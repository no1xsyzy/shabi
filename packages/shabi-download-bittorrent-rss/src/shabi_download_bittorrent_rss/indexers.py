"""Read-only release indexes. Convert the chosen query to an upstream RSS feed."""

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import quote, urlencode, urljoin, urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml.ElementTree import fromstring

from .feed import local, torrent_source
from .filters import publication

DMHY = "https://share.dmhy.org"
SITES = {"dmhy": "DMHY", "moe": "bangumi.moe", "nyaa": "Nyaa"}
FACETS = {"team_id": "Team", "user_id": "Uploader", "sort_id": "Category"}
ERRORS = (httpx.HTTPError, httpx.InvalidURL, ParseError, ValueError, LookupError, TimeoutError)


@dataclass
class Result:
    title: str
    source: str
    url: str
    published: int | None
    size: str = ""
    category: str = ""
    team: str = ""
    author: str = ""
    seeders: str = ""
    ids: dict[str, str] = field(default_factory=dict)


def feed_url(site: str, query: str) -> str:
    if site == "dmhy":
        return DMHY + "/topics/rss/rss.xml?" + urlencode({"keyword": query})
    if site == "moe":
        return "https://bangumi.moe/rss/search/" + quote(query, safe="")
    if site == "nyaa":
        return "https://nyaa.si/?" + urlencode({"page": "rss", "q": query, "c": "1_0"})
    raise ValueError("Unknown site")


def same_site(url: str, origin: str) -> bool:
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and parsed.netloc == urlsplit(origin).netloc
    except ValueError:
        return False


def rss_results(body: bytes, url: str) -> list[Result]:
    root = fromstring(body, forbid_dtd=True)
    if local(root) != "rss":
        raise ValueError("Expected RSS")
    results = []
    for item in root.iter("item"):
        fields = {local(x): (x.text or "").strip() for x in item}
        source = torrent_source(item, url)
        if (
            not fields.get("title")
            or not source
            or not (source.startswith("magnet:?") or same_site(source, url))
        ):
            continue
        link = next((fields[k] for k in ("guid", "link") if same_site(fields.get(k, ""), url)), "")
        size = fields.get("size", "")
        enclosure = item.find("enclosure")
        if not size and enclosure is not None:
            length = enclosure.get("length", "")
            if length.isascii() and length.isdigit() and 0 < len(length) < 19 and int(length):
                size = f"{int(length)/(1<<20):.1f} MiB"
        results.append(
            Result(
                fields["title"],
                source,
                link,
                publication(fields.get("pubDate", "")),
                size,
                fields.get("category", ""),
                author=fields.get("author", ""),
                seeders=fields.get("seeders", ""),
            )
        )
    return results


@dataclass
class Cell:
    text: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)


class Listing(HTMLParser):
    """Read only topic_list cells. Preserve nested inline text in title anchors."""

    def __init__(self):
        super().__init__()
        self.results: list[Result] = []
        self.found = self.inside = self.anchor = False
        self.cells: list[Cell] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table" and attrs.get("id") == "topic_list":
            self.found = self.inside = True
        if not self.inside:
            return
        if tag == "tr":
            self.cells = []
        elif tag == "td":
            self.cells.append(Cell())
        elif tag == "a" and self.cells:
            self.anchor = True
            self.cells[-1].links.append((attrs.get("href") or "", ""))

    def handle_data(self, data):
        if self.inside and self.cells:
            cell = self.cells[-1]
            cell.text += data
            if self.anchor and cell.links:
                href, text = cell.links[-1]
                cell.links[-1] = href, text + data

    def handle_endtag(self, tag):
        if not self.inside:
            return
        if tag in {"td", "a", "tr"}:
            self.anchor = False
        if tag == "table":
            self.inside = False
        elif tag == "tr" and len(self.cells) >= 9:
            self.row()

    def row(self):
        cells = self.cells
        link, title = next(
            ((u, t.strip()) for u, t in cells[2].links if "/topics/view/" in u), ("", "")
        )
        magnet = next((u for u, _ in cells[3].links if u.startswith("magnet:?")), "")
        url = urljoin(DMHY, link)
        if not title or not magnet or not same_site(url, DMHY):
            return
        result = Result(
            title, magnet, url, publication(cells[0].text.strip()), cells[4].text.strip()
        )
        for key, attr, index in (
            ("team_id", "team", 2),
            ("sort_id", "category", 1),
            ("user_id", "author", 8),
        ):
            for href, text in cells[index].links:
                if "/topics/view/" in href:
                    continue
                match = re.search(r"/(\d+)/?(?:\?.*)?$", href)
                if match and text.strip():
                    result.ids[key] = match[1]
                    setattr(result, attr, text.strip())
                    break
        self.results.append(result)


def facets(results):
    options = {}
    for key, attr in (("team_id", "team"), ("sort_id", "category"), ("user_id", "author")):
        counts = Counter(
            (item.ids[key], getattr(item, attr)) for item in results if key in item.ids
        )
        options[key] = {ident: f"{label} ({n})" for (ident, label), n in counts.most_common()}
    tags = Counter(
        tag.strip()
        for item in results
        for tag in re.findall(r"[\[【]([^\]】]{2,32})[]】]", item.title)
        if not re.fullmatch(r"\d+(?:v\d+)?", tag.strip())
    )
    return options, [tag for tag, _ in tags.most_common(16)]


class Indexes:
    def __init__(self):
        self.cache = {}

    async def get(self, client, url):
        now = monotonic()
        if url in self.cache and self.cache[url][0] > now:
            return self.cache[url][1]
        data = bytearray()
        async with asyncio.timeout(12), client.stream("GET", url, timeout=8) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > 4 << 20:
                    raise ValueError("Index exceeds 4 MiB")
                data.extend(chunk)
        if "no-store" not in response.headers.get("cache-control", ""):
            while len(self.cache) >= 16:
                self.cache.pop(next(iter(self.cache)))
            self.cache[url] = now + 120, bytes(data)
        return bytes(data)

    async def search(self, client, site, query, page):
        url = feed_url(site, query)
        fallback = False
        if site == "dmhy":
            listing = DMHY + f"/topics/list/page/{page}?" + urlencode({"keyword": query})
            try:
                body = await self.get(client, listing)
                parser = Listing()
                try:
                    text = body.decode()
                except UnicodeDecodeError:
                    text = body.decode("gb18030", errors="replace")
                parser.feed(text)
                if parser.found and parser.results:
                    return parser.results, False
            except ERRORS:
                if page > 1:
                    raise
            if page > 1:
                return [], False
            fallback = True
        return rss_results(await self.get(client, url), url), fallback
