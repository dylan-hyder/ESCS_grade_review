"""Term -> Blackboard courses -> SharePoint tracker rows (one row per course, all sections)."""

from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from .blackboard import BlackboardClient, BlackboardError, Course, Person, Term, filter_courses
from .config import Config
from .gradebook import active_students
from .schema import SYNC_OWNED_FIELDS
from .terms import decode_term_code, parse_term


def course_key(
    course_id: str,
    group_pattern: str = "",
    aliases: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
) -> str:
    """Group key for a Blackboard Course ID; sections sharing a key become one review row.

    With the DFCS pattern, "202620-G-DFCS-COMPSCI471-800" -> "COMPSCI471", and with
    aliases {"COMPSCI": "CS"} -> "CS471" (how CARs name the course).

    overrides win over everything: {"COMPSCI110-KBRAUN": "CS110H"} sends any shell whose
    ID contains that text (any term) to its own "CS110H" row.
    """
    for fragment, key in (overrides or {}).items():
        if fragment.upper() in course_id.upper():
            return key
    key = course_id
    if group_pattern:
        m = re.search(group_pattern, course_id, re.I)
        if m:
            key = (m.group(1) if m.groups() else m.group(0)).strip()
    if aliases:
        upper = {k.upper(): v for k, v in aliases.items()}
        m = re.fullmatch(r"([A-Za-z]+)(\s*\d.*)", key)
        if m and m.group(1).upper() in upper:
            key = upper[m.group(1).upper()] + m.group(2)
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
        """All course directors' emails, ';'-separated (what the approval flow sends to)."""
        return ";".join(self.course_director_emails)

    @property
    def instructors_text(self) -> str:
        return "; ".join(f"{p.display_name} <{p.email or p.username}>" for p in self.instructors)

    def owned_fields(self) -> dict:
        fields = {
            "Title": self.key,
            "Term": self.term.name or self.term.external_id,
            "CourseName": self.courses[0].name,
            "Instructors": self.instructors_text,
            "BbCourseURL": self.course_urls[0],
            "BbCoursePK": ";".join(c.pk for c in self.courses),
            "BbSections": ";".join(c.course_id for c in self.courses),
            "SyncKey": self.sync_key,
        }
        assert set(fields) == set(SYNC_OWNED_FIELDS)
        return fields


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
    names = [spec] if isinstance(spec, str) else list(spec)
    found, missing = [], []
    for name in names:
        n = name.strip().lower()
        hits = [p for p in instructors if n in (p.email.lower(), p.display_name.lower(), p.family_name.lower(), p.username.lower())]
        if len(hits) == 1:
            if hits[0] not in found:
                found.append(hits[0])
        else:
            missing.append(f"{name!r} {'matches several instructors' if hits else 'is not an instructor in Blackboard'}")
    return found, missing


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
        return course_key(c.course_id, bb.course_group_pattern, bb.subject_aliases, bb.course_key_overrides)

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


@dataclass
class SyncPlan:
    creates: list[dict]
    updates: list[tuple[str, dict]]      # (item_id, changed fields)
    missing_in_bb: list[dict]            # SharePoint rows for this term no longer found in Blackboard


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_emails(text: str | None) -> str:
    return ";".join(sorted(e.strip().lower() for e in (text or "").split(";") if e.strip()))


def plan_sync(records: Iterable[CourseRecord], existing: Iterable[dict]) -> SyncPlan:
    """Pure diff: what to create/update so SharePoint matches Blackboard.

    Never touches workflow fields (Status, approvals, comments, outputs).
    Course directors: ones listed in config.toml are always applied; Blackboard's
    automatic guess only fills a row that has no course director yet, so people
    picked by hand in SharePoint survive a re-sync.
    """
    records, existing = list(records), list(existing)
    by_key = {i["fields"].get("SyncKey"): i for i in existing if i["fields"].get("SyncKey")}
    now = _now()
    creates, updates, seen = [], [], set()

    for rec in records:
        seen.add(rec.sync_key)
        owned = rec.owned_fields()
        item = by_key.get(rec.sync_key)
        if item is None:
            creates.append(
                {**owned, "CourseDirectorEmail": rec.course_director_email, "Status": "Not Started", "LastSynced": now}
            )
            continue
        current = item["fields"]
        changed = {k: v for k, v in owned.items() if (current.get(k) or "") != v}
        has_director = current.get("CourseDirectorEmail") or current.get("CourseDirectorId")
        if rec.directors_from_config:
            if rec.course_director_email and _norm_emails(current.get("CourseDirectorEmail")) != _norm_emails(rec.course_director_email):
                changed["CourseDirectorEmail"] = rec.course_director_email
        elif not has_director and rec.course_director_email:
            changed["CourseDirectorEmail"] = rec.course_director_email
        if changed:
            changed["LastSynced"] = now
            updates.append((item["id"], changed))

    synced_terms = {r.sync_key.split("|")[0] + "|" for r in records}
    missing = [
        i for i in existing
        if str(i["fields"].get("SyncKey", "")).startswith(tuple(synced_terms)) and i["fields"]["SyncKey"] not in seen
    ]
    return SyncPlan(creates, updates, missing)


def push_to_sharepoint(sp, records: list[CourseRecord], dry_run: bool = False,
                       log: Callable[[str], None] = print) -> SyncPlan:
    """Create/update tracker rows via the bridge (3 round trips: read, people, write)."""
    select = ["Id", "CourseDirectorEmail", "CourseDirectorId", *SYNC_OWNED_FIELDS]
    existing = [{"id": str(i["Id"]), "fields": i} for i in sp.items(select)]
    plan = plan_sync(records, existing)
    log(f"SharePoint: {len(plan.creates)} to create, {len(plan.updates)} to update.")
    for item in plan.missing_in_bb:
        log(f"  ! In SharePoint but not in Blackboard (left alone): {item['fields'].get('Title')}")
    if dry_run or not (plan.creates or plan.updates):
        return plan

    # Course Director is a (multi-)Person column: resolve emails to SharePoint user ids first.
    def emails(fields):
        return [e for e in (fields.get("CourseDirectorEmail") or "").split(";") if e]

    all_emails = [e for f in plan.creates for e in emails(f)] + [e for _, u in plan.updates for e in emails(u)]
    ids = sp.ensure_users(all_emails)

    def with_people(fields):
        if "CourseDirectorEmail" not in fields:
            return fields
        uids = [ids[e.lower()] for e in emails(fields) if e.lower() in ids]
        return {**fields, "CourseDirectorId": uids}

    requests = [sp.create_item_req(with_people(f)) for f in plan.creates]
    requests += [sp.update_item_req(item_id, with_people(f)) for item_id, f in plan.updates]
    sp.run(requests)
    return plan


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
            f = r.owned_fields()
            w.writerow([
                f["Title"], f["CourseName"], f["Term"], r.course_director_email, f["Instructors"],
                f["BbSections"], f["BbCourseURL"], f["BbCoursePK"], f["SyncKey"],
            ])
    return path
