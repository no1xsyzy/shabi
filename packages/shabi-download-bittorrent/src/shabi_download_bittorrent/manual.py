"""Build an independent, restartable release from a user-submitted source."""

import re
from urllib.parse import unquote
from uuid import NAMESPACE_URL, uuid5

import libtorrent as lt
from pydantic import HttpUrl
from shabi_core import Release, ReleaseGroup


def manual_release(source: str, title: str = "", bgm_url: str = "") -> Release:
    source = source.strip()
    if not source or len(source) > 12000 or len(title) > 1000:
        raise ValueError("Invalid task")
    if source.startswith("magnet:?"):
        params = lt.parse_magnet_uri(source)
        hashes = params.info_hashes
        if not hashes.has_v1() and not hashes.has_v2():
            raise ValueError("Missing info hash")
        identity = str(hashes.v1 if hashes.has_v1() else hashes.v2)
        fallback = params.name or identity
    else:
        url = HttpUrl(source)
        identity = source = str(url)
        fallback = unquote((url.path or "").rsplit("/", 1)[-1]).removesuffix(".torrent")
    ident = uuid5(NAMESPACE_URL, "shabi:manual:" + identity)
    title = title.strip() or fallback or "Untitled transfer"
    hints = {}
    group_id = uuid5(ident, "group")
    if bgm_url.strip():
        match = re.fullmatch(
            r"https?://(?:bgm\.tv|bangumi\.tv|chii\.in)/subject/([1-9][0-9]*)/?(?:[?#].*)?",
            bgm_url.strip(),
        )
        if not match:
            raise ValueError("Invalid subject")
        hints["bgm"] = f"https://bgm.tv/subject/{match[1]}"
        group_id = uuid5(NAMESPACE_URL, hints["bgm"])
    return Release(
        id=ident,
        title=title,
        source=source,
        scrape_hints=hints,
        group=ReleaseGroup(id=group_id, title=title),
    )
