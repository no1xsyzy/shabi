"""Conservative filename hints. Never assign a batch to its first episode."""

import re
import unicodedata

from pydantic import BaseModel, Field, PositiveInt
from shabi_core import Episode

_NUMBER = r"(?P<number>[0-9]{1,3}(?:\.[0-9]{1,2})?)(?:v(?P<revision>[1-9][0-9]?))?"
_END = r"(?=$|[\s\[\]()_]|[.]m(?:kv|p4)$)"
_BATCH = re.compile(
    r"(?:^|[\[(]| -\s*|(?<![a-z0-9])(?=\d{1,3}[-~–—&+至]))"
    r"(?:EP?)?\d{1,3}(?:v\d+)?\s*[-~–—&+至]\s*(?:EP?)?\d{1,3}(?!\d|[pi])",
    re.IGNORECASE,
)
_PATTERNS = [
    rf"(?<![a-z0-9])(?P<season>S\d{{1,2}})?(?P<kind>EP?|SP|(?:NC)?(?:OP|ED))[ ._-]*{_NUMBER}{_END}",
    rf"第\s*{_NUMBER}\s*[话話集回]",
    rf"[\[(]\s*{_NUMBER}\s*(?:END|完|\(NC Ver\.\))?\s*[\])]",
    rf"\s[-–—]\s*{_NUMBER}{_END}",
    rf"(?:^|\s){_NUMBER}(?=\s*(?:$|\[|\(|[.]mkv$|[.]mp4$))",
]
_PATTERNS = [re.compile(pattern, re.IGNORECASE) for pattern in _PATTERNS]


def parse_episode(title: str) -> tuple[Episode | None, str]:
    text = unicodedata.normalize("NFKC", title).replace("【", "[").replace("】", "]")
    if _BATCH.search(text):
        return None, ""
    for pattern in _PATTERNS:
        matches = list(pattern.finditer(text))
        if not matches:
            continue
        if len(matches) > 1:
            return None, ""
        match = matches[0]
        kind = (match.groupdict().get("kind") or "EP").upper().removeprefix("NC")
        prefix = text[: match.start()].strip(" -_")
        if kind == "E":
            kind = "EP"
        if pattern is _PATTERNS[-1] and re.search(
            r"(?:Season|Part|Vol\.?)\s*$", prefix, re.IGNORECASE
        ):
            return None, ""
        series = re.sub(r"^\[[^]]+\]\s*(?=.)", "", prefix).strip(" []")
        if season := match.groupdict().get("season"):
            series = f"{series} {season}".strip()
        return (
            Episode(number=float(match["number"]), kind=kind, revision=int(match["revision"] or 1)),
            series,
        )
    return None, ""


class Chapter(BaseModel):
    id: PositiveInt
    type: int
    sort: float = Field(allow_inf_nan=False)
    ep: float | None = None
    name: str = ""
    name_cn: str = ""
    airdate: str = ""
    desc: str = ""
    duration: str = ""


class Page(BaseModel):
    total: int = Field(ge=0)
    data: list[Chapter]


def resolve(hint: Episode, chapters: list[Chapter]) -> Chapter | None:
    kind = ("EP", "SP", "OP", "ED").index(hint.kind)
    # Some sequels are numbered both across the series (sort) and locally (ep).
    # A conflict is safer left unresolved than mapped to the wrong episode.
    matches = [
        row
        for row in chapters
        if row.type == kind and (row.sort == hint.number or (kind == 0 and row.ep == hint.number))
    ]
    return matches[0] if len(matches) == 1 else None
