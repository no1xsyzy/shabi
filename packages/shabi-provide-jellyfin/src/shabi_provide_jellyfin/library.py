"""Library discovery and client-facing projections of the same catalogue."""

from .browse import page


def views(cat):
    return list(cat.descendants(cat.root["Id"], recursive=False))


def virtual_folder(view):
    # The server has no client-mountable paths. Never expose storage locations.
    return {
        "Name": view["Name"],
        "ItemId": view["Id"],
        "CollectionType": view["CollectionType"],
        "Locations": [],
        "RefreshStatus": "Idle",
        "LibraryOptions": {
            "Enabled": True,
            "PathInfos": [],
            "EnablePhotos": False,
            "EnableRealtimeMonitor": False,
            "EnableLUFSScan": False,
            "EnableChapterImageExtraction": False,
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableTrickplayImageExtraction": False,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "SaveLocalMetadata": False,
            "EnableInternetProviders": False,
            "EnableAutomaticSeriesGrouping": False,
            "EnableEmbeddedTitles": False,
            "EnableEmbeddedExtrasTitles": False,
            "EnableEmbeddedEpisodeInfos": False,
            "AutomaticRefreshIntervalDays": 0,
            "SeasonZeroDisplayName": "Specials",
            "DisabledLocalMetadataReaders": [],
            "DisabledSubtitleFetchers": [],
            "SubtitleFetcherOrder": [],
            "DisabledMediaSegmentProviders": [],
            "MediaSegmentProvideOrder": [],
            "SkipSubtitlesIfEmbeddedSubtitlesPresent": False,
            "SkipSubtitlesIfAudioTrackMatches": False,
            "RequirePerfectSubtitleMatch": True,
            "SaveSubtitlesWithMedia": False,
            "SaveLyricsWithMedia": False,
            "SaveTrickplayWithMedia": False,
            "DisabledLyricFetchers": [],
            "LyricFetcherOrder": [],
            "PreferNonstandardArtistsTag": False,
            "UseCustomTagDelimiters": False,
            "CustomTagDelimiters": [],
            "DelimiterWhitelist": [],
            "AutomaticallyAddToCollection": False,
            "AllowEmbeddedSubtitles": "AllowAll",
            "TypeOptions": [],
        },
    }


def theme_media(key, action):
    empty = dict(page([], {}), OwnerId=key)
    if action != "thememedia":
        return empty
    return {name + "Result": empty for name in ("ThemeVideos", "ThemeSongs", "SoundtrackSongs")}


def search_hint(item):
    hint = {
        k: item[k]
        for k in (
            "Id",
            "Name",
            "Type",
            "MediaType",
            "IsFolder",
            "IndexNumber",
            "ProductionYear",
            "ParentIndexNumber",
            "RunTimeTicks",
            "Album",
            "AlbumId",
            "AlbumArtist",
        )
        if k in item
    }
    hint.update(ItemId=item["Id"], Artists=item.get("Artists", []))
    if "SeriesName" in item:
        hint["Series"] = item["SeriesName"]
    if tag := item["ImageTags"].get("Primary"):
        hint["PrimaryImageTag"] = tag
    return hint


def device_info(session):
    return {
        "Id": session["DeviceId"],
        "Name": session["DeviceName"],
        "LastUserId": session["UserId"],
        "LastUserName": session["UserName"],
        "AppName": session["Client"],
        "AppVersion": session["ApplicationVersion"],
        "DateLastActivity": session["LastActivityDate"],
        "Capabilities": session["Capabilities"],
    }
