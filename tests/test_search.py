import asyncio
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from celeb.theatre import Theatre
from shabi_download_bittorrent.manual import manual_release
from shabi_download_bittorrent_rss import Subscription
from shabi_download_bittorrent_rss.filters import Filters, publication
from shabi_download_bittorrent_rss.indexers import Listing, feed_url, rss_results
from shabi_download_bittorrent_rss.search import parse_query

CONFIG = Path(__file__).resolve().parents[1] / "celeb.toml"
MAGNET = "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=Sample"
TABLE = f"""<table id="topic_list"><tbody><tr><td>2024/04/17 13:00</td>
<td><a href="/topics/list/sort_id/2">Anime</a></td>
<td><span class="tag"><a href="/topics/list/team_id/123">Studio</a></span>
<a href="/topics/view/12_example.html">[Studio] <b>Example</b> - 01 [CHS][1080p]</a></td>
<td><a href="{MAGNET}">magnet</a></td><td>205 MiB</td>
<td>12</td><td>2</td><td>16</td><td><a href="/topics/list/user_id/42">User</a></td>
</tr></tbody></table>"""
RSS = b"""<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa"><channel>
<item><title>[Studio] Example - 01 [CHS][1080p]</title><link>https://nyaa.si/download/1.torrent</link>
<guid>https://nyaa.si/view/1</guid><pubDate>Wed, 17 Apr 2024 05:00:00 GMT</pubDate>
<nyaa:seeders>8</nyaa:seeders><nyaa:size>205 MiB</nyaa:size></item>
<item><title>Other</title><link>https://nyaa.si/download/2.torrent</link></item></channel></rss>"""
MOE = b"""<rss><channel><item><title>Example</title>
<link>https://bangumi.moe/torrent/id</link>
<enclosure url="https://bangumi.moe/download/id/example.torrent" type="application/x-bittorrent" length="1048576"/>
</item></channel></rss>"""


def fake(request):
    path = request.url.path
    if path == "/v0/search/subjects":
        return httpx.Response(
            200, json={"data": [{"name": "Example", "id": 42, "date": "2024-04-01"}]}
        )
    if path == "/v0/subjects/42":
        return httpx.Response(200, json={"id": 42, "name": "Example"})
    if path == "/v0/episodes":
        return httpx.Response(200, json={"total": 1, "data": [{"id": 87, "sort": 1, "type": 0}]})
    if path.startswith("/topics/list/"):
        return httpx.Response(200, text=TABLE)
    if path.startswith("/rss/search"):
        return httpx.Response(200, content=MOE)
    if path.endswith("all.txt"):
        return httpx.Response(200, content=b"192.0.2.0/24")
    if path in ("/topics/rss/rss.xml", "/"):
        return httpx.Response(200, content=RSS)
    return httpx.Response(503)


def token(response):
    return re.search('name="token" value="([^"]+)"', response.text)[1]


class SearchTests(IsolatedAsyncioTestCase):
    def test_filters_and_sources(self):
        listing = Listing()
        listing.feed(TABLE)
        (item,) = listing.results
        self.assertEqual(item.ids, {"team_id": "123", "user_id": "42", "sort_id": "2"})
        self.assertEqual(item.source, MAGNET)
        self.assertIn("Example - 01", item.title)
        q, expr, choices = parse_query({"q": "Example date:24Q2 lang:has:简 team_id:123"})
        self.assertEqual((q, choices), ("Example", {"team_id": "123"}))
        self.assertTrue(Filters(expr).accepts(item.title, item.published))
        self.assertFalse(Filters("date:<2024-04-16").accepts(item.title, item.published))
        self.assertTrue(Filters("lang:has:简").accepts("[簡繁日]", None))
        self.assertFalse(Filters("lang:简").accepts("[簡繁日]", None))
        feed = Subscription(url=feed_url("nyaa", q), filters=expr)
        (only,) = feed.parse(RSS)
        self.assertEqual(only.source, "https://nyaa.si/download/1.torrent")
        (moe,) = rss_results(MOE, feed_url("moe", q))
        self.assertEqual(moe.size, "1.0 MiB")
        self.assertEqual(moe.source, "https://bangumi.moe/download/id/example.torrent")
        self.assertEqual(publication("2024-04-17T05:00:00Z"), item.published)
        self.assertEqual(feed_url("moe", "A / B"), "https://bangumi.moe/rss/search/A%20%2F%20B")

    def test_stale_boundary(self):
        feed = Subscription(url="https://example.org/", latest=1)
        self.assertFalse(feed.stale(864001))
        self.assertTrue(feed.stale(864002))
        self.assertTrue(Subscription(url=feed.url, created=1).stale(864002))

    async def test_activity_persists_between_checks(self):
        rss = Theatre.load(CONFIG, local=False).actors["rss"]
        rss.storage.root = Path(self.enterContext(TemporaryDirectory()))
        rss._client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(fake))
        )
        rss.update_subscription("", {"url": "https://nyaa.si/", "include": "Example"})
        (feed,) = rss.subscriptions.values()
        await rss._ingest(feed)
        saved = json.loads(rss.storage.read_state(rss.state_key))[0]
        self.assertTrue(Subscription.model_validate(saved).stale(int(time())))
        self.assertEqual(saved["latest"], publication("2024-04-17T05:00:00Z"))
        await rss._ingest(rss.subscriptions[feed.key])
        self.assertEqual(rss.subscriptions[feed.key].latest, saved["latest"])
        (ident,) = rss._pending
        rss._pending.clear()
        await rss.storage.delete(frozenset({ident}))
        await rss._ingest(rss.subscriptions[feed.key])
        self.assertFalse(rss._pending)
        self.assertEqual(await rss.storage.releases(), [])
        rss.update_subscription(feed.key, {"url": "https://nyaa.si/", "include": "Other"})
        await rss._ingest(rss.subscriptions[feed.key])
        self.assertFalse(rss.subscriptions[feed.key].stale(int(time())))

    async def test_search_and_new_task_ui(self):
        book = Theatre.load(CONFIG, local=False)
        lib = book.actors["library"]
        rss = book.actors["rss"]
        jellyfin = book.actors["jellyfin"]
        lib.storage.root = Path(self.enterContext(TemporaryDirectory()))
        lib.hosting.bind_port = jellyfin.bind_port = 0
        jellyfin.lan_interface = None
        jellyfin.discovery_port = 0
        bt = rss.downloader
        bt.listen_interfaces = "127.0.0.1:0"
        bt.enable_dht = False
        self.assertIs(bt.scraper, rss.scraper)
        client = httpx.AsyncClient
        async with client(trust_env=False) as web:
            with patch(
                "httpx.AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(fake), **kw),
            ):
                job = asyncio.create_task(book.run())
                try:
                    async with asyncio.timeout(12):
                        while not hasattr(rss, "_search"):
                            if job.done():
                                await job
                            await asyncio.sleep(0.05)
                    base = f"http://127.0.0.1:{lib.hosting._apparent_bind_port}/act"
                    search = base + "/search/"
                    page = await web.get(search, params={"q": "Example"})
                    self.assertIn("source-moe", page.text)
                    self.assertIn("source-nyaa", page.text)
                    self.assertIn(
                        "https://bgm.tv/subject/42",
                        (await web.get(search + "subjects?q=Example")).text,
                    )
                    results = await web.get(search + "results/dmhy?q=Example")
                    self.assertIn("Studio (1)", results.text)
                    self.assertIn("205 MiB", results.text)
                    self.assertIn(
                        "8 seeds", (await web.get(search + "results/nyaa?q=Example")).text
                    )
                    self.assertIn("1.0 MiB", (await web.get(search + "results/moe?q=Example")).text)
                    action = search + "action"
                    self.assertEqual(
                        (await web.post(action, data={"action": "download"})).status_code, 403
                    )
                    form = {
                        "site": "dmhy",
                        "token": token(results),
                        "bgm_url": "https://bgm.tv/subject/42",
                    }
                    submit = await web.post(
                        action,
                        data={
                            **form,
                            "action": "download",
                            "source": MAGNET,
                            "title": "Example - 01",
                        },
                    )
                    self.assertIn("Queued in BitTorrent", submit.text)
                    (record,) = await lib.storage.releases()
                    self.assertEqual(record.scrape_hints["bgm"], form["bgm_url"])
                    self.assertEqual(rss.subscriptions, {})
                    task_url = base + "/bt/"
                    new = {"token": token(await web.get(task_url)), "action": "new"}
                    headers = {"HX-Request": "true"}
                    for link, expected in [
                        (MAGNET, "Already"),
                        ("bad", "Check the magnet"),
                        ("https://example.org/test.torrent", "Transfer queued"),
                    ]:
                        self.assertIn(
                            expected,
                            (
                                await web.post(
                                    task_url, data={**new, "source": link}, headers=headers
                                )
                            ).text,
                        )
                    self.assertIn(
                        manual_release("https://example.org/test.torrent").id, bt.transfers.entries
                    )
                    subscribe = await web.post(
                        action,
                        data={
                            **form,
                            "action": "subscribe",
                            "query": "Example team_id:123",
                            "include": "1080p",
                            "filters": "lang:has:简",
                        },
                    )
                    self.assertIn("Subscription saved", subscribe.text)
                    (feed,) = rss.subscriptions.values()
                    self.assertEqual(str(feed.url), feed_url("dmhy", "Example team_id:123"))
                    self.assertEqual(str(feed.bgm_url), form["bgm_url"])
                    async with asyncio.timeout(6):
                        while not rss.subscriptions[feed.key].latest:
                            await asyncio.sleep(0.05)
                    self.assertIn(
                        "No updates for over 10 days", (await web.get(base + "/rss/")).text
                    )
                finally:
                    book.request_stop()
                    await job
