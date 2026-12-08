"""Build grade reviews: Blackboard grades + CAR -> roll-up PDF, gradebook CSV, tracker update.

`build_review` is the core and needs only Blackboard (used by the local
`grade-review rollup` command). `Worker` wraps it for SharePoint: it picks up
rows with Status = Submitted (through the Power Automate bridge), saves the
outputs into the OneDrive-synced library, and hands the row to the approval
flow by setting Status = Instructor Review.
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
from .sharepoint import SharePoint
from .terms import TermLabel, parse_term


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


def course_label(fields: dict) -> str:
    key = str(fields.get("SyncKey") or "").rpartition("|")[2].strip()
    return key or str(fields.get("Title") or fields.get("Id") or "").strip()


def pick_car_attachment(attachments: list[dict]) -> tuple[dict | None, list[str]]:
    pdfs = [a for a in attachments if a.get("FileName", "").lower().endswith(".pdf")]
    if not pdfs:
        others = ", ".join(repr(a.get("FileName", "")) for a in attachments)
        return None, ([f"The attached CAR must be a PDF; {others} could not be used. "
                       f"Save the CAR as PDF, attach it and Submit again to include the GPA trend."]
                      if attachments else [])
    named = [a for a in pdfs if "car" in a["FileName"].lower()]
    choice = (named or pdfs)[0]
    notes = []
    if len(pdfs) > 1:
        notes.append(f"Several PDFs attached; used {choice['FileName']!r} as the CAR.")
    return choice, notes


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


ITEM_SELECT = [
    "Id", "Title", "Term", "CourseName", "Instructors", "CourseDirectorEmail", "CourseDirectorComments",
    "PercentColumn", "BbCourseURL", "BbCoursePK", "BbSections", "SubmissionVersion", "SyncKey",
    "AttachmentFiles", "CourseDirector/Title",
]
ITEM_EXPAND = ["AttachmentFiles", "CourseDirector"]


class Worker:
    """Process Submitted rows. Each pass = 3 bridge round trips, however many rows are waiting."""

    def __init__(self, cfg: Config, sp: SharePoint | None = None, bb: BlackboardClient | None = None, log=print):
        self.cfg = cfg
        self.sp = sp or SharePoint(cfg, progress=log)
        self._bb = bb
        self.log = log

    @property
    def bb(self) -> BlackboardClient:
        if self._bb is None:
            self._bb = get_client(self.cfg, interactive=False)
        return self._bb

    def pending(self, item_id: str | None = None) -> list[dict]:
        flt = f"Id eq {int(item_id)}" if item_id else "Status eq 'Submitted'"
        return self.sp.items(ITEM_SELECT, filter=flt, expand=ITEM_EXPAND)

    def run_once(self, item_id: str | None = None) -> int:
        items = self.pending(item_id)
        if not items:
            return 0

        # Round trip 2: claim the rows (Status = Processing) and download their CARs.
        requests, cars = [], {}
        for it in items:
            requests.append(self.sp.update_item_req(it["Id"], {"Status": "Processing", "ProcessingError": ""}))
            attachment, notes = pick_car_attachment(it.get("AttachmentFiles") or [])
            slot = None
            if attachment:
                slot = len(requests)
                requests.append(self.sp.file_req(attachment["ServerRelativeUrl"]))
            cars[it["Id"]] = (slot, attachment, notes)
        responses = self.sp.run(requests, check=False)

        # Build each review locally, then round trip 3: write all results.
        updates, done = [], set()
        try:
            for it in items:
                slot, attachment, notes = cars[it["Id"]]
                car_bytes = None
                if slot is not None:
                    if responses[slot].ok:
                        car_bytes = responses[slot].content()
                    else:
                        notes = notes + [f"Could not download the attached CAR {attachment['FileName']!r}: "
                                         f"{responses[slot].error_text()}"]
                updates.append(self.process(it, car_bytes, attachment, notes))
                done.add(it["Id"])
        except SessionExpired:
            # Put everything not yet built back in the queue for after re-login.
            updates += [self.sp.update_item_req(it["Id"], {"Status": "Submitted"}) for it in items if it["Id"] not in done]
            self.sp.run(updates, check=False)
            raise
        self.sp.run(updates)
        return len(items)

    def process(self, it: dict, car_bytes: bytes | None, attachment: dict | None, notes: list[str]) -> dict:
        """Build one review; returns the SharePoint update request (success or error)."""
        # The course key comes from SyncKey ("<term>|CS110"), which only sync writes; Title is
        # editable by people and flows, so it is only a fallback.
        label = course_label(it)
        try:
            term = parse_term(it.get("Term") or "")
            if term is None:
                raise ValueError(f"Can't interpret term {it.get('Term')!r} (expected e.g. 'Fall 2026').")
            pks = [p for p in (it.get("BbCoursePK") or "").split(";") if p]
            if not pks:
                raise ValueError("Row has no Blackboard course (Blackboard Course PK); re-run sync.")
            version = int(it.get("SubmissionVersion") or 0) + 1
            people = it.get("CourseDirector") or []
            people = people if isinstance(people, list) else [people]
            director = ", ".join(p.get("Title", "") for p in people if p.get("Title")) or _director_name(it)

            out = build_review(
                self.bb, self.cfg,
                term=term,
                course_code=label,
                course_name=it.get("CourseName") or "",
                course_pks=pks,
                section_labels=[s for s in (it.get("BbSections") or "").split(";") if s],
                car_bytes=car_bytes,
                car_filename=attachment["FileName"] if attachment else "",
                instructors=_names_from_instructors(it.get("Instructors") or ""),
                course_director=director,
                comments=it.get("CourseDirectorComments") or "",
                percent_column=it.get("PercentColumn") or "",
                submission_version=version,
                notes=notes,
            )
            pdf_url = self.sp.write_file(f"{out.folder}/{out.pdf_name}", out.pdf)
            csv_url = self.sp.write_file(f"{out.folder}/{out.csv_name}", out.csv)
            self.log(f"  {label}: done (v{version}, {out.rollup.summary.n} students, {len(out.rollup.warnings)} note(s))")
            return self.sp.update_item_req(it["Id"], {
                **summary_fields(out.rollup),
                "RollupPDF": pdf_url,
                "GradebookCSV": csv_url,
                "ApprovalSummary": approval_markdown(out.rollup, pdf_url, csv_url, it.get("BbCourseURL") or ""),
                "SubmissionVersion": version,
                "LastProcessed": _now(),
                "ProcessingError": "",
                "Status": "Instructor Review",   # Power Automate approval flow starts here
            })
        except SessionExpired:
            raise
        except Exception as e:
            traceback.print_exc()
            self.log(f"  {label}: ERROR {e}")
            return self.sp.update_item_req(it["Id"], {"Status": "Error", "ProcessingError": f"{type(e).__name__}: {e}"[:4000]})

    def run_forever(self) -> None:
        interval = self.cfg.worker.poll_seconds
        self.log(f"Watching '{self.cfg.sharepoint.list_name}' every {interval}s for submitted courses. Ctrl+C to stop.")
        while True:
            try:
                n = self.run_once()
                if n:
                    self.log(f"{datetime.now():%H:%M} processed {n} course(s)")
            except SessionExpired:
                self._bb = None
                self.log(f"{datetime.now():%H:%M} Blackboard session expired and silent re-login failed. "
                         "Run `grade-review login` in another window; will retry.")
            except Exception as e:  # network blips, bridge timeouts etc. shouldn't kill the worker
                self.log(f"{datetime.now():%H:%M} worker error: {e}")
            time.sleep(interval)
