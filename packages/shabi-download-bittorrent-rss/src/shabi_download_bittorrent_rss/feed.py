import re
from time import time
from urllib.parse import urljoin, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator
from shabi_core import Release, ReleaseGroup

from .filters import Filters, publication


def revision(title: str) -> int:
    match = re.search(r"(?<!\d)\d{1,3}v([1-9]\d?)(?!\w)", title, re.IGNORECASE)
    return int(match[1]) if match else 1


class Subscription(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[A-Za-z0-9_-]{1,100}$")
    name: str = Field(default="", max_length=120)
    url: HttpUrl = Field(repr=False)
    bgm_url: HttpUrl | None = None
    # Only group editions when the subscription explicitly identifies a work.
    group_id: UUID | None = None
    group_title: str | None = Field(default=None, min_length=1)
    external_ids: dict[str, str] = Field(default_factory=dict)
    include: str = Field(default="", max_length=300)

    filters: str = Field(default="", max_length=180)
    created: int = Field(default_factory=lambda: int(time()))
    latest: int | None = None

    @property
    def criteria(self):
        return self.url, self.include.casefold(), self.filters

    def stale(self, now: int) -> bool:
        return now - (self.latest if self.latest is not None else self.created) > 10 * 86400

    @field_validator("filters")
    @classmethod
    def valid_filters(cls, value: str):
        if Filters(value).terms:
            raise ValueError("Expected date: or lang:")
        return value

    @field_validator("bgm_url")
    @classmethod
    def subject_link(cls, url: HttpUrl | None):
        if url is None:
            return None
        parts = (url.path or "").rstrip("/").split("/")
        if (
            url.host not in {"bgm.tv", "bangumi.tv", "chii.in"}
            or len(parts) != 3
            or parts[1] != "subject"
            or not parts[2].isascii()
            or not parts[2].isdigit()
            or int(parts[2]) <= 0
        ):
            raise ValueError("Expected a Bangumi subject URL")
        return HttpUrl(f"https://bgm.tv/subject/{int(parts[2])}")

    def parse(self, xml: bytes) -> list[Release]:
        root = fromstring(xml, forbid_dtd=True)
        found = {}
        filters = Filters(self.filters)
        for entry in root.iter():
            if local(entry) not in {"item", "entry"}:
                continue
            fields = {local(e): (e.text or "").strip() for e in entry}
            title = fields.get("title")
            if not title or self.include.casefold() not in title.casefold():
                continue
            published = publication(
                fields.get("pubDate")
                or fields.get("published")
                or fields.get("updated")
                or fields.get("date", "")
            )
            if not filters.accepts(title, published):
                continue
            source = torrent_source(entry, str(self.url))
            if not source:
                continue
            guid = fields.get("guid") or fields.get("id") or source
            ident = uuid5(NAMESPACE_URL, f"shabi:rss:{self.key!r}:{guid}")
            version = revision(title)
            base = ident
            if version > 1:
                ident = uuid5(base, f"revision:{version}")
            if ident in found:
                continue
            subject = str(self.bgm_url) if self.bgm_url else None
            group = ReleaseGroup(
                id=(
                    uuid5(NAMESPACE_URL, subject)
                    if subject
                    else self.group_id or uuid5(ident, "group")
                ),
                title=self.group_title or (self.name if subject else "") or title,
                external_ids=self.external_ids,
            )
            hints = {"bgm": str(self.bgm_url)} if self.bgm_url else {}
            found[ident] = Release(
                id=ident, title=title, group=group, source=source, scrape_hints=hints
            )
            metadata = {}
            if version > 1:
                metadata["original_id"] = str(base)
            if published is not None:
                metadata["published"] = published
            if metadata:
                found[ident].metadata["shabi_download_bittorrent_rss"] = metadata
        return list(found.values())


def local(node) -> str:
    return node.tag.rsplit("}", 1)[-1]


def torrent_source(entry, base_url: str) -> str | None:
    for node in entry:
        kind = local(node)
        if kind not in {"enclosure", "link", "magnetURI"}:
            continue
        value = (node.get("url") or node.get("href") or node.text or "").strip()
        if value.startswith("magnet:?"):
            return value
        if not value:
            continue
        try:
            url = urljoin(base_url, value)
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        mime = node.get("type", "").split(";")[0].lower()
        if mime == "application/x-bittorrent" or parsed.path.lower().endswith(".torrent"):
            return url
        if (kind == "enclosure" or node.get("rel") == "enclosure") and mime in {
            "",
            "application/octet-stream",
        }:
            return url
    return None
