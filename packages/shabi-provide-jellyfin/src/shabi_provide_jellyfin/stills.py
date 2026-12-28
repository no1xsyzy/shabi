"""Pick a representative keyframe without reading the whole episode."""

import subprocess
from itertools import pairwise
from statistics import pstdev

from shabi_core import MediaFile, StorageActor
from starlette.exceptions import HTTPException

WIDTH, HEIGHT = 480, 270
FRAME = WIDTH * HEIGHT * 3 // 2
SAMPLES = 6


def sample(storage: StorageActor, file: MediaFile, duration: int, seed: int) -> bytes:
    # Stagger the seek point across the middle of the episode, away from OP and ED.
    start = duration / 1000 * (0.24 + seed % 350 / 1000)
    container = "mov" if file.name.lower().endswith((".mp4", ".mov", ".m4v")) else "matroska"
    with storage.open_media(file) as source:
        return run(
            "-threads",
            "2",
            "-protocol_whitelist",
            "fd",
            "-ss",
            f"{start:.3f}",
            "-noaccurate_seek",
            "-skip_frame",
            "nokey",
            "-f",
            container,
            "-i",
            "fd:",
            "-map",
            "0:V:0",
            "-vf",
            f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
            f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuvj420p,setpts=N",
            "-frames:v",
            str(SAMPLES),
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            stdin=source,
        )


def run(*args, **kwargs):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", *args, "pipe:1"],
        capture_output=True,
        timeout=8,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **kwargs,
    ).stdout


def choose(frames: bytes, recent: list[int]) -> tuple[bytes, int] | None:
    best = None
    high = 0
    for offset in range(0, len(frames) - FRAME + 1, FRAME):
        frame = frames[offset : offset + FRAME]
        # Sample central luminance, ignoring letterboxing and the subtitle area.
        rows = [frame[y * WIDTH + 32 : y * WIDTH + WIDTH - 32 : 8] for y in range(35, 222, 8)]
        pixels = b"".join(rows)
        mean = sum(pixels) / len(pixels)
        contrast = pstdev(pixels, mean)
        if not 20 < mean < 235 or contrast < 14:
            continue
        # Compare relative brightness of adjacent blocks, insensitive to overall exposure.
        signature = 0
        for row in rows[::3]:
            blocks = [sum(row[i : i + 5]) for i in range(0, 45, 5)]
            for a, b in pairwise(blocks):
                signature = (signature << 1) | (a > b)
        if any((signature ^ other).bit_count() <= 6 for other in recent):
            continue
        edges = sum(abs(a - b) > 18 for row in rows for a, b in pairwise(row))
        score = min(contrast, 65) + min(edges / len(pixels), 0.35) * 100 - abs(mean - 115) / 4
        if score > high:
            best, high = (frame, signature), score
    return best


def render(storage, file, probe, seed, recent):
    try:
        duration = probe(file).get("attributes", {}).get("duration")
        if not duration:
            return None
        for point in (seed, seed + 175):
            selected = choose(sample(storage, file, duration, point), recent)
            if selected:
                frame, signature = selected
                jpeg = run(
                    "-f",
                    "rawvideo",
                    "-video_size",
                    f"{WIDTH}x{HEIGHT}",
                    "-pixel_format",
                    "yuvj420p",
                    "-i",
                    "pipe:0",
                    "-frames:v",
                    "1",
                    "-c:v",
                    "mjpeg",
                    "-q:v",
                    "3",
                    "-f",
                    "image2pipe",
                    input=frame,
                )
                if jpeg.startswith(b"\xff\xd8\xff"):
                    return signature.to_bytes(8, "big") + jpeg
    except (HTTPException, OSError, ValueError, subprocess.SubprocessError):
        pass
    return None
