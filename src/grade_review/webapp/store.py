"""SQLite store for the review app: one row per course per term, plus an audit trail.

Student-level grades are never stored in the database; they live only in the
generated CSV/PDF files under the storage directory.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# Workflow states.
NOT_STARTED = "Not Started"
DRAFT = "Draft"                    # roll-up built; course director has not confirmed yet
FINAL_REVIEW = "Final Review"      # confirmed; XO and Dept Head decide in parallel
APPROVED = "Approved"
RETURNED = "Returned"              # XO or Dept Head sent it back; course director rebuilds
STATUSES = [NOT_STARTED, DRAFT, FINAL_REVIEW, APPROVED, RETURNED]

PENDING = "Pending"

SCHEMA = """
CREATE TABLE IF NOT EXISTS courses (
    id              INTEGER PRIMARY KEY,
    sync_key        TEXT UNIQUE NOT NULL,     -- "<term id>|<course key>"
    term            TEXT NOT NULL,            -- "Fall 2026"
    course_key      TEXT NOT NULL,            -- "CS471"
    course_name     TEXT NOT NULL DEFAULT '',
    bb_pks          TEXT NOT NULL DEFAULT '', -- ';'-separated Blackboard course PKs
    bb_sections     TEXT NOT NULL DEFAULT '', -- ';'-separated Course IDs
    bb_url          TEXT NOT NULL DEFAULT '',
    instructors     TEXT NOT NULL DEFAULT '[]',   -- JSON [{name, email}]
    director_emails TEXT NOT NULL DEFAULT '',     -- ';'-separated, lower case
    director_names  TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'Not Started',
    percent_column  TEXT NOT NULL DEFAULT '',
    comments        TEXT NOT NULL DEFAULT '',
    car_file        TEXT NOT NULL DEFAULT '',     -- path relative to storage dir
    car_name        TEXT NOT NULL DEFAULT '',
    version         INTEGER NOT NULL DEFAULT 0,
    stats           TEXT NOT NULL DEFAULT '{}',   -- JSON summary numbers
    warnings        TEXT NOT NULL DEFAULT '[]',   -- JSON list of review notes
    pdf_file        TEXT NOT NULL DEFAULT '',
    csv_file        TEXT NOT NULL DEFAULT '',
    built_by        TEXT NOT NULL DEFAULT '',
    built_at        TEXT NOT NULL DEFAULT '',
    confirmed_by    TEXT NOT NULL DEFAULT '',
    confirmed_at    TEXT NOT NULL DEFAULT '',
    xo_decision     TEXT NOT NULL DEFAULT '',
    xo_by           TEXT NOT NULL DEFAULT '',
    xo_at           TEXT NOT NULL DEFAULT '',
    xo_comment      TEXT NOT NULL DEFAULT '',
    dh_decision     TEXT NOT NULL DEFAULT '',
    dh_by           TEXT NOT NULL DEFAULT '',
    dh_at           TEXT NOT NULL DEFAULT '',
    dh_comment      TEXT NOT NULL DEFAULT '',
    last_synced     TEXT NOT NULL DEFAULT '',
    active          INTEGER NOT NULL DEFAULT 1    -- 0 when no longer in Blackboard's current courses
);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY,
    course_id INTEGER,
    at        TEXT NOT NULL,
    who       TEXT NOT NULL,
    action    TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS events_course ON events(course_id);
"""

# Columns refresh-from-Blackboard may overwrite. Workflow fields are never touched.
SYNC_FIELDS = ("term", "course_key", "course_name", "bb_pks", "bb_sections", "bb_url",
               "instructors", "director_emails", "director_names")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Course:
    row: dict

    def __getattr__(self, name: str) -> Any:
        try:
            return self.row[name]
        except KeyError:
            raise AttributeError(name) from None

    @property
    def stats_dict(self) -> dict:
        return json.loads(self.row["stats"] or "{}")

    @property
    def warning_list(self) -> list[str]:
        return json.loads(self.row["warnings"] or "[]")

    @property
    def instructor_list(self) -> list[dict]:
        return json.loads(self.row["instructors"] or "[]")

    @property
    def director_list(self) -> list[str]:
        return [e for e in self.row["director_emails"].split(";") if e]

    @property
    def pks(self) -> list[str]:
        return [p for p in self.row["bb_pks"].split(";") if p]

    @property
    def sections(self) -> list[str]:
        return [s for s in self.row["bb_sections"].split(";") if s]


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    # ---- reads -------------------------------------------------------------
    def courses(self, include_inactive: bool = False) -> list[Course]:
        sql = "SELECT * FROM courses" + ("" if include_inactive else " WHERE active = 1")
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY term, course_key").fetchall()
        return [Course(dict(r)) for r in rows]

    def course(self, course_id: int) -> Course | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM courses WHERE id = ?", (course_id,)).fetchone()
        return Course(dict(r)) if r else None

    def events(self, course_id: int) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM events WHERE course_id = ? ORDER BY id DESC", (course_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---- writes ------------------------------------------------------------
    def update(self, course_id: int, who: str, action: str, detail: str = "", **fields) -> None:
        with self._lock, self._db:
            if fields:
                cols = ", ".join(f"{k} = ?" for k in fields)
                self._db.execute(f"UPDATE courses SET {cols} WHERE id = ?", (*fields.values(), course_id))
            self._db.execute("INSERT INTO events (course_id, at, who, action, detail) VALUES (?, ?, ?, ?, ?)",
                             (course_id, now(), who, action, detail))

    def upsert_from_blackboard(self, records: Iterable[dict], who: str) -> tuple[int, int, int]:
        """records: dicts with sync_key + SYNC_FIELDS. Returns (added, updated, deactivated)."""
        added = updated = 0
        seen: set[str] = set()
        with self._lock, self._db:
            existing = {r["sync_key"]: dict(r) for r in self._db.execute("SELECT * FROM courses")}
            for rec in records:
                key = rec["sync_key"]
                seen.add(key)
                values = {k: rec[k] for k in SYNC_FIELDS}
                if key not in existing:
                    cols = ["sync_key", *values, "last_synced"]
                    self._db.execute(
                        f"INSERT INTO courses ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        (key, *values.values(), now()))
                    added += 1
                    continue
                old = existing[key]
                changed = {k: v for k, v in values.items() if old.get(k) != v}
                if changed or not old["active"]:
                    changed.update(last_synced=now(), active=1)
                    cols = ", ".join(f"{k} = ?" for k in changed)
                    self._db.execute(f"UPDATE courses SET {cols} WHERE sync_key = ?", (*changed.values(), key))
                    updated += 1
            gone = [k for k, r in existing.items() if k not in seen and r["active"]]
            for k in gone:
                self._db.execute("UPDATE courses SET active = 0 WHERE sync_key = ?", (k,))
            self._db.execute("INSERT INTO events (course_id, at, who, action, detail) VALUES (NULL, ?, ?, ?, ?)",
                             (now(), who, "Refreshed courses from Blackboard",
                              f"{added} added, {updated} updated, {len(gone)} no longer current"))
        return added, updated, len(gone)
