"""Build a grade review: Blackboard grades + CAR -> roll-up PDF and gradebook CSV.

Used by the review web app and the local `grade-review rollup` command.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .blackboard import BlackboardClient
from .car import CarData, parse_car
from .config import Config
from .gradebook import fetch_grades, grades_csv
from .grading import StudentGrade
from .rollup import Rollup, build_rollup
from .rollup_pdf import render_pdf
from .terms import TermLabel


@dataclass
class ReviewOutput:
    rollup: Rollup
    grades: list[StudentGrade]
    pdf: bytes
    csv: bytes

    @property
    def folder(self) -> str:
        term = self.rollup.term
        return f"{term.year} {term.season.title()}/{_safe(self.rollup.course_code)}"   # e.g. "2026 Fall/CS471"

    @property
    def pdf_name(self) -> str:
        return f"{_safe(self.rollup.course_code)}_{self.rollup.term.short}_GradeReview.pdf"

    @property
    def csv_name(self) -> str:
        return f"{_safe(self.rollup.course_code)}_{self.rollup.term.short}_Gradebook.csv"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "course"


def load_car(car_bytes: bytes | None, filename: str = "") -> tuple[CarData | None, list[str]]:
    if not car_bytes:
        return None, []
    try:
        return parse_car(car_bytes), []
    except Exception as e:  # corrupt / not a PDF: still produce the grade review
        return None, [f"Could not read the attached CAR {filename!r}: {e}"]


def build_review(
    client: BlackboardClient,
    cfg: Config,
    *,
    term: TermLabel,
    course_code: str,
    course_name: str,
    course_pks: list[str],
    section_labels: list[str],
    car_bytes: bytes | None = None,
    car_filename: str = "",
    instructors: list[str] | None = None,
    course_director: str = "",
    comments: str = "",
    submission_version: int = 1,
    notes: list[str] | None = None,
    percent_column: str = "",
) -> ReviewOutput:
    car, car_notes = load_car(car_bytes, car_filename)
    labels = section_labels if len(section_labels) == len(course_pks) else course_pks
    bb = cfg.blackboard
    percent_column = (percent_column or bb.percent_column_name).strip()
    if not percent_column:
        raise ValueError(
            "No percentage column given. Choose the gradebook column that holds each "
            "student's final percentage."
        )
    pull = fetch_grades(client, zip(course_pks, labels), percent_column, bb.letter_column_name)
    grades = pull.grades
    rollup = build_rollup(
        course_code=course_code,
        course_name=course_name,
        term=term,
        grades=grades,
        car=car,
        instructors=instructors,
        course_director=course_director,
        grade_columns=[percent_column, bb.letter_column_name],
        grade_sources=pull.sources,
        comments=comments,
        submission_version=submission_version,
        notes=(notes or []) + pull.notes + car_notes,
    )
    return ReviewOutput(rollup, grades, render_pdf(rollup), grades_csv(grades))
