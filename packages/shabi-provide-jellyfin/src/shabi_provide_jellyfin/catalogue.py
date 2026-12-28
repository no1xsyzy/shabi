"""Jellyfin's view hierarchy over the release catalogue. No storage paths leave Storage."""

from collections import defaultdict
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from shabi_core import MediaFile, Release, StorageActor

from .posters import cover_url

VIDEO = {"avi", "m4v", "mkv", "mov", "mp4", "mpeg", "mpg", "ts", "webm", "wmv"}
AUDIO = {"aac", "alac", "flac", "m4a", "mp3", "ogg", "opus", "wav", "wma"}
SUBS = {"ass", "ssa", "srt", "vtt"}


def uid(value):
    return uuid5(NAMESPACE_URL, value).hex


def legacy(value):
    # Numeric IDs of the old provider, needed only for importing history and artwork.
    return (uuid5(NAMESPACE_URL, value).int >> 76) or 1


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


class Catalogue:
    def __init__(self, server):
        self.server = server
        self.items = {}
        self.parts: dict[str, MediaFile] = {}
        self.sidecars = {}
        self.owners = {}
        self.source_aliases = {}
        self.children = defaultdict(list)
        self.posters = {}
        self.stills = {}
        self.old_keys = {}
        self.root = self.folder(uid("shabi/root"), "Folder", "Media", None)
        self.shows = self.folder(
            uid("shabi/tv"), "CollectionFolder", "TV Shows", self.root, CollectionType="tvshows"
        )
        self.movies = self.folder(
            uid("shabi/movies"), "CollectionFolder", "Movies", self.root, CollectionType="movies"
        )
        self.music = self.folder(
            uid("shabi/music"), "CollectionFolder", "Music", self.root, CollectionType="music"
        )

    def folder(self, key, kind, name, parent, **extra):
        if key not in self.items:
            item = dict(
                Id=key,
                Name=name,
                SortName=name,
                Type=kind,
                ServerId=self.server,
                IsFolder=True,
                MediaType="Unknown",
                LocationType="FileSystem",
                ImageTags={},
                BackdropImageTags=[],
                ProviderIds={},
                ChildCount=0,
                RecursiveItemCount=0,
                **extra,
            )
            self.items[key] = item
            if parent:
                item["ParentId"] = parent["Id"]
                self.children[parent["Id"]].append(key)
                parent["ChildCount"] += 1
        return self.items[key]

    def poster(self, item, bgm):
        if url := cover_url(bgm):
            item["ImageTags"]["Primary"] = uid(url)
            self.posters[item["Id"]] = url

    def year(self, year):
        return {
            "Id": uid(f"year/{year}"),
            "Name": str(year),
            "Type": "Year",
            "ProductionYear": year,
            "MediaType": "Unknown",
            "ServerId": self.server,
        }

    @classmethod
    def build(cls, releases: list[Release], storage: StorageActor):
        cat = cls(storage.identity("media"))
        seasons = {}
        for r in releases:
            value = r.group.metadata.get("shabi_scrape_bgm", {}).get("season")
            if type(value) is int and value > 0:
                seasons[r.group.id] = value
        for r in sorted(
            releases,
            key=lambda x: (-(x.episode.revision if x.episode else 0), x.title.casefold(), x.id),
        ):
            cat.add(r, storage, seasons.get(r.group.id, 1))
        for children in cat.children.values():
            children.sort(key=lambda key: cat.order(cat.items[key]))
        return cat

    @staticmethod
    def order(item):
        return (
            item.get("ParentIndexNumber", 0),
            item.get("IndexNumber", 0),
            item["SortName"].casefold(),
            item["Id"],
        )

    def descendants(self, key, recursive=True):
        for child in self.children.get(key, ()):
            yield self.items[child]
            if recursive:
                yield from self.descendants(child)

    def source_id(self, value):
        key = (value or "").lower().replace("-", "")
        return self.source_aliases.get(key, key)

    def _episode(self, r, bgm, season, part):
        ep, group = r.episode, r.group
        index = season if ep.kind == "EP" else 0
        show = self.folder(
            uid(f"show/{group.id}"),
            "Series",
            group.title,
            self.shows,
            Overview=str(bgm.get("summary") or ""),
            Status="Continuing",
        )
        self.poster(show, bgm)
        if group.external_ids.get("bgm"):
            show["ProviderIds"]["Bangumi"] = group.external_ids["bgm"]
        season_item = self.folder(
            uid(f"season/{group.id}/{index}"),
            "Season",
            f"Season {index}" if index else "Specials",
            show,
            IndexNumber=index,
            SeriesId=show["Id"],
            SeriesName=group.title,
        )
        self.poster(season_item, bgm)
        label = f"{ep.kind} {ep.number:02g}"
        name = ep.title or label
        if ep.kind != "EP" and ep.title:
            name = label + " · " + name
        if part:
            name += f" · Part {part+1}"
        tag = show["ImageTags"].get("Primary")
        attributes = {
            "SeriesId": show["Id"],
            "SeriesName": group.title,
            "SeasonId": season_item["Id"],
            "SeasonName": season_item["Name"],
            "ParentIndexNumber": index,
            "IndexNumber": int(ep.number),
        }
        if tag:
            attributes.update(
                SeriesPrimaryImageTag=tag,
                ParentPrimaryImageTag=tag,
                ParentPrimaryImageItemId=show["Id"],
            )
        return f"episode/{group.id}/{ep.kind}/{ep.number!r}/{part}", season_item, name, attributes

    def add(self, r, storage, season=1):
        if not r.media:
            return []
        files = [(f, f.name.rpartition(".")[2].lower()) for f in storage.media_files(r.media)]
        videos = sum(ext in VIDEO for _, ext in files)
        video = track = 0
        result = []
        chapter = r.metadata.get("shabi_scrape_bgm", {})
        bgm = r.group.metadata.get("shabi_scrape_bgm", chapter)
        for file, ext in files:
            if ext not in VIDEO | AUDIO:
                continue
            source = f"{r.id}/{file.key}"
            source_id = uid(source)
            identity = source
            name = r.title
            extra = {}
            if ext in VIDEO and r.episode:
                identity, parent, name, extra = self._episode(r, bgm, season, video)
                video += 1
                kind = "Episode"
            elif ext in VIDEO:
                parent, kind = self.movies, "Movie"
                if videos > 1:
                    name += f" · {file.name.rsplit('.',1)[0]}"
            else:
                track += 1
                kind = "Audio"
                artist = self.folder(
                    uid("shabi/unknown-artist"), "MusicArtist", "Unknown Artist", self.music
                )
                parent = self.folder(
                    uid(str(r.id)), "MusicAlbum", r.title, artist, AlbumArtist=artist["Name"]
                )
                self.poster(parent, bgm)
                name = file.name.rsplit(".", 1)[0]
                extra.update(
                    Album=r.title, AlbumId=parent["Id"], Artists=[artist["Name"]], IndexNumber=track
                )
            key = uid(identity)
            result.append(key)
            if key not in self.items:
                item = self.folder(key, kind, name, parent, **extra)
                item.pop("ChildCount")
                item.pop("RecursiveItemCount")
                media = "Audio" if kind == "Audio" else "Video"
                item.update(
                    IsFolder=False,
                    MediaType=media,
                    Container=ext,
                    MediaSources=[],
                    MediaStreams=[],
                    DateCreated=timestamp(file.modified),
                    Overview=str(chapter.get("desc") or bgm.get("summary") or ""),
                    CanDownload=True,
                    PlayAccess="Full",
                    SupportsExternalTransfer=True,
                )
                if media == "Video":
                    item["VideoType"] = "VideoFile"
                date = str(chapter.get("airdate") or bgm.get("date") or "")
                try:
                    item["PremiereDate"] = timestamp(
                        datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
                    )
                    item["ProductionYear"] = int(date[:4])
                except ValueError:
                    pass
                if r.external_ids.get("bgm"):
                    item["ProviderIds"]["Bangumi"] = r.external_ids["bgm"]
                self.old_keys[key] = str(legacy(identity))
                self.poster(item, bgm)
                if kind == "Episode":
                    stamp = legacy(
                        f"still/1//library/parts/{legacy(source)}/{file.modified}/file.{ext}/{file.size}"
                    )
                    path = f"/library/metadata/{legacy(identity)}/thumb/{stamp}"
                    self.stills[key] = (path, file, item["SeriesId"])
                    item["ImageTags"]["Primary"] = uid(path)
                node = parent
                while node:
                    node["RecursiveItemCount"] += 1
                    node = self.items.get(node.get("ParentId"))
            item = self.items[key]
            if source_id in self.owners:
                continue
            # Jellyfin represents the default file with the item's own GUID.
            # Keep previously published file GUIDs usable after an upgrade.
            if not item["MediaSources"] and source_id != key:
                self.source_aliases[source_id] = key
                self.owners[source_id] = key
                source_id = key
            self.parts[source_id] = file
            self.owners[source_id] = key
            base = file.name.rsplit(".", 1)[0].casefold()
            self.sidecars[source_id] = [
                s
                for s, suffix in files
                if suffix in SUBS and s.name.casefold().startswith(base + ".")
            ]
            # A server-relative virtual path works for clients that derive a URL
            # or a file extension from Path. No storage path or token goes on the wire.
            video_source = item["MediaType"] == "Video"
            route = "Videos" if video_source else "Audio"
            stream_path = f"/{route}/{source_id}/stream.{ext}"
            etag = uid(f"{source}/{file.modified}/{file.size}")
            if not item["MediaSources"]:
                item.update(Path=stream_path, Etag=etag)
            item["MediaSources"].append(
                {
                    "Id": source_id,
                    "Name": r.title,
                    "Path": stream_path,
                    "ETag": etag,
                    **({"VideoType": "VideoFile"} if video_source else {}),
                    "Protocol": "File",
                    "Type": "Default",
                    "Container": ext,
                    "Size": file.size,
                    "IsRemote": False,
                    "ReadAtNativeFramerate": False,
                    "IgnoreDts": False,
                    "IgnoreIndex": False,
                    "GenPtsInput": False,
                    "UseMostCompatibleTranscodingProfile": False,
                    "RequiresLooping": False,
                    "SupportsProbing": True,
                    "TranscodingSubProtocol": "http",
                    "HasSegments": False,
                    "SupportsDirectPlay": True,
                    "SupportsDirectStream": True,
                    "SupportsTranscoding": False,
                    "IsInfiniteStream": False,
                    "RequiresOpening": False,
                    "RequiresClosing": False,
                    "MediaStreams": [],
                    "MediaAttachments": [],
                    "Formats": [],
                    "RequiredHttpHeaders": {},
                }
            )
            item["MediaSourceCount"] = len(item["MediaSources"])
        return result
