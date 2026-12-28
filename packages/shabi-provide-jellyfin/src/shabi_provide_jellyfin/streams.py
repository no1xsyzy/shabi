"""Inspect bounded media headers and expose Direct Play sources."""

import asyncio
import json
import subprocess
from copy import deepcopy
from functools import lru_cache
from urllib.parse import quote

from shabi_core import MediaFile, StorageActor
from starlette.exceptions import HTTPException


def header(stream, fmt: str) -> bytes:
    if fmt != "mov":
        return stream.read(2 << 20)
    # MP4 can put moov after the payload. Skip mdat without reading the whole file.
    data = bytearray()
    for _ in range(128):
        start = stream.tell()
        atom = stream.read(8)
        if len(atom) < 8:
            break
        size = int.from_bytes(atom[:4], "big")
        if size == 1:
            size = int.from_bytes(stream.read(8), "big")
        if size < 8 or start + size > 1 << 63:
            break
        if atom[4:] in {b"moov", b"ftyp"}:
            if size > (16 << 20) - len(data):
                break
            stream.seek(start)
            data.extend(stream.read(size))
            if atom[4:] == b"moov":
                break
        stream.seek(start + size)
    return bytes(data)


def probe(storage: StorageActor, file: MediaFile) -> dict:
    fmt = {
        "mkv": "matroska",
        "webm": "matroska",
        "mp4": "mov",
        "m4v": "mov",
        "mov": "mov",
        "m4a": "mov",
    }.get(file.name.rpartition(".")[2].lower())
    if not fmt:
        return {}
    try:
        with storage.open_media(file) as stream:
            data = header(stream, fmt)
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "pipe",
                "-f",
                fmt,
                "-show_entries",
                "format=duration:stream=index,codec_type,codec_name,width,height,channels,sample_rate,bit_rate,profile,pix_fmt:stream_tags=language,title:stream_disposition=default,forced",
                "-of",
                "json",
                "pipe:0",
            ],
            input=data,
            capture_output=True,
            timeout=6,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        info = json.loads(result.stdout)
        duration = round(float(info["format"]["duration"]) * 1000)
        if duration <= 0:
            return {}

        streams = []
        for t in info["streams"]:
            kind = {"video": "Video", "audio": "Audio", "subtitle": "Subtitle"}.get(t["codec_type"])
            if not kind:
                continue
            codec = t.get("codec_name", "unknown")
            tags = t.get("tags", {})
            flags = t.get("disposition", {})
            row = {
                "IsInterlaced": False,
                "IsHearingImpaired": False,
                "VideoRange": "Unknown",
                "VideoRangeType": "Unknown",
                "AudioSpatialFormat": "None",
                "Type": kind,
                "Index": t["index"],
                "Codec": codec,
                "Language": tags.get("language", "und"),
                "DisplayTitle": tags.get("title") or codec.upper(),
                "IsDefault": bool(flags.get("default")),
                "IsForced": bool(flags.get("forced")),
                "IsExternal": False,
                "SupportsExternalStream": False,
                "IsTextSubtitleStream": codec
                in {"subrip", "ass", "ssa", "webvtt", "mov_text", "srt"},
            }
            for key, attr in [
                ("width", "Width"),
                ("height", "Height"),
                ("sample_rate", "SampleRate"),
                ("channels", "Channels"),
                ("bit_rate", "BitRate"),
            ]:
                if str(t.get(key)).isdecimal():
                    row[attr] = int(t[key])
            if kind == "Video":
                row.update(IsInterlaced=False, VideoRange="SDR", VideoRangeType="SDR")
                if t.get("pix_fmt"):
                    row["PixelFormat"] = t["pix_fmt"]
            streams.append(row)
        return {"attributes": {"duration": duration}, "streams": streams}
    except (
        HTTPException,
        OSError,
        subprocess.SubprocessError,
        KeyError,
        ValueError,
        OverflowError,
        TypeError,
    ):
        return {}


class Streams:
    def __init__(self, storage):
        self.storage = storage
        self.probe = lru_cache(maxsize=512)(lambda file: probe(storage, file))
        self.limit = asyncio.Semaphore(3)
        self.locks = [asyncio.Lock() for _ in range(32)]

    async def describe(self, cat, item):
        if not item.get("MediaSources"):
            return item
        async with self.locks[int(item["Id"], 16) % len(self.locks)]:
            if "Chapters" in item:
                return item
            enriched = deepcopy(item)
            for src in enriched["MediaSources"]:
                sid = src["Id"]
                file = cat.parts[sid]
                async with self.limit:
                    info = await asyncio.to_thread(self.probe, file)
                if info:
                    duration = info["attributes"]["duration"]
                    src.update(
                        RunTimeTicks=duration * 10000,
                        Bitrate=round(file.size * 8000 / duration),
                        MediaStreams=list(info["streams"]),
                    )
                streams = src["MediaStreams"]
                tracks = [s for s in streams if s["Type"] == "Audio"]
                if tracks:
                    src["DefaultAudioStreamIndex"] = next(
                        (s["Index"] for s in tracks if s["IsDefault"]), tracks[0]["Index"]
                    )
                first = max((s["Index"] for s in streams), default=-1) + 1
                for i, sub in enumerate(cat.sidecars[sid], first):
                    ext = sub.name.rsplit(".", 1)[1].lower()
                    streams.append(
                        {
                            "Index": i,
                            "IsInterlaced": False,
                            "IsHearingImpaired": False,
                            "VideoRange": "Unknown",
                            "VideoRangeType": "Unknown",
                            "AudioSpatialFormat": "None",
                            "Type": "Subtitle",
                            "Codec": ext,
                            "DisplayTitle": sub.name,
                            "IsDefault": False,
                            "IsForced": False,
                            "IsExternal": True,
                            "SupportsExternalStream": True,
                            "IsTextSubtitleStream": True,
                            "DeliveryMethod": "External",
                            "DeliveryUrl": f"/Videos/{item['Id']}/{sid}/Subtitles/{i}/Stream.{ext}",
                        }
                    )
            source = enriched["MediaSources"][0]
            enriched.update(MediaStreams=source["MediaStreams"], Chapters=[])
            if source.get("RunTimeTicks"):
                enriched["RunTimeTicks"] = source["RunTimeTicks"]
            item.update(enriched)
            return item

    async def serve(self, cat, item, source_id, subtitle=None, *, download=False):
        if not item.get("MediaSources"):
            raise HTTPException(404)
        sid = cat.source_id(source_id) or item["Id"]
        if cat.owners.get(sid) != item["Id"]:
            raise HTTPException(404)
        if subtitle is None:
            file = cat.parts[sid]
            result = self.storage.serve(file)
            if download:
                result.headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(
                    file.name, safe=""
                )
            return result
        await self.describe(cat, item)
        src = next(s for s in item["MediaSources"] if s["Id"] == sid)
        external = [s for s in src["MediaStreams"] if s["IsExternal"]]
        for row, file in zip(external, cat.sidecars[sid]):
            if row["Index"] == subtitle:
                response = self.storage.serve(file)
                response.headers["Content-Type"] = "text/plain; charset=utf-8"
                response.headers["X-Content-Type-Options"] = "nosniff"
                return response
        raise HTTPException(404)
