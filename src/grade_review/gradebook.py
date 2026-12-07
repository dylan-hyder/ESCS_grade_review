"""Pull final grades from Blackboard Ultra gradebooks and write the review CSV.

Department policy: every gradebook has two standard columns, one with the final
percentage and one with the final letter grade (names set in config.toml). We
read exactly those two columns, so the review shows what Blackboard shows;
nothing is recalculated here.
"""

from __future__ import annotations

import csv
import io
from typing import Iterable

from .blackboard import BlackboardClient, BlackboardError
from .grading import StudentGrade


def find_column(columns: list[dict], name: str, kind: str) -> dict:
    wanted = name.strip().lower()
    for c in columns:
        if (c.get("name") or c.get("displayName") or "").strip().lower() == wanted:
            return c
    names = ", ".join(repr(c.get("name")) for c in columns[:30])
    raise BlackboardError(
        f"Gradebook has no {kind} column named {name!r} (department standard). Columns found: {names}"
    )


def read_percent(grade: dict | None, column: dict) -> float | None:
    if not grade:
        return None
    display = grade.get("displayGrade") or {}
    if display.get("scaleType") == "Percent" and display.get("score") is not None:
        return float(display["score"])
    possible = (column.get("score") or {}).get("possible") or 0
    if grade.get("score") is not None and possible:
        return float(grade["score"]) / float(possible) * 100
    for text in (display.get("text"), grade.get("text")):   # e.g. "91.23%" in a text column
        try:
            return float(str(text).strip().rstrip("%"))
        except (TypeError, ValueError):
            continue
    return None


def read_letter(grade: dict | None) -> str:
    if not grade:
        return ""
    display = grade.get("displayGrade") or {}
    return str(display.get("text") or grade.get("text") or "").strip()


def fetch_course_grades(
    client: BlackboardClient,
    course_pk: str,
    percent_column: str,
    letter_column: str,
    section_label: str = "",
) -> list[StudentGrade]:
    columns = client.gradebook_columns(course_pk)
    pct_col = find_column(columns, percent_column, "percentage")
    letter_col = find_column(columns, letter_column, "letter grade")
    pct_by_user = {g.get("userId"): g for g in client.column_grades(course_pk, pct_col["id"])}
    letter_by_user = {g.get("userId"): g for g in client.column_grades(course_pk, letter_col["id"])}

    rows = []
    for s in client.course_members(course_pk, ["Student"]):
        if not s.available or s.username.lower().endswith("_previewuser"):
            continue
        rows.append(StudentGrade(
            s.family_name, s.given_name, s.username,
            read_percent(pct_by_user.get(s.user_id), pct_col),
            read_letter(letter_by_user.get(s.user_id)),
            section_label,
        ))
    return rows


def merge_sections(per_section: list[list[StudentGrade]]) -> tuple[list[StudentGrade], list[str]]:
    """Combine sections, counting each student once (merged parent + child shells overlap)."""
    merged: dict[str, StudentGrade] = {}
    notes: list[str] = []
    for rows in per_section:
        for g in rows:
            key = g.username.lower()
            first = merged.get(key)
            if first is None:
                merged[key] = g
            elif (first.letter, first.percent) != (g.letter, g.percent):
                notes.append(
                    f"{g.last_name}, {g.first_name} is in {first.section} and {g.section} with different grades "
                    f"({first.letter or 'none'} vs {g.letter or 'none'}); used {first.section}."
                )
    grades = sorted(merged.values(), key=lambda g: (g.last_name.lower(), g.first_name.lower()))
    return grades, notes


def fetch_grades(
    client: BlackboardClient,
    courses: Iterable[tuple[str, str]],
    percent_column: str,
    letter_column: str,
) -> tuple[list[StudentGrade], list[str]]:
    """Grades across all sections: courses = [(course_pk, section_label), ...]."""
    per_section = [fetch_course_grades(client, pk, percent_column, letter_column, label) for pk, label in courses]
    return merge_sections(per_section)


CSV_HEADERS = ["Last Name", "First Name", "Percentage", "Letter Grade"]


def grades_csv(grades: Iterable[StudentGrade]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_HEADERS)
    for g in grades:
        w.writerow([g.last_name, g.first_name, "" if g.percent is None else f"{g.percent:.2f}", g.letter])
    return buf.getvalue().encode("utf-8-sig")   # BOM so Excel opens it cleanly
