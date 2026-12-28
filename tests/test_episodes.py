from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from uuid import NAMESPACE_URL, uuid5

import httpx
from shabi_download_bittorrent_rss import Subscription
from shabi_scrape_bgm import BgmScraper
from shabi_scrape_bgm.episodes import Chapter, parse_episode, resolve
from shabi_storage_filesystem import FilesystemStorage


class EpisodeTests(IsolatedAsyncioTestCase):
    def test_filename_hints(self):
        for title, expected in [
            ("[Group] Work [04v2][WebRip][1080p]", ("EP", 4, 2)),
            ("[Group] Work - 04v3 [1080p]", ("EP", 4, 3)),
            ("Work S02 - 13 [1080p]", ("EP", 13, 1)),
            ("Work Season 3 - 05 [WebRip]", ("EP", 5, 1)),
            ("Work 05 [WebRip]", ("EP", 5, 1)),
            ("Work S02E03.mkv", ("EP", 3, 1)),
            ("Work EP08 [BluRay 1920x1080p]", ("EP", 8, 1)),
            ("Work 第１２話", ("EP", 12, 1)),
            ("Work [12.5]", ("EP", 12.5, 1)),
            ("Work [SP01]", ("SP", 1, 1)),
            ("Work [NCED02]", ("ED", 2, 1)),
            ("Work [04(NC Ver.)]", ("EP", 4, 1)),
        ]:
            with self.subTest(title=title):
                episode, _ = parse_episode(title)
                self.assertEqual((episode.kind, episode.number, episode.revision), expected)
        for title in ("Work [01-12]", "Work - 01~12", "Work [1080p][HEVC-10bit]", "Work Season 2"):
            self.assertIsNone(parse_episode(title)[0], title)

    def test_local_and_absolute_numbering(self):
        chapter = Chapter(id=10, type=0, sort=13, ep=1)
        for name in ("Work [01]", "Work [13]"):
            self.assertEqual(resolve(parse_episode(name)[0], [chapter]), chapter)
        other = Chapter(id=11, type=0, sort=25, ep=13)
        self.assertIsNone(resolve(parse_episode("Work [13]")[0], [chapter, other]))
        self.assertIsNone(resolve(parse_episode("Work [SP01]")[0], [chapter]))

    async def test_revisions_and_pagination(self):
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if request.url.path == "/v0/subjects/42":
                return httpx.Response(200, json={"id": 42, "name": "Show", "name_cn": "Series"})
            self.assertEqual(request.url.path, "/v0/episodes")
            self.assertEqual(request.url.params["subject_id"], "42")
            index = int(request.url.params["offset"])
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "data": [{"type": 0, "id": 100 + index, "sort": 3 + index, "name": "Chapter"}],
                },
            )

        feed = Subscription(url="https://example.org/feed", bgm_url="https://bgm.tv/subject/42")
        entries = feed.parse(b"""<rss>
           <item><title>Work [04]</title><guid>x</guid><enclosure url="a.torrent"/></item>
           <item><title>Work [04v2]</title><guid>x</guid><enclosure url="b.torrent"/></item>
           <item><title>Work [03]</title><guid>y</guid><enclosure url="c.torrent"/></item>
        </rss>""")
        self.assertEqual(len({item.id for item in entries}), 3)
        self.assertEqual(len({item.group.id for item in entries}), 1)
        scraper = BgmScraper(user_agent="test")
        async with httpx.AsyncClient(
            base_url="https://api.bgm.tv", transport=httpx.MockTransport(respond)
        ) as client:
            scraper._client = client
            for entry in entries:
                await scraper.scrape(entry)
                self.assertEqual(entry.group.title, "Series")
                self.assertEqual(entry.group.metadata[scraper.cls]["id"], 42)
                self.assertEqual(entry.episode.title, "Chapter")
        self.assertEqual([item.external_ids["bgm"] for item in entries], ["101", "101", "100"])
        self.assertEqual([item.episode.revision for item in entries], [1, 2, 1])
        self.assertEqual(requests, ["/v0/subjects/42", "/v0/episodes", "/v0/episodes"])

    async def test_bgm_uses_air_dates_even_for_a_later_prequel(self):
        scraper = BgmScraper(user_agent="test")
        feed = Subscription(url="https://example.org/feed", bgm_url="https://bgm.tv/subject/42")
        (entry,) = feed.parse(
            b'<rss><item><title>Show [01]</title><enclosure url="a.torrent"/></item></rss>'
        )
        calls = []

        def respond(request):
            path = request.url.path
            calls.append(path)
            if path == "/v0/episodes":
                return httpx.Response(
                    200, json={"total": 1, "data": [{"type": 0, "id": 81, "sort": 1}]}
                )
            if path.endswith("/subjects"):
                links = (
                    [
                        {"id": 12, "type": 2, "relation": "续集"},
                        {"id": 13, "type": 2, "relation": "前传"},
                        {"id": 14, "type": 2, "relation": "前传"},
                    ]
                    if path == "/v0/subjects/42/subjects"
                    else [{"id": 42, "type": 2, "relation": "前传"}]
                )
                return httpx.Response(200, json=links)
            ident = int(path.rsplit("/", 1)[1])
            year = {42: 2026, 12: 2016, 13: 2027, 14: 2020}[ident]
            return httpx.Response(
                200,
                json={
                    "id": ident,
                    "platform": "剧场版" if ident == 14 else "TV",
                    "date": f"{year}-10-01",
                },
            )

        async with httpx.AsyncClient(
            base_url="https://api.bgm.tv", transport=httpx.MockTransport(respond)
        ) as client:
            scraper._client = client
            await scraper.scrape(entry)
            self.assertEqual(entry.group.metadata[scraper.cls].pop("season"), 2)
            self.assertTrue(scraper.needs_refresh(entry))
            await scraper.scrape(entry)
            self.assertFalse(scraper.needs_refresh(entry))
            scraper.season_overrides[42] = 4
            self.assertTrue(scraper.needs_refresh(entry))
            await scraper.scrape(entry)
            self.assertEqual(entry.group.metadata[scraper.cls]["season"], 4)
            self.assertFalse(scraper.needs_refresh(entry))
            self.assertEqual(calls.count("/v0/subjects/42/subjects"), 1)

    async def test_legacy_record_and_local_filename(self):
        feed = Subscription(url="https://example.org/feed", bgm_url="https://bgm.tv/subject/42")
        (entry,) = feed.parse(
            b'<rss><item><title>Work</title><enclosure url="a.torrent"/></item></rss>'
        )
        scraper = BgmScraper(user_agent="test", only_hinted=True)
        original = entry.id
        entry.group.id = uuid5(original, "group")
        entry.group.external_ids["bgm"] = "42"
        entry.metadata[scraper.cls] = {"id": 42, "name": "Show"}
        self.assertTrue(scraper.needs_refresh(entry))
        root = Path(self.enterContext(TemporaryDirectory()))
        target = FilesystemStorage(root=root).local_fs_cache(entry.id, "example")
        target.folder.mkdir(parents=True)
        (target.folder / "Work [04v2].mkv").touch()
        entry.media = target.reference()

        def respond(request):
            self.assertEqual(request.url.path, "/v0/episodes")
            return httpx.Response(
                200, json={"total": 1, "data": [{"id": 81, "sort": 4, "type": 0}]}
            )

        async with httpx.AsyncClient(
            base_url="https://api.bgm.tv", transport=httpx.MockTransport(respond)
        ) as client:
            scraper._client = client
            await scraper.scrape(entry)
        self.assertFalse(scraper.needs_refresh(entry))
        self.assertEqual(entry.group.id, uuid5(NAMESPACE_URL, "https://bgm.tv/subject/42"))
        self.assertEqual(entry.id, original)
        self.assertEqual(entry.episode.revision, 2)
        self.assertEqual(entry.metadata[scraper.cls]["id"], 81)
        self.assertTrue((target.folder / "Work [04v2].mkv").exists())
