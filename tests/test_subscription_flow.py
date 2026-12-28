import asyncio
import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
import libtorrent as lt
from celeb.theatre import Theatre
from shabi_download_bittorrent.transfers import Limits, Transfer, Transfers
from shabi_download_bittorrent_rss import Subscription

CONFIG = Path(__file__).resolve().parents[1] / "celeb.toml"


def form_token(page):
    return re.search('name="token" value="([^"]+)"', page.text)[1]


class SubscriptionFlow(IsolatedAsyncioTestCase):
    def test_limit_boundaries(self):
        entry = Transfer(title="test", source="url", downloaded=100, uploaded=1000)
        self.assertEqual(entry.ratio, 10)
        self.assertIsNone(entry.reached(Limits()))
        entry.complete = True
        self.assertEqual(entry.reached(Limits()), "Ratio limit reached")
        entry.uploaded = 999
        entry.seconds = 7 * 86400 - 1
        self.assertIsNone(entry.reached(Limits()))
        entry.seconds += 1
        self.assertEqual(entry.reached(Limits()), "Time limit reached")

    def test_per_subscription_hint(self):
        xml = b"<rss><item><title>Test</title><link>/1.torrent</link></item></rss>"
        plain = Subscription(url="https://example.org/feed")
        hinted = Subscription(url=plain.url, bgm_url="https://bangumi.tv/subject/123/?ref=x")
        self.assertEqual(plain.parse(xml)[0].scrape_hints, {})
        self.assertEqual(hinted.parse(xml)[0].scrape_hints, {"bgm": "https://bgm.tv/subject/123"})

    async def test_ui_to_jellyfin(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        payload = b"local transfer" * 512
        seed = lt.session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            }
        )
        torrent = lt.bencode(
            {
                b"info": {
                    b"name": b"clip.mp4",
                    b"piece length": 16384,
                    b"length": len(payload),
                    b"pieces": hashlib.sha1(payload).digest(),
                }
            }
        )
        (root / "clip.mp4").write_bytes(payload)
        params = lt.load_torrent_buffer(torrent)
        params.save_path = str(root)
        # The fixture is the only seed. Start it immediately, outside the queue.
        params.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        source = seed.add_torrent(params)

        def respond(request):
            path = request.url.path
            if path == "/feed":
                return httpx.Response(
                    200,
                    content=b"""<rss><channel>
                <item><title>Sample [04v2]</title><guid>one</guid><enclosure url="/clip.torrent"/></item>
                <item><title>Excluded</title><link>/skip.torrent</link></item>
                </channel></rss>""",
                )
            if path == "/v0/subjects/123":
                return httpx.Response(
                    200, json={"id": 123, "name": "Sample Series", "summary": "BGM test"}
                )
            if path == "/v0/episodes":
                return httpx.Response(
                    200,
                    json={
                        "total": 1,
                        "data": [
                            {
                                "id": 321,
                                "type": 0,
                                "sort": 4,
                                "name": "Chapter Four",
                                "desc": "Episode summary",
                            }
                        ],
                    },
                )
            if path == "/clip.torrent":
                return httpx.Response(200, content=torrent)
            if path.endswith("/all.txt"):
                return httpx.Response(200, content=b"192.0.2.0/24")
            raise AssertionError(path)

        book = Theatre.load(CONFIG, local=False)
        library = book.actors["library"]
        rss = book.actors["rss"]
        jellyfin = book.actors["jellyfin"]
        bt = rss.downloader
        library.storage.root = root
        self.assertIs(bt.storage, library.storage)
        rss.check_seconds = 1
        bt.enable_dht = False
        bt.listen_interfaces = "127.0.0.1:0"
        library.hosting.bind_port = jellyfin.bind_port = 0
        jellyfin.lan_interface = None
        jellyfin.discovery_port = 0
        client = httpx.AsyncClient
        async with client(trust_env=False) as web:
            with patch(
                "httpx.AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
            ):
                job = asyncio.create_task(book.run())
                try:
                    async with asyncio.timeout(10):
                        while not hasattr(rss, "_act") or not hasattr(jellyfin, "_server"):
                            if job.done():
                                await job
                            await asyncio.sleep(0.05)
                    act = f"http://127.0.0.1:{library.hosting._apparent_bind_port}/act"
                    server = f"http://127.0.0.1:{jellyfin.port}"
                    feeds = act + "/rss/"
                    downloads = act + "/bt/"
                    token = form_token(await web.get(feeds))
                    bt_page = await web.get(downloads)
                    bt_token = form_token(bt_page)
                    self.assertIn('value="10.0"', bt_page.text)
                    self.assertIn('value="7.0"', bt_page.text)
                    self.assertIsNone(bt._session)
                    self.assertEqual(
                        (await web.post(feeds, data={"token": "bad"})).status_code, 403
                    )
                    form = {
                        "token": token,
                        "url": "https://example.org/feed",
                        "name": "First",
                        "include": "sample",
                    }
                    bad = await web.post(
                        feeds, data={**form, "bgm_url": "https://example.org/subject/1"}
                    )
                    self.assertIn("Use a Bangumi subject", bad.text)
                    self.assertFalse(rss.storage.has_state(rss.state_key))
                    form["bgm_url"] = "https://bgm.tv/subject/123"
                    created = await web.post(feeds, data=form, headers={"HX-Request": "true"})
                    self.assertIn("Subscription saved", created.text)
                    key = json.loads(rss.storage.read_state(rss.state_key))[0]["key"]
                    async with asyncio.timeout(15):
                        while (
                            not bt._handles
                            or not source.status().is_seeding
                            or source.status().paused
                            or not seed.listen_port()
                        ):
                            if job.done():
                                await job
                            await asyncio.sleep(0.1)
                        (handle,) = bt._handles.values()
                        while (
                            handle.status().paused
                            or handle.status().state != lt.torrent_status.downloading
                        ):
                            await asyncio.sleep(0.1)
                        bt._session.apply_settings(
                            {"min_reconnect_time": 1, "enable_outgoing_utp": False}
                        )
                        handle.connect_peer(("127.0.0.1", seed.listen_port()), 0, 0)
                        checks = 0
                        while (
                            not (records := await library.storage.releases())
                            or not records[0].media
                        ):
                            if job.done():
                                await job
                            checks += 1
                            if checks == 100:
                                self.fail(
                                    f"Seed {seed.listen_port()}, downloader {handle.status().state}, "
                                    f"progress {handle.status().progress}, peers {handle.status().num_peers}, "
                                    f"rows {bt.transfers}, pending {rss._pending}, records {records}, "
                                    f"files {list(root.rglob('*'))}, alerts {[str(a) for a in bt._session.pop_alerts()][-10:]}"
                                )
                            await asyncio.sleep(0.1)
                    (record,) = await library.storage.releases()
                    self.assertEqual(record.scrape_hints["bgm"], form["bgm_url"])
                    self.assertEqual(record.group.external_ids["bgm"], "123")
                    self.assertEqual(record.external_ids["bgm"], "321")
                    self.assertEqual(record.episode.revision, 2)
                    self.assertEqual(
                        record.group.metadata["shabi_scrape_bgm"]["summary"], "BGM test"
                    )
                    rows = await web.get(downloads + "?rows=1")
                    self.assertIn("100.0%", rows.text)
                    self.assertIn("Ratio", rows.text)
                    self.assertIn("↑ ", rows.text)
                    self.assertNotIn("↓ 7.0 KiB", rows.text)
                    self.assertIn('popovertarget="peer-view"', rows.text)
                    self.assertRegex(rows.text, r">\d+\(\d+\)</button>")
                    control = {"token": bt_token, "id": str(record.id), "action": "pause"}
                    hx = {"HX-Request": "true"}
                    paused = await web.post(downloads, data=control, headers=hx)
                    self.assertIn("Resume", paused.text)
                    self.assertTrue(handle.status().paused)
                    self.assertIn("0(0)", paused.text)
                    await web.post(downloads, data={**control, "action": "resume"}, headers=hx)
                    self.assertFalse(handle.status().paused)
                    peers = downloads + "?peers=" + str(record.id)
                    self.assertIn("Uploads are cumulative", (await web.get(peers)).text)
                    self.assertIn("Force recheck", (await web.get(peers)).text)
                    self.assertEqual(
                        (await web.post(peers, data={"address": "127.0.0.1"})).status_code, 403
                    )
                    stale = await web.post(peers, data={"token": bt_token, "address": "192.0.2.99"})
                    self.assertIn("No ban applied", stale.text)
                    self.assertIn("IP filter events", (await web.get(downloads + "?bans=1")).text)
                    limits = {"token": bt_token, "ratio": "0", "days": "1"}
                    result = await web.post(downloads, data=limits)
                    self.assertIn("Seeding limits saved", result.text)
                    self.assertIn('class="limited"', result.text)
                    self.assertIn("Completed", result.text)
                    self.assertNotIn("Ratio limit reached", result.text)
                    self.assertTrue(handle.status().paused)
                    self.assertFalse(handle.flags() & lt.torrent_flags.auto_managed)
                    self.assertEqual(
                        (await web.post(peers, data={"action": "recheck"})).status_code, 403
                    )
                    checked = await web.post(peers, data={"token": bt_token, "action": "recheck"})
                    self.assertIn("Full file check requested", checked.text)
                    async with asyncio.timeout(4):
                        while not handle.status().is_seeding or not handle.status().paused:
                            await asyncio.sleep(0.05)
                    self.assertEqual(
                        Transfers.model_validate_json(bt.storage.read_state("bt.transfers")).limits,
                        Limits(ratio=0, days=1),
                    )
                    await web.post(downloads, data={**limits, "ratio": "4"})
                    self.assertTrue(handle.flags() & lt.torrent_flags.auto_managed)
                    page = await web.get(act + "/library/")
                    self.assertIn("Free on disk", page.text)
                    self.assertIn("Sample Series", page.text)
                    self.assertIn("Chapter Four", page.text)
                    self.assertIn("https://bgm.tv/ep/321", page.text)
                    self.assertIn("7.0 KiB", page.text)
                    login = await web.post(
                        server + "/Users/AuthenticateByName", json={"Username": "Shabi", "Pw": ""}
                    )
                    auth = {"X-Emby-Token": login.raise_for_status().json()["AccessToken"]}
                    listing = await web.get(
                        server + "/Items?Recursive=true&IncludeItemTypes=Episode", headers=auth
                    )
                    (movie,) = listing.json()["Items"]
                    self.assertEqual(movie["Overview"], "Episode summary")
                    part = f"/Videos/{movie['Id']}/stream?Static=true"
                    streamed = await web.get(
                        server + part, headers={**auth, "Range": "bytes=13-121"}
                    )
                    self.assertEqual(streamed.status_code, 206)
                    self.assertEqual(streamed.content, payload[13:122])
                    edit = await web.get(feeds + "?edit=" + key)
                    self.assertIn(form["url"], edit.text)
                    await web.post(feeds, data={**form, "key": key, "name": "Edited"})
                    (edited,) = json.loads(rss.storage.read_state(rss.state_key))
                    self.assertEqual((edited["name"], edited["key"]), ("Edited", key))
                    await web.post(feeds, data={"key": key, "token": token, "action": "delete"})
                    self.assertEqual(json.loads(rss.storage.read_state(rss.state_key)), [])
                    self.assertTrue(library.storage.media_files(record.media))
                    await library.storage.delete(frozenset([record.id]))
                    self.assertNotIn(record.id, bt._handles)
                    self.assertNotIn(record.id, bt.transfers.entries)
                    self.assertFalse(bt._resume.exists(record.id))
                    self.assertEqual(await library.storage.releases(), [])
                    self.assertFalse(library.storage.media_files(record.media))
                    self.assertEqual((await web.get(server + part, headers=auth)).status_code, 404)
                finally:
                    book.request_stop()
                    await asyncio.wait_for(job, 10)
                    seed.pause()
