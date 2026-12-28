import asyncio
from collections.abc import Callable
from time import monotonic, time
from typing import Literal
from uuid import UUID

import httpx
import libtorrent as lt
from celeb.actor import task
from celeb.theatre import Act, Auditorium
from pydantic import Field, HttpUrl, PrivateAttr
from shabi_core import DownloadActor, Release, Scraper, Storage

from .manual import manual_release
from .peers import PeerGuard, PeerPolicy
from .resume import ResumeStore
from .rules import RULES_URL, parse_rules, update_cache
from .transfers import Limits, Transfer, Transfers
from .ui import transfer_act

_FAILURES = (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, RuntimeError)


class BittorrentDownloader(DownloadActor):
    cls: Literal["shabi_download_bittorrent"] = "shabi_download_bittorrent"
    storage: Storage
    scraper: Scraper | None = None
    checkpoint_seconds: int = Field(default=300, ge=1)
    hosting: Auditorium | None = None
    start_on_demand: bool = False
    rules_url: HttpUrl = HttpUrl(RULES_URL)
    refresh_seconds: int = Field(default=21600, ge=60)
    listen_interfaces: str = "0.0.0.0:6881,[::]:6881"
    enable_dht: bool = True
    peer_policy: PeerPolicy = Field(default_factory=PeerPolicy)

    _manual: dict[UUID, Release] = PrivateAttr(default_factory=dict)
    _new_task: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _queue_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _unsubscribe: Callable[[], None] | None = None
    _guard: PeerGuard
    _base_filter: lt.ip_filter
    _client: httpx.AsyncClient | None = None
    _act: Act
    _session: lt.session | None = None
    _handles: dict[UUID, lt.torrent_handle] = PrivateAttr(default_factory=dict)
    _adding: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _transfers: Transfers = PrivateAttr(default_factory=Transfers)
    _protection: str = "Waiting for first transfer"
    _restore: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _resume: ResumeStore
    _checkpoint_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _checkpoint_due: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _saving: dict[lt.torrent_handle, UUID] = PrivateAttr(default_factory=dict)
    _saved: dict[UUID, bytes] = PrivateAttr(default_factory=dict)

    @property
    def protection(self) -> str:
        return self._protection

    @property
    def transfers(self) -> Transfers:
        return self._transfers

    @property
    def guard(self) -> PeerGuard:
        return self._guard

    async def _fetch(self, url: str, limit: int) -> bytes:
        async with self._client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > limit:
                    raise ValueError("Download exceeds size limit")
                data.extend(chunk)
            return bytes(data)

    async def _rules(self) -> lt.ip_filter:
        text = (await self._fetch(str(self.rules_url), 8 << 20)).decode("utf-8")
        return await asyncio.to_thread(update_cache, self.storage, text)

    async def _start(self):
        self._resume = ResumeStore(self.storage, self.cls)
        self._checkpoint_due.clear()
        self._guard = PeerGuard(self.peer_policy, self.storage)
        self._guard.begin(int(time()))
        data = self.storage.read_state("bt.transfers")
        self._transfers = Transfers.model_validate_json(data) if data is not None else Transfers()
        self._unsubscribe = self.storage.on_removal(self._forget)
        self._manual.clear()
        for ident, row in list(self.transfers.entries.items()):
            if self.storage.removed(ident):
                del self.transfers.entries[ident]
        for release in await self.storage.releases():
            if release.metadata.get(self.cls, {}).get("manual") and (
                not release.media or (self.scraper and self.scraper.needs_refresh(release))
            ):
                self._queue_manual(release)
        self._client = None
        if not self.start_on_demand:
            await self._open_session()
        if self.hosting:
            self._act = transfer_act(self, self.hosting)
            self.hosting.install(self._act)
        self._restore.set()

    def _queue_manual(self, release: Release):
        self._manual[release.id] = release
        self._transfers.entries.setdefault(
            release.id, Transfer(title=release.title, source=release.source or "")
        )
        self._new_task.set()

    async def enqueue(self, source: str, title: str = "", bgm_url: str = "") -> bool:
        release = manual_release(source, title, bgm_url)
        async with self._queue_lock:
            if any(row.source == release.source for row in self.transfers.entries.values()):
                return False
            if await self.storage.load(release.id) is not None:
                return False
            release.metadata[self.cls] = {"manual": True, "auto_title": not title.strip()}
            await self.storage.store(release, restore=True)
            self._queue_manual(release)
            return True

    @task
    async def _manual_loop(self):
        retry_at = {}
        while True:
            self._new_task.clear()
            for ident, release in list(self._manual.items()):
                if ident not in self._manual or monotonic() < retry_at.get(ident, 0):
                    continue
                try:
                    old = release.progress
                    if not release.media:
                        await self.download(release)
                    if release.media:
                        await self.storage.store(release)
                        if self.scraper:
                            try:
                                await self.scraper.scrape(release)
                            except (*_FAILURES, LookupError) as exc:
                                self._logger.warning(
                                    "Metadata unavailable for %s (%s)", ident, type(exc).__name__
                                )
                    if old != release.progress or release.media:
                        await self.storage.store(release)
                    if release.media:
                        self._manual.pop(ident, None)
                        retry_at.pop(ident, None)
                except _FAILURES as exc:
                    self._logger.warning(
                        "Manual transfer %s failed (%s)", ident, type(exc).__name__
                    )
                    retry_at[ident] = monotonic() + 60
            try:
                await asyncio.wait_for(self._new_task.wait(), 3 if self._manual else None)
            except TimeoutError:
                pass

    async def _open_session(self):
        self._protection = "Loading rules"
        if self._client is None:
            self._client = await self.push_async_context_manager(
                await asyncio.to_thread(httpx.AsyncClient, timeout=30, follow_redirects=True)
            )
        try:
            rules = await self._rules()
            self._protection = "Active"
        except _FAILURES as exc:
            self._logger.warning("PBH-BTN unavailable (%s), trying cache", type(exc).__name__)
            try:
                rules = parse_rules((self.storage.read_state("bt.rules") or b"").decode())
                self._protection = "Using cached rules"
            except (OSError, ValueError, RuntimeError) as error:
                self._protection = "Blocked · no valid rules"
                raise RuntimeError("No valid PBH-BTN rules. Refusing to start") from error

        params = lt.session_params()
        self._base_filter = rules
        params.ip_filter = self.guard.combined_filter(rules)
        params.settings = {
            "alert_mask": int(
                lt.alert_category.ip_block | lt.alert_category.storage | lt.alert_category.status
            ),
            "listen_interfaces": self.listen_interfaces,
            "enable_dht": self.enable_dht,
            "enable_lsd": False,
            "enable_upnp": False,
            "enable_natpmp": False,
            "ssrf_mitigation": True,
            "apply_filter_to_dht": True,
        }
        if self._started:
            self._session = lt.session(params)

    async def refresh_rules(self):
        try:
            rules = await self._rules()
            if self._session is not None:
                self._session.set_ip_filter(self.guard.combined_filter(rules))
                self._base_filter = rules
                self._protection = "Active"
        except _FAILURES as exc:
            self._protection = "Using previous rules"
            self._logger.warning("Keeping previous PBH-BTN filter (%s)", type(exc).__name__)

    @task
    async def _refresh_loop(self):
        while True:
            await asyncio.sleep(self.refresh_seconds)
            if self._session is not None:
                await self.refresh_rules()

    def _save(self):
        self._transfers.save(self.storage)
        self.guard.save()

    def set_limits(self, limits: Limits):
        self._transfers.model_copy(update={"limits": limits}).save(self.storage)
        self._transfers.limits = limits
        self._sample()
        self._restore.set()

    async def _forget(self, ids: frozenset[UUID]) -> set[UUID]:
        async with self._checkpoint_lock, self._adding:
            affected = set()
            for ident in ids:
                handle = self._handles.pop(ident, None)
                if handle is not None:
                    affected.add(handle)
                self._manual.pop(ident, None)
                self._saved.pop(ident, None)
                self._resume.invalidate(ident)
                self.transfers.entries.pop(ident, None)
            for handle in affected:
                self._saving.pop(handle, None)
                if handle not in self._handles.values():
                    handle.pause()
                    self._session.remove_torrent(handle)
                elif all(
                    self.transfers.entries[i].paused
                    for i, h in self._handles.items()
                    if h == handle
                ):
                    handle.unset_flags(lt.torrent_flags.auto_managed)
                    handle.pause()
            self._save()
            return {row.cache_id or ident for ident, row in self.transfers.entries.items()}

    async def set_paused(self, ident: UUID, paused: bool):
        async with self._adding:
            row = self.transfers.entries[ident]
            if row.paused == paused:
                return
            handle = self._handles.get(ident)
            reason = row.reached(self.transfers.limits)
            if reason:
                row.stopped, row.status = True, reason
                row.idle()
            elif paused:
                if handle is not None and not any(
                    h == handle and i != ident and not self.transfers.entries[i].paused
                    for i, h in self._handles.items()
                ):
                    handle.unset_flags(lt.torrent_flags.auto_managed)
                    handle.pause()
                row.idle()
                self._checkpoint_due.set()
            else:
                row.status = "Queued"
                if handle is not None:
                    handle.set_flags(lt.torrent_flags.auto_managed)
                    handle.resume()
                self._new_task.set()
                self._restore.set()
            row.paused = paused and not reason
            self._save()

    def _drain_alerts(self):
        # pop_alerts consumes the whole queue. Keep filtering and resume saves together.
        for alert in self._session.pop_alerts():
            if isinstance(alert, lt.peer_blocked_alert) and alert.reason == lt.reason_t.ip_filter:
                self.guard.blocked += 1
            elif isinstance(alert, (lt.torrent_finished_alert, lt.torrent_paused_alert)):
                self._checkpoint_due.set()
            elif isinstance(alert, (lt.save_resume_data_alert, lt.save_resume_data_failed_alert)):
                ident = self._saving.pop(alert.handle, None)
                if ident is None:
                    continue
                if isinstance(alert, lt.save_resume_data_alert):
                    self._saved[ident] = lt.write_resume_data_buf(alert.params)
                else:
                    self._logger.warning("Could not generate resume data for %s", ident)

    async def _checkpoint(self, *, final: bool = False):
        async with self._checkpoint_lock:
            if self._session is None or (not self._started and not final):
                return
            self._drain_alerts()
            for ident, handle in self._handles.items():
                # The first release owns the shared handle's cache and checkpoint.
                if handle in self._saving:
                    continue
                try:
                    status = handle.status()
                    if (
                        not status.has_metadata
                        or status.errc.value()
                        or status.state
                        in (
                            lt.torrent_status.checking_files,
                            lt.torrent_status.checking_resume_data,
                        )
                    ):
                        continue
                    if (
                        not final
                        and not handle.need_save_resume_data()
                        and self._resume.exists(ident)
                    ):
                        continue
                    handle.save_resume_data(
                        lt.torrent_handle.save_info_dict | lt.torrent_handle.flush_disk_cache
                    )
                    self._saving[handle] = ident
                except RuntimeError:
                    self._logger.warning("Cannot request resume data for %s", ident)
            deadline = monotonic() + 5
            while self._saving and monotonic() < deadline:
                await asyncio.sleep(0.025)
                self._drain_alerts()
            if self._saving:
                self._logger.warning("Timed out waiting for %d resume records", len(self._saving))
                self._saving.clear()
            saved, self._saved = self._saved, {}
            for ident, raw in saved.items():
                source = self.transfers.entries[ident].source
                try:
                    await asyncio.to_thread(
                        self._resume.save,
                        ident,
                        source,
                        raw,
                        self.transfers.entries[ident].cache_id,
                    )
                except (OSError, ValueError, RuntimeError):
                    self._logger.warning("Could not write resume data for %s", ident)

    @task
    async def _checkpoint_loop(self):
        while self._started:
            try:
                await asyncio.wait_for(self._checkpoint_due.wait(), self.checkpoint_seconds)
            except TimeoutError:
                pass
            self._checkpoint_due.clear()
            await self._checkpoint()

    def _sample(self):
        now = int(time())
        guard = self.guard
        guard.begin(now)
        if self._session is not None:
            self._drain_alerts()
        seen = {}
        for ident, handle in self._handles.items():
            try:
                row = self._transfers.entries[ident]
                status = row.sample(handle, self._transfers.limits)
                row.transferring = 0
                if row.paused or row.stopped or not status.num_peers or status.paused:
                    row.peers = 0
                    continue
                hashes = status.info_hashes
                torrent = str(hashes.v1 if hashes.has_v1() else hashes.v2)
                if torrent not in seen:
                    start = len(guard.live)
                    for peer in handle.get_peer_info():
                        guard.observe(ident, torrent, row.size, peer, now)
                    seen[torrent] = guard.live[start:]
                connected = seen[torrent]
                row.peers = len(connected)
                row.transferring = sum(bool(peer.rate or peer.down_rate) for peer in connected)
            except RuntimeError:
                self._transfers.entries[ident].idle()
                self._transfers.entries[ident].status = "Transfer error"
        if guard.filter_changed:
            try:
                self._apply_bans()
            except OSError:
                self._logger.warning("Could not checkpoint peer bans")

    def _apply_bans(self):
        if self._session is not None:
            self._session.set_ip_filter(self.guard.combined_filter(self._base_filter))
        self.guard.filter_changed = False
        self.guard.save()

    def same_transfer(self, left: UUID, right: UUID) -> bool:
        if (row := self.transfers.entries.get(right)) is None or row.paused or row.stopped:
            return False
        return left == right or (
            left in self._handles and self._handles[left] == self._handles.get(right)
        )

    def ban_peer(self, release: UUID, address: str) -> bool:
        for peer in self.guard.live:
            if self.same_transfer(peer.release, release) and peer.address == address:
                self.guard.ban(peer, int(time()))
                self._apply_bans()
                return True
        return False

    @task
    async def _monitor(self):
        next_save = monotonic() + 15
        while self._started:
            self._sample()
            if self._handles and monotonic() >= next_save:
                try:
                    self._save()
                except OSError:
                    self._logger.warning("Could not checkpoint transfers")
                next_save = monotonic() + 15
            await asyncio.sleep(1)

    @task
    async def _restore_seeding(self):
        # RSS stops checking completed releases. Their seeding lifecycle belongs here.
        while True:
            await self._restore.wait()
            self._restore.clear()
            for ident, row in list(self._transfers.entries.items()):
                if ident in self._handles or row.paused or not row.complete:
                    continue
                if reason := row.reached(self._transfers.limits):
                    row.stopped, row.status = True, reason
                    continue
                try:
                    if not self.storage.local_fs_cache(row.cache_id or ident, self.cls).available():
                        row.status = "Media unavailable"
                        continue
                    await self._ensure(ident, row)
                except _FAILURES as exc:
                    row.status = f"Cannot resume ({type(exc).__name__})"

    async def _stop(self):
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self.hosting:
            self.hosting.uninstall(self._act)
        self._sample()
        if self._session is not None:
            self._session.pause()
            await self._checkpoint(final=True)
            self._handles.clear()
            self._session = None
        self._save()

    async def _ensure(
        self, ident: UUID, row: Transfer, *, checking: bool = False
    ) -> lt.torrent_handle:
        async with self._adding:
            if (
                self.transfers.entries.get(ident) is not row
                or row.paused
                or self.storage.removed(ident)
            ):
                raise ValueError("Transfer is no longer scheduled")
            if ident in self._handles:
                return self._handles[ident]
            if self._session is None:
                await self._open_session()
            try:
                params = await asyncio.to_thread(self._resume.load, ident, row.source, row.cache_id)
            except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
                self._logger.warning("Ignoring invalid resume data for %s", ident)
                params = None
            if params is not None:
                # A checkpoint can record a limit pause. Current limits own the queue.
                params.flags |= lt.torrent_flags.auto_managed | lt.torrent_flags.paused
                params.flags &= ~(
                    lt.torrent_flags.seed_mode
                    | lt.torrent_flags.no_verify_files
                    | lt.torrent_flags.stop_when_ready
                )
            elif row.source.startswith("magnet:?"):
                params = lt.parse_magnet_uri(row.source)
            else:
                url = HttpUrl(row.source)
                data = await self._fetch(str(url), 16 << 20)
                params = lt.load_torrent_buffer(data)

            params.flags |= lt.torrent_flags.apply_ip_filter
            params.flags &= ~lt.torrent_flags.duplicate_is_error
            if checking and row.stopped:
                if params.ti is None:
                    raise ValueError("No torrent metadata available")
                params.flags &= ~lt.torrent_flags.auto_managed
                params.flags |= lt.torrent_flags.paused
            params.save_path = self.storage.local_fs_cache(row.cache_id or ident, self.cls).location
            params.total_downloaded = max(params.total_downloaded, row.downloaded)
            params.total_uploaded = max(params.total_uploaded, row.uploaded)
            params.seeding_time = max(params.seeding_time, row.seconds)
            if self._session is None or not self._started:
                raise RuntimeError("Downloader stopped")
            handle = self._session.add_torrent(params)
            for owner, current in self._handles.items():
                if current == handle:
                    row.cache_id = self.transfers.entries[owner].cache_id or owner
                    if not checking and not row.reached(self.transfers.limits):
                        handle.set_flags(lt.torrent_flags.auto_managed)
                        handle.resume()
                    break
            self._handles[ident] = handle
            if not checking:
                row.stopped = False
            return handle

    async def recheck(self, ident: UUID):
        row = self.transfers.entries[ident]
        async with self._checkpoint_lock:
            if (
                ident not in self._handles
                and not self.storage.local_fs_cache(row.cache_id or ident, self.cls).available()
            ):
                raise ValueError("No local files to verify")
            handle = await self._ensure(ident, row, checking=True)
            if not handle.status().has_metadata:
                raise ValueError("No torrent metadata available")
            self._resume.invalidate(ident)
            handle.force_recheck()
            if row.stopped:
                handle.set_flags(lt.torrent_flags.stop_when_ready)
                handle.resume()
            row.status = "Checking files"
            row.active = False

    async def download(self, release: Release) -> Release:
        if not self._started:
            raise RuntimeError("Start the downloader before adding a torrent")
        if release.id not in self.transfers.entries and self.storage.removed(release.id):
            return release
        row = self._transfers.entries.setdefault(
            release.id, Transfer(title=release.title, source=release.source or "")
        )
        if row.paused:
            return release
        try:
            handle = await self._ensure(release.id, row)
            status = row.sample(handle, self._transfers.limits)
        except _FAILURES as exc:
            row.status = f"Waiting to retry ({type(exc).__name__})"
            raise
        hashes = status.info_hashes
        state = release.metadata.setdefault(self.cls, {})
        if state.get("auto_title") and status.has_metadata and status.name:
            release.title = row.title = release.group.title = status.name
        state.update(
            {
                "v1": str(hashes.v1) if hashes.has_v1() else None,
                "v2": str(hashes.v2) if hashes.has_v2() else None,
                "state": row.status,
                "peers": row.peers,
                "download_rate": row.rate,
                "ratio": row.ratio,
                "seeding_seconds": row.seconds,
                "filter": "PBH-BTN",
            }
        )
        release.progress = row.progress
        if status.is_seeding and status.has_metadata:
            cache = self.storage.local_fs_cache(row.cache_id or release.id, self.cls)
            if not cache.matches(status.save_path) or not cache.available():
                raise ValueError("Unexpected media cache")
            release.media = await asyncio.to_thread(cache.reference)
            self._save()
        return release
