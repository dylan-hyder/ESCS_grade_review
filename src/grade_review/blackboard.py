"""Read-only Blackboard Learn client.

Authentication is your own browser session (see ``bb_auth``); data is read from
Learn's public REST endpoints using that session's cookies. Nothing here writes
to Blackboard.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Iterator

import requests

API = "/learn/api/public"


class BlackboardError(RuntimeError):
    pass


class SessionExpired(BlackboardError):
    """The saved Blackboard session is missing or no longer valid."""


@dataclass(frozen=True)
class Term:
    id: str
    external_id: str
    name: str

    @classmethod
    def from_api(cls, d: dict) -> "Term":
        return cls(id=d["id"], external_id=d.get("externalId", ""), name=d.get("name", ""))


@dataclass(frozen=True)
class Person:
    username: str
    given_name: str = ""
    family_name: str = ""
    email: str = ""
    role: str = ""
    user_id: str = ""       # Blackboard user primary key, joins to gradebook rows
    available: bool = True  # False for disabled/dropped enrollments

    @property
    def display_name(self) -> str:
        name = f"{self.given_name} {self.family_name}".strip()
        return name or self.username

    @classmethod
    def from_membership(cls, m: dict) -> "Person":
        user = m.get("user") or {}
        name = user.get("name") or {}
        contact = user.get("contact") or {}
        return cls(
            username=user.get("userName", m.get("userId", "")),
            given_name=name.get("given", ""),
            family_name=name.get("family", ""),
            email=contact.get("email", ""),
            role=m.get("courseRoleId", ""),
            user_id=m.get("userId", ""),
            available=(m.get("availability") or {}).get("available", "Yes") != "No",
        )


@dataclass
class Course:
    pk: str            # Blackboard primary key, e.g. "_12345_1"
    course_id: str     # human Course ID, e.g. "ESCS101-26F-01"
    name: str
    term_id: str = ""
    external_id: str = ""
    instructors: list[Person] = field(default_factory=list)
    students: int = 0          # active students (filled in by sync)

    @classmethod
    def from_api(cls, d: dict) -> "Course":
        return cls(
            pk=d["id"],
            course_id=d.get("courseId", ""),
            name=d.get("name", ""),
            term_id=d.get("termId", ""),
            external_id=d.get("externalId", ""),
        )


def match_term(terms: Iterable[Term], query: str) -> Term:
    """Find a term by id, external id or name (case-insensitive, exact first, then substring)."""
    terms = list(terms)
    q = query.strip().lower()
    exact = [t for t in terms if q in (t.id.lower(), t.external_id.lower(), t.name.lower())]
    if len(exact) == 1:
        return exact[0]
    partial = exact or [t for t in terms if q in t.name.lower() or q in t.external_id.lower()]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        raise BlackboardError(f"No Blackboard term matches {query!r}. Run `grade-review terms` to list them.")
    options = "; ".join(f"{t.name} ({t.external_id})" for t in partial[:10])
    raise BlackboardError(f"Term {query!r} is ambiguous: {options}")


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _within(duration: dict, now: datetime) -> bool:
    start, end = _parse_dt(duration.get("start")), _parse_dt(duration.get("end"))
    return (start is None or start <= now) and (end is None or now <= end)


def is_current(course: dict, terms: dict[str, dict], now: datetime) -> bool:
    """Mirror Ultra's Current Courses: term dates win, then the course's own dates.

    Courses with no dates anywhere (continuous) count as current, as in Ultra;
    disabled courses never do.
    """
    availability = course.get("availability") or {}
    if availability.get("available") == "Disabled":
        return False
    term = terms.get(course.get("termId") or "")
    if term:
        term_duration = (term.get("availability") or {}).get("duration") or {}
        if term_duration.get("type") == "DateRange":
            return _within(term_duration, now)
    duration = availability.get("duration") or {}
    if duration.get("type") == "DateRange":
        return _within(duration, now)
    return True


def filter_courses(courses: Iterable[Course], include: str = "", exclude: str = "") -> list[Course]:
    inc = re.compile(include, re.I) if include else None
    exc = re.compile(exclude, re.I) if exclude else None
    out = []
    for c in courses:
        if inc and not inc.search(c.course_id):
            continue
        if exc and exc.search(c.course_id):
            continue
        out.append(c)
    return sorted(out, key=lambda c: c.course_id)


class BlackboardClient:
    def __init__(self, base_url: str, session: requests.Session):
        self.base_url = base_url.rstrip("/")
        self.session = session
        self._terms_raw: list[dict] | None = None

    # ---- transport -------------------------------------------------------
    def _get(self, path: str, params: dict | None = None) -> dict:
        url = path if path.startswith("http") else self.base_url + path
        r = self.session.get(url, params=params, timeout=60, allow_redirects=False)
        if r.status_code in (401, 302, 303):
            raise SessionExpired("Blackboard session is not valid; run `grade-review login`.")
        if not r.ok:
            raise BlackboardError(f"GET {path} -> HTTP {r.status_code}: {r.text[:300]}")
        if "json" not in r.headers.get("Content-Type", ""):
            # A login page served with 200 means the session is gone.
            raise SessionExpired("Blackboard returned a non-JSON page; run `grade-review login`.")
        return r.json()

    def _paged(self, path: str, params: dict | None = None) -> Iterator[dict]:
        data = self._get(path, params)
        yield from data.get("results", [])
        next_page = (data.get("paging") or {}).get("nextPage")
        while next_page:
            data = self._get(next_page)  # nextPage already carries the query string
            yield from data.get("results", [])
            next_page = (data.get("paging") or {}).get("nextPage")

    # ---- identity / terms -----------------------------------------------
    def whoami(self, username: str) -> dict:
        return self._get(f"{API}/v1/users/userName:{username}")

    def is_authenticated(self, username: str) -> bool:
        try:
            self.whoami(username)
            return True
        except BlackboardError:
            return False

    def terms_raw(self) -> list[dict]:
        if self._terms_raw is None:
            self._terms_raw = list(self._paged(f"{API}/v1/terms"))
        return self._terms_raw

    def terms(self) -> list[Term]:
        return [Term.from_api(t) for t in self.terms_raw()]

    # ---- courses ----------------------------------------------------------
    def course(self, pk: str) -> Course:
        return Course.from_api(self._get(f"{API}/v3/courses/{pk}"))

    def _my_courses_raw(self, username: str) -> Iterator[dict]:
        """Raw course objects for every course the user is enrolled in (any role)."""
        for m in self._paged(f"{API}/v1/users/userName:{username}/courses", {"expand": "course"}):
            raw = m.get("course")
            if not raw or "availability" not in raw:
                raw = self._get(f"{API}/v3/courses/{m['courseId']}")
            yield raw

    def current_courses(self, username: str, now: datetime | None = None) -> list[Course]:
        """Same set as Ultra's "Current Courses" filter on the Courses page."""
        now = now or datetime.now(timezone.utc)
        terms = {t["id"]: t for t in self.terms_raw()}
        courses = {raw["id"]: Course.from_api(raw) for raw in self._my_courses_raw(username) if is_current(raw, terms, now)}
        return list(courses.values())

    def courses_for_term(self, term: Term, username: str, discovery: str = "memberships") -> list[Course]:
        """A specific (e.g. past) term, for back-filling; normal runs use current_courses."""
        if discovery == "term":
            return [Course.from_api(c) for c in self._paged(f"{API}/v3/courses", {"termId": term.id})]
        courses = {raw["id"]: Course.from_api(raw) for raw in self._my_courses_raw(username) if raw.get("termId") == term.id}
        return list(courses.values())

    def course_members(self, course_pk: str, roles: Iterable[str] | None = None) -> list[Person]:
        wanted = {r.lower() for r in roles} if roles else None
        people = [
            Person.from_membership(m)
            for m in self._paged(f"{API}/v1/courses/{course_pk}/users", {"expand": "user"})
        ]
        if wanted is None:
            return people
        return [p for p in people if p.role.lower() in wanted]

    def course_url(self, course_pk: str) -> str:
        # The launcher URL works for both Original and Ultra courses.
        return f"{self.base_url}/webapps/blackboard/execute/launcher?type=Course&id={course_pk}&url="

    # ---- gradebook (used by the Phase 2 worker) ----------------------------
    def gradebook_columns(self, course_pk: str) -> list[dict]:
        return list(self._paged(f"{API}/v2/courses/{course_pk}/gradebook/columns"))

    def column_grades(self, course_pk: str, column_id: str) -> list[dict]:
        return list(self._paged(f"{API}/v2/courses/{course_pk}/gradebook/columns/{column_id}/users"))
