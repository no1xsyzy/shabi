import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
from celeb.theatre import Theatre
from defusedxml.common import DTDForbidden
from shabi_core import DownloadActor, MediaRef, ProvideActor, Release, ReleaseGroup
from shabi_download_bittorrent_rss import BittorrentRssDownloader, Subscription
from shabi_scrape_bgm import BgmScraper
from shabi_storage_filesystem import FilesystemStorage

ROOT = Path(__file__).resolve().parents[1]
FEED = b"""<rss><channel>
<item><title>Edition A</title><guid>1</guid><link>https://example.org/post</link>
<enclosure url="/fetch/1" type="application/x-bittorrent"/></item>
<item><title>Duplicate</title><guid>1</guid><link>/other.torrent</link></item>
<item><title>Edition B</title><guid>2</guid><link>magnet:?xt=urn:btih:abc</link></item>
<item><title>Not a torrent</title><link>file:///secret.torrent</link></item>
</channel></rss>"""


class LocalDownload(DownloadActor):
    cls: Literal["test_download"] = "test_download"
    calls: int = 0
    ready: bool = False

    async def download(self, release):
        self.calls += 1
        release.progress = 1 if self.ready else 0.5
        release.media = MediaRef(id=release.id) if self.ready else None
        return release


class PluginTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = FilesystemStorage(root=self.root)
        self.feed = Subscription(
            key="test", url="https://example.org/rss", group_id=uuid4(), group_title="Work"
        )

    def test_celeb_override(self):
        config = self.root / "celeb.toml"
        config.write_bytes((ROOT / config.name).read_bytes())
        override = self.root / "celeb.override.toml"
        self.assertIsNone(Theatre.load(config).actors["jellyfin"].lan_interface)
        example = (ROOT / "celeb.override.toml.example").read_text(encoding="utf-8")
        override.write_text(example, encoding="utf-8")
        self.assertIsNone(Theatre.load(config).actors["jellyfin"].lan_interface)
        override.write_text(example.replace("# lan_interface", "lan_interface"), encoding="utf-8")
        actors = Theatre.load(config).actors
        self.assertEqual(list(actors), ["library", "rss", "jellyfin"])
        jellyfin = actors["jellyfin"]
        self.assertEqual(jellyfin.id, "jellyfin")
        self.assertEqual(str(jellyfin.lan_interface), "192.168.1.10/24")
        self.assertEqual(jellyfin.bind_port, 8096)
        self.assertIs(jellyfin.storage, actors["library"].storage)
        self.assertIs(jellyfin.storage, actors["rss"].downloader.storage)
        self.assertIsNone(Theatre.load(config, local=False).actors["jellyfin"].lan_interface)
        for invalid in ('lan_interface = "0.0.0.0/0"', 'cls = "other"', "["):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                override.write_text("[actors.jellyfin]\n" + invalid, encoding="utf-8")
                Theatre.load(config)

    def test_rss_atom_identity(self):
        first, second = self.feed.parse(FEED)
        self.assertEqual(first.group, second.group)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(first.source, "https://example.org/fetch/1")
        self.assertEqual(first.id, self.feed.parse(FEED)[0].id)
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom">
            <entry><id>1</id><title>Edition A</title>
            <link rel="enclosure" href="abc.torrent"/></entry></feed>"""
        (found,) = self.feed.parse(atom)
        self.assertEqual(first.id, found.id)
        self.assertEqual(found.source, "https://example.org/abc.torrent")
        with self.assertRaises(DTDForbidden):
            self.feed.parse(b'<!DOCTYPE rss [<!ENTITY x "hello">]><rss>&x;</rss>')

    async def test_storage_roundtrip(self):
        first, second = self.feed.parse(FEED)
        first.metadata["unknown"] = {"data": [True, 123, None]}
        await self.store.store(first)
        await self.store.store(second)
        first.progress = 0.2
        await self.store.store(first)
        self.assertEqual(await self.store.load(first.id), first)
        self.assertEqual(len(await self.store.releases()), 2)
        self.assertIsNone(await self.store.load(uuid4()))
        with self.assertRaises(ValueError):
            await self.store.load("../bad")
        self.assertEqual(len(list((self.root / "releases").iterdir())), 2)

    async def test_bgm_ambiguous_match(self):
        release = self.feed.parse(FEED)[0]
        scraper = BgmScraper(user_agent="test/1.0")

        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/v0/search/subjects")
            return httpx.Response(200, json={"data": [{"name": "Work", "id": n} for n in (1, 2)]})

        async with httpx.AsyncClient(
            base_url="https://api.bgm.tv", transport=httpx.MockTransport(respond)
        ) as client:
            scraper._client = client
            with self.assertRaisesRegex(ValueError, "unique"):
                await scraper.scrape(release)
        self.assertFalse(release.metadata)
        self.assertFalse(release.group.external_ids)

    async def test_invalid_bangumi_payload_is_recoverable(self):
        release = self.feed.parse(FEED)[0]
        scraper = BgmScraper(user_agent="test/1.0", only_hinted=True)
        await scraper.scrape(release)
        self.assertIsNone(scraper._client)
        release.scrape_hints["bgm"] = "https://bgm.tv/subject/123"
        async with httpx.AsyncClient(
            base_url="https://api.bgm.tv",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"null")),
        ) as client:
            scraper._client = client
            with self.assertRaisesRegex(ValueError, "Unexpected Bangumi subject"):
                await scraper.scrape(release)
        self.assertFalse(release.metadata)

    async def test_edit_and_resume_ownership(self):
        def build(name):
            return BittorrentRssDownloader(
                subscription_set=name,
                downloader=LocalDownload(),
                storage=FilesystemStorage(root=self.root),
            )

        first = build("first")
        first.save(self.feed.key, self.feed)
        first.update_subscription(self.feed.key, {"name": "New name", "url": str(self.feed.url)})
        self.assertEqual(first.subscriptions[self.feed.key].group_id, self.feed.group_id)
        resumed = build("first")
        entry = self.feed.parse(FEED)[0]
        entry.metadata[first.cls] = {"subscription": self.feed.key, "owner": first.owner}
        await self.store.store(entry)
        first.save(self.feed.key, None)
        other = build("other")
        async with other.context(), resumed.context():
            self.assertNotIn(entry.id, other._pending)
            self.assertIn(entry.id, resumed._pending)

    async def test_subscription_restart_and_provider_retry(self):
        attempts = []

        class TestProvider(ProvideActor):
            cls: Literal["test_provider"] = "test_provider"

            async def provide(self, release):
                attempts.append(release.id)
                if len(attempts) == 1:
                    raise RuntimeError("Temporarily unavailable")
                release.metadata[self.cls] = {"provided": True}
                return release

        FilesystemStorage(root=self.root).write_state(
            "rss.subscriptions", json.dumps([self.feed.model_dump(mode="json")]).encode()
        )
        requests = []
        feed = FEED

        def respond(request):
            requests.append(request.url.path)
            if request.url.path == "/rss":
                return httpx.Response(200, content=feed)
            if request.url.path == "/v0/subjects/123":
                self.assertEqual(request.headers["User-Agent"], "test/1.0")
                return httpx.Response(200, json={"id": 123, "name": "Work", "rating": {"score": 8}})
            return httpx.Response(404)

        def build(ready):
            return BittorrentRssDownloader(
                downloader=LocalDownload(ready=ready),
                scraper=BgmScraper(subject_id=123, user_agent="test/1.0"),
                storage=FilesystemStorage(root=self.root),
                provider=TestProvider(),
            )

        async def run_once(actor):
            # Exercise the managed task and wait until its first sleep.
            finished = asyncio.Event()
            original = BittorrentRssDownloader.poll

            async def poll(self, **kwargs):
                await original(self, **kwargs)
                finished.set()

            with patch.object(BittorrentRssDownloader, "poll", poll):
                async with actor.context():
                    await asyncio.wait_for(finished.wait(), timeout=5)

        client = httpx.AsyncClient
        with patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
        ):
            await run_once(build(False))
            self.assertFalse(attempts)
            self.assertTrue(all(r.progress == 0.5 for r in await self.store.releases()))
            feed = b"<rss/>"
            await run_once(build(True))
            self.assertEqual(len(attempts), 2)
            feed = FEED
            final = build(False)
            await run_once(final)
            self.assertEqual(final.downloader.calls, 0)
            self.assertEqual(len(attempts), 3)
            self.assertEqual(requests.count("/v0/subjects/123"), 2)
            for record in await self.store.releases():
                self.assertTrue(record.metadata[final.cls]["done"])
                self.assertEqual(record.group.external_ids, {"bgm": "123"})
                self.assertTrue(record.metadata[final.provider.cls]["provided"])

    async def test_library_refresh_during_shutdown(self):
        library = Theatre.load(ROOT / "celeb.toml", local=False).actors["library"]
        library.storage.root = self.root
        library.hosting.bind_port = 0
        item = Release(title="Clip", group=ReleaseGroup(title="Group"), media=MediaRef(id=uuid4()))
        reading = asyncio.Event()
        resume = asyncio.Event()

        async def releases():
            reading.set()
            await resume.wait()
            return [item]

        async with library.context():
            web = await self.enterAsyncContext(
                httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{library.hosting._apparent_bind_port}",
                    transport=httpx.ASGITransport(app=library.hosting._app),
                )
            )
            with patch.object(FilesystemStorage, "releases", side_effect=releases):
                refresh = asyncio.create_task(
                    web.get("/act/library/", headers={"HX-Request": "true"})
                )
                await asyncio.wait_for(reading.wait(), timeout=5)
        resume.set()
        response = await refresh
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"/act/library/groups/{item.group.id}.m3u", response.text)
        self.assertEqual((await web.get("/act/library/")).status_code, 404)

    async def test_theatre_and_htmx(self):
        theatre = Theatre.load(ROOT / "celeb.toml", local=False)
        library = theatre.actors["library"]
        subscription = theatre.actors["rss"]
        jellyfin = theatre.actors["jellyfin"]
        self.assertIs(jellyfin.storage, library.storage)
        self.assertIs(library.storage, subscription.storage)
        self.assertIs(library.hosting, theatre.hosting)
        library.storage.root = self.root
        library.hosting.bind_port = 0
        example = Release(
            title="<script>untrusted</script>", group=ReleaseGroup(title="Work"), source="private"
        )
        await library.storage.store(example)
        async with library.context():
            url = f"http://127.0.0.1:{library.hosting._apparent_bind_port}"
            async with httpx.AsyncClient(base_url=url, trust_env=False) as web:
                page = await web.get("/act/library/")
                self.assertEqual(page.status_code, 200)
                self.assertIn("/static/htmx.min.js", page.text)
                self.assertIn("&lt;script&gt;", page.text)
                self.assertNotIn("private", page.text)
                space = await web.get("/act/storage/")
                self.assertEqual(space.status_code, 200)
                self.assertIn("Free on disk", space.text)
                self.assertIn("Media on disk", space.text)
                self.assertIn("Disk capacity", space.text)
                fragment = await web.get("/act/library/?q=missing", headers={"HX-Request": "true"})
                self.assertIn("No matching releases", fragment.text)
                self.assertNotIn("<html", fragment.text)
        self.assertFalse(library.hosting._act_routes)
