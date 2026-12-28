import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from celeb.actor import BaseActor
from celeb.theatre import Act, Auditorium
from celeb.theatre.forms import LocalForms
from jinja2 import PackageLoader
from pydantic import Field
from shabi_core import Release, ReleaseGroup, Storage, StorageUsage
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


@dataclass
class GroupUsage:
    group: ReleaseGroup
    items: list[tuple[Release, int]] = field(default_factory=list)
    size: int = 0
    ready: int = 0

    @property
    def cover(self) -> str:
        images = self.group.metadata.get("shabi_scrape_bgm", {}).get("images")
        if isinstance(images, dict):
            url = images.get("common") or images.get("medium") or images.get("large")
            if isinstance(url, str) and url.startswith("https://lain.bgm.tv/"):
                return url
        return ""


def storage_groups(records: list[Release], space: StorageUsage, order: str):
    groups = {}
    seen = set()
    ready = 0
    for item in sorted(records, key=lambda r: (r.media is None, edition_key(r))):
        ident = item.media.id if item.media else item.id
        size = 0 if ident in seen else space.by_media.get(ident, 0)
        seen.add(ident)
        group = groups.setdefault(item.group.id, GroupUsage(item.group))
        group.items.append((item, size))
        group.size += size
        if item.media:
            ready += size
            group.ready += 1

    def key(group):
        primary = {"size": -group.size, "count": -len(group.items)}.get(order, 0)
        return primary, group.group.title.casefold()

    ordered = sorted(groups.values(), key=key)
    return ordered, ready, sum(g.size for g in ordered) - ready


def episode_key(item: Release):
    if item.episode:
        return (("EP", "SP", "OP", "ED").index(item.episode.kind), item.episode.number)
    return (4, 0)


def edition_key(item: Release):
    return (
        *episode_key(item),
        -(item.episode.revision if item.episode else 0),
        item.title.casefold(),
    )


VIDEO = {"avi", "m4v", "mkv", "mov", "mp4", "mpeg", "mpg", "ts", "webm", "wmv"}
AUDIO = {"aac", "alac", "flac", "m4a", "mp3", "ogg", "opus", "wav", "wma"}


def playable(storage, item):
    if not item or not item.media:
        return []
    files = [
        (file, file.name.rpartition(".")[2].lower())
        for file in storage.media_files(item.media)
        if file.size
    ]
    # Do not queue commentary tracks alongside the video.
    formats = VIDEO if any(ext in VIDEO for _, ext in files) else AUDIO
    return [(file, uuid5(item.id, file.key), ext) for file, ext in files if ext in formats]


def playlist_entries(storage, records, group_id):
    seen = set()
    for item in sorted(records, key=lambda r: (edition_key(r), r.id)):
        if item.group.id != group_id or not item.media:
            continue
        slot = episode_key(item) if item.episode else item.media.id
        if slot in seen:
            continue
        files = playable(storage, item)
        for file, key, ext in files:
            seen.add(slot)
            title = item.title
            if ep := item.episode:
                title = f"{item.group.title} · {ep.kind} {ep.number:02g} {ep.title}".strip()
            if len(files) > 1:
                title += f" · {file.name}"
            yield " ".join(title.replace("\x00", "").splitlines()), item.id, key, ext


def selection(records: list[Release]):
    """Build deletion scopes from the full catalogue, including filtered-out rows."""
    choices = defaultdict(list)
    for item in records:
        choices["edition", item.id].append(item.id)
        choices["group", item.group.id].append(item.id)
        if item.episode:
            choices["episode", item.group.id, episode_key(item)].append(item.id)
    return choices


def fingerprint(ids: list[UUID]) -> str:
    return uuid5(NAMESPACE_URL, ",".join(sorted(map(str, ids)))).hex


class Library(BaseActor):
    """Optional library view of a release store on the shared Theatre host."""

    cls: Literal["shabi_library"] = "shabi_library"
    storage: Storage
    show_storage: bool = False
    hosting: Auditorium = Field(default=None, validate_default=True)
    _act: Act
    _storage_act: Act

    async def _start(self):
        templates = self.hosting.make_templates(PackageLoader(__package__, "templates"))
        forms = LocalForms(self.hosting)
        lock = asyncio.Lock()
        stats = None
        valid_until = 0

        async def usage(*, refresh=False):
            nonlocal stats, valid_until
            async with lock:
                if refresh or stats is None or monotonic() >= valid_until:
                    stats = await asyncio.to_thread(self.storage.usage)
                    valid_until = monotonic() + 10
                return stats

        async def storage_page(request: Request):
            order = request.query_params.get("sort", "size")
            space = await usage(refresh="refresh" in request.query_params)
            groups, ready, pending = storage_groups(await self.storage.releases(), space, order)
            other = max(0, space.total - space.free - space.media)
            segments = [
                ("Available", ready, "var(--accent)"),
                ("Downloading", pending, "#8663bd"),
                ("Unassigned", max(0, space.media - ready - pending), "#148979"),
                ("Other disk usage", other, "#dba746"),
                ("Free", space.free, "#e1e7ee"),
            ]
            return templates.TemplateResponse(
                request,
                "storage.html.jinja",
                context={
                    "title": "Storage",
                    "space": space,
                    "groups": groups,
                    "sort": order,
                    "segments": segments,
                },
                headers={"Cache-Control": "no-store"},
            )

        async def playlist(request: Request):
            forms.check_host(request)
            ident = request.path_params["ident"]
            records = await self.storage.releases()
            entries = await asyncio.to_thread(
                lambda: list(playlist_entries(self.storage, records, ident))
            )
            if not entries:
                raise HTTPException(404, "No playable media in this group")
            lines = ["#EXTM3U"]
            for title, release_id, key, ext in entries:
                url = request.url_for("act:library:stream", ident=release_id, key=key, ext=ext)
                lines.extend([f"#EXTINF:-1,{title}", str(url)])
            return Response(
                "\n".join(lines) + "\n",
                media_type="audio/x-mpegurl",
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="{ident}.m3u"',
                },
            )

        async def stream(request: Request):
            forms.check_host(request)
            params = request.path_params
            item = await self.storage.load(params["ident"])
            for file, key, ext in await asyncio.to_thread(playable, self.storage, item):
                if key == params["key"] and ext == params["ext"]:
                    return self.storage.serve(file)
            raise HTTPException(404)

        async def index(request: Request):
            forms.check_host(request)
            params = request.query_params
            message = error = ""
            records = await self.storage.releases()
            choices = selection(records)
            if request.method == "POST":
                params = await forms.read(request)
                try:
                    anchor = UUID(params["id"])
                    scope = params["scope"]
                    key = (scope, anchor)
                    if scope == "episode":
                        item = next((r for r in records if r.id == anchor and r.episode), None)
                        if item:
                            key = ("episode", item.group.id, episode_key(item))
                    ids = choices.get(key, [])
                    if not ids or fingerprint(ids) != params.get("selection"):
                        error = "The selection changed. Review it and try again."
                    else:
                        await self.storage.delete(frozenset(ids))
                        message = f"Deleted {len(ids)} release(s)."
                except (KeyError, ValueError, RuntimeError, OSError):
                    error = "Could not finish deletion. Check active files and storage, then retry."
                records = await self.storage.releases()
                choices = selection(records)
            query = params.get("q", "").strip().casefold()
            status = params.get("status", "")
            groups = defaultdict(list)
            counts = Counter()
            for release in records:
                if release.episode:
                    counts[release.group.id, episode_key(release)] += 1
                episode_title = release.episode.title if release.episode else ""
                if query not in f"{release.group.title} {release.title} {episode_title}".casefold():
                    continue
                if status == "ready" and release.media is None:
                    continue
                if status == "pending" and release.media is not None:
                    continue
                groups[release.group.id].append(release)
            ordered = sorted(groups.values(), key=lambda items: items[0].group.title.casefold())
            for items in ordered:
                items.sort(key=edition_key)
            fragment = request.headers.get("HX-Request") == "true"
            return templates.TemplateResponse(
                request,
                "editions.html.jinja" if fragment else "library.html.jinja",
                context={
                    "title": "Releases",
                    "token": forms.token,
                    "choices": choices,
                    "fingerprint": fingerprint,
                    "episode_key": episode_key,
                    "message": message,
                    "error": error,
                    "groups": ordered,
                    "available": {r.group.id for r in records if r.media},
                    "count": sum(map(len, ordered)),
                    "query": query,
                    "status": status,
                    "space": await usage(refresh=request.method == "POST"),
                    "duplicates": {
                        item.id
                        for items in ordered
                        for item in items
                        if counts[item.group.id, episode_key(item)] > 1
                    },
                },
                headers={"Cache-Control": "no-store", "Vary": "HX-Request"},
            )

        self._act = Act(
            "/library",
            "library",
            "Releases",
            routes=[
                Route("/", index, name="index", methods=["GET", "POST"]),
                Route("/groups/{ident:uuid}.m3u", playlist, name="playlist"),
                Route("/media/{ident:uuid}/{key:uuid}.{ext}", stream, name="stream"),
            ],
        )
        self.hosting.install(self._act)
        if self.show_storage:
            self._storage_act = Act(
                "/storage", "storage", "Storage", routes=[Route("/", storage_page, name="index")]
            )
            self.hosting.install(self._storage_act)

    async def _stop(self):
        if self.show_storage:
            self.hosting.uninstall(self._storage_act)
        self.hosting.uninstall(self._act)
