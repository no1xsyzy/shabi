import asyncio
import hashlib
import os
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
import libtorrent as lt
from shabi_core import Release, ReleaseGroup
from shabi_download_bittorrent import BittorrentDownloader
from shabi_download_bittorrent.rules import update_cache
from shabi_download_bittorrent.transfers import Limits, Transfer, Transfers
from shabi_storage_filesystem import FilesystemStorage

RULES = b"# test\n192.0.2.0/24\n2001:db8::/32 # IPv6\n198.51.100.2\n"


class BitTorrentTests(IsolatedAsyncioTestCase):
    def setUp(self):
        # Avoid network access and system proxy discovery in the tests.
        client = httpx.AsyncClient
        self.enterContext(
            patch(
                "httpx.AsyncClient",
                side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(lambda _: httpx.Response(503)), **kw
                ),
            )
        )
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bt = BittorrentDownloader(
            listen_interfaces="127.0.0.1:0",
            enable_dht=False,
            storage=FilesystemStorage(
                root=self.root, state_aliases={"bt.resume": "resume/{id}.fastresume"}
            ),
        )

    def test_filter_and_cache(self):
        rules = update_cache(self.bt.storage, RULES.decode())
        self.assertEqual(rules.access("192.0.2.255"), 1)
        self.assertEqual(rules.access("192.0.3.0"), 0)
        self.assertEqual(rules.access("2001:db8::1"), 1)
        self.assertEqual(rules.access("198.51.100.2"), 1)
        for text in ["# no rules", "0.0.0.0/0", "192.0.2.0/24\n<html>"]:
            with self.assertRaises(ValueError):
                update_cache(self.bt.storage, text)
        self.assertEqual(self.bt.storage.read_state("bt.rules"), RULES)

    async def test_no_unprotected_start(self):
        with patch.object(BittorrentDownloader, "_fetch", side_effect=OSError):
            with self.assertRaisesRegex(RuntimeError, "No valid PBH-BTN"):
                await self.bt.start()
            self.assertIsNone(self.bt._session)
            self.assertTrue(self.bt._client.is_closed)

    async def test_cached_rules_and_magnet(self):
        self.bt.storage.write_state("bt.rules", RULES)
        release = Release(
            title="test", group=ReleaseGroup(title="test"), source="magnet:?xt=urn:btih:" + "a" * 40
        )
        with patch.object(BittorrentDownloader, "_fetch", side_effect=OSError):
            async with self.bt.context():
                self.assertEqual(self.bt._session.get_ip_filter().access("192.0.2.2"), 1)
                for _ in range(2):
                    await self.bt.download(release)
                self.assertEqual(len(self.bt._session.get_torrents()), 1)
                self.assertIsNone(release.media)
                self.assertEqual(release.metadata[self.bt.cls]["v1"], "a" * 40)
                self.assertTrue(
                    self.bt._handles[release.id].flags() & lt.torrent_flags.apply_ip_filter
                )
        self.assertIsNone(self.bt._session)
        self.assertFalse(self.bt._handles)

    async def test_live_filter_replacement(self):
        with patch.object(
            BittorrentDownloader, "_fetch", side_effect=[RULES, b"<html>", b"203.0.113.4"]
        ):
            async with self.bt.context():
                await self.bt.refresh_rules()
                self.assertEqual(self.bt._session.get_ip_filter().access("192.0.2.2"), 1)
                self.assertEqual(self.bt.storage.read_state("bt.rules"), RULES)
                await self.bt.refresh_rules()
                rules = self.bt._session.get_ip_filter()
                self.assertEqual(rules.access("192.0.2.2"), 0)
                self.assertEqual(rules.access("203.0.113.4"), 1)

    def local_seed(self):
        release = Release(
            title="Sample",
            group=ReleaseGroup(title="Group"),
            source="https://example.org/test.torrent",
        )
        path = (self.root / "media") / str(release.id) / "sample.mkv"
        path.parent.mkdir(parents=True)
        piece = b"x" * 16384
        path.write_bytes(piece * 128)
        torrent = lt.bencode(
            {
                b"info": {
                    b"name": b"sample.mkv",
                    b"piece length": len(piece),
                    b"length": path.stat().st_size,
                    b"pieces": hashlib.sha1(piece).digest() * 128,
                }
            }
        )
        checkpoint = self.root / "resume" / f"{release.id}.fastresume"
        return release, path, torrent, checkpoint

    async def wait_for_seed(self, release):
        async with asyncio.timeout(8):
            while release.id not in self.bt._handles:
                await asyncio.sleep(0.05)
            handle = self.bt._handles[release.id]
            while not handle.status().is_seeding:
                await asyncio.sleep(0.05)
            self.bt._sample()
            return handle

    async def blocks_read(self):
        session = self.bt._session
        async with asyncio.timeout(3), self.bt._checkpoint_lock:
            self.bt._drain_alerts()
            while True:
                session.post_session_stats()
                await asyncio.sleep(0.03)
                for alert in session.pop_alerts():
                    if isinstance(alert, lt.session_stats_alert):
                        return alert.values["disk.num_blocks_read"]

    def restart(self):
        self.bt = BittorrentDownloader(
            storage=FilesystemStorage(
                root=self.root, state_aliases={"bt.resume": "resume/{id}.fastresume"}
            ),
            listen_interfaces="127.0.0.1:0",
            enable_dht=False,
        )

    async def test_fast_resume_avoids_payload_reads_and_supports_recheck(self):
        release, path, torrent, checkpoint = self.local_seed()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                await self.bt.download(release)
                await self.wait_for_seed(release)
                self.assertGreaterEqual(await self.blocks_read(), 128)
        params = lt.read_resume_data(checkpoint.read_bytes())
        self.assertTrue(params.ti)
        self.assertEqual(sum(params.have_pieces), 128)
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES]) as fetch:
            async with self.bt.context():
                handle = await self.wait_for_seed(release)
                self.assertEqual(await self.blocks_read(), 0)
                self.assertTrue(handle.flags() & lt.torrent_flags.apply_ip_filter)
                await self.bt.recheck(release.id)
                await self.wait_for_seed(release)
                self.assertGreaterEqual(await self.blocks_read(), 128)
                self.assertEqual(fetch.await_count, 1)
        self.assertTrue(checkpoint.exists())
        self.assertTrue(path.exists())

    async def test_manual_task_resumes_and_publishes_without_rss(self):
        from shabi_download_bittorrent.manual import manual_release

        original, path, torrent, _ = self.local_seed()
        release = manual_release(original.source)
        cache = self.bt.storage.local_fs_cache(release.id, self.bt.cls)
        cache.folder.mkdir(parents=True)
        (cache.folder / path.name).write_bytes(path.read_bytes())
        self.assertTrue(await self.bt.enqueue(original.source))
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context(), asyncio.timeout(12):
                while not (saved := await self.bt.storage.load(release.id)).media:
                    await asyncio.sleep(0.1)
                self.assertEqual(saved.title, "sample.mkv")
                self.assertEqual(saved.media.names, ["sample.mkv"])
                self.assertTrue(saved.metadata[self.bt.cls]["manual"])
                self.assertFalse(await self.bt.enqueue(original.source))

    async def test_manual_pause_survives_restart_and_limit_changes(self):
        release, _, torrent, _ = self.local_seed()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                await self.bt.download(release)
                handle = await self.wait_for_seed(release)
                await self.bt.set_paused(release.id, True)
                self.bt.set_limits(Limits(ratio=6))
                self.assertTrue(handle.status().paused)
                self.assertFalse(handle.flags() & lt.torrent_flags.auto_managed)
                self.assertEqual(self.bt.transfers.entries[release.id].phase, "Paused")
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES]):
            async with self.bt.context():
                await self.bt.download(release)
                self.assertNotIn(release.id, self.bt._handles)
                await self.bt.set_paused(release.id, False)
                handle = await self.wait_for_seed(release)
                self.assertTrue(handle.flags() & lt.torrent_flags.auto_managed)
                await self.bt.set_paused(release.id, True)
                self.bt.set_limits(Limits(ratio=0))
                await self.bt.set_paused(release.id, False)
                self.assertEqual(self.bt.transfers.entries[release.id].phase, "Completed")
                self.assertTrue(handle.status().paused)
                self.bt.set_limits(Limits())
                self.assertFalse(handle.status().paused)

    async def test_duplicate_handle_uses_original_cache_and_checkpoint(self):
        release, _, torrent, checkpoint = self.local_seed()
        duplicate = Release(title="Alias", group=release.group, source=release.source)
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent, torrent]):
            async with self.bt.context():
                await self.bt.download(release)
                await self.wait_for_seed(release)
                await self.bt.download(release)
                await self.bt.download(duplicate)
                self.assertEqual(duplicate.media.id, release.id)
                self.assertEqual(duplicate.media, release.media)
        self.assertTrue(checkpoint.exists())
        self.assertFalse(self.bt.storage.has_state(f"bt.resume:{duplicate.id}"))

    async def test_changed_media_and_bad_resume_fall_back(self):
        release, path, torrent, checkpoint = self.local_seed()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                await self.bt.download(release)
                await self.wait_for_seed(release)
        stamp = path.stat().st_mtime_ns + 10_000_000_000
        os.utime(path, ns=(stamp, stamp))
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES]):
            async with self.bt.context():
                await self.wait_for_seed(release)
                self.assertGreaterEqual(await self.blocks_read(), 128)
        checkpoint.write_bytes(b"bad resume")
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                await self.wait_for_seed(release)
                self.assertGreaterEqual(await self.blocks_read(), 128)
        self.assertTrue(lt.read_resume_data(checkpoint.read_bytes()).ti)

    async def test_periodic_partial_checkpoint_and_recovery(self):
        release, path, torrent, checkpoint = self.local_seed()
        path.write_bytes(path.read_bytes()[: 16384 * 32])
        self.bt.checkpoint_seconds = 1
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context(), asyncio.timeout(6):
                await self.bt.download(release)
                while not checkpoint.exists():
                    await asyncio.sleep(0.05)
                self.assertEqual(sum(lt.read_resume_data(checkpoint.read_bytes()).have_pieces), 32)
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES]):
            async with self.bt.context(), asyncio.timeout(6):
                await self.bt.download(release)
                handle = self.bt._handles[release.id]
                while handle.status().state != lt.torrent_status.downloading:
                    await asyncio.sleep(0.05)
                self.assertEqual(handle.status().num_pieces, 32)
                self.assertEqual(await self.blocks_read(), 0)

    async def test_force_recheck_does_not_restart_limited_seed(self):
        release, _, torrent, checkpoint = self.local_seed()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                self.bt.set_limits(Limits(ratio=0))
                await self.bt.download(release)
                await self.wait_for_seed(release)
        self.assertTrue(checkpoint.exists())
        self.restart()
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES]):
            async with self.bt.context():
                self.assertFalse(self.bt._handles)
                await self.bt.recheck(release.id)
                handle = await self.wait_for_seed(release)
                self.assertTrue(handle.status().paused)
                self.assertFalse(handle.status().announcing_to_trackers)
                self.assertFalse(handle.status().announcing_to_dht)
                self.assertGreaterEqual(await self.blocks_read(), 128)
                self.bt.set_limits(Limits())
                self.assertFalse(handle.status().paused)

    async def test_live_peer_ban(self):
        release = Release(
            title="probe",
            group=ReleaseGroup(title="probe"),
            source="magnet:?xt=urn:btih:" + "a" * 40,
        )
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, b"203.0.113.4"]):
            async with self.bt.context(), asyncio.timeout(12):
                await self.bt.download(release)
                session = self.bt._session
                while not session.listen_port() or self.bt._handles[release.id].status().paused:
                    await asyncio.sleep(0.05)
                endpoint = ("127.0.0.1", session.listen_port())
                reader, writer = await asyncio.open_connection(*endpoint)
                try:
                    writer.write(
                        b"\x13BitTorrent protocol" + bytes(8) + bytes.fromhex("a" * 40) + b"x" * 20
                    )
                    await writer.drain()
                    await reader.readexactly(68)
                    while not self.bt.guard.live:
                        await asyncio.sleep(0.1)
                    self.assertFalse(self.bt.ban_peer(release.id, "192.0.2.11"))
                    self.assertTrue(self.bt.ban_peer(release.id, "127.0.0.1"))
                    self.assertTrue(self.bt.storage.has_state("bt.peers"))
                    await self.bt.refresh_rules()
                    rules = session.get_ip_filter()
                    self.assertTrue(rules.access("127.0.0.1"))
                    self.assertTrue(rules.access("203.0.113.4"))
                    self.assertFalse(rules.access("192.0.2.1"))
                    while self.bt._handles[release.id].status().num_peers:
                        await asyncio.sleep(0.1)
                    _, rejected = await asyncio.open_connection(*endpoint)
                    rejected.close()
                    while not self.bt.guard.blocked:
                        await asyncio.sleep(0.1)
                finally:
                    writer.close()

    async def test_progress_gap_disconnects_a_real_peer(self):
        # Request a piece from a local seed without announcing it via HAVE.
        payload = b"x" * 16384
        info = {
            b"name": b"probe.bin",
            b"piece length": 16384,
            b"length": 2 * len(payload),
            b"pieces": hashlib.sha1(payload).digest() * 2,
        }
        torrent = lt.bencode({b"info": info})
        release = Release(
            title="probe",
            group=ReleaseGroup(title="probe"),
            source="https://example.org/probe.torrent",
        )
        media = (self.root / "media") / str(release.id)
        media.mkdir(parents=True)
        (media / "probe.bin").write_bytes(payload * 2)
        self.bt.peer_policy.minimum_size = 1
        self.bt.peer_policy.grace_seconds = 1
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context(), asyncio.timeout(18):
                await self.bt.download(release)
                session = self.bt._session
                handle = self.bt._handles[release.id]
                while (
                    not session.listen_port()
                    or not handle.status().is_seeding
                    or handle.status().paused
                ):
                    await asyncio.sleep(0.05)
                reader, writer = await asyncio.open_connection("127.0.0.1", session.listen_port())
                try:
                    digest = hashlib.sha1(lt.bencode(info)).digest()
                    writer.write(b"\x13BitTorrent protocol" + bytes(8) + digest + b"p" * 20)
                    await reader.readexactly(68)
                    writer.write(struct.pack(">IB", 1, 2))  # interested
                    while True:
                        length = int.from_bytes(await reader.readexactly(4), "big")
                        if await reader.readexactly(length) == b"\x01":  # unchoke
                            break
                    writer.write(struct.pack(">IBIII", 13, 6, 0, 0, len(payload)))
                    await writer.drain()
                    while not self.bt.guard.active:
                        await asyncio.sleep(0.1)
                    ban = self.bt.guard.ledger.bans[0]
                    self.assertEqual((ban.reason, ban.uploaded), ("Progress gap", len(payload)))
                    self.assertTrue(session.get_ip_filter().access("127.0.0.1"))
                    while handle.status().num_peers:
                        await asyncio.sleep(0.05)
                finally:
                    writer.close()

    async def test_real_loopback_transfer(self):
        payload = b"Shabi test " * 1024
        torrent = lt.bencode(
            {
                b"info": {
                    b"name": b"sample.txt",
                    b"piece length": 16384,
                    b"length": len(payload),
                    b"pieces": hashlib.sha1(payload).digest(),
                }
            }
        )
        seed = lt.session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_upnp": False,
                "enable_natpmp": False,
                "enable_lsd": False,
            }
        )
        (self.root / "sample.txt").write_bytes(payload)
        params = lt.load_torrent_buffer(torrent)
        params.save_path = str(self.root)
        source = seed.add_torrent(params)
        release = Release(
            title="test",
            group=ReleaseGroup(title="group"),
            source="https://example.org/test.torrent",
        )
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                self.bt._session.apply_settings(
                    {"min_reconnect_time": 1, "enable_outgoing_utp": False}
                )
                await self.bt.download(release)
                handle = self.bt._handles[release.id]
                async with asyncio.timeout(20):
                    # Wait for both file checks before the first peer connection.
                    while (
                        not source.status().is_seeding
                        or source.status().paused
                        or handle.status().state != lt.torrent_status.downloading
                        or handle.status().paused
                        or not seed.listen_port()
                    ):
                        await asyncio.sleep(0.05)
                    handle.connect_peer(("127.0.0.1", seed.listen_port()), 0, 0)
                    while release.media is None:
                        await asyncio.sleep(0.2)
                        await self.bt.download(release)
                self.assertEqual(release.progress, 1)
                self.assertEqual(
                    (self.root / "media" / str(release.media.id) / "sample.txt").read_bytes(),
                    payload,
                )
        seed.pause()

    async def test_seeding_limits_survive_restart(self):
        release = Release(
            title="test",
            group=ReleaseGroup(title="test"),
            source="https://example.org/test.torrent",
        )
        media = (self.root / "media") / str(release.id)
        media.mkdir(parents=True)
        payload = b"sample"
        (media / "test.mp4").write_bytes(payload)
        torrent = lt.bencode(
            {
                b"info": {
                    b"name": b"test.mp4",
                    b"length": len(payload),
                    b"piece length": 16384,
                    b"pieces": hashlib.sha1(payload).digest(),
                }
            }
        )
        self.bt.start_on_demand = True
        Transfers(
            entries={
                release.id: Transfer(
                    title=release.title,
                    source=release.source,
                    complete=True,
                    downloaded=6,
                    uploaded=12,
                    seconds=86400,
                )
            },
            limits=Limits(ratio=10, days=1),
        ).save(self.bt.storage)
        with patch.object(BittorrentDownloader, "_fetch", side_effect=[RULES, torrent]):
            async with self.bt.context():
                row = self.bt.transfers.entries[release.id]
                async with asyncio.timeout(5):
                    while not row.stopped:
                        await asyncio.sleep(0.05)
                self.assertIsNone(self.bt._session)
                self.bt.set_limits(Limits())
                async with asyncio.timeout(10):
                    while release.id not in self.bt._handles:
                        await asyncio.sleep(0.05)
                    handle = self.bt._handles[release.id]
                    while not handle.status().is_seeding or not self.bt._session.listen_port():
                        await asyncio.sleep(0.05)
                self.bt.set_limits(Limits(ratio=2))
                self.assertEqual(row.ratio, 2)
                self.assertGreaterEqual(row.seconds, 86400)
                self.assertEqual(row.status, "Ratio limit reached")
                self.assertTrue(handle.status().paused)
                self.assertFalse(row.active)
                self.assertFalse(handle.status().announcing_to_trackers)
                self.assertFalse(handle.status().announcing_to_dht)
                self.assertEqual((row.peers, row.upload_rate), (0, 0))
                reader, writer = await asyncio.open_connection(
                    "127.0.0.1", self.bt._session.listen_port()
                )
                try:
                    digest = hashlib.sha1(lt.bencode(lt.bdecode(torrent)[b"info"])).digest()
                    writer.write(b"\x13BitTorrent protocol" + bytes(8) + digest + b"r" * 20)
                    await writer.drain()
                    try:
                        self.assertEqual(await asyncio.wait_for(reader.read(68), 3), b"")
                    except ConnectionResetError:
                        pass
                finally:
                    writer.close()
                self.bt.set_limits(Limits(ratio=10))
                self.assertFalse(handle.status().paused)
