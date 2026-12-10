"""Review workflow rules: who may do what, building roll-ups, confirmations and decisions."""

from __future__ import annotations

import json
import pickle
import re
import threading
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..blackboard import BlackboardClient
from ..config import Config, save_course_director
from ..rollup_pdf import RoutingLine, render_pdf
from ..rollup import summary_fields
from ..sync import CourseRecord, collect, normalize_key
from ..terms import parse_term
from ..review import _safe, build_review
from .store import (APPROVED, DRAFT, FINAL_REVIEW, NOT_STARTED, PENDING, RETURNED, Course, Store, now)

EDITABLE = (NOT_STARTED, DRAFT, RETURNED)
XO, DH = "xo", "dh"
ROLE_TITLES = {XO: "XO", DH: "Dept Head"}


class ReviewError(Exception):
    """A problem the user can fix (shown on the page)."""


# ---- people & permissions --------------------------------------------------

@dataclass(frozen=True)
class User:
    email: str
    admin: bool = False
    xo: bool = False
    dept_head: bool = False

    @classmethod
    def for_email(cls, email: str, cfg: Config) -> "User":
        e = email.strip().lower()
        return cls(e, e in cfg.app.admins, e in cfg.app.xo, e in cfg.app.dept_heads)

    @property
    def sees_all(self) -> bool:
        return self.admin or self.xo or self.dept_head

    def directs(self, c: Course) -> bool:
        return self.email in c.director_list

    def can_view(self, c: Course) -> bool:
        return self.sees_all or self.directs(c)

    def can_build(self, c: Course) -> bool:
        return (self.directs(c) or self.admin) and c.status in EDITABLE

    def can_confirm(self, c: Course) -> bool:
        return (self.directs(c) or self.admin) and c.status == DRAFT and bool(c.pdf_file)

    def decision_roles(self, c: Course) -> list[str]:
        """Which decisions this user can still make on the course right now."""
        if c.status != FINAL_REVIEW:
            return []
        roles = []
        if self.xo and c.xo_decision == PENDING:
            roles.append(XO)
        if self.dept_head and c.dh_decision == PENDING:
            roles.append(DH)
        return roles

    def waiting_on_me(self, c: Course) -> bool:
        return bool(self.decision_roles(c)) or (self.directs(c) and c.status in EDITABLE)


# ---- Blackboard -------------------------------------------------------------

def record_to_row(rec: CourseRecord) -> dict:
    return {
        "sync_key": rec.sync_key,
        "term": rec.term.name or rec.term.external_id,
        "course_key": rec.key,
        "course_name": rec.courses[0].name,
        "bb_pks": ";".join(c.pk for c in rec.courses),
        "bb_sections": ";".join(c.course_id for c in rec.courses),
        "bb_url": rec.course_urls[0],
        "instructors": json.dumps([{"name": p.display_name, "email": (p.email or "").lower()} for p in rec.instructors]),
        "director_emails": ";".join(rec.course_director_emails),
        "director_names": ", ".join(p.display_name for p in rec.course_directors),
    }


def refresh_courses(store: Store, client: BlackboardClient, cfg: Config, who: str,
                    collector: Callable = collect) -> tuple[int, int, int]:
    records = collector(client, cfg)
    return store.upsert_from_blackboard([record_to_row(r) for r in records], who)


def set_course_director(store: Store, cfg: Config, c: Course, choice: str, who: str) -> str:
    """Admin picks the course director from the course's Blackboard instructors.

    Saved on the course now and in config.toml's [course_directors], so later refreshes keep it.
    `choice` is an instructor's email, or "*" for every instructor. Returns their names.
    """
    with_email = [i for i in c.instructor_list if i.get("email")]
    if choice == "*":
        chosen, spec = with_email, "*"
    else:
        chosen = [i for i in with_email if i["email"] == choice.strip().lower()]
        spec = chosen[0]["email"] if chosen else ""
    if not chosen:
        raise ReviewError("Choose one of the course's Blackboard instructors.")
    _save_director_spec(cfg, c, spec)
    names = ", ".join(i["name"] for i in chosen)
    store.update(c.id, who, "Set course director", names,
                 director_emails=";".join(i["email"] for i in chosen), director_names=names)
    return names


EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def enter_course_director(store: Store, cfg: Config, c: Course, name: str, email: str, who: str) -> str:
    """Admin types in a course director (name + email) for a course Blackboard shows no
    instructors for. The email is how they sign in. Saved like set_course_director."""
    name, email = " ".join(name.split()), email.strip().lower()
    if not name:
        raise ReviewError("Enter the course director's name.")
    if not EMAIL.fullmatch(email):
        raise ReviewError("Enter the course director's email address; it's what they sign in with.")
    spec = {"name": name, "email": email}
    _save_director_spec(cfg, c, spec)
    store.update(c.id, who, "Set course director", f"{name} <{email}> (entered by admin)",
                 director_emails=email, director_names=name)
    return name


def _save_director_spec(cfg: Config, c: Course, spec) -> None:
    if cfg.config_path:
        try:
            save_course_director(cfg.config_path, c.course_key, spec)
        except (OSError, ValueError) as e:
            raise ReviewError(f"Couldn't save the course director to config.toml: {e}") from e
    for k in [k for k in cfg.course_directors if normalize_key(k) == normalize_key(c.course_key)]:
        del cfg.course_directors[k]
    cfg.course_directors[c.course_key] = spec


def known_people(courses: list[Course]) -> list[dict]:
    """Everyone with an email across the courses (instructors and course directors), by name:
    suggestions when the admin types in a course director."""
    people: dict[str, str] = {}
    for c in courses:
        for i in c.instructor_list:
            if i.get("email"):
                people.setdefault(i["email"], i["name"])
        for e, n in zip(c.director_list, (c.director_names or "").split(", ")):
            people.setdefault(e, n)
    return sorted(({"name": n, "email": e} for e, n in people.items()), key=lambda p: p["name"].lower())


PERCENT_HINT = re.compile(r"percent|%|final|total|overall|grade", re.I)


def gradebook_column_names(client: BlackboardClient, c: Course) -> list[str]:
    """Column names across the course's shells, likely percentage columns first."""
    names: list[str] = []
    for pk in c.pks:
        for col in client.gradebook_columns(pk):
            n = (col.get("name") or "").strip()
            if n and n not in names:
                names.append(n)
    return sorted(names, key=lambda n: (not PERCENT_HINT.search(n), names.index(n)))


# ---- building ---------------------------------------------------------------

_build_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _course_lock(course_id: int) -> threading.Lock:
    with _locks_guard:
        return _build_locks.setdefault(course_id, threading.Lock())


def stored_path(storage: Path, rel: str) -> Path:
    """A file path saved in the database, resolved under `storage` on any OS.

    Paths are saved with '/' (see `_rel`); rows written on Windows before that may use '\\'.
    """
    return storage.joinpath(*rel.replace("\\", "/").split("/"))


def _rel(path: Path) -> str:
    """How a file under the storage folder is recorded: forward slashes, so the database
    works on Windows and macOS alike."""
    return path.as_posix()


def build(store: Store, storage: Path, client: BlackboardClient, cfg: Config, c: Course, user: User,
          percent_column: str, comments: str, car: tuple[str, bytes] | None) -> Course:
    """Pull grades now and produce the roll-up PDF + CSV (a few seconds)."""
    if not user.can_build(c):
        raise ReviewError("This course can't be rebuilt right now.")
    percent_column = percent_column.strip()
    if not percent_column:
        raise ReviewError("Choose the gradebook column that holds each student's final percentage.")
    term = parse_term(c.term)
    if term is None:
        raise ReviewError(f"Can't interpret the term {c.term!r}.")
    if car is not None:
        name, data = car
        if not name.lower().endswith(".pdf") or not data.startswith(b"%PDF"):
            raise ReviewError(f"The CAR must be a PDF ({name!r} isn't). Save it as PDF and upload it again.")

    lock = _course_lock(c.id)
    if not lock.acquire(blocking=False):
        raise ReviewError("A roll-up for this course is already being built. Refresh in a few seconds.")
    try:
        version = c.version + 1
        base = Path(f"{term.year} {term.season.title()}") / _safe(c.course_key)
        car_rel, car_name = c.car_file, c.car_name            # keep the previous CAR unless replaced
        if car is not None:
            car_name = car[0]
            car_rel = _rel(base / "car" / f"v{version}_{_safe(Path(car_name).stem)}.pdf")
            stored_path(storage, car_rel).parent.mkdir(parents=True, exist_ok=True)
            stored_path(storage, car_rel).write_bytes(car[1])
        car_bytes = (stored_path(storage, car_rel).read_bytes()
                     if car_rel and stored_path(storage, car_rel).exists() else None)

        try:
            out = build_review(
                client, cfg, term=term, course_code=c.course_key, course_name=c.course_name,
                course_pks=c.pks, section_labels=c.sections, car_bytes=car_bytes, car_filename=car_name,
                instructors=[i["name"] for i in c.instructor_list], course_director=c.director_names,
                comments=comments.strip(), submission_version=version, percent_column=percent_column,
            )
        except ValueError as e:          # wrong column name, letter column showing %, ...
            raise ReviewError(str(e)) from e

        out_dir = base / f"v{version}"
        (storage / out_dir).mkdir(parents=True, exist_ok=True)
        pdf_rel, csv_rel = _rel(out_dir / out.pdf_name), _rel(out_dir / out.csv_name)
        stored_path(storage, pdf_rel).write_bytes(out.pdf)
        stored_path(storage, csv_rel).write_bytes(out.csv)
        # Kept so the PDF's routing block can be redrawn as approvals come in, without
        # reading Blackboard again (and without the grades changing under the reviewers).
        _rollup_path(storage, pdf_rel).write_bytes(pickle.dumps(out.rollup))

        s = out.rollup.summary
        stats = summary_fields(out.rollup) | {"Distribution": s.distribution, "Other": s.other_grades}
        store.update(
            c.id, user.email, f"Built roll-up v{version}",
            f"{s.n} students, column '{percent_column}'" + (f", CAR {car_name}" if car_name else ", no CAR"),
            status=DRAFT, percent_column=percent_column, comments=comments.strip(),
            car_file=car_rel or "", car_name=car_name or "", version=version,
            stats=json.dumps(stats), warnings=json.dumps(out.rollup.warnings),
            pdf_file=pdf_rel, csv_file=csv_rel, built_by=user.email, built_at=now(),
            confirmed_by="", confirmed_at="",
        )
        return store.course(c.id)
    finally:
        lock.release()


# ---- approvals ----------------------------------------------------------------

def confirm(store: Store, c: Course, user: User, storage: Path | None = None) -> None:
    if not user.can_confirm(c):
        raise ReviewError("Only the course director can confirm a built roll-up.")
    store.update(c.id, user.email, f"Confirmed roll-up v{c.version}", "sent to XO and Dept Head",
                 status=FINAL_REVIEW, confirmed_by=user.email, confirmed_at=now(),
                 xo_decision=PENDING, xo_by="", xo_at="", xo_comment="",
                 dh_decision=PENDING, dh_by="", dh_at="", dh_comment="")
    if storage:
        refresh_pdf_routing(store, storage, store.course(c.id))


def decide(store: Store, c: Course, user: User, role: str, approve: bool, comment: str,
           storage: Path | None = None) -> None:
    if role not in user.decision_roles(c):
        raise ReviewError("That decision isn't yours to make, or it has already been made.")
    comment = comment.strip()
    if not approve and not comment:
        raise ReviewError("Say what needs fixing when you return a roll-up.")
    p = "xo" if role == XO else "dh"
    decision = "Approved" if approve else "Returned"
    fields = {f"{p}_decision": decision, f"{p}_by": user.email, f"{p}_at": now(), f"{p}_comment": comment}
    other = c.dh_decision if role == XO else c.xo_decision
    if not approve:
        fields["status"] = RETURNED          # one return is enough; no need to wait for the other
    elif other == "Approved":
        fields["status"] = APPROVED
    store.update(c.id, user.email, f"{ROLE_TITLES[role]} {decision.lower()} v{c.version}", comment, **fields)
    if storage:
        refresh_pdf_routing(store, storage, store.course(c.id))


# ---- routing block and email --------------------------------------------------

def format_time(iso: str) -> str:
    """Stored UTC time -> this computer's local time, e.g. 'Dec 10, 2026 14:32 MST'."""
    try:
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
    except ValueError:
        return iso
    return f"{dt:%b} {dt.day}, {dt:%Y %H:%M %Z}".strip()


def routing_for(c: Course) -> list[RoutingLine]:
    """Where the roll-up stands with each approver, for the bottom of the PDF."""
    def line(role: str, decision: str, at: str, by: str) -> RoutingLine:
        if decision in ("Approved", "Returned"):
            return RoutingLine(role, decision, format_time(at), by)
        return RoutingLine(role)
    return [line("Course Director", "Approved" if c.confirmed_at else "", c.confirmed_at, c.confirmed_by),
            line("XO", c.xo_decision, c.xo_at, c.xo_by),
            line("Dept Head", c.dh_decision, c.dh_at, c.dh_by)]


def _rollup_path(storage: Path, pdf_rel: str) -> Path:
    return stored_path(storage, pdf_rel).with_name("rollup.pickle")


def refresh_pdf_routing(store: Store, storage: Path, c: Course) -> bool:
    """Redraw the roll-up PDF with the current routing status. False if it can't be
    (a roll-up built before routing was added): that PDF is left as it was."""
    if not c.pdf_file:
        return False
    saved = _rollup_path(storage, c.pdf_file)
    try:
        rollup = pickle.loads(saved.read_bytes())
        pdf = render_pdf(rollup, routing_for(c))
    except FileNotFoundError:
        return False
    except Exception as e:      # an old or damaged save: keep the PDF, say so in the history
        store.update(c.id, "system", "Couldn't update the PDF's routing status", str(e))
        return False
    stored_path(storage, c.pdf_file).write_bytes(pdf)
    return True
