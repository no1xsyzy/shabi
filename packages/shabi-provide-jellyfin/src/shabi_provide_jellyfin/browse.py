"""Library navigation shared by Jellyfin's current and user-scoped routes."""

from time import time

from starlette.exceptions import HTTPException

from .catalogue import timestamp


def number(params, key, default):
    value = params.get(key)
    if value in (None, ""):
        return default
    if not value.isdecimal() or len(value) > 10:
        raise HTTPException(400)
    return int(value)


def split(params, key):
    return set(params.get(key, "").casefold().replace("-", "").split(",")) - {""}


def find(cat, key):
    key = key.lower().replace("-", "")
    item = cat.items.get(cat.owners.get(key, key))
    if not item:
        raise HTTPException(404)
    return item


def next_up(cat, items, history):
    for show in items:
        episodes = [
            ep
            for ep in cat.descendants(show["Id"])
            if ep["Type"] == "Episode" and ep["ParentIndexNumber"]
        ]
        states = [history.state(cat, item) for item in episodes]
        if not any(s.get("LastPlayedDate") or s.get("Played") for s in states):
            continue
        for episode, state in zip(episodes, states):
            if not state.get("Played"):
                yield episode
                break


def select(cat, path, q, history):
    parts = path.split("/")
    parent = q.get("parentid", "").lower().replace("-", "")
    recursive = q.get("recursive", "false").lower() == "true" or not parent
    if path in {"views", "userviews", "library/mediafolders"}:
        return list(cat.descendants(cat.root["Id"], False))
    if len(parts) == 3 and parts[0] == "shows":
        parent = parts[1]
        if season_id := q.get("seasonid"):
            season_item = find(cat, season_id)
            if (
                season_item.get("SeriesId") != find(cat, parent)["Id"]
                or season_item["Type"] != "Season"
            ):
                raise HTTPException(404)
            parent = season_id
        recursive = parts[2] == "episodes"
    if path in {
        "items/suggestions",
        "shows/upcoming",
        "items/resume",
        "items/latest",
        "shows/nextup",
        "artists",
        "artists/albumartists",
        "items/nextup",
    }:
        recursive = True
    if parent in ("", "root", "00000000000000000000000000000000"):
        parent = cat.root["Id"]
    if q.get("seriesid") and path == "shows/nextup":
        pool = [find(cat, q["seriesid"])]
    elif ids := split(q, "ids"):
        pool = [cat.items[k] for k in ids if k in cat.items]
    else:
        pool = list(cat.descendants(find(cat, parent)["Id"], recursive))
    kinds = split(q, "includeitemtypes")
    if parts[0] == "shows" and parts[-1] in {"seasons", "episodes"}:
        kinds = {parts[-1][:-1]}
    elif path in {"shows/nextup", "items/nextup"}:
        pool = list(next_up(cat, (x for x in pool if x["Type"] == "Series"), history))
    elif path.startswith("artists"):
        kinds = {"musicartist"}
    elif path == "shows/upcoming":
        kinds = {"episode"}
        now = timestamp(time())
        pool = [i for i in pool if i.get("PremiereDate", "") > now]
    elif path == "items/suggestions":
        kinds = split(q, "type") or {"movie", "series", "episode", "audio"}
    if path == "items/latest" and not kinds:
        pool = [i for i in pool if not i["IsFolder"]]
    if q.get("season"):
        season = number(q, "season", 0)
        pool = [i for i in pool if i.get("ParentIndexNumber") == season]
    exclude = split(q, "excludeitemtypes")
    media = split(q, "mediatypes") or split(q, "mediatype")
    years = split(q, "years")
    term = q.get("searchterm", "").casefold().strip()
    filters = split(q, "filters")
    if path == "items/resume":
        filters.add("isresumable")
    for key in ("isplayed", "isfavorite", "isresumable", "isfolder"):
        if q.get(key, "").lower() == "true":
            filters.add(key)
    if q.get("isplayed", "").lower() == "false":
        filters.add("isunplayed")
    if q.get("isfolder", "").lower() == "false":
        filters.add("isnotfolder")
    rows = []
    for item in pool:
        if years and str(item.get("ProductionYear")) not in years:
            continue
        kind = item["Type"].casefold()
        if (kinds and kind not in kinds) or kind in exclude:
            continue
        if media and item.get("MediaType", "").casefold() not in media:
            continue
        if term and term not in (item["Name"] + " " + item.get("SeriesName", "")).casefold():
            continue
        if filters:
            data = history.user_data(cat, item)
            if "isresumable" in filters and not data["PlaybackPositionTicks"]:
                continue
            if "isfavorite" in filters and not data["IsFavorite"]:
                continue
            if "isliked" in filters and data.get("Likes") is not True:
                continue
            if "isdisliked" in filters and data.get("Likes") is not False:
                continue
            if (
                "isplayed" in filters
                and not data["Played"]
                or "isunplayed" in filters
                and data["Played"]
            ):
                continue
            if (
                "isfolder" in filters
                and not item["IsFolder"]
                or "isnotfolder" in filters
                and item["IsFolder"]
            ):
                continue
        rows.append(item)
    sort = q.get("sortby", "").casefold().split(",")[0]
    reverse = q.get("sortorder", "").casefold().startswith("desc")
    if path == "items/resume" or sort == "dateplayed":
        rows.sort(
            key=lambda i: history.state(cat, i).get("LastPlayedDate", ""),
            reverse=path == "items/resume" or reverse,
        )
    elif path == "items/latest" or sort == "datecreated":
        rows.sort(key=lambda i: i.get("DateCreated", ""), reverse=path == "items/latest" or reverse)
    elif sort in ("sortname", "name"):
        rows.sort(
            key=lambda i: (
                cat.order(i)
                if i["Type"] in {"Episode", "Season", "Audio"}
                else (0, 0, i["SortName"].casefold(), i["Id"])
            ),
            reverse=reverse,
        )
    elif sort == "premieredate":
        rows.sort(key=lambda i: i.get("PremiereDate", ""), reverse=reverse)
    if start_id := q.get("startitemid"):
        start = find(cat, start_id)["Id"]
        rows = rows[next((idx for idx, i in enumerate(rows) if i["Id"] == start), len(rows)) :]
    return rows


def page(rows, q):
    start = number(q, "startindex", 0)
    limit = number(q, "limit", len(rows))
    return {
        "Items": rows[start : start + limit],
        "TotalRecordCount": len(rows),
        "StartIndex": start,
    }
