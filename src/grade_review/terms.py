"""Normalize term names ("Spring 2026", "S26", "2026FA", "Fall '24") for sorting and labels."""

from __future__ import annotations

import re
from dataclasses import dataclass

_SEASONS = {"spring": (1, "S"), "summer": (2, "U"), "fall": (3, "F")}
_CODES = {"S": "spring", "SP": "spring", "U": "summer", "SU": "summer", "F": "fall", "FA": "fall"}


@dataclass(frozen=True, order=True)
class TermLabel:
    year: int
    order: int      # Spring < Summer < Fall within a year
    season: str     # "spring" | "summer" | "fall"

    @classmethod
    def of(cls, season: str, year: int) -> "TermLabel":
        season = season.lower()
        if year < 100:
            year += 2000
        return cls(year, _SEASONS[season][0], season)

    @property
    def short(self) -> str:
        return f"{_SEASONS[self.season][1]}{self.year % 100:02d}"

    @property
    def long(self) -> str:
        return f"{self.season.title()} {self.year}"

    def __str__(self) -> str:
        return self.short


# Course ID prefix "YYYYNN-" -> term, used only when a course's Blackboard term name doesn't say.
# Matches Blackboard's own assignments: 202620-* courses are in "2026 FALL" and 202730-* in
# "Spring 2027", so 20 = Fall and 30 = Spring of the same year. 10 = Summer is assumed.
DEFAULT_TERM_CODES: dict[str, list] = {"10": ["summer", 0], "20": ["fall", 0], "30": ["spring", 0]}


def decode_term_code(course_id: str, codes: dict[str, list] | None = None) -> TermLabel | None:
    """'202620-G-DFCS-COMPSCI471-800' -> Spring 2026 (with the default code table)."""
    m = re.match(r"^(\d{4})(\d{2})(?:-|$)", course_id or "")
    if not m:
        return None
    entry = (codes or DEFAULT_TERM_CODES).get(m.group(2))
    if not entry:
        return None
    season, offset = entry[0], int(entry[1]) if len(entry) > 1 else 0
    return TermLabel.of(season, int(m.group(1)) + offset)


def parse_term(text: str) -> TermLabel | None:
    """Best-effort parse of a term name; None if it doesn't look like a term."""
    if not text:
        return None
    t = text.strip()
    m = re.search(r"\b(spring|summer|fall)\s*['’]?\s*(\d{4}|\d{2})\b", t, re.I)
    if m:
        return TermLabel.of(m.group(1), int(m.group(2)))
    m = re.search(r"\b(\d{4})\s*(spring|summer|fall)\b", t, re.I)
    if m:
        return TermLabel.of(m.group(2), int(m.group(1)))
    m = re.fullmatch(r"(\d{4})\s*(SP|SU|FA)", t, re.I) or re.fullmatch(r"(\d{2})\s*([SUF])", t, re.I)
    if m:
        return TermLabel.of(_CODES[m.group(2).upper()], int(m.group(1)))
    m = re.fullmatch(r"([SUF])\s*(\d{2})", t, re.I)
    if m:
        return TermLabel.of(_CODES[m.group(1).upper()], int(m.group(2)))
    return None
