"""Cache artwork and episode stills through Storage."""

import asyncio
import re
from collections import defaultdict, deque
from uuid import NAMESPACE_URL, uuid5

import httpx
from shabi_core import StorageActor
from starlette.exceptions import HTTPException
from starlette.responses import Response

from .stills import render

LIMIT = 8 << 20


def cover_url(subject: dict) -> str | None:
    images = subject.get("images")
    if isinstance(images, dict):
        for name in ("medium", "common", "large", "small", "grid"):
            url = images.get(name)
            if (
                isinstance(url, str)
                and re.fullmatch(
                    r"https://lain\.bgm\.tv/(?:r/[0-9]+/)?pic/cover/[a-zA-Z0-9_./-]+", url
                )
                and ".." not in url
            ):
                return url
    return None


def image_type(data: bytes):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class Posters:
    def __init__(self, storage: StorageActor, probe):
        self.probe = probe
        self.workers = asyncio.Semaphore(2)
        self.signatures = defaultdict(lambda: deque(maxlen=64))
        self.storage = storage
        self.locks = [asyncio.Lock() for _ in range(16)]

    async def fetch(self, url):
        async with httpx.AsyncClient(
            timeout=8, headers={"User-Agent": "shabi/shabi-provide-jellyfin/0.1"}
        ) as client:
            try:
                return await self._download(client, url)
            except httpx.HTTPError:
                # Bangumi exposes the same cover in multiple sizes.
                small = re.sub(
                    r"^https://lain\.bgm\.tv/(?:r/[0-9]+/)?pic/cover/",
                    "https://lain.bgm.tv/r/400/pic/cover/",
                    url,
                )
                return await self._download(client, small)

    async def _download(self, client, url):
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > LIMIT:
                    raise HTTPException(502)
                data.extend(chunk)
            return bytes(data)

    async def still(self, path, file, show):
        ident = uuid5(NAMESPACE_URL, path)
        key = f"jellyfin.still:{ident}"
        async with self.locks[ident.int % len(self.locks)]:
            data = await asyncio.to_thread(self.storage.read_state, key)
            recent = self.signatures[show]
            if not data:
                data = await asyncio.to_thread(self.storage.read_state, f"plex.still:{ident}")
            if not data or not image_type(data[8:]):
                async with self.workers:
                    data = await asyncio.to_thread(
                        render, self.storage, file, self.probe, ident.int, list(recent)
                    )
                    if not data:
                        return None
                    await asyncio.to_thread(self.storage.write_state, key, data)
            signature = int.from_bytes(data[:8], "big")
            if signature not in recent:
                recent.append(signature)
            return data[8:]

    async def serve(self, key, catalogue):
        still = catalogue.stills.get(key)
        if still and (data := await self.still(*still)):
            return Response(
                data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"}
            )
        url = catalogue.posters.get(key)
        if not url:
            raise HTTPException(404)
        ident = uuid5(NAMESPACE_URL, url)
        key = f"jellyfin.poster:{ident}"
        async with self.locks[ident.int % len(self.locks)]:
            data = await asyncio.to_thread(self.storage.read_state, key)
            if not data:
                data = await asyncio.to_thread(self.storage.read_state, f"plex.poster:{ident}")
            if not data or not image_type(data):
                try:
                    data = await self.fetch(url)
                except httpx.HTTPError as exc:
                    raise HTTPException(502) from exc
                if not image_type(data):
                    raise HTTPException(502)
                await asyncio.to_thread(self.storage.write_state, key, data)
        return Response(
            data,
            media_type=image_type(data),
            headers={
                "Cache-Control": "private, max-age=60" if still else "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )
