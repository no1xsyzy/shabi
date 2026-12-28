import asyncio
from datetime import date
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from celeb.config import EnvSecret
from celeb.telemetry import request_secret
from pydantic import BaseModel, Field, HttpUrl, PositiveInt, PrivateAttr
from shabi_core import Release, ScrapeActor

from .episodes import Chapter, Page, parse_episode, resolve


def _episode_hint(release: Release):
    hint, series = parse_episode(release.title)
    if hint or not release.media:
        return hint, series
    # After a download, a single video can clarify a generic RSS title.
    videos = [
        name for name in release.media.names if name.lower().endswith((".mkv", ".mp4", ".webm"))
    ]
    if len(videos) != 1:
        return None, ""
    return parse_episode(videos[0].rsplit(".", 1)[0])


class _Match(BaseModel):
    id: PositiveInt
    name: str = ""
    name_cn: str = ""
    date: str | None = None
    images: dict[str, str] | None = None


class _SearchResult(BaseModel):
    data: list[_Match]


class BgmScraper(ScrapeActor):
    cls: Literal["shabi_scrape_bgm"] = "shabi_scrape_bgm"
    base_url: HttpUrl = HttpUrl("https://api.bgm.tv/")
    user_agent: str = Field(min_length=1)
    token: EnvSecret | None = None
    subject_id: PositiveInt | None = None
    only_hinted: bool = False
    season_overrides: dict[PositiveInt, PositiveInt] = Field(default_factory=dict)

    _client: httpx.AsyncClient | None = None
    _chapters: dict[int, tuple[float, list[Chapter]]] = PrivateAttr(default_factory=dict)
    _subjects: dict[int, tuple[float, dict]] = PrivateAttr(default_factory=dict)

    _seasons: dict[int, tuple[float, int | None]] = PrivateAttr(default_factory=dict)

    async def _start(self):
        self._seasons.clear()
        self._client = None
        self._chapters.clear()
        self._subjects.clear()

    async def _connect(self):
        headers = {"User-Agent": self.user_agent}
        if self.token:
            headers["Authorization"] = f"Bearer {request_secret(self.token)}"
        self._client = await self.push_async_context_manager(
            await asyncio.to_thread(
                httpx.AsyncClient, base_url=str(self.base_url), headers=headers, timeout=15
            )
        )

    async def search_subjects(self, title: str) -> list[_Match]:
        if self._client is None:
            await self._connect()
        response = await self._client.post(
            "v0/search/subjects",
            params={"limit": 12},
            json={"keyword": title, "sort": "match", "filter": {"type": [2]}},
        )
        return _SearchResult.model_validate_json(response.raise_for_status().content).data

    async def _search(self, title: str) -> int:
        response = await self._client.post(
            "v0/search/subjects",
            json={"keyword": title, "sort": "match"},
            params={"limit": 10},
        )
        payload = _SearchResult.model_validate_json(response.raise_for_status().content)
        matches = [item.id for item in payload.data if title in (item.name, item.name_cn)]
        if len(matches) != 1:
            raise ValueError("No unique exact Bangumi match. Specify a subject ID")
        return int(matches[0])

    def needs_refresh(self, release: Release) -> bool:
        if (
            release.scrape_hints.get("bgm") or release.group.external_ids.get("bgm")
        ) and self.cls not in release.group.metadata:
            return True
        if release.episode:
            data = release.group.metadata.get(self.cls, {})
            if release.group.external_ids.get("bgm") and data.get("id"):
                return "season" not in data or data.get(
                    "season_override"
                ) != self.season_overrides.get(data["id"])
            return False
        return _episode_hint(release)[0] is not None

    async def _subject(self, ident: int, *, cache: bool = True) -> dict:
        cached = self._subjects.get(ident)
        if cached and monotonic() < cached[0]:
            return cached[1]
        response = await self._client.get(f"v0/subjects/{ident}")
        subject = response.raise_for_status().json()
        if not isinstance(subject, dict) or subject.get("id") != ident:
            raise ValueError("Unexpected Bangumi subject")
        if cache:
            self._subjects[ident] = (monotonic() + 300, subject)
        return subject

    async def _aired_season(self, subject: dict) -> int:
        """Walk only unambiguous earlier TV neighbours. Relation direction is narrative."""
        seen = set()
        while len(seen) < 16:
            ident = subject["id"]
            seen.add(ident)
            aired = date.fromisoformat(subject["date"])
            response = await self._client.get(f"v0/subjects/{ident}/subjects")
            links = response.raise_for_status().json()
            if not isinstance(links, list):
                raise TypeError("Unexpected Bangumi relations")
            neighbours = {
                link["id"]
                for link in links
                if isinstance(link, dict)
                and link.get("type") == 2
                and link.get("relation") in {"前传", "续集"}
                and isinstance(link.get("id"), int)
            } - seen
            if len(neighbours) > 6:
                return 1
            earlier = []
            for other in sorted(neighbours):
                candidate = await self._subject(other)
                if candidate.get("platform") != "TV" or not candidate.get("date"):
                    continue
                if date.fromisoformat(candidate["date"]) < aired:
                    earlier.append(candidate)
            if not earlier:
                return len(seen)
            if len(earlier) != 1:
                return 1
            subject = earlier[0]
        return 1

    async def _season(self, subject: dict) -> int | None:
        ident = subject["id"]
        if ident in self.season_overrides:
            return self.season_overrides[ident]
        if subject.get("platform") != "TV" or not subject.get("date"):
            return 1
        cached = self._seasons.get(ident)
        if cached and monotonic() < cached[0]:
            return cached[1]
        try:
            value = await self._aired_season(subject)
        except (httpx.HTTPError, ValueError, TypeError):
            # A relation outage must not prevent matching the episode itself.
            value = None
        self._seasons[ident] = (monotonic() + 300, value)
        return value

    async def _episodes(self, subject_id: int) -> list[Chapter]:
        cached = self._chapters.get(subject_id)
        if cached and monotonic() < cached[0]:
            return cached[1]
        chapters = []
        while True:
            response = await self._client.get(
                "v0/episodes",
                params={"subject_id": subject_id, "limit": 100, "offset": len(chapters)},
            )
            page = Page.model_validate_json(response.raise_for_status().content)
            chapters.extend(page.data)
            if len(chapters) >= page.total:
                break
            if not page.data or len(chapters) >= 10000:
                raise ValueError("Incomplete Bangumi episode list")
        self._chapters[subject_id] = (monotonic() + 300, chapters)
        return chapters

    async def scrape(self, release: Release) -> Release:
        known = release.group.external_ids.get("bgm")
        if hint := release.scrape_hints.get("bgm"):
            url = urlsplit(hint)
            if url.hostname not in {"bgm.tv", "bangumi.tv", "chii.in"} or not url.path.startswith(
                "/subject/"
            ):
                raise ValueError("Invalid Bangumi hint")
            digits = url.path.rstrip("/").removeprefix("/subject/")
            if not digits.isascii() or not digits.isdigit():
                raise ValueError("Invalid Bangumi subject ID")
            hinted = int(digits)
            if known and int(known) != hinted:
                raise ValueError("Conflicting Bangumi hint")
            known = str(hinted)
        if known and self.subject_id and int(known) != self.subject_id:
            raise ValueError("Conflicting Bangumi subject IDs")
        subject_id = int(known) if known else self.subject_id
        episode, series = _episode_hint(release)
        if release.episode is None:
            release.episode = episode
        if subject_id is None and self.only_hinted:
            if series and release.group.id == uuid5(release.id, "group"):
                release.group.id = uuid5(NAMESPACE_URL, "shabi:series:" + series.casefold())
                release.group.title = series
            return release
        if self._client is None:
            await self._connect()
        if subject_id is None:
            subject_id = await self._search(release.group.title)
        if subject_id <= 0:
            raise ValueError("Invalid Bangumi subject ID")
        release.group.id = uuid5(NAMESPACE_URL, f"https://bgm.tv/subject/{subject_id}")
        # Previous catalogues kept the subject on the edition. Reuse it offline.
        legacy = release.metadata.get(self.cls, {})
        if legacy.get("id") == subject_id and self.cls not in release.group.metadata:
            subject = release.metadata.pop(self.cls)
        else:
            subject = await self._subject(subject_id, cache=release.episode is not None)
        release.group.external_ids["bgm"] = str(subject_id)
        title = subject.get("name_cn") or subject.get("name")
        if isinstance(title, str) and title.strip():
            release.group.title = title.strip()
        previous = release.group.metadata.get(self.cls, {})
        release.group.metadata[self.cls] = {
            key: subject[key]
            for key in (
                "id",
                "name",
                "name_cn",
                "type",
                "platform",
                "summary",
                "date",
                "images",
                "rating",
                "tags",
            )
            if key in subject
        }
        if release.episode:
            data = release.group.metadata[self.cls]
            season = await self._season(subject)
            if season is not None:
                data["season"] = season
                if subject_id in self.season_overrides:
                    data["season_override"] = season
            elif previous.get("season"):
                data["season"] = previous["season"]
            chapter = resolve(release.episode, await self._episodes(subject_id))
            if not chapter:
                raise LookupError("No unique Bangumi episode yet")
            release.external_ids["bgm"] = str(chapter.id)
            release.episode.title = chapter.name_cn or chapter.name
            release.metadata[self.cls] = chapter.model_dump()
        return release
