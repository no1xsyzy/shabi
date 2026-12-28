"""Local peer accounting and progress checks inspired by PBH's ProgressCheatBlocker."""

from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address, ip_network
from uuid import UUID

import libtorrent as lt
from pydantic import BaseModel, Field, IPvAnyNetwork
from shabi_core import StorageActor


class PeerPolicy(BaseModel):
    minimum_size: int = Field(default=50_000_000, gt=0)
    maximum_gap: float = Field(default=0.10, gt=0, le=1)
    maximum_rewind: float = Field(default=0.07, gt=0, le=1)
    grace_seconds: int = Field(default=30, ge=1)
    excessive_ratio: float = Field(default=1.5, ge=1, allow_inf_nan=False)
    ipv6_prefix: int = Field(default=64, ge=48, le=128)
    ban_seconds: int = Field(default=86400, gt=0)
    retention_seconds: int = Field(default=14 * 86400, gt=0)


class Traffic(BaseModel):
    uploaded: int = 0
    peak: float = 0
    seen: int = 0


class Ban(BaseModel):
    network: IPvAnyNetwork
    address: str
    release: UUID
    client: str
    reason: str
    uploaded: int
    progress: float
    started: int
    expires: int


class Ledger(BaseModel):
    traffic: dict[str, Traffic] = Field(default_factory=dict)
    bans: list[Ban] = Field(default_factory=list)


@dataclass
class Peer:
    release: UUID
    address: str
    client: str
    uploaded: int
    progress: float
    rate: int
    port: int
    down_rate: int
    downloaded: int
    warning: str = ""


class PeerGuard:
    def __init__(self, policy: PeerPolicy, storage: StorageActor):
        self.policy = policy
        self.storage = storage
        data = storage.read_state("bt.peers")
        self.ledger = Ledger.model_validate_json(data) if data is not None else Ledger()
        self.active = {ban.network: ban for ban in self.ledger.bans}
        self.live: list[Peer] = []
        self.blocked = 0
        self._counters: dict[tuple[str, str], int] = {}
        self._warnings: dict[tuple[str, str], tuple[str, int]] = {}
        self._previous: dict[tuple[str, str], tuple[str, int]] = {}
        self._next_cleanup = 0
        self.dirty = False
        self.filter_changed = False

    def save(self):
        if self.dirty:
            self.storage.write_state("bt.peers", self.ledger.model_dump_json().encode())
            self.dirty = False

    def combined_filter(self, base: lt.ip_filter) -> lt.ip_filter:
        # session_params copies its input. Keep the original BTN filter for expiry.
        params = lt.session_params()
        params.ip_filter = base
        rules = params.ip_filter
        for net in self.active:
            rules.add_rule(str(net.network_address), str(net.broadcast_address), 1)
        return rules

    def begin(self, now: int):
        self.live.clear()
        # A missing sample breaks a progress check, but does not erase upload history.
        self._previous, self._warnings = self._warnings, {}
        for net, ban in list(self.active.items()):
            if ban.expires <= now:
                del self.active[net]
                self.filter_changed = True
        if now >= self._next_cleanup:
            cutoff = now - self.policy.retention_seconds
            self._next_cleanup = now + 3600
            old = self.ledger
            self.ledger = Ledger(
                traffic={k: v for k, v in old.traffic.items() if v.seen > cutoff},
                bans=[ban for ban in old.bans if ban.expires > cutoff],
            )
            if len(old.traffic) != len(self.ledger.traffic) or len(old.bans) != len(
                self.ledger.bans
            ):
                self.dirty = True
            self._counters = {
                k: v for k, v in self._counters.items() if k[0] in self.ledger.traffic
            }

    def observe(self, release: UUID, torrent: str, size: int, info: lt.peer_info, now: int):
        if info.connection_type != lt.peer_info.standard_bittorrent or info.flags & (
            lt.peer_info.connecting | lt.peer_info.handshake
        ):
            return
        addr = ip_address(info.ip[0])
        if isinstance(addr, IPv6Address):
            addr = addr.ipv4_mapped or addr
        prefix = self.policy.ipv6_prefix if addr.version == 6 else 32
        net = ip_network((addr, prefix), strict=False)
        if net in self.active or ip_network(addr) in self.active:
            return
        key = f"{torrent}/{net}"
        address = str(addr)
        counter = (key, address)
        progress = min(1.0, max(0.0, info.progress))
        try:
            client = info.client[:96] or "Unknown"
            if isinstance(client, bytes):
                client = client.decode("utf-8", errors="replace")
        except UnicodeError:
            client = "Unknown"
        traffic = self.ledger.traffic.get(key)
        peer = Peer(
            release,
            address,
            client,
            traffic.uploaded if traffic else 0,
            progress,
            info.payload_up_speed,
            info.ip[1],
            info.payload_down_speed,
            info.total_download,
        )
        self.live.append(peer)
        if size <= 0:
            return

        # libtorrent can restore the previous payload counter rounded down to KiB
        # on a new connection. A full reset starts a new counter, even on the same IP.
        total = info.total_upload
        previous = self._counters.get(counter, 0)
        if total < previous and total != previous // 1024 * 1024:
            previous = 0
        if total or previous:
            self._counters[counter] = max(previous, total)
        if total <= 0:
            return
        delta = max(0, total - previous)
        if traffic is None:
            traffic = self.ledger.traffic[key] = Traffic()
        if delta or progress > traffic.peak:
            traffic.uploaded += delta
            traffic.seen = now
            self.dirty = True
        peer.uploaded = traffic.uploaded
        policy = self.policy
        reason = ""
        if traffic.uploaded > max(size, policy.minimum_size) * policy.excessive_ratio:
            reason = "Excessive download"
        elif size >= policy.minimum_size:
            if traffic.peak - progress > policy.maximum_rewind:
                reason = "Progress rewind"
            elif min(1, traffic.uploaded / size) - progress > policy.maximum_gap:
                reason = "Progress gap"
        traffic.peak = max(traffic.peak, progress)
        if not reason:
            return
        if reason != "Excessive download":
            prior, since = self._previous.get(counter, ("", now))
            if prior != reason:
                if not delta:
                    return
                since = now
            self._warnings[counter] = (reason, since)
            peer.warning = reason
            if now - since < policy.grace_seconds:
                return

        self.ban(peer, now, reason, net)

    def ban(self, peer: Peer, now: int, reason: str = "Manual", network=None):
        # Manual actions target one address even when automatic checks group IPv6 peers.
        net = network or ip_network(peer.address)
        ban = Ban(
            network=net,
            address=peer.address,
            release=peer.release,
            client=peer.client,
            reason=reason,
            uploaded=peer.uploaded,
            progress=peer.progress,
            started=now,
            expires=now + self.policy.ban_seconds,
        )
        self.active[net] = ban
        self.ledger.bans.append(ban)
        self.live = [p for p in self.live if ip_address(p.address) not in net]
        self.filter_changed = self.dirty = True
        # Start with a clean slate after the ban, even on other torrents.
        for k in list(self.ledger.traffic):
            if k.endswith(f"/{net}"):
                del self.ledger.traffic[k]
        self._warnings = {k: v for k, v in self._warnings.items() if k[0] in self.ledger.traffic}
