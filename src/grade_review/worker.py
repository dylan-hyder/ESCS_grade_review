"""Build grade reviews: Blackboard grades + CAR -> roll-up PDF, gradebook CSV, tracker update.

`build_review` is the core and needs only Blackboard (used by the local
`grade-review rollup` command). `Worker` wraps it for SharePoint: it picks up
rows with Status = Submitted, uploads the outputs and hands the row to the
Power Automate approval flow by setting Status = Instructor Review.
"""

from __future__ import annotations

import re
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone

from .bb_auth import get_client
from .blackboard import BlackboardClient, SessionExpired
from .car import CarData, parse_car
from .config import Config
from .gradebook import fetch_grades, grades_csv
from .grading import StudentGrade
from .rollup import Rollup, approval_markdown, build_rollup, summary_fields
from .rollup_pdf import render_pdf
from .sharepoint import SharePointClient
from .terms import TermLabel, parse_term


@dataclass
class ReviewOutput:
    rollup: Rollup
    grades: list[StudentGrade]
    pdf: bytes
    csv: bytes

    @property
    def folder(self) -> str:
        return f"{self.rollup.term.short}/{_safe(self.rollup.course_code)}"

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
            "No percentage column given. Enter your gradebook's percentage column name in "
            "'Percentage Column' on the course's row, then click Submit again."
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


# ---- SharePoint-driven worker ---------------------------------------------

def _names_from_instructors(text: str) -> list[str]:
    return [re.sub(r"\s*<[^>]*>\s*", "", part).strip() for part in (text or "").split(";") if part.strip()]


def _director_name(fields: dict) -> str:
    email = (fields.get("CourseDirectorEmail") or "").lower()
    for part in (fields.get("Instructors") or "").split(";"):
        if email and email in part.lower():
            return re.sub(r"\s*<[^>]*>\s*", "", part).strip()
    return fields.get("CourseDirectorEmail") or ""


def pick_car_attachment(attachments: list[dict]) -> tuple[dict | None, list[str]]:
    pdfs = [a for a in attachments if a.get("FileName", "").lower().endswith(".pdf")]
    if not pdfs:
        return None, []
    named = [a for a in pdfs if "car" in a["FileName"].lower()]
    choice = (named or pdfs)[0]
    notes = []
    if len(pdfs) > 1:
        notes.append(f"Several PDFs attached; used {choice['FileName']!r} as the CAR.")
    return choice, notes


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Worker:
    def __init__(self, cfg: Config, sp: SharePointClient | None = None, bb: BlackboardClient | None = None):
        self.cfg = cfg
        self.sp = sp or SharePointClient(cfg)
        self._bb = bb
        list_id = self.sp.find_list(cfg.sharepoint.list_name)
        if list_id is None:
            raise RuntimeError(f"List '{cfg.sharepoint.list_name}' not found; run `grade-review setup-list`.")
        self.list_id = list_id
        self.drive_id = self.sp.ensure_library(cfg.sharepoint.library_name)

    @property
    def bb(self) -> BlackboardClient:
        if self._bb is None:
            self._bb = get_client(self.cfg, interactive=False)
        return self._bb

    def pending(self) -> list[dict]:
        return [i for i in self.sp.list_items(self.list_id) if i["fields"].get("Status") == "Submitted"]

    def process(self, item: dict) -> None:
        f = item["fields"]
        item_id = item["id"]
        label = f.get("Title", item_id)
        self.sp.update_item(self.list_id, item_id, {"Status": "Processing", "ProcessingError": ""})
        try:
            term = parse_term(f.get("Term", ""))
            if term is None:
                raise ValueError(f"Can't interpret term {f.get('Term')!r} (expected e.g. 'Spring 2027').")
            pks = [p for p in (f.get("BbCoursePK") or "").split(";") if p]
            if not pks:
                raise ValueError("Row has no Blackboard course (BbCoursePK); re-run sync.")

            attachment, notes = pick_car_attachment(self.sp.attachments(self.list_id, item_id))
            car_bytes = self.sp.download_attachment(attachment["ServerRelativeUrl"]) if attachment else None
            version = int(f.get("SubmissionVersion") or 0) + 1

            out = build_review(
                self.bb, self.cfg,
                term=term,
                course_code=label,
                course_name=f.get("CourseName", ""),
                course_pks=pks,
                section_labels=[s for s in (f.get("BbSections") or "").split(";") if s],
                car_bytes=car_bytes,
                car_filename=attachment["FileName"] if attachment else "",
                instructors=_names_from_instructors(f.get("Instructors", "")),
                course_director=_director_name(f),
                comments=f.get("CourseDirectorComments") or "",
                percent_column=f.get("PercentColumn") or "",
                submission_version=version,
                notes=notes,
            )
            pdf_url = self.sp.upload(self.drive_id, f"{out.folder}/{out.pdf_name}", out.pdf, "application/pdf")
            csv_url = self.sp.upload(self.drive_id, f"{out.folder}/{out.csv_name}", out.csv, "text/csv")
            self.sp.update_item(self.list_id, item_id, {
                **summary_fields(out.rollup),
                "RollupPDF": pdf_url,
                "GradebookCSV": csv_url,
                "ApprovalSummary": approval_markdown(out.rollup, pdf_url, csv_url, f.get("BbCourseURL", "")),
                "SubmissionVersion": version,
                "LastProcessed": _now(),
                "ProcessingError": "",
                "Status": "Instructor Review",   # Power Automate approval flow starts here
            })
            print(f"  {label}: done (v{version}, {out.rollup.summary.n} students, {len(out.rollup.warnings)} note(s))")
        except SessionExpired:
            self.sp.update_item(self.list_id, item_id, {"Status": "Submitted"})  # retry after re-login
            raise
        except Exception as e:
            traceback.print_exc()
            self.sp.update_item(self.list_id, item_id, {"Status": "Error", "ProcessingError": f"{type(e).__name__}: {e}"[:4000]})
            print(f"  {label}: ERROR {e}")

    def run_once(self, item_id: str | None = None) -> int:
        items = [self.sp.get_item(self.list_id, item_id)] if item_id else self.pending()
        for item in items:
            self.process(item)
        return len(items)

    def run_forever(self) -> None:
        interval = self.cfg.worker.poll_seconds
        print(f"Watching '{self.cfg.sharepoint.list_name}' every {interval}s for submitted courses. Ctrl+C to stop.")
        while True:
            try:
                n = self.run_once()
                if n:
                    print(f"{datetime.now():%H:%M} processed {n} course(s)")
            except SessionExpired:
                self._bb = None
                print(f"{datetime.now():%H:%M} Blackboard session expired and silent re-login failed. "
                      "Run `grade-review login` in another window; will retry.")
            except Exception as e:  # network blips etc. shouldn't kill the worker
                print(f"{datetime.now():%H:%M} worker error: {e}")
            time.sleep(interval)
