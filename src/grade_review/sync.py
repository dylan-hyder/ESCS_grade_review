"""Blackboard courses -> one record per course (all its sections), with instructors and course directors."""

from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .blackboard import BlackboardClient, BlackboardError, Course, Person, Term, filter_courses
from .config import Config
from .gradebook import active_students
from .terms import decode_term_code, parse_term


def course_key(
    course_id: str,
    group_pattern: str = "",
    aliases: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
    separate: Iterable[str] | None = None,
) -> str:
    """Group key for a Blackboard Course ID; sections sharing a key become one review row.

    With the DFCS pattern, "202620-G-DFCS-COMPSCI471-800" -> "COMPSCI471", and with
    aliases {"COMPSCI": "CS"} -> "CS471" (how CARs name the course).

    overrides win over everything: {"COMPSCI110-KBRAUN": "CS110H"} sends any shell whose
    ID contains that text (any term) to its own "CS110H" row.

    separate lists course keys that are not merged: with ["CS499"],
    "202620-G-DFCS-COMPSCI499-103" -> "CS499-103", one row per section.
    """
    for fragment, key in (overrides or {}).items():
        if fragment.upper() in course_id.upper():
            return key
    key = course_id
    section = ""
    if group_pattern:
        m = re.search(group_pattern, course_id, re.I)
        if m:
            key = (m.group(1) if m.groups() else m.group(0)).strip()
            section = course_id[m.end():].strip(" -_")
    if aliases:
        upper = {k.upper(): v for k, v in aliases.items()}
        m = re.fullmatch(r"([A-Za-z]+)(\s*\d.*)", key)
        if m and m.group(1).upper() in upper:
            key = upper[m.group(1).upper()] + m.group(2)
    if section and normalize_key(key) in {normalize_key(k) for k in (separate or ())}:
        key = f"{key}-{section}"
    return key


def resolve_term(course: Course, terms_by_id: dict[str, Term], term_codes: dict | None = None) -> Term:
    """The review term for a course: Blackboard term name first, then the Course ID prefix."""
    bb_term = terms_by_id.get(course.term_id)
    label = None
    if bb_term:
        label = parse_term(bb_term.name) or parse_term(bb_term.external_id)
    label = label or decode_term_code(course.course_id, term_codes)
    if label:
        return Term(id=label.short, external_id=bb_term.external_id if bb_term else label.short, name=label.long)
    return bb_term or Term(id="unknown", external_id="", name="Unknown term")


def normalize_key(key: str) -> str:
    return re.sub(r"[\s\-_]", "", key).upper()


@dataclass
class CourseRecord:
    term: Term
    key: str
    courses: list[Course]          # one per Blackboard section shell
    course_urls: list[str]
    course_directors: list[Person] = field(default_factory=list)
    directors_from_config: bool = False   # True: always applied by sync (overrides manual edits)
    notes: list[str] = field(default_factory=list)

    @property
    def sync_key(self) -> str:
        return f"{self.term.id}|{self.key}"

    @property
    def instructors(self) -> list[Person]:
        seen, out = set(), []
        for c in self.courses:
            for p in c.instructors:
                if p.username not in seen:
                    seen.add(p.username)
                    out.append(p)
        return out

    @property
    def course_director_emails(self) -> list[str]:
        return [p.email.lower() for p in self.course_directors if p.email]

    @property
    def course_director_email(self) -> str:
        """All course directors' emails, ';'-separated."""
        return ";".join(self.course_director_emails)

    @property
    def instructors_text(self) -> str:
        return "; ".join(f"{p.display_name} <{p.email or p.username}>" for p in self.instructors)



def pick_course_director(instructors: list[Person], director_role: str = "") -> Person | None:
    """Only auto-assign when it's unambiguous; otherwise leave it for a human."""
    if director_role:
        candidates = [p for p in instructors if p.role.lower() == director_role.lower()]
    else:
        candidates = instructors
    return candidates[0] if len(candidates) == 1 else None


def match_directors(spec, instructors: list[Person]) -> tuple[list[Person], list[str]]:
    """Resolve a [course_directors] entry against the course's Blackboard instructors.

    spec: "*" (every instructor), or a name/list of names. A name matches an email,
    full name, or last name, case-insensitively ("Bolton", "Sarah Bolton", "x@y.edu").
    """
    if spec == "*":
        return list(instructors), []
    names = [spec] if isinstance(spec, (str, dict)) else list(spec)
    found, missing = [], []
    for name in names:
        if isinstance(name, dict):       # { name = "Jane Doe", email = "jane@x.edu" }: entered by an admin
            p = person_from_entry(name, instructors)
            if p is None:
                missing.append(f"{name!r} needs an email")
            elif p not in found:
                found.append(p)
            continue
        n = name.strip().lower()
        hits = [p for p in instructors if n in (p.email.lower(), p.display_name.lower(), p.family_name.lower(), p.username.lower())]
        if len(hits) == 1:
            if hits[0] not in found:
                found.append(hits[0])
        else:
            missing.append(f"{name!r} {'matches several instructors' if hits else 'is not an instructor in Blackboard'}")
    return found, missing


def person_from_entry(entry: dict, instructors: list[Person] = ()) -> Person | None:
    """A course director the admin typed in (name + email), who may not be a Blackboard
    instructor of the course. The email is what they sign in to the app with."""
    email = str(entry.get("email", "")).strip().lower()
    if "@" not in email:
        return None
    for p in instructors:                       # in Blackboard after all: use their record
        if p.email.lower() == email:
            return p
    name = str(entry.get("name", "")).strip()
    given, _, family = name.rpartition(" ")
    return Person(username=email, given_name=given or family, family_name=family if given else "",
                  email=email, role="Course director")


def _safe_members(client: BlackboardClient, course: Course):
    try:
        return client.course_members(course.pk)
    except BlackboardError as e:
        if "403" in str(e) or "not available" in str(e).lower():
            return None          # private course you aren't enrolled in: Blackboard won't show it
        raise


def collect(
    client: BlackboardClient,
    cfg: Config,
    term: Term | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
    only_key: str = "",
) -> list[CourseRecord]:
    """Courses to review: Ultra's Current Courses by default, or one specific term."""
    bb = cfg.blackboard
    if term is None:
        courses = client.current_courses(bb.username, grace_days=bb.current_grace_days)
        if bb.course_discovery == "term":
            # Your current courses tell us which terms are current; then take every
            # department shell in those terms, including sections you aren't enrolled in.
            seed = filter_courses(courses, bb.include_pattern, bb.exclude_pattern)
            by_pk = {c.pk: c for c in courses}
            for term_id in sorted({c.term_id for c in seed if c.term_id}):
                for c in client.courses_in_term(term_id, grace_days=bb.current_grace_days):
                    by_pk.setdefault(c.pk, c)
            courses = list(by_pk.values())
    else:
        courses = client.courses_for_term(term, bb.username, bb.course_discovery)
    courses = filter_courses(courses, bb.include_pattern, bb.exclude_pattern)

    def key_of(c: Course) -> str:
        return course_key(c.course_id, bb.course_group_pattern, bb.subject_aliases, bb.course_key_overrides,
                          bb.separate_sections)

    if only_key:
        courses = [c for c in courses if normalize_key(key_of(c)) == normalize_key(only_key)]
    roles = {r.lower() for r in bb.instructor_roles} | ({bb.course_director_role.lower()} if bb.course_director_role else set())
    terms_by_id = {t.id: t for t in client.terms()}

    groups: dict[tuple[str, str], tuple[Term, list[Course]]] = {}
    progress(f"reading members of {len(courses)} course shells...")
    with ThreadPoolExecutor(max_workers=8) as pool:      # ~8x faster than one shell at a time
        all_members = list(pool.map(lambda c: _safe_members(client, c), courses))
    private = [c.course_id for c, m in zip(courses, all_members) if m is None]
    if private:
        progress(f"skipped {len(private)} private shell(s) you aren't enrolled in (Blackboard won't share "
                 f"their rosters; usually sections covered by a merged parent), e.g. {', '.join(private[:3])}")
    for course, members in zip(courses, all_members):
        if members is None:
            continue
        course.instructors = [p for p in members if p.role.lower() in roles]
        course.students = len(active_students(members))
        course_term = resolve_term(course, terms_by_id, bb.term_codes)
        groups.setdefault((course_term.id, key_of(course)), (course_term, []))[1].append(course)

    configured = {normalize_key(k): v for k, v in cfg.course_directors.items()}
    records = []
    for (term_id, key) in sorted(groups):
        course_term, group = groups[(term_id, key)]
        if not any(c.students for c in group):
            progress(f"skipped {key} ({course_term.name}): no students enrolled")
            continue
        rec = CourseRecord(course_term, key, group, [client.course_url(c.pk) for c in group])
        spec = configured.get(normalize_key(key))
        if spec is not None:
            rec.course_directors, missing = match_directors(spec, rec.instructors)
            rec.directors_from_config = True
            rec.notes += [f"course_directors: {m}" for m in missing]
        else:
            auto = pick_course_director(rec.instructors, bb.course_director_role)
            rec.course_directors = [auto] if auto else []
        records.append(rec)
    return records


CSV_HEADERS = [
    "Course", "Course Name", "Term", "Course Director Email", "Instructors",
    "Sections", "Blackboard Course", "Blackboard PKs", "Sync Key",
]


def write_csv(records: Iterable[CourseRecord], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:  # BOM so Excel opens it cleanly
        w = csv.writer(fh)
        w.writerow(CSV_HEADERS)
        for r in records:
            w.writerow([
                r.key, r.courses[0].name, r.term.name or r.term.external_id, r.course_director_email,
                r.instructors_text, ";".join(c.course_id for c in r.courses), r.course_urls[0],
                ";".join(c.pk for c in r.courses), r.sync_key,
            ])
    return path
