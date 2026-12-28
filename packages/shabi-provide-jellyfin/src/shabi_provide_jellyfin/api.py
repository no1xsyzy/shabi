"""Jellyfin HTTP compatibility for a local direct-play library."""

import asyncio
import json
import logging
import re
import secrets
from collections import Counter
from time import monotonic, time

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from .browse import find, number, page, select, split
from .catalogue import timestamp
from .direct import DIRECT_FILE, DirectLinks
from .library import device_info, search_hint, theme_media, views, virtual_folder

VERSION = "10.10.7"
log = logging.getLogger(__name__)


def route_label(path):
    # Never log raw URLs, query parameters, credentials or media filenames.
    if DIRECT_FILE.fullmatch(path):
        return "/:media"
    return "/" + "/".join(
        part if re.fullmatch(r"[a-z]{1,28}", part) else ":id"
        for part in normalized(path).split("/")[:9]
        if part
    )


def response(data=None):
    if data is None:
        return Response(status_code=204)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def bitrate_test(q):
    size = number(q, "size", 102400)
    if not 1 <= size <= 100_000_000:
        raise HTTPException(400)

    async def chunks():
        block = bytes(65536)
        for offset in range(0, size, len(block)):
            yield block[: size - offset]

    return StreamingResponse(
        chunks(),
        media_type="application/octet-stream",
        headers={"Content-Length": str(size), "Cache-Control": "no-store"},
    )


async def payload(request):
    if request.method not in {"POST", "PUT"}:
        return {}
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 2 << 20:
            raise HTTPException(413)
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise HTTPException(400) from e
    if not isinstance(body, dict):
        raise HTTPException(400)
    return {k.lower(): v for k, v in body.items()}


def normalized(raw):
    path = raw.lower().strip("/")
    return re.sub(r"^(?:emby|jellyfin)/", "", path)


def entry(cat, item, history, detail=False):
    data = dict(item, UserData=history.user_data(cat, item))
    if not detail:
        data.pop("MediaStreams", None)
        data.pop("MediaSources", None)
    if item["Id"] in cat.stills:
        data["ImageTags"] = dict(item["ImageTags"], Thumb=item["ImageTags"]["Primary"])
    return data


class RequestLog:
    """Record the final status, including ranges resolved by FileResponse."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = monotonic()
        route = route_label(scope["path"])
        peer = "local" if scope.get("client") and scope["client"][0] == "127.0.0.1" else "LAN"

        async def logged(message):
            if message["type"] == "http.response.start":
                status = message["status"]
                log.log(
                    logging.WARNING if status >= 400 else logging.INFO,
                    "%s %s %s %d (%d ms)",
                    peer,
                    scope["method"],
                    route,
                    status,
                    round(1000 * (monotonic() - started)),
                )
            await send(message)

        return await self.app(scope, receive, logged)


class Api:
    def __init__(self, actor):
        self.actor = actor
        self.accounts = actor._accounts
        self.history = actor._history
        self.streams = actor._streams
        self.direct = DirectLinks(self.accounts)

    def system(self, host):
        return {
            "Id": self.accounts.server,
            "ServerName": self.actor.friendly_name,
            "Version": VERSION,
            "ProductName": "Jellyfin Server",
            "OperatingSystem": "Windows",
            "StartupWizardCompleted": True,
            "LocalAddress": f"http://{host}:{self.actor.port}",
        }

    async def request(self, request: Request):
        if not self.actor.in_scope(request):
            raise HTTPException(403)
        path = normalized(request.url.path)
        q = {k.lower(): v for k, v in request.query_params.items()}
        method = request.method
        read = method in {"GET", "HEAD"}
        local = request.scope["server"][0]
        origin = f"http://{local}:{self.actor.port}"
        if path in {"system/ping", "ping"} and (read or method == "POST"):
            return Response("Jellyfin Server", media_type="text/plain")
        if read and path == "health":
            return Response("Healthy", media_type="text/plain")
        if read and path in {"", "system/info/public"}:
            return response(self.system(local))
        if read and path == "branding/configuration":
            return response({"SplashscreenEnabled": False, "CustomCss": "", "LoginDisclaimer": ""})
        if read and path in {"branding/css", "branding/css.css"}:
            return Response("", media_type="text/css")
        if read and path == "quickconnect/enabled":
            return response(False)
        if read and path == "getutctime":
            return response(
                {
                    "RequestReceptionTime": timestamp(time()),
                    "ResponseTransmissionTime": timestamp(time()),
                }
            )
        if read and path == "users/public":
            return response([self.accounts.user()])
        if path == "users/authenticatebyname" and method == "POST":
            return response(await self.accounts.login(request, await payload(request)))
        if match := DIRECT_FILE.fullmatch(request.scope["path"]):
            if not read or request.scope["query_string"]:
                raise HTTPException(401)
            cat = await self.actor.index()
            item = cat.items.get(cat.owners.get(match[1]))
            source = (
                next((s for s in item["MediaSources"] if s["Id"] == match[1]), None)
                if item
                else None
            )
            if not source:
                raise HTTPException(401)
            self.direct.authorize(match, source)
            result = await self.streams.serve(cat, item, source["Id"])
            result.headers["Cache-Control"] = "private, no-store"
            return result
        session = self.accounts.require(request)
        user = self.accounts.user()
        if q.get("userid") and q["userid"].replace("-", "").lower() != self.accounts.user_id:
            raise HTTPException(404)
        if read and path == "system/info":
            return response(
                {
                    **self.system(local),
                    "HasPendingRestart": False,
                    "IsShuttingDown": False,
                    "SupportsLibraryMonitor": False,
                    "WebSocketPortNumber": self.actor.port,
                    "CanSelfRestart": False,
                    "CanLaunchWebBrowser": False,
                    "HasUpdateAvailable": False,
                    "CompletedInstallations": [],
                }
            )
        if read and path == "system/endpoint":
            return response({"IsLocal": True, "IsInNetwork": True})
        if read and path == "users":
            return response([user])
        if read and path in ("users/me", f"users/{user['Id']}"):
            return response(user)
        if path == "sessions/logout" and method == "POST":
            await self.accounts.revoke(session["Id"])
            return response()
        if read and path in {"sessions", "devices", "devices/info", "devices/options"}:
            current = self.accounts.session_info(session)
            if path == "sessions":
                return response(
                    [current]
                    if q.get("deviceid", session["DeviceId"]) == session["DeviceId"]
                    else []
                )
            if path == "devices":
                return response(page([device_info(current)], q))
            if q.get("id", session["DeviceId"]) != session["DeviceId"]:
                raise HTTPException(404)
            if path == "devices/options":
                return response({"Id": 0, "DeviceId": session["DeviceId"]})
            return response(device_info(current))
        if read and path == "playback/bitratetest":
            return bitrate_test(q)
        if read and path in {
            "plugins",
            "system/wakeonlaninfo",
            "fallbackfont/fonts",
            "channels/features",
            "movies/recommendations",
            "library/physicalpaths",
        }:
            return response([])
        if method == "DELETE" and path == "videos/activeencodings":
            # Direct play never starts an encoder.
            return response()
        if (
            path
            in {
                "sessions/capabilities",
                "sessions/capabilities/full",
                "sessions/viewing",
                "sessions/playing/ping",
                "playingitems/ping",
                "livestreams/close",
            }
            and method == "POST"
        ):
            return response()
        if re.fullmatch(r"displaypreferences/[^/]+", path) and (read or method == "POST"):
            key = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            body = None if read else await payload(request)
            return response(await self.accounts.preferences_for(key, q.get("client", ""), body))
        if method == "POST" and path == "users/configuration":
            return response(await self.accounts.preferences_for(None, None, await payload(request)))
        if path.startswith("users/"):
            _, _, tail = path.partition("/")
            ident, _, path = tail.partition("/")
            if ident.replace("-", "") not in ("me", self.accounts.user_id):
                raise HTTPException(404)
            if not path and read:
                return response(user)
            if path == "groupingoptions":
                path = "userviews/groupingoptions"
        if path.startswith("useritems/"):
            path = path.removeprefix("user")
        if not read and not (
            method == "POST"
            and re.fullmatch(
                r"sessions/playing(?:/progress|/stopped)?|items/[^/]+/(?:playbackinfo|userdata)|playingitems/[^/]+/progress",
                path,
            )
            or method in {"POST", "DELETE"}
            and re.fullmatch(
                r"(?:user)?(?:played|favorite)items/[^/]+|playingitems/[^/]+|items/[^/]+/rating",
                path,
            )
        ):
            raise HTTPException(405)
        cat = await self.actor.index()
        if path == "library/virtualfolders":
            return response([virtual_folder(v) for v in views(cat)])
        if path == "userviews/groupingoptions":
            # Unlike UserViews, Jellyfin returns an unpaged array of SpecialViewOptionDto.
            return response(
                [
                    {"Name": view["Name"], "Id": view["Id"]}
                    for view in sorted(views(cat), key=lambda v: v["Name"].casefold())
                    if view["Type"] == "CollectionFolder"
                    and view.get("CollectionType") in {"movies", "tvshows", None}
                ]
            )
        if path == "items/root":
            return response(entry(cat, cat.root, self.history))
        if path in {"items/counts", "itemcounts"}:
            counts = Counter(item["Type"] for item in cat.items.values())
            return response(
                {
                    kind + "Count": counts[kind]
                    for kind in [
                        "Movie",
                        "Series",
                        "Episode",
                        "Artist",
                        "Program",
                        "Trailer",
                        "Song",
                        "Album",
                        "MusicVideo",
                        "BoxSet",
                        "Book",
                        "Item",
                    ]
                }
                | {
                    "ItemCount": len(cat.items),
                    "ArtistCount": counts["MusicArtist"],
                    "SongCount": counts["Audio"],
                    "AlbumCount": counts["MusicAlbum"],
                }
            )
        if path in {
            "genres",
            "musicgenres",
            "studios",
            "persons",
            "playlists",
            "collections",
            "livetv/channels",
            "channels",
            "channels/items/latest",
            "trailers",
        }:
            return response(page([], q))
        if path == "items/filters2":
            return response({"Genres": [], "Tags": []})
        if path in {"items/filters", "years"}:
            candidates = select(cat, "items", dict(q, recursive="true"), self.history)
            years = sorted({i["ProductionYear"] for i in candidates if "ProductionYear" in i})
            if path == "years":
                return response(page([cat.year(y) for y in years], q))
            return response(
                {
                    "Genres": [],
                    "Tags": [],
                    "Years": years,
                    "OfficialRatings": [],
                }
            )
        if match := re.fullmatch(r"years/(\d{4})", path):
            year = int(match[1])
            if any(i.get("ProductionYear") == year for i in cat.items.values()):
                return response(cat.year(year))
            raise HTTPException(404)
        if (match := re.fullmatch(r"artists/([^/]+)", path)) and match[1] != "albumartists":
            for artist in cat.descendants(cat.music["Id"], False):
                if artist["Name"].casefold() == match[1].casefold():
                    return response(entry(cat, artist, self.history))
            raise HTTPException(404)
        if path in {
            "views",
            "userviews",
            "library/mediafolders",
            "items",
            "items/resume",
            "items/latest",
            "items/suggestions",
            "shows/nextup",
            "shows/upcoming",
            "items/nextup",
            "artists",
            "artists/albumartists",
            "search/hints",
        } or re.fullmatch(r"shows/[^/]+/(seasons|episodes)", path):
            rows = select(cat, path, q, self.history)
            result = page(rows, q)
            selected = result["Items"]
            if path == "search/hints":
                return response(
                    {
                        "SearchHints": [search_hint(i) for i in selected],
                        "TotalRecordCount": len(rows),
                    }
                )
            fields = split(q, "fields")
            detail = bool(fields & {"mediasources", "mediastreams", "chapters"})
            if detail:
                await asyncio.gather(*(self.streams.describe(cat, item) for item in selected))
            result["Items"] = [
                self.direct.project(
                    entry(cat, i, self.history, detail),
                    session,
                    origin,
                    primary=i["MediaSources"][0] if i.get("MediaSources") else None,
                )
                for i in selected
            ]
            return response(result["Items"] if path == "items/latest" else result)
        if match := re.fullmatch(r"playingitems/([^/]+)(/progress)?", path):
            item = find(cat, match[1])
            if item["IsFolder"] or read:
                raise HTTPException(405)
            action = "stopped" if method == "DELETE" else "progress" if match[2] else "playing"
            if action == "stopped":
                await self.streams.describe(cat, item)
            raw = q.get("positionticks", "0")
            if not raw.isdecimal() or len(raw) > 19:
                raise HTTPException(400)
            await self.history.change(cat, item, action, dict(q, positionticks=int(raw)))
            return response()
        if (
            path in {"sessions/playing", "sessions/playing/progress", "sessions/playing/stopped"}
            and method == "POST"
        ):
            body = await payload(request)
            item = find(cat, str(body.get("itemid", "")).lower())
            if item["IsFolder"]:
                raise HTTPException(400)
            if path.endswith("stopped"):
                await self.streams.describe(cat, item)
            await self.history.change(cat, item, path.split("/")[-1], body)
            return response()
        if match := re.fullmatch(r"(?:user)?(played|favorite)items/([^/]+)", path):
            if method not in {"POST", "DELETE"}:
                raise HTTPException(405)
            action = ("un" if method == "DELETE" else "") + match[1]
            return response(await self.history.change(cat, find(cat, match[2]), action))
        if match := re.fullmatch(
            r"(videos|audio)/([^/]+)/(?:stream|original|universal)(?:\.[a-z0-9]+)?", path
        ):
            item = find(cat, match[2])
            sid = q.get("mediasourceid") or match[2]
            return await self.streams.serve(cat, item, sid)
        if match := re.fullmatch(
            r"videos/([^/]+)/([^/]+)/subtitles/(\d{1,6})/(?:\d+/)?stream(?:\.[a-z0-9]+)?", path
        ):
            return await self.streams.serve(cat, find(cat, match[1]), match[2], int(match[3]))
        if match := re.fullmatch(
            r"(?:videos/([^/]+)/additionalparts|mediasegments/([^/]+)|(?:movies|shows|albums|artists|trailers)/([^/]+)/similar)",
            path,
        ):
            find(cat, match[1] or match[2] or match[3])
            return response(page([], q))
        if match := re.fullmatch(r"items/([^/]+)(?:/(.*))?", path):
            item = cat.root if match[1].replace("-", "") == "0" * 32 else find(cat, match[1])
            key = item["Id"]
            action = match[2] or ""
            if not action:
                await self.streams.describe(cat, item)
                return response(
                    self.direct.project(entry(cat, item, self.history, True), session, origin)
                )
            if action == "userdata":
                if method == "POST":
                    return response(
                        await self.history.change(cat, item, "update", await payload(request))
                    )
                return response(self.history.user_data(cat, item))
            if action == "rating" and not read:
                likes = q.get("likes", "").lower() if method == "POST" else ""
                if likes not in {"true", "false", ""}:
                    raise HTTPException(400)
                return response(await self.history.change(cat, item, "rating", {"likes": likes}))
            if action == "playbackinfo":
                if item["IsFolder"]:
                    raise HTTPException(404)
                body = await payload(request)
                sid = cat.source_id(str(body.get("mediasourceid") or q.get("mediasourceid") or ""))
                if not sid and cat.source_id(match[1]) != key:
                    sid = cat.source_id(match[1])
                await self.streams.describe(cat, item)
                sources = [v for v in item["MediaSources"] if not sid or sid == v["Id"]]
                if not sources:
                    raise HTTPException(404)
                data = {"MediaSources": sources, "PlaySessionId": secrets.token_hex(16)}
                return response(self.direct.project(data, session, origin))
            if action in {"download", "file"}:
                return await self.streams.serve(
                    cat, item, q.get("mediasourceid") or match[1], download=action == "download"
                )
            if action == "images":
                return response(
                    [
                        {"ImageType": k, "ImageIndex": 0, "ImageTag": v, "Size": 0}
                        for k, v in item["ImageTags"].items()
                    ]
                )
            if re.fullmatch(r"images/(?:primary|thumb)(?:/0)?", action):
                return await self.actor._posters.serve(key, cat)
            if action == "ancestors":
                parents = []
                while item.get("ParentId"):
                    item = find(cat, item["ParentId"])
                    parents.append(entry(cat, item, self.history))
                return response(parents)
            if action in {"similar", "intros", "criticreviews"}:
                return response(page([], q))
            if action in {"thememedia", "themevideos", "themesongs"}:
                return response(theme_media(key, action))
            if action in {"specialfeatures", "localtrailers", "externalidinfos"}:
                return response([])
        raise HTTPException(404)
