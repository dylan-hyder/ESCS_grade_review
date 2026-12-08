"""Pull final grades from Blackboard Ultra gradebooks and write the review CSV.

Department policy: every gradebook has two standard columns, one with the final
percentage and one with the final letter grade (names set in config.toml). We
read exactly those two columns, so the review shows what Blackboard shows;
nothing is recalculated here.
"""

from __future__ import annotations

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Iterable

from .blackboard import BlackboardClient, BlackboardError, Person
from .grading import StudentGrade


def find_column(columns: list[dict], name: str, kind: str) -> dict:
    wanted = name.strip().lower()
    for c in columns:
        if (c.get("name") or c.get("displayName") or "").strip().lower() == wanted:
            return c
    names = ", ".join(repr(c.get("name")) for c in columns[:40])
    hint = " Check 'Percentage Column' on the course's row." if kind == "percentage" else ""
    raise BlackboardError(f"Gradebook has no {kind} column named {name!r}.{hint} Columns found: {names}")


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


def read_points(letter_grade: dict | None, pct_grade: dict | None) -> tuple[float | None, float | None]:
    """(points earned, points possible) for one student.

    Blackboard's calculated letter column (e.g. Overall Grade) carries both in displayGrade:
    {"scaleType": "Tabular", "score": 618.07561, "possible": 736.0, "text": "B"}. Its percentage
    column carries the same student's points possible next to the percent, which gives earned
    points when the letter column has none.
    """
    for g in (letter_grade, pct_grade):
        display = (g or {}).get("displayGrade") or {}
        score, possible = display.get("score"), display.get("possible")
        if score is None or not possible:
            continue
        if display.get("scaleType") == "Percent":
            return float(score) * float(possible) / 100, float(possible)
        return float(score), float(possible)
    return None, None


def fmt_points(points: float | None, possible: float | None) -> str:
    """'618.08 / 736' (blank when Blackboard has no points for the student)."""
    if points is None or not possible:
        return ""
    pos = f"{possible:.0f}" if float(possible).is_integer() else f"{possible:.2f}"
    return f"{points:.2f} / {pos}"


def check_letter_display(grades: Iterable[dict], letter_column: str) -> None:
    """Fail clearly when the letter column is set to display numbers instead of letters."""
    grades = [g for g in grades if g]
    if not grades or any(read_letter(g) for g in grades):
        return
    kinds = {(g.get("displayGrade") or {}).get("scaleType") for g in grades} - {None}
    if kinds and kinds <= {"Percent", "Score"}:
        shown = "percentages" if kinds == {"Percent"} else "scores"
        raise ValueError(
            f"The '{letter_column}' column is showing {shown}, not letter grades. In Blackboard, edit that "
            f"column and set its grade display to Letter, then click Submit again."
        )


def active_students(people: Iterable[Person]) -> list[Person]:
    return [
        p for p in people
        if p.role == "Student" and p.available and not p.username.lower().endswith("_previewuser")
    ]


def fetch_course_grades(
    client: BlackboardClient,
    course_pk: str,
    students: list[Person],
    percent_column: str,
    letter_column: str,
    section_label: str = "",
) -> list[StudentGrade]:
    columns = client.gradebook_columns(course_pk)
    pct_col = find_column(columns, percent_column, "percentage")
    letter_col = find_column(columns, letter_column, "letter grade")
    with ThreadPoolExecutor(max_workers=2) as pool:      # both columns at once
        pct_rows, letter_rows = pool.map(lambda col: client.column_grades(course_pk, col["id"], expected=len(students)),
                                         (pct_col, letter_col))
    pct_by_user = {g.get("userId"): g for g in pct_rows}
    letter_by_user = {g.get("userId"): g for g in letter_rows}
    check_letter_display(letter_by_user.values(), letter_column)
    # Merged courses: label each student with the section shell they enrolled through.
    child_pks = {s.child_course_pk for s in students if s.child_course_pk}
    section_ids = client.section_course_ids(course_pk, child_pks) if child_pks else {}
    grades = []
    for s in students:
        pct_grade, letter_grade = pct_by_user.get(s.user_id), letter_by_user.get(s.user_id)
        points, possible = read_points(letter_grade, pct_grade)
        grades.append(StudentGrade(
            s.family_name, s.given_name, s.username,
            read_percent(pct_grade, pct_col),
            read_letter(letter_grade),
            section_ids.get(s.child_course_pk) or section_label,
            s.middle_name,
            points, possible,
        ))
    return grades


@dataclass
class ShellPlan:
    read: list[str]                   # shells whose gradebooks are used
    children: dict[str, list[str]]    # merged parent -> the section shells it contains
    empty: list[str]                  # shells with no students (ignored)


def plan_shells(rosters: dict[str, set[str]]) -> ShellPlan:
    """Decide which gradebooks to read, given each shell's student usernames (in display order).

    Blackboard merged courses: the parent shell's roster contains every child section's
    roster and grading happens in the parent. Any shell whose students all appear in
    another (larger, or equal and listed earlier) shell is a child: read the parent only.
    Shells that only partly overlap are both read and de-duplicated afterwards.
    """
    order = list(rosters)
    with_students = [s for s in order if rosters[s]]
    parent_of: dict[str, str] = {}
    for child in with_students:
        candidates = [
            p for p in with_students
            if p != child and (rosters[child] < rosters[p] or (rosters[child] == rosters[p] and order.index(p) < order.index(child)))
        ]
        if candidates:
            parent_of[child] = max(candidates, key=lambda p: len(rosters[p]))

    def root(shell: str) -> str:
        seen = set()
        while shell in parent_of and shell not in seen:
            seen.add(shell)
            shell = parent_of[shell]
        return shell

    children: dict[str, list[str]] = {}
    for child in parent_of:
        children.setdefault(root(child), []).append(child)
    return ShellPlan(
        read=[s for s in with_students if s not in parent_of],
        children=children,
        empty=[s for s in order if not rosters[s]],
    )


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


@dataclass
class GradePull:
    grades: list[StudentGrade]
    notes: list[str]
    sources: list[str]     # human-readable: which shells' gradebooks were used


def fetch_grades(
    client: BlackboardClient,
    courses: Iterable[tuple[str, str]],
    percent_column: str,
    letter_column: str,
) -> GradePull:
    """Grades for one review row: courses = [(course_pk, shell label), ...] for all its shells."""
    courses = list(courses)
    labels = dict(courses)
    with ThreadPoolExecutor(max_workers=8) as pool:
        rosters = list(pool.map(lambda c: client.course_members(c[0]), courses))
    students = {pk: active_students(members) for (pk, _), members in zip(courses, rosters)}
    plan = plan_shells({pk: {s.username.lower() for s in students[pk]} for pk, _ in courses})

    per_shell = [
        fetch_course_grades(client, pk, students[pk], percent_column, letter_column, labels[pk])
        for pk in plan.read
    ]
    grades, notes = merge_sections(per_shell)
    sources = []
    for pk in plan.read:
        kids = plan.children.get(pk, [])
        sources.append(f"{labels[pk]} (merged parent of {len(kids)} section(s))" if kids else labels[pk])
    return GradePull(grades, notes, sources)


# Blackboard's grade approval export columns, plus Score (points earned / points possible).
CSV_HEADERS = ["CourseID", "Last Name", "First Name", "Middle Name", "Overall Grade", "Score", "Percentage"]


def grades_csv(grades: Iterable[StudentGrade]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_HEADERS)
    for g in sorted(grades, key=lambda g: (g.section, g.last_name.lower(), g.first_name.lower())):
        w.writerow([g.section, g.last_name, g.first_name, g.middle_name, g.letter,
                    fmt_points(g.points, g.possible),
                    "" if g.percent is None else f"{g.percent:.2f}"])
    return buf.getvalue().encode("utf-8-sig")   # BOM so Excel opens it cleanly
