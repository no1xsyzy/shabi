"""Local title and publication filters shared by search previews and polling."""

import re
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

_EAST = timezone(timedelta(hours=8))
_ALIASES = {
    "UNKNOWN": 0,
    "简体": 1,
    "简": 1,
    "CHS": 1,
    "GB": 1,
    "繁体": 2,
    "繁": 2,
    "CHT": 2,
    "BIG5": 2,
    "简繁": 3,
    "繁简": 3,
    "GB_BIG5": 3,
    "CHS_CHT": 3,
    "日语": 4,
    "日": 4,
    "JP": 4,
    "简日": 5,
    "CHS_JP": 5,
    "GB_JP": 5,
    "繁日": 6,
    "CHT_JP": 6,
    "简繁日": 7,
    "GB_BIG5_JP": 7,
    "英语": 8,
    "英": 8,
    "ENG": 8,
    "泰语": 16,
    "泰": 16,
    "TH": 16,
    "简繁泰": 19,
    "CHS_CHT_TH": 19,
    "简繁英泰": 31,
    "CHS_CHT_ENG_TH": 31,
}
_TRADITIONAL = str.maketrans("簡體語&/", "简体语__")


def publication(value: str) -> int | None:
    if not value:
        return None
    try:
        if value.startswith(("今天", "昨天")):
            day = datetime.now(_EAST).date() - timedelta(days=int(value.startswith("昨天")))
            value = f"{day} {value[2:].strip()}"
        try:
            when = datetime.fromisoformat(value.replace("/", "-"))
        except ValueError:
            when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=_EAST)
        return int(when.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def boundary(value: str, end: bool) -> date:
    if not value:
        return date.max if end else date.min
    if match := re.fullmatch(r"(\d{2}|\d{4})[Qq]([1-4])", value):
        year, quarter = map(int, match.groups())
        if year < 100:
            year += 2000
        if end:
            return date(year + quarter // 4, quarter % 4 * 3 + 1, 1) - timedelta(days=1)
        return date(year, quarter * 3 - 2, 1)
    if re.fullmatch(r"\d{4}", value):
        return date(int(value), 12, 31) if end else date(int(value), 1, 1)
    return date.fromisoformat(value)


def subtitle(title: str) -> int:
    words = re.findall(r"[\[【]([^\]】]+)[]】]", title) or title.split()
    for word in words:
        word = word.upper().translate(_TRADITIONAL)
        for n in range(min(18, len(word)), 0, -1):
            if word[:n] in _ALIASES:
                return _ALIASES[word[:n]]
    return 0


class Filters:
    def __init__(self, expression: str):
        self.after, self.before = date.min, date.max
        self.lang = None
        self.contains = False
        self.terms = []
        for word in expression.split():
            if word.startswith("date:"):
                spec = word[5:]
                if ".." in spec:
                    a, b = spec.split("..", 1)
                elif spec.startswith(">"):
                    a, b = spec[1:], ""
                elif spec.startswith("<"):
                    a, b = "", spec[1:]
                else:
                    a = b = spec
                self.after, self.before = boundary(a, False), boundary(b, True)
                if not (a or b) or self.before < self.after:
                    raise ValueError("Invalid date range")
            elif word.startswith("lang:"):
                language = word[5:]
                self.contains = language.startswith("has:")
                language = language.removeprefix("has:").removeprefix("equal:")
                self.lang = _ALIASES.get(language.upper().translate(_TRADITIONAL))
                if self.lang is None:
                    raise ValueError("Unknown subtitle language")
            else:
                self.terms.append(word)

    def accepts(self, title: str, published: int | None):
        if (self.after != date.min or self.before != date.max) and (
            published is None
            or not self.after <= datetime.fromtimestamp(published, _EAST).date() <= self.before
        ):
            return False
        if self.lang is not None:
            value = subtitle(title)
            if (value & self.lang if self.contains else value) != self.lang:
                return False
        return True
