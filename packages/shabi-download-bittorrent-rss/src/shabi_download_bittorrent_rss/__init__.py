import asyncio
from collections.abc import Callable
from time import monotonic, time
from typing import Literal
from uuid import UUID
from xml.etree.ElementTree import ParseError

import httpx
from celeb.actor import task
from celeb.theatre import Act, Auditorium
from pydantic import Field, PrivateAttr, TypeAdapter
from shabi_core import DownloadActor, Downloader, ProvideActor, Release, Scraper, Storage

from .feed import Subscription, revision
from .search import search_act
from .ui import subscription_act

_PLUGIN_ERRORS = (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError, ValueError, LookupError)
_FEEDS = TypeAdapter(list[Subscription])


class BittorrentRssDownloader(DownloadActor):
    """Subscriptions are mutable application data. Theatre configuration wires services only."""

    cls: Literal["shabi_download_bittorrent_rss"] = "shabi_download_bittorrent_rss"
    storage: Storage
    scraper: Scraper | None = None
    downloader: Downloader
    provider: ProvideActor | None = None
    hosting: Auditorium | None = None
    subscription_set: str = Field(default="default", pattern=r"^[A-Za-z0-9_-]{1,100}$")
    interval: int = Field(default=900, ge=1)
    check_seconds: int = Field(default=10, ge=1)

    _client: httpx.AsyncClient | None = None
    show_search: bool = False
    _http_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _search: Act
    _act: Act
    _subscriptions: dict[str, Subscription] = PrivateAttr(default_factory=dict)
    _statuses: dict[str, str] = PrivateAttr(default_factory=dict)
    _due: set[str] = PrivateAttr(default_factory=set)
    _wake: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _unsubscribe: Callable[[], None] | None = None
    _pending: dict[UUID, Release] = PrivateAttr(default_factory=dict)

    @property
    def state_key(self) -> str:
        if self.subscription_set == "default":
            return "rss.subscriptions"
        return f"rss.subscriptions:{self.subscription_set}"

    @property
    def owner(self) -> str:
        return self.storage.identity(self.state_key)

    @property
    def subscriptions(self):
        return self._subscriptions.copy()

    @property
    def statuses(self):
        return self._statuses.copy()

    async def _start(self):
        self._client = None
        self._subscriptions.clear()
        self._statuses.clear()
        data = self.storage.read_state(self.state_key)
        if data is not None:
            feeds = _FEEDS.validate_json(data)
            self._subscriptions = {s.key: s for s in feeds}
            if any("created" not in s.model_fields_set for s in feeds):
                self._persist(self._subscriptions)
        self._unsubscribe = self.storage.on_removal(self._forget)
        self._pending.clear()
        owner = self.owner
        for release in await self.storage.releases():
            state = release.metadata.get(self.cls, {})
            belongs = (
                state.get("owner") == owner
                if "owner" in state
                else state.get("subscription") in self._subscriptions
            )
            if not belongs:
                continue
            if self.scraper and self.scraper.needs_refresh(release):
                state["scraped"] = state["done"] = False
            if not state.get("done"):
                self._pending[release.id] = release
        if self.hosting:
            self._act = subscription_act(self, self.hosting)
            self.hosting.install(self._act)
            if self.show_search:
                self._search = search_act(self, self.hosting)
                self.hosting.install(self._search)

    async def _forget(self, ids: frozenset[UUID]) -> set[UUID]:
        for ident in ids:
            self._pending.pop(ident, None)
        return set()

    async def _stop(self):
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self.hosting:
            if self.show_search:
                self.hosting.uninstall(self._search)
            self.hosting.uninstall(self._act)

    def update_subscription(self, key: str, fields: dict[str, str]):
        data = self._subscriptions[key].model_dump() if key else {}
        for field in ("name", "url", "include", "bgm_url", "filters"):
            data[field] = fields.get(field, "").strip()
        data["bgm_url"] = data["bgm_url"] or None
        feed = Subscription.model_validate(data)
        if key and self._subscriptions[key].criteria != feed.criteria:
            feed = feed.model_copy(update={"latest": None, "created": int(time())})
        self.save(feed.key, feed)

    def _persist(self, feeds):
        self.storage.write_state(self.state_key, _FEEDS.dump_json(list(feeds.values()), indent=2))

    def save(self, key: str, subscription: Subscription | None):
        updated = self._subscriptions.copy()
        if subscription is None:
            del updated[key]
        else:
            if any(s.criteria == subscription.criteria for k, s in updated.items() if k != key):
                raise ValueError("Duplicate subscription")
            updated[key] = subscription
        self._persist(updated)
        self._subscriptions = updated
        self._statuses.pop(key, None)
        if subscription is not None:
            self.check_now(key)

    def check_now(self, key: str):
        self._due.add(key)
        self._statuses[key] = "Queued"
        self._wake.set()

    async def http_client(self) -> httpx.AsyncClient:
        async with self._http_lock:
            if self._client is None:
                self._client = await self.push_async_context_manager(
                    await asyncio.to_thread(
                        httpx.AsyncClient,
                        follow_redirects=True,
                        timeout=30,
                        headers={"User-Agent": "Shabi/0.1 (local media library)"},
                    )
                )
            return self._client

    async def discover(self, subscription: Subscription) -> list[Release]:
        client = await self.http_client()
        data = bytearray()
        async with client.stream("GET", str(subscription.url)) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > 4 << 20:
                    raise ValueError("Feed exceeds 4 MiB")
                data.extend(chunk)
        return subscription.parse(bytes(data))

    async def _ingest(self, feed: Subscription):
        self._statuses[feed.key] = "Checking…"
        try:
            entries = await self.discover(feed)
        except (httpx.HTTPError, httpx.InvalidURL, ParseError, ValueError, LookupError) as exc:
            if self._subscriptions.get(feed.key) is feed:
                self._statuses[feed.key] = f"Check failed ({type(exc).__name__})"
            self._logger.warning("Cannot read feed %s (%s)", feed.key, type(exc).__name__)
            return
        added = 0
        now = int(time())
        latest = feed.latest
        for release in entries:
            published = release.metadata.get(self.cls, {}).get("published")
            if isinstance(published, int) and 0 < published <= now:
                latest = max(latest or 0, published)
            if release.id in self._pending or self.storage.removed(release.id):
                continue
            try:
                stored = await self.storage.load(release.id)
                original = release.metadata.get(self.cls, {}).get("original_id")
                if original and stored is None:
                    # Pre-revision catalogues used the plain GUID even for v2.
                    previous = await self.storage.load(UUID(original))
                    if previous and revision(previous.title) == revision(release.title):
                        continue
            except ValueError:
                self._logger.warning("Preserving unreadable release %s", release.id)
                continue
            if self._subscriptions.get(feed.key) is not feed:
                return
            if stored is not None:
                continue
            if not published or published > now:
                latest = now
            release.metadata.setdefault(self.cls, {}).update(
                {"subscription": feed.key, "owner": self.owner}
            )
            await self.storage.store(release)
            if not self.storage.removed(release.id):
                self._pending[release.id] = release
                added += 1
        if self._subscriptions.get(feed.key) is feed:
            if latest != feed.latest:
                updated = {
                    **self._subscriptions,
                    feed.key: feed.model_copy(update={"latest": latest}),
                }
                self._persist(updated)
                self._subscriptions = updated
            self._statuses[feed.key] = f"{len(entries)} matched · {added} new"

    async def download(self, release: Release) -> Release:
        return await self.downloader.download(release)

    async def _advance(self, release: Release, *, retry: bool):
        state = release.metadata[self.cls]
        if release.media is None:
            await self.download(release)
            if release.media is not None and self.scraper and self.scraper.needs_refresh(release):
                state["scraped"] = False
                retry = True
        if retry and self.scraper and not state.get("scraped"):
            try:
                await self.scraper.scrape(release)
                state["scraped"] = True
                state.pop("scrape_error", None)
            except _PLUGIN_ERRORS as exc:
                state["scrape_error"] = type(exc).__name__
                self._logger.warning("Scrape failed for %s (%s)", release.id, type(exc).__name__)
        if release.media is not None:
            if self.provider and not state.get("provided"):
                await self.storage.store(release)
                await self.provider.provide(release)
                state["provided"] = True
            state["done"] = self.scraper is None or bool(state.get("scraped"))
        state.pop("error", None)

    async def poll(self, *, refresh_feed: bool = True):
        due, self._due = self._due, set()
        for key, feed in list(self._subscriptions.items()):
            if (refresh_feed or key in due) and self._subscriptions.get(key) is feed:
                await self._ingest(feed)

        for ident, release in list(self._pending.items()):
            if ident not in self._pending:
                continue
            state = release.metadata[self.cls]
            retry = refresh_feed or state.get("subscription") in due
            if not retry and (state.get("error") or release.media is not None):
                continue
            try:
                await self._advance(release, retry=retry)
            except _PLUGIN_ERRORS as exc:
                state["error"] = type(exc).__name__
                self._logger.warning("Release %s failed (%s)", ident, type(exc).__name__)
            await self.storage.store(release)
            if state.get("done"):
                self._pending.pop(ident, None)

    @task
    async def watch(self):
        next_feed = 0
        while True:
            self._wake.clear()
            refresh = monotonic() >= next_feed
            if refresh:
                next_feed = monotonic() + self.interval
            await self.poll(refresh_feed=refresh)
            try:
                await asyncio.wait_for(self._wake.wait(), min(self.check_seconds, self.interval))
            except TimeoutError:
                pass
