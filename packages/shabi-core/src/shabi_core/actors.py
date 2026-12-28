from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Annotated, BinaryIO, Protocol
from uuid import UUID

from celeb.actor import BaseActor, pooled

from .models import MediaFile, MediaRef, Release, StorageUsage

if TYPE_CHECKING:
    from starlette.responses import Response


class ScrapeActor(BaseActor, ABC):
    def needs_refresh(self, release: Release) -> bool:
        """Whether a completed record needs a metadata-only upgrade."""
        return False

    @abstractmethod
    async def scrape(self, release: Release) -> Release:
        """Enrich the release without replacing its edition identity."""


class DownloadActor(BaseActor, ABC):
    @abstractmethod
    async def download(self, release: Release) -> Release:
        """Start or check a transfer. Only completed transfers set media."""


class ProvideActor(BaseActor, ABC):
    @abstractmethod
    async def provide(self, release: Release) -> Release:
        """Expose local content and record the result on the release."""


class LocalFsCache(Protocol):
    """Plugin-bound workspace for native libraries. Pass location through unchanged."""

    @property
    def location(self) -> str: ...
    def available(self) -> bool: ...
    def matches(self, location: str) -> bool: ...
    def stamps(self, names: Iterable[str]) -> list[list[int]]: ...
    def reference(self) -> MediaRef: ...


RemovalHook = Callable[[frozenset[UUID]], Awaitable[set[UUID]]]


class StorageActor(BaseActor, ABC):
    @abstractmethod
    def on_removal(self, hook: RemovalHook) -> Callable[[], None]:
        """Stop consumers before removal. Hooks return media IDs still in use."""

    @abstractmethod
    def removed(self, ident: UUID) -> bool:
        """Whether a removed edition should be skipped by automatic discovery."""

    @abstractmethod
    async def delete(self, ids: frozenset[UUID]) -> None:
        """Remove editions and any media left without references."""

    @abstractmethod
    def identity(self, key: str) -> str:
        """Stable identifier for a service or state namespace."""

    @abstractmethod
    def read_state(self, key: str) -> bytes | None: ...

    @abstractmethod
    def write_state(self, key: str, data: bytes | None) -> None:
        """Atomically replace a state value. None invalidates it."""

    @abstractmethod
    def has_state(self, key: str) -> bool: ...

    @abstractmethod
    def local_fs_cache(self, ident: UUID, plugin: str) -> LocalFsCache:
        """Bind a media workspace to the calling actor's stable cls discriminator."""

    @abstractmethod
    def media_files(self, media: MediaRef) -> list[MediaFile]: ...

    @abstractmethod
    def open_media(self, file: MediaFile) -> BinaryIO:
        """Open a seekable read-only stream for a listed media object."""

    @abstractmethod
    def serve(self, file: MediaFile) -> "Response":
        """Return a range-capable response for a previously listed media object."""

    @abstractmethod
    def usage(self) -> StorageUsage: ...

    @abstractmethod
    async def store(self, release: Release, *, restore: bool = False) -> None:
        """Persist the complete release snapshot."""

    @abstractmethod
    async def load(self, release_id: UUID) -> Release | None:
        """Retrieve one edition by its stable ID."""

    @abstractmethod
    async def releases(self) -> list[Release]:
        """List stored editions, including unfinished transfers."""


Scraper = Annotated[ScrapeActor, pooled(ScrapeActor)]
Storage = Annotated[StorageActor, pooled(StorageActor)]
Downloader = Annotated[DownloadActor, pooled(DownloadActor)]
