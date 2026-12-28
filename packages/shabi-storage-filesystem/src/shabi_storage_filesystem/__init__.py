"""The application data root, including release snapshots, media and plugin state."""

import asyncio
import json
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field, PrivateAttr
from shabi_core import MediaFile, MediaRef, Release, StorageActor, StorageUsage
from shabi_core.actors import RemovalHook
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse

from .media import LocalCache, media_files, safe, space_usage


class FilesystemStorage(StorageActor):
    cls: Literal["shabi_storage_filesystem"] = "shabi_storage_filesystem"
    root: Path = Path(".shabi")
    state_aliases: dict[str, str] = Field(default_factory=dict)
    _io: threading.RLock = PrivateAttr(default_factory=threading.RLock)

    _hooks: list[RemovalHook] = PrivateAttr(default_factory=list)
    _mutation: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    _deleting: frozenset[UUID] = PrivateAttr(default_factory=frozenset)

    def on_removal(self, hook: RemovalHook) -> Callable[[], None]:
        self._hooks.append(hook)
        return lambda: self._hooks.remove(hook)

    def _marker(self, ident: UUID):
        return self.root / "removed" / str(UUID(str(ident)))

    def removed(self, ident: UUID) -> bool:
        return ident in self._deleting or safe(self.root, self._marker(ident)).is_file()

    def _plan_removal(self, ids: frozenset[UUID]) -> set[UUID]:
        # Fail closed if an unreadable record could be referencing shared media.
        candidates = set(ids)
        retained = set()
        found = set()
        for path in safe(self.root, self.root / "releases").glob("*.json"):
            record = self._read(UUID(path.stem))
            if record is None:
                continue
            media_id = record.media.id if record.media else record.id
            if record.id in ids:
                found.add(record.id)
                candidates.add(media_id)
            else:
                retained.update((record.id, media_id))
        if found != ids:
            raise ValueError("Catalogue changed")
        return candidates - retained

    def _delete(self, ids: frozenset[UUID], candidates: set[UUID]):
        for ident in candidates:
            folder = self._cache(ident).folder
            if folder.exists():
                shutil.rmtree(folder)
            self._write(self.root / "owners" / str(ident), None)
        for ident in ids:
            self._write(self._marker(ident), b"")
            self._write(self._path(ident), None)

    async def delete(self, ids: frozenset[UUID]) -> None:
        async with self._mutation:
            if not ids:
                raise ValueError("Unknown release")
            candidates = await asyncio.to_thread(self._plan_removal, ids)
            self._deleting = ids
            try:
                for hook in tuple(self._hooks):
                    candidates.difference_update(await hook(ids))
                await asyncio.to_thread(self._delete, ids, candidates)
            finally:
                self._deleting = frozenset()

    def _state(self, key: str) -> Path:
        # Optional legacy locations belong to the deployment, not the plugin API.
        namespace, _, item = key.partition(":")
        if alias := self.state_aliases.get(namespace):
            if not item and "{id}" not in alias:
                return self.root / alias
            if item and "{id}" in alias:
                return self.root / alias.replace("{id}", str(UUID(item)))
        return self.root / "state" / uuid5(NAMESPACE_URL, key).hex

    def identity(self, key: str) -> str:
        if key == "media":
            return uuid5(NAMESPACE_URL, str((self.root / "media").resolve())).hex
        return uuid5(NAMESPACE_URL, self._state(key).resolve().as_uri()).hex

    def _read_bytes(self, path: Path) -> bytes | None:
        with self._io:
            try:
                return safe(self.root, path).read_bytes()
            except FileNotFoundError:
                return None

    def _write(self, path: Path, data: bytes | None):
        with self._io:
            path = safe(self.root, path)
            if data is None:
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                temp = Path(tmp.name)
                try:
                    tmp.write(data)
                    tmp.close()
                    temp.replace(path)
                finally:
                    temp.unlink(missing_ok=True)

    def read_state(self, key: str) -> bytes | None:
        return self._read_bytes(self._state(key))

    def write_state(self, key: str, data: bytes | None):
        self._write(self._state(key), data)

    def has_state(self, key: str) -> bool:
        return safe(self.root, self._state(key)).is_file()

    def _cache(self, ident: UUID) -> LocalCache:
        return LocalCache(safe(self.root, self.root / "media"), UUID(str(ident)))

    def local_fs_cache(self, ident: UUID, plugin: str) -> LocalCache:
        if not plugin:
            raise ValueError("Missing cache owner")
        cache = self._cache(ident)
        with self._io:
            # A legacy workspace is claimed on first use. Keep its media ID intact.
            owner = self.root / "owners" / str(cache.ident)
            previous = self._read_bytes(owner)
            if previous is None:
                self._write(owner, plugin.encode())
            elif previous != plugin.encode():
                raise ValueError("Cache is bound to another plugin")
        return cache

    def media_files(self, media: MediaRef) -> list[MediaFile]:
        return media_files(safe(self.root, self.root / "media"), media.id)

    def _media_path(self, file: MediaFile) -> Path:
        try:
            root = safe(self.root, self.root / "media")
            ident, relative = file.key.split("/", 1)
            folder = safe(root, root / str(UUID(ident)))
            path = safe(folder, folder / relative)
            if not path.is_file() or path.name != file.name:
                raise HTTPException(404)
        except (OSError, ValueError) as exc:
            raise HTTPException(404) from exc
        return path

    def open_media(self, file: MediaFile):
        return self._media_path(file).open("rb")

    def serve(self, file: MediaFile) -> FileResponse:
        return FileResponse(self._media_path(file))

    def usage(self) -> StorageUsage:
        return space_usage(safe(self.root, self.root / "media"))

    def _path(self, release_id: UUID) -> Path:
        return self.root / "releases" / f"{UUID(str(release_id))}.json"

    async def store(self, release: Release, *, restore: bool = False) -> None:
        async with self._mutation:
            if not restore and self.removed(release.id):
                return
            release.metadata[self.cls] = {"record": self._path(release.id).name}
            await asyncio.to_thread(
                self._write, self._path(release.id), release.model_dump_json(indent=2).encode()
            )
            if restore:
                self._write(self._marker(release.id), None)

    def _read(self, release_id: UUID) -> Release | None:
        data = self._read_bytes(self._path(release_id))
        if data is None:
            return None
        record = json.loads(data)
        if not isinstance(record, dict) or "id" not in record:
            raise ValueError("Invalid release")
        legacy = record.pop("media_path", None)
        if legacy and not record.get("media"):
            # Older catalogues stored absolute paths. Only accept managed UUIDs.
            try:
                media_id = UUID(Path(legacy).name)
                target = self._cache(media_id)
                if target.available():
                    record["media"] = target.reference()
            except (OSError, TypeError, ValueError):
                pass
        result = Release.model_validate(record)
        if result.id != release_id:
            raise ValueError("Release ID does not match record name")
        return result

    async def load(self, release_id: UUID) -> Release | None:
        return await asyncio.to_thread(self._read, release_id)

    def _list(self) -> list[Release]:
        records = []
        for path in sorted(safe(self.root, self.root / "releases").glob("*.json")):
            try:
                release = self._read(UUID(path.stem))
            except (ValueError, OSError):
                self._logger.warning("Skipping unreadable record %s", path.name)
                continue
            if release is not None:
                records.append(release)
        return records

    async def releases(self) -> list[Release]:
        return await asyncio.to_thread(self._list)
