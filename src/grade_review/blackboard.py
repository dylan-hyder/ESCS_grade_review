"""Read-only Blackboard Learn client.

Authentication is your own browser session (see ``bb_auth``); data is read from
Learn's public REST endpoints using that session's cookies. Nothing here writes
to Blackboard.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
    middle_name: str = ""
    child_course_pk: str = ""  # merged courses: the section shell the student is enrolled through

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
            middle_name=name.get("middle", "") or "",
            child_course_pk=m.get("childCourseId", "") or "",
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


def _within(duration: dict, now: datetime, grace: timedelta = timedelta(0)) -> bool:
    start, end = _parse_dt(duration.get("start")), _parse_dt(duration.get("end"))
    return (start is None or start <= now) and (end is None or now <= end + grace)


def is_current(course: dict, terms: dict[str, dict], now: datetime, grace_days: int = 0) -> bool:
    """Mirror Ultra's Current Courses: term dates win, then the course's own dates.

    Courses with no dates anywhere (continuous) count as current, as in Ultra;
    disabled courses never do. grace_days keeps a course current for that long after
    its end date, so grade review (which happens after classes end) still finds it.
    """
    grace = timedelta(days=grace_days)
    availability = course.get("availability") or {}
    if availability.get("available") == "Disabled":
        return False
    term = terms.get(course.get("termId") or "")
    if term:
        term_duration = (term.get("availability") or {}).get("duration") or {}
        if term_duration.get("type") == "DateRange":
            return _within(term_duration, now, grace)
    duration = availability.get("duration") or {}
    if duration.get("type") == "DateRange":
        return _within(duration, now, grace)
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
        self._term_course_ids: dict[str, dict[str, str]] = {}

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

    def current_courses(self, username: str, now: datetime | None = None, grace_days: int = 0) -> list[Course]:
        """Ultra's "Current Courses" (plus grace_days after courses end)."""
        now = now or datetime.now(timezone.utc)
        terms = {t["id"]: t for t in self.terms_raw()}
        courses = {raw["id"]: Course.from_api(raw) for raw in self._my_courses_raw(username)
                   if is_current(raw, terms, now, grace_days)}
        return list(courses.values())

    COURSE_FIELDS = "id,courseId,name,termId,externalId,availability"

    def courses_in_term(self, term_id: str, now: datetime | None = None, grace_days: int = 0) -> list[Course]:
        """Every course in a term that is current (not just ones you're enrolled in)."""
        now = now or datetime.now(timezone.utc)
        terms = {t["id"]: t for t in self.terms_raw()}
        rows = self._paged(f"{API}/v3/courses", {"termId": term_id, "fields": self.COURSE_FIELDS})
        return [Course.from_api(raw) for raw in rows if is_current(raw, terms, now, grace_days)]

    def section_course_ids(self, course_pk: str, wanted: Iterable[str] = ()) -> dict[str, str]:
        """{course pk: Course ID} for a merged course's section shells, including sections you
        can't open (Blackboard lists them in the term even when it hides the course itself).

        Searches for shells whose Course ID contains the parent's (fast: a handful of rows);
        only if some wanted sections are still missing does it list the whole term."""
        me = self._get(f"{API}/v3/courses/{course_pk}", {"fields": "termId,courseId"})
        term_id, parent_id = me.get("termId"), me.get("courseId", "")
        wanted = set(wanted)
        found: dict[str, str] = {}
        if parent_id:
            # (Blackboard won't combine courseId and termId searches; the ID already carries the term.)
            params = {"courseId": parent_id, "fields": "id,courseId"}
            found = {c["id"]: c.get("courseId", "") for c in self._paged(f"{API}/v3/courses", params)}
        if term_id and not wanted <= set(found):
            if term_id not in self._term_course_ids:
                self._term_course_ids[term_id] = {
                    c["id"]: c.get("courseId", "")
                    for c in self._paged(f"{API}/v3/courses", {"termId": term_id, "fields": "id,courseId"})}
            found = {**self._term_course_ids[term_id], **found}
        return found

    def courses_for_term(self, term: Term, username: str, discovery: str = "memberships") -> list[Course]:
        """A specific (e.g. past) term, for back-filling; normal runs use current_courses."""
        if discovery == "term":
            return [Course.from_api(c) for c in self._paged(f"{API}/v3/courses", {"termId": term.id})]
        courses = {raw["id"]: Course.from_api(raw) for raw in self._my_courses_raw(username) if raw.get("termId") == term.id}
        return list(courses.values())

    # Only what we use: a fraction of the full user record, which matters for 600-student shells.
    MEMBER_FIELDS = ("userId,courseRoleId,childCourseId,availability.available,"
                     "user.userName,user.name.given,user.name.middle,user.name.family,user.contact.email")

    def course_members(self, course_pk: str, roles: Iterable[str] | None = None) -> list[Person]:
        wanted = {r.lower() for r in roles} if roles else None
        people = [
            Person.from_membership(m)
            for m in self._paged(f"{API}/v1/courses/{course_pk}/users", {"expand": "user", "fields": self.MEMBER_FIELDS})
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

    GRADE_PAGE = 200    # Blackboard's page size for gradebook rows

    def column_grades(self, course_pk: str, column_id: str, expected: int = 0) -> list[dict]:
        """Every student's grade in one column.

        Calculated columns take Blackboard ~3 s per page, so when the class size is known
        the pages are requested in parallel instead of one after another."""
        path = f"{API}/v2/courses/{course_pk}/gradebook/columns/{column_id}/users"
        if expected <= self.GRADE_PAGE:
            return list(self._paged(path))
        offsets = range(0, expected, self.GRADE_PAGE)
        with ThreadPoolExecutor(max_workers=min(8, len(offsets))) as pool:
            pages = list(pool.map(lambda o: self._get(path, {"offset": o, "limit": self.GRADE_PAGE}), offsets))
        rows = [r for page in pages for r in page.get("results", [])]
        next_page = (pages[-1].get("paging") or {}).get("nextPage")
        while next_page:                       # more rows than expected (e.g. dropped students)
            data = self._get(next_page)
            rows += data.get("results", [])
            next_page = (data.get("paging") or {}).get("nextPage")
        return rows
