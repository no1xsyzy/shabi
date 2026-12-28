"""Native media access and allocation accounting for the filesystem backend."""

import os
import shutil
import stat
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from shabi_core import MediaFile, MediaRef, StorageUsage


def safe(root: Path, path: Path) -> Path:
    # Reject traversal and redirected entries, including Windows directory junctions.
    relative = path.relative_to(root)
    base = root.resolve()
    candidate = base / relative
    if ".." in relative.parts or candidate.resolve() != candidate:
        raise ValueError("Unsafe storage object")
    return candidate


def media_files(root: Path, ident: UUID) -> list[MediaFile]:
    try:
        folder = safe(root, root / str(ident))
    except (ValueError, OSError):
        return []
    result = []
    for entry in sorted(folder.rglob("*")):
        try:
            path = safe(folder, entry)
            info = path.stat()
        except (ValueError, OSError):
            continue
        if stat.S_ISREG(info.st_mode):
            result.append(
                MediaFile(
                    path.relative_to(root).as_posix(), path.name, info.st_size, int(info.st_mtime)
                )
            )
    return result


@dataclass(frozen=True)
class LocalCache:
    root: Path
    ident: UUID

    @property
    def folder(self) -> Path:
        return safe(self.root, self.root / str(self.ident))

    def available(self) -> bool:
        return self.folder.is_dir()

    @property
    def location(self) -> str:
        return str(self.folder)

    def matches(self, location: str) -> bool:
        return Path(location) == self.folder

    def stamps(self, names: Iterable[str]) -> list[list[int]]:
        folder = self.folder
        stamps = []
        for name in names:
            path = safe(folder, folder / name)
            try:
                info = path.stat()
            except FileNotFoundError:
                stamps.append([-1, -1])
            else:
                stamps.append([info.st_size, info.st_mtime_ns])
        return stamps

    def reference(self) -> MediaRef:
        return MediaRef(
            id=self.ident, names=[item.name for item in media_files(self.root, self.ident)]
        )


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _compressed_size = ctypes.WinDLL("kernel32", use_last_error=True).GetCompressedFileSizeW
    _compressed_size.argtypes = [wintypes.LPCWSTR, wintypes.LPDWORD]
    _compressed_size.restype = wintypes.DWORD


def allocated(path: Path, info: os.stat_result) -> int:
    if os.name == "nt" and info.st_file_attributes & (
        stat.FILE_ATTRIBUTE_SPARSE_FILE | stat.FILE_ATTRIBUTE_COMPRESSED
    ):
        high = wintypes.DWORD()
        ctypes.set_last_error(0)
        low = _compressed_size(str(path), ctypes.byref(high))
        if low != 0xFFFFFFFF or not ctypes.get_last_error():
            return (high.value << 32) | low
    if hasattr(info, "st_blocks"):
        return info.st_blocks * 512
    return info.st_size


def space_usage(root: Path) -> StorageUsage:
    root.mkdir(parents=True, exist_ok=True)
    used = logical = files = 0
    seen = set()
    by_media = Counter()
    for path in sorted(root.rglob("*")):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            safe(root, path)
            files += 1
            logical += info.st_size
            identity = (info.st_dev, info.st_ino)
            if info.st_nlink > 1 and identity in seen:
                continue
            if info.st_nlink > 1:
                seen.add(identity)
            size = allocated(path, info)
            used += size
            by_media[UUID(path.relative_to(root).parts[0])] += size
        except (OSError, ValueError):
            continue
    disk = shutil.disk_usage(root)
    return StorageUsage(
        str(root.parent), disk.total, disk.free, used, logical, files, dict(by_media)
    )
