"""Native libtorrent checkpoints with a local media manifest."""

from hashlib import sha256
from uuid import UUID

import libtorrent as lt
from shabi_core import LocalFsCache, StorageActor


def manifest(cache: LocalFsCache, params: lt.add_torrent_params) -> list[list[int]]:
    if params.ti is None or params.renamed_files or not cache.matches(params.save_path):
        raise ValueError("Incompatible checkpoint")
    ti = params.ti
    files = ti.layout() if hasattr(ti, "layout") else ti.files()
    return cache.stamps(
        files.file_path(i)
        for i in range(files.num_files())
        if not files.file_flags(i) & files.flag_pad_file
    )


class ResumeStore:
    def __init__(self, storage: StorageActor, plugin: str):
        self.plugin = plugin
        self.storage = storage
        self._verified: dict[UUID, list[list[int]]] = {}

    def exists(self, ident: UUID) -> bool:
        return self.storage.has_state(f"bt.resume:{ident}")

    def invalidate(self, ident: UUID):
        self.storage.write_state(f"bt.resume:{ident}", None)
        self._verified.pop(ident, None)

    def load(
        self, ident: UUID, source: str, cache_id: UUID | None = None
    ) -> lt.add_torrent_params | None:
        raw = self.storage.read_state(f"bt.resume:{ident}")
        if raw is None:
            return None
        data = lt.bdecode(raw)
        if not isinstance(data, dict):
            raise TypeError("Expected a resume dictionary")
        checksum = data.pop(b"shabi-checksum", None)
        if checksum != sha256(lt.bencode(data)).digest():
            raise ValueError("Invalid checkpoint")
        if data.pop(b"shabi-source", None) != sha256(source.encode()).digest():
            raise ValueError("Checkpoint belongs to a different source")
        stamps = data.pop(b"shabi-files", None)
        params = lt.read_resume_data(lt.bencode(data))
        cache = self.storage.local_fs_cache(cache_id or ident, self.plugin)
        if stamps != manifest(cache, params):
            # Keep the original metainfo even if the RSS enclosure is now offline.
            # Fresh parameters make libtorrent verify the existing pieces again.
            fresh = lt.add_torrent_params()
            fresh.ti = params.ti
            fresh.trackers = params.trackers
            fresh.tracker_tiers = params.tracker_tiers
            fresh.url_seeds = params.url_seeds
            fresh.http_seeds = params.http_seeds
            return fresh
        if params.have_pieces and all(params.have_pieces):
            self._verified[ident] = stamps
        return params

    def save(self, ident: UUID, source: str, raw: bytes, cache_id: UUID | None = None):
        params = lt.read_resume_data(raw)
        if params.ti is None:
            return
        stamps = manifest(self.storage.local_fs_cache(cache_id or ident, self.plugin), params)
        if params.have_pieces and all(params.have_pieces):
            # Don't bless edits made while a verified file was being seeded.
            if self._verified.setdefault(ident, stamps) != stamps:
                return
        else:
            self._verified.pop(ident, None)
        data = lt.bdecode(raw)
        data[b"shabi-source"] = sha256(source.encode()).digest()
        data[b"shabi-files"] = stamps
        data[b"shabi-checksum"] = sha256(lt.bencode(data)).digest()
        self.storage.write_state(f"bt.resume:{ident}", lt.bencode(data))
