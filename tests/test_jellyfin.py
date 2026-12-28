import asyncio
import json
import os
import re
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from celeb.theatre import Theatre
from shabi_core import Episode, Release, ReleaseGroup
from shabi_provide_jellyfin import JellyfinProvider
from shabi_provide_jellyfin.catalogue import legacy
from shabi_provide_jellyfin.posters import Posters
from shabi_storage_filesystem import FilesystemStorage
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


class JellyfinTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = FilesystemStorage(root=self.root)
        self.group = ReleaseGroup(
            title="Show",
            metadata={
                "shabi_scrape_bgm": {
                    "season": 2,
                    "images": {"medium": "https://lain.bgm.tv/pic/cover/l/ab/cd/123.jpg"},
                }
            },
        )
        self.client = await self.enterAsyncContext(httpx.AsyncClient(trust_env=False))

    def server(self):
        return JellyfinProvider(storage=self.store, bind_port=0, discovery_port=0)

    async def add(self, num=1, revision=1, ext="mkv", data=b"abcdefghij"):
        item = Release(title=f"Release {num} v{revision}", group=self.group)
        if num:
            item.episode = Episode(number=num, revision=revision, title=f"Part {num}")
        cache = self.store.local_fs_cache(item.id, "test")
        cache.folder.mkdir(parents=True)
        (cache.folder / f"video.{ext}").write_bytes(data)
        (cache.folder / "video.en.srt").write_bytes(b"subtitles")
        (cache.folder / "private.txt").write_bytes(b"secret")
        item.media = cache.reference()
        await self.store.store(item)
        return item

    async def signin(self, p):
        self.base = f"http://127.0.0.1:{p.port}"
        login = await self.client.post(
            self.base + "/Users/AuthenticateByName",
            json={"Username": "Shabi", "Pw": ""},
            headers={
                "Authorization": 'MediaBrowser Client="Jellyfin", Device="TV", DeviceId="tv", Version="8"'
            },
        )
        data = login.raise_for_status().json()
        self.token = data["AccessToken"]
        self.user = data["User"]["Id"]
        self.client.headers["Authorization"] = f'MediaBrowser Token="{self.token}"'
        return data

    async def get(self, path):
        return (await self.client.get(self.base + path)).raise_for_status().json()

    async def test_infuse_direct_flow(self):
        """Exercise discovery, all libraries, browsing, playback and profile updates in order."""
        self.group.metadata["shabi_scrape_bgm"]["date"] = "2025-03-02"
        for num in (1, 2, 0):
            await self.add(num)
        await self.add(0, ext="flac")
        contract = None
        if spec := os.getenv("SHABI_JELLYFIN_OPENAPI"):
            from tests.jellyfin_contract import Contract

            contract = Contract(spec)
            self.client.event_hooks["response"].append(contract.check)

        async with self.server().context() as p:
            self.base = f"http://127.0.0.1:{p.port}"
            self.client.headers["X-Emby-Authorization"] = (
                'MediaBrowser Client="Infuse-Direct", Device="iPad", DeviceId="tablet", Version="8.5.12"'
            )

            async def call(method, path, **kwargs):
                r = await self.client.request(method, self.base + path, **kwargs)
                return r.raise_for_status()

            async def post(path, data=None):
                return await call("POST", path, json=data)

            await call("GET", "/System/Ping")
            await post("/System/Ping")
            await call("GET", "/Branding/Css")
            await call("GET", "/Branding/Css.css")
            self.assertFalse(await self.get("/QuickConnect/Enabled"))
            for path in (
                "System/Info/Public",
                "GetUtcTime",
                "Branding/Configuration",
                "Users/Public",
            ):
                await self.get("/" + path)
            data = (await post("/Users/AuthenticateByName", {"Username": "Shabi", "Pw": ""})).json()
            self.client.headers["X-Emby-Authorization"] += ', Token="' + data["AccessToken"] + '"'
            user = data["User"]["Id"]
            await post("/Sessions/Capabilities?PlayableMediaTypes=Video,Audio")
            await post("/Sessions/Capabilities/Full", {"PlayableMediaTypes": ["Video", "Audio"]})
            for path in (
                "System/Info",
                "System/Endpoint",
                "System/WakeOnLanInfo",
                "Users",
                "Users/Me",
                f"Users/{user}",
                "Devices",
                "Devices/Info?Id=tablet",
                "Devices/Options?Id=tablet",
                "Sessions?DeviceId=tablet",
                "Plugins",
                "FallbackFont/Fonts",
                "Items/Root",
                "Channels",
                "Channels/Features",
                "Channels/Items/Latest",
                "LiveTv/Channels",
                "Trailers",
            ):
                await self.get("/" + path)
            self.assertEqual(
                (await self.get("/Devices/Info?Id=tablet"))["AppName"], "Infuse-Direct"
            )
            views = (await self.get("/UserViews?UserId=" + user))["Items"]
            groups = await self.get("/UserViews/GroupingOptions")
            virtual = await self.get("/library/virtualfolders")
            physical = (await self.get("/Library/MediaFolders"))["Items"]
            self.assertEqual(await self.get("/Library/PhysicalPaths"), [])
            by_type = {i["CollectionType"]: i["Id"] for i in views}
            self.assertEqual(set(by_type), {"movies", "tvshows", "music"})
            self.assertEqual({v["Id"] for v in groups}, {by_type["movies"], by_type["tvshows"]})
            self.assertEqual(by_type, {v["CollectionType"]: v["ItemId"] for v in virtual})
            self.assertEqual(by_type, {v["CollectionType"]: v["Id"] for v in physical})
            for folder in virtual:
                self.assertFalse(folder["Locations"])
                self.assertTrue(folder["LibraryOptions"]["Enabled"])
                self.assertTrue((await self.get("/Items?ParentId=" + folder["ItemId"]))["Items"])
            self.assertNotIn(str(self.root), str(virtual))
            prefs = f"/DisplayPreferences/usersettings?UserId={user}&Client=Infuse"
            guid = "3ce5b65d-e116-d731-65d1-efc4a30ec35c"
            self.assertEqual((await self.get(prefs))["Id"], guid)
            await post(prefs, {"SortOrder": "Descending", "CustomPrefs": {"key": "value"}})
            self.assertEqual(
                (await self.get(prefs.replace("usersettings", guid)))["SortOrder"], "Descending"
            )
            self.assertEqual(
                (await self.get(prefs.replace("Infuse", "Other")))["SortOrder"], "Ascending"
            )
            await post("/Users/Configuration?UserId=" + user, {"SubtitleMode": "Smart"})
            self.assertEqual(
                (await self.get("/Users/Me"))["Configuration"]["SubtitleMode"], "Smart"
            )
            for path in (
                "Items/Counts",
                "Items/Filters",
                "Items/Filters2",
                "Genres",
                "MusicGenres",
                "Persons",
                "Years",
                "Years/2025",
                "Studios",
                "Artists",
                "Artists/AlbumArtists",
                "Artists/Unknown%20Artist",
                "Items/Suggestions",
                "Items/Latest",
                "Shows/NextUp",
                "Shows/Upcoming",
                "Movies/Recommendations",
            ):
                await self.get("/" + path)
            hints = await self.get("/Search/Hints?SearchTerm=Show")
            self.assertTrue(hints["SearchHints"])
            series = (await self.get("/Items?IncludeItemTypes=Series&Recursive=true"))["Items"][0][
                "Id"
            ]
            season = (await self.get(f"/Shows/{series}/Seasons"))["Items"][0]["Id"]
            one, two = (await self.get(f"/Shows/{series}/Episodes?SeasonId={season}"))["Items"]
            key = one["Id"]
            for action in (
                "Ancestors",
                "Images",
                "Similar",
                "Intros",
                "SpecialFeatures",
                "LocalTrailers",
                "ThemeMedia",
                "ThemeVideos",
                "ThemeSongs",
                "CriticReviews",
                "ExternalIdInfos",
            ):
                await self.get(f"/Items/{key}/" + action)
            await self.get(f"/Shows/{series}/Similar")
            await self.get(f"/Videos/{key}/AdditionalParts")
            await self.get(f"/MediaSegments/{key}")
            await self.get(f"/Items/{key}")
            await self.get(f"/Items/{key}/PlaybackInfo?UserId={user}")
            playback = (await post(f"/Items/{key}/PlaybackInfo", {"UserId": user})).json()
            src = playback["MediaSources"][0]
            await call("GET", src["MediaStreams"][0]["DeliveryUrl"])
            probe = await call("GET", "/Playback/BitrateTest?Size=131073")
            self.assertEqual(len(probe.content), 131073)
            event = {
                "ItemId": key,
                "MediaSourceId": src["Id"],
                "PlaySessionId": playback["PlaySessionId"],
            }
            await post(f"/Sessions/Viewing?ItemId={key}")
            await post("/Sessions/Playing", event)
            await post("/Sessions/Playing/Ping?PlaySessionId=" + event["PlaySessionId"])
            for suffix in ("", "." + src["Container"]):
                stream = f"/Videos/{key}/stream{suffix}?Static=true&MediaSourceId=" + src["Id"]
                await call("HEAD", stream)
                self.assertEqual((await call("GET", stream)).content, b"abcdefghij")
            for action in ("Progress", "Stopped"):
                await post("/Sessions/Playing/" + action, dict(event, PositionTicks=123456789))
            self.assertEqual((await self.get("/UserItems/Resume"))["Items"][0]["Id"], key)
            await call("DELETE", "/Videos/ActiveEncodings?DeviceId=tablet")
            for action in ("Download", "File"):
                await call("GET", f"/Items/{key}/{action}")
            audio = (await self.get("/Items?IncludeItemTypes=Audio"))["Items"][0]["Id"]
            for action in ("stream", "stream.flac", "universal"):
                await call("GET", f"/Audio/{audio}/{action}")
            await post(f"/PlayingItems/{key}")
            await post(f"/PlayingItems/{key}/Progress?PositionTicks=555")
            await call("DELETE", f"/PlayingItems/{key}?PositionTicks=999")
            profile = f"/UserItems/{key}/UserData"
            self.assertEqual((await self.get(profile))["PlaybackPositionTicks"], 999)
            await post(profile, {"PlaybackPositionTicks": 101, "IsFavorite": True})
            self.assertEqual((await self.get(profile))["PlaybackPositionTicks"], 101)
            for action in (
                f"/UserItems/{key}/Rating",
                f"/UserFavoriteItems/{key}",
                f"/UserPlayedItems/{key}",
            ):
                await post(action + "?Likes=true")
                await call("DELETE", action)
            await post(f"/UserPlayedItems/{key}")
            self.assertEqual((await self.get("/Shows/NextUp"))["Items"][0]["Id"], two["Id"])
            await post("/Sessions/Logout")
        if contract:
            contract.report()
        self.store = FilesystemStorage(root=self.root)
        async with self.server().context() as p:
            await self.signin(p)
            self.assertEqual((await self.get(prefs))["CustomPrefs"]["key"], "value")
            self.assertEqual(
                (await self.get("/Users/Me"))["Configuration"]["SubtitleMode"], "Smart"
            )

    async def test_virtual_folders_access_and_aliases(self):
        async with self.server().context() as p:
            base = f"http://127.0.0.1:{p.port}"
            path = "/Library/VirtualFolders"
            self.assertEqual((await self.client.get(base + path)).status_code, 401)
            await self.signin(p)
            for prefix in ("", "/emby", "/jellyfin"):
                self.assertEqual(await self.get(prefix + path), await self.get(path))
            for method in ("POST", "DELETE", "PUT"):
                self.assertEqual((await self.client.request(method, base + path)).status_code, 405)
            self.assertEqual((await self.client.get(base + "/Library/Unknown")).status_code, 404)
            self.assertEqual(
                (await self.client.get(base + "/Playback/BitrateTest?size=100000001")).status_code,
                400,
            )

    async def test_infuse_grouping_options(self):
        await self.add()
        async with self.server().context() as p:
            endpoint = "/UserViews/GroupingOptions"
            base = f"http://127.0.0.1:{p.port}"
            self.assertEqual((await self.client.get(base + endpoint)).status_code, 401)
            await self.signin(p)
            views = (await self.get("/UserViews"))["Items"]
            expected = sorted(
                (
                    {"Id": v["Id"], "Name": v["Name"]}
                    for v in views
                    if v["CollectionType"] != "music"
                ),
                key=lambda v: v["Name"],
            )
            self.assertIn("Music", [v["Name"] for v in views])
            self.assertEqual([v["Name"] for v in expected], ["Movies", "TV Shows"])
            for path in (
                endpoint,
                "/userviews/groupingoptions",
                f"{endpoint}?UserId={self.user}",
                f"/Users/{self.user}/GroupingOptions",
            ):
                self.assertEqual(await self.get(path), expected)
            for path in (endpoint + "?UserId=unknown", "/Users/unknown/GroupingOptions"):
                self.assertEqual((await self.client.get(base + path)).status_code, 404)

    async def test_settings_login_websocket_and_revocation(self):
        p = Theatre.load(Path(__file__).resolve().parents[1] / "celeb.toml", local=False).actors[
            "jellyfin"
        ]
        self.assertEqual(p.bind_port, 8096)
        p.storage.root = self.root
        p.lan_interface = None
        p.hosting.bind_port = p.bind_port = p.discovery_port = 0
        async with p.context():
            base = f"http://127.0.0.1:{p.port}"
            settings = f"http://127.0.0.1:{p.hosting._apparent_bind_port}/act/jellyfin/"
            self.assertEqual((await self.client.get(base + "/Items")).status_code, 401)
            self.assertTrue(
                (await self.client.get(base + "/System/Info/Public")).json()[
                    "StartupWizardCompleted"
                ]
            )
            data = await self.signin(p)
            self.assertFalse(data["User"]["Policy"]["IsAdministrator"])
            for field in ("AuthenticationProviderId", "PasswordResetProviderId"):
                self.assertTrue(data["User"]["Policy"][field])
            self.assertEqual(data["SessionInfo"]["SupportedCommands"], [])
            self.assertEqual(data["SessionInfo"]["PlayState"]["RepeatMode"], "RepeatNone")
            self.assertEqual((await self.get("/System/Info"))["WebSocketPortNumber"], p.port)
            self.assertEqual((await self.get("/Users/Me"))["Id"], self.user)
            socket_url = f"ws://127.0.0.1:{p.port}/socket"
            with self.assertRaises(InvalidStatus):
                async with connect(socket_url, proxy=None):
                    self.fail()
            with self.assertLogs("uvicorn.error", level="INFO") as log:
                async with connect(socket_url + "?api_key=" + self.token, proxy=None) as ws:
                    self.assertEqual(json.loads(await ws.recv())["MessageType"], "ForceKeepAlive")
                    await ws.send('{"MessageType":"KeepAlive"}')
                    self.assertEqual(json.loads(await ws.recv())["MessageType"], "KeepAlive")
            self.assertNotIn(self.token, " ".join(log.output))
            first = self.token
            with self.assertLogs("shabi_provide_jellyfin.api", level="INFO") as trace:
                await self.signin(p)
                self.assertEqual(
                    (await self.client.get(base + "/Users/Me?api_key=" + first)).status_code,
                    200,
                )
                self.assertEqual(
                    (
                        await self.client.get(base + "/unsupported?api_key=" + self.token)
                    ).status_code,
                    404,
                )
            recorded = " ".join(trace.output)
            self.assertIn("GET /unsupported 404", recorded)
            self.assertNotIn(first, recorded)
            self.assertNotIn(self.token, recorded)
            page = (await self.client.get(settings)).text
            self.assertIn("Jellyfin", page)
            self.assertIn("Signed-in devices · 1", page)
            self.assertNotIn(data["SessionInfo"]["Id"], page)
            self.assertNotIn(self.token, page)
            form = {"action": "revoke", "device": data["SessionInfo"]["Id"]}
            self.assertEqual((await self.client.post(settings, data=form)).status_code, 403)
            csrf = re.search('name="token" value="([^"]+)"', page)[1]
            await self.client.post(settings, data={**form, "token": csrf})
            self.assertEqual((await self.client.get(base + "/Items")).status_code, 401)
            self.assertEqual(
                (
                    await self.client.get(base + "/Items", headers={"X-Emby-Token": first})
                ).status_code,
                401,
            )
            await self.client.post(
                settings, data={"action": "password", "password": "new secret", "token": csrf}
            )
            url = base + "/users/authenticatebyname"
            self.assertEqual(
                (await self.client.post(url, json={"Username": "Shabi"})).status_code, 401
            )
            accepted = await self.client.post(url, json={"Username": "Shabi", "Pw": "new secret"})
            self.assertEqual(accepted.status_code, 200)
            self.assertNotIn(b"new secret", self.store.read_state("jellyfin.account"))

    async def test_discovery_and_lan_scope(self):
        for bad in ("0.0.0.0/0", "192.168.1.1/8", "8.8.8.8/24", "100.64.1.2/24"):
            with self.assertRaises(ValueError):
                JellyfinProvider(storage=self.store, lan_interface=bad)
        lan = JellyfinProvider(storage=self.store, lan_interface="192.168.1.10/24")
        self.assertTrue(lan.allowed("192.168.1.20"))
        self.assertFalse(lan.allowed("192.168.2.20"))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        p = self.server()
        p.discovery_port = port
        async with p.context():
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.settimeout(3)
                client.sendto(b"Who is JellyfinServer?", ("127.0.0.1", port))
                info = json.loads(await asyncio.to_thread(client.recv, 1024))
                self.assertEqual(info["Address"], f"http://127.0.0.1:{p.port}")

    async def test_infuse_direct_url_is_scoped_to_active_session_and_file(self):
        await self.add(1)
        await self.add(2)
        async with self.server().context() as p:
            await self.signin(p)
            item, other = (await self.get("/Items?IncludeItemTypes=Episode"))["Items"]
            key = item["Id"]
            regular = await self.get(f"/Items/{key}")
            self.assertEqual(regular["MediaSources"][0]["Protocol"], "File")
            login = await self.client.post(
                self.base + "/Users/AuthenticateByName",
                headers={
                    "Authorization": 'MediaBrowser Client="Infuse-Direct", Device="iPad", DeviceId="ipad"'
                },
                json={"Username": "Shabi", "Pw": ""},
            )
            token = login.json()["AccessToken"]
            self.client.headers["Authorization"] = f'MediaBrowser Token="{token}"'
            play = await self.client.post(
                self.base + f"/Items/{key}/PlaybackInfo",
                headers={"Host": "invalid.example"},
                json={"UserId": self.user},
            )
            source = play.json()["MediaSources"][0]
            self.assertEqual(source["Protocol"], "Http")
            url = source["Path"]
            self.assertRegex(url, rf"^{re.escape(self.base)}/[0-9a-f]+\.mkv$")
            self.assertNotIn(token, url)
            details = await self.get(f"/Items/{key}")
            self.assertEqual(details["Path"], url)
            self.assertEqual(details["MediaSources"][0]["Path"], url)
            listed = await self.get(f"/Items?Ids={key}&Fields=Path")
            self.assertEqual(listed["Items"][0]["Path"], url)
            info = await self.get(f"/Items/{key}/PlaybackInfo")
            self.assertEqual(info["MediaSources"][0]["Path"], url)
            async with httpx.AsyncClient(trust_env=False) as player:
                self.assertEqual((await player.head(url)).status_code, 200)
                self.assertEqual(
                    (await player.get(url, headers={"Range": "bytes=1-4"})).content, b"bcde"
                )
                self.assertEqual((await player.get(url)).content, b"abcdefghij")
                self.assertEqual(
                    (await player.get(url.replace(key, other["Id"], 1))).status_code, 401
                )
                self.assertEqual(
                    (await player.get(url + "?MediaSourceId=" + other["Id"])).status_code, 401
                )
                self.assertEqual(
                    (
                        await player.get(self.base + "/Users/Me?api_key=" + url.rsplit("/", 1)[1])
                    ).status_code,
                    401,
                )
                self.assertEqual((await player.get(url[:-3] + "mp4")).status_code, 401)
                with patch("shabi_provide_jellyfin.direct.time", return_value=5_000_000_000):
                    self.assertEqual((await player.get(url)).status_code, 401)
                await self.client.post(self.base + "/Sessions/Logout")
                self.assertEqual((await player.get(url)).status_code, 401)
            self.client.headers["Authorization"] = f'MediaBrowser Token="{self.token}"'
            self.assertEqual(
                (await self.get(f"/Items/{key}"))["MediaSources"][0], regular["MediaSources"][0]
            )

    async def test_cached_playback_url_survives_restart_until_revision_replaced(self):
        release = await self.add(1, ext="mp4", data=b"old version")
        release.title = "[01] ? version"
        cache = self.store.local_fs_cache(release.id, "test")
        (cache.folder / "video.mp4").rename(cache.folder / "[01].mp4")
        await self.store.store(release)
        async with self.server().context() as p:
            self.base = f"http://127.0.0.1:{p.port}"
            auth = 'MediaBrowser Client="Infuse", Device="iPad", DeviceId="cached"'
            login = await self.client.post(
                self.base + "/Users/AuthenticateByName",
                headers={"Authorization": auth},
                json={"Username": "Shabi", "Pw": ""},
            )
            self.client.headers["X-Emby-Token"] = login.json()["AccessToken"]
            (item,) = (await self.get("/Items?IncludeItemTypes=Episode"))["Items"]
            info = await self.get(f"/Items/{item['Id']}/PlaybackInfo")
            url = info["MediaSources"][0]["Path"]
            self.assertRegex(url, rf"^{re.escape(self.base)}/[0-9a-f]+\.mp4$")
            self.assertEqual(item["Path"], url)
            path = url.removeprefix(self.base)
            self.client.headers.clear()
        self.store = FilesystemStorage(root=self.root)
        async with self.server().context() as p:
            cached = f"http://127.0.0.1:{p.port}" + path
            self.assertEqual((await self.client.get(cached)).content, b"old version")
            await self.add(1, 2, ext="mp4", data=b"replaced")
            p._expires = 0
            self.assertEqual((await self.client.get(cached)).status_code, 401)

    async def test_primary_video_source_and_download(self):
        await self.add(1, 1, data=b"earlier")
        await self.add(1, 2, data=b"latest")
        async with self.server().context() as p:
            await self.signin(p)
            (episode,) = (
                await self.get("/Items?IncludeItemTypes=Episode&Fields=Path,MediaSources")
            )["Items"]
            key = episode["Id"]
            item = await self.get(f"/Items/{key}")
            source, alternate = item["MediaSources"]
            with self.subTest("Jellyfin file metadata"):
                self.assertEqual(source["Id"], key)
                self.assertEqual(source["VideoType"], "VideoFile")
                self.assertEqual(item["Path"], episode["Path"])
                self.assertEqual(item["Path"], source["Path"])
                self.assertTrue(source["Path"].startswith("/"))
                self.assertTrue(source["Path"].endswith(".mkv"))
                self.assertTrue(source["ETag"])
                self.assertNotEqual(source["ETag"], alternate["ETag"])
            with self.subTest("playback by item id"):
                play = await self.client.post(
                    self.base + f"/Items/{key}/PlaybackInfo", json={"MediaSourceId": key}
                )
                self.assertEqual(play.status_code, 200)
                self.assertEqual(play.json()["MediaSources"], [source])
            for row, data in [(source, b"latest"), (alternate, b"earlier")]:
                sid = key if row is source else row["Id"]
                with self.subTest("download by version", primary=row is source):
                    path = f"/Items/{sid}/Download"
                    expected_size = str(len(data))
                    self.assertEqual(
                        (await self.client.head(self.base + path)).headers["content-length"],
                        expected_size,
                    )
                    downloaded = await self.client.get(self.base + path)
                    self.assertEqual(downloaded.content, data)
                    self.assertIn("attachment", downloaded.headers.get("content-disposition", ""))
                with self.subTest("static stream", primary=row is source):
                    url = self.base + f"/Videos/{key}/stream.mkv?Static=true&MediaSourceId={sid}"
                    r = await self.client.get(url, headers={"Range": "bytes=1-"})
                    self.assertEqual(r.status_code, 206)
                    self.assertEqual(r.content, data[1:])
                with self.subTest("playback path", primary=row is source):
                    url = self.base + row["Path"]
                    self.assertEqual((await self.client.get(url)).content, data)
                    async with httpx.AsyncClient(trust_env=False) as player:
                        self.assertEqual((await player.get(url)).status_code, 401)
                        for name in ("api_key", "ApiKey"):
                            part = await player.get(
                                url, params={name: self.token}, headers={"Range": "bytes=1-2"}
                            )
                            self.assertEqual(part.status_code, 206)
                            self.assertEqual(part.content, data[1:3])
            old_id = next(
                sid
                for sid, owner in (await p.index()).owners.items()
                if owner == key and sid not in (key, alternate["Id"])
            )
            old = await self.get(f"/Items/{key}/PlaybackInfo?MediaSourceId={old_id}")
            self.assertEqual(old["MediaSources"], [source])

    async def test_direct_play_versions_images_and_subtitles(self):
        for num, rev in [(1, 1), (2, 1), (1, 2)]:
            await self.add(num, rev, data=b"abcdefghij" + bytes([rev]))
        async with self.server().context() as p:
            await self.signin(p)
            views = (await self.get(f"/Users/{self.user}/Views"))["Items"]
            root = next(i for i in views if i["CollectionType"] == "tvshows")
            (show,) = (await self.get("/Items?ParentId=" + root["Id"]))["Items"]
            series = show["Id"]
            (season,) = (await self.get(f"/Shows/{series}/Seasons"))["Items"]
            self.assertEqual(season["IndexNumber"], 2)
            first, second = (await self.get(f"/Shows/{series}/Episodes?SeasonId={season['Id']}"))[
                "Items"
            ]
            self.assertEqual((first["IndexNumber"], second["IndexNumber"]), (1, 2))
            key = first["Id"]
            route = f"/Items/{key}"
            play = await self.client.post(
                self.base + route + "/PlaybackInfo", json={"UserId": self.user}
            )
            a, b = play.raise_for_status().json()["MediaSources"]
            self.assertEqual(a["Name"], "Release 1 v2")
            self.assertNotEqual(a["Id"], b["Id"])
            self.assertNotIn(str(self.root), play.text)
            self.assertEqual(
                (await self.client.get(self.base + a["MediaStreams"][0]["DeliveryUrl"])).content,
                b"subtitles",
            )
            for source, rev in [(a, 2), (b, 1)]:
                url = (
                    self.base
                    + f"/Videos/{key}/stream.mkv?Static=true&MediaSourceId="
                    + source["Id"]
                )
                self.assertEqual((await self.client.head(url)).headers["content-length"], "11")
                with self.assertLogs("shabi_provide_jellyfin.api", level="INFO") as trace:
                    chunk = await self.client.get(url, headers={"Range": "bytes=8-10"})
                self.assertIn("GET /videos/:id/:id 206", " ".join(trace.output))
                self.assertEqual(chunk.status_code, 206)
                self.assertEqual(chunk.content, b"ij" + bytes([rev]))
                self.assertEqual(
                    (await self.client.get(url.replace(key, second["Id"], 1))).status_code, 404
                )
            still = b"\xff\xd8\xffstill"
            with patch(
                "shabi_provide_jellyfin.posters.render", return_value=bytes(8) + still
            ) as render:
                for _ in range(2):
                    self.assertEqual(
                        (await self.client.get(self.base + route + "/Images/Primary")).content,
                        still,
                    )
                render.assert_called_once()
            with (
                patch.object(Posters, "fetch", return_value=b"\xff\xd8\xffposter"),
                patch("shabi_provide_jellyfin.posters.render", return_value=None),
            ):
                self.assertEqual(
                    (
                        await self.client.get(self.base + f"/Items/{second['Id']}/Images/Primary")
                    ).content,
                    b"\xff\xd8\xffposter",
                )

    async def test_migration_and_history_survive_restart_and_revision(self):
        await self.add()
        await self.add(2)
        oldkey = str(legacy(f"episode/{self.group.id}/EP/1.0/0"))
        original = json.dumps({oldkey: {"viewOffset": 123456, "lastViewedAt": 1000000}}).encode()
        self.store.write_state("plex.progress", original)
        async with self.server().context() as p:
            await self.signin(p)
            (resume,) = (await self.get("/UserItems/Resume"))["Items"]
            self.assertEqual(resume["UserData"]["PlaybackPositionTicks"], 1234560000)
            key = resume["Id"]
            self.assertEqual(
                (await self.get(f"/UserItems/{key}/UserData"))["PlaybackPositionTicks"], 1234560000
            )
            for action, pos in [("Progress", 3210000000), ("Stopped", 0)]:
                self.assertEqual(
                    (
                        await self.client.post(
                            self.base + "/Sessions/Playing/" + action,
                            json={"ItemId": key, "PositionTicks": pos},
                        )
                    ).status_code,
                    204,
                )
        self.store = FilesystemStorage(root=self.root)
        await self.add(1, 2)
        async with self.server().context() as p:
            self.base = f"http://127.0.0.1:{p.port}"
            (resume,) = (await self.get("/Items/Resume"))["Items"]
            self.assertEqual(resume["Id"], key)
            self.assertEqual(resume["UserData"]["PlaybackPositionTicks"], 3210000000)
            self.assertEqual(resume["MediaSourceCount"], 2)
            await self.client.post(self.base + "/UserPlayedItems/" + key)
            self.assertEqual((await self.get("/Shows/NextUp"))["Items"][0]["IndexNumber"], 2)
            await self.client.delete(self.base + "/UserPlayedItems/" + key)
            self.assertFalse((await self.get(f"/Items/{key}"))["UserData"]["Played"])
            self.assertEqual(self.store.read_state("plex.progress"), original)
            await self.client.post(self.base + "/Sessions/Logout")
            self.assertEqual((await self.client.get(self.base + "/Items")).status_code, 401)

    async def test_music_movies_paging_and_incomplete(self):
        await self.add(0, 1, "flac")
        film = await self.add(0, 2, "mp4")
        await self.store.store(Release(title="Pending", group=self.group))
        async with self.server().context() as p:
            await self.signin(p)
            await p.provide(film)
            rows = await self.get("/Items?Recursive=true&IncludeItemTypes=Audio,Movie&limit=1")
            self.assertEqual((len(rows["Items"]), rows["TotalRecordCount"]), (1, 2))
            (audio,) = (await self.get("/Items?IncludeItemTypes=Audio"))["Items"]
            self.assertEqual(
                (await self.client.get(self.base + f"/Audio/{audio['Id']}/stream")).content,
                b"abcdefghij",
            )
            self.assertEqual((await self.get("/Items?SearchTerm=Pending"))["TotalRecordCount"], 0)
            self.assertEqual(
                (await self.get("/Items?IncludeItemTypes=Movie"))["Items"][0]["Id"],
                film.metadata[p.cls]["ids"][0],
            )

    def test_mp4_header_skips_payload_before_movie_metadata(self):
        from io import BytesIO

        from shabi_provide_jellyfin.streams import header

        ftyp = b"\x00\x00\x00\x0cftypisom"
        mdat = b"\x00\x00\x00\x01mdat" + (23).to_bytes(8, "big") + b"payload"
        moov = b"\x00\x00\x00\x0cmoovdata"
        self.assertEqual(header(BytesIO(ftyp + mdat + moov), "mov"), ftyp + moov)

    def test_still_avoids_flat_and_duplicate_frames(self):
        from shabi_provide_jellyfin.stills import FRAME, choose

        blank = bytes(FRAME)
        flat = bytes([120]) * FRAME
        striped = (bytes([40]) * 40 + bytes([190]) * 40) * (FRAME // 80)
        self.assertIsNone(choose(blank + flat, []))
        frame, signature = choose(blank + striped, [])
        self.assertEqual(frame, striped)
        self.assertIsNone(choose(striped, [signature]))
