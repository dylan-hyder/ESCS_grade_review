"""Combine Blackboard grades + CAR history into one roll-up for review."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime

from .car import CarData, HistoryPoint, normalize_course_code
from .grading import LETTERS, GradeSummary, StudentGrade, summarize
from .terms import TermLabel

HISTORY_OFFERINGS = 5


@dataclass
class Rollup:
    course_code: str
    course_name: str
    term: TermLabel
    summary: GradeSummary
    history: list[HistoryPoint]                # prior offerings, oldest first
    instructors: list[str] = field(default_factory=list)
    course_director: str = ""
    grade_columns: list[str] = field(default_factory=list)
    grade_sources: list[str] = field(default_factory=list)   # Blackboard shells read
    comments: str = ""
    submission_version: int = 1
    car_term: TermLabel | None = None
    # Letter-grade counts of the previous offering, from the CAR (empty if not available).
    prior_distribution: dict[str, int] = field(default_factory=dict)
    prior_term: TermLabel | None = None
    warnings: list[str] = field(default_factory=list)
    generated_at: datetime = field(default_factory=datetime.now)

    @property
    def previous(self) -> HistoryPoint | None:
        return self.history[-1] if self.history else None

    @property
    def prior_mean(self) -> float | None:
        return statistics.fmean(p.gpa for p in self.history) if self.history else None

    @property
    def gpa_change(self) -> float | None:
        if self.previous is None or self.summary.avg_gpa is None:
            return None
        return self.summary.avg_gpa - self.previous.gpa

    def prior_share(self, letter: str) -> float | None:
        """Fraction of the previous offering's students who earned `letter` (None without CAR data)."""
        total = sum(self.prior_distribution.get(k, 0) for k in LETTERS)
        return self.prior_distribution.get(letter, 0) / total if total else None

    @property
    def title(self) -> str:
        return f"{self.course_code} | {self.term.short}"


def select_history(car: CarData | None, current: TermLabel, n: int = HISTORY_OFFERINGS) -> list[HistoryPoint]:
    if car is None:
        return []
    return [p for p in car.all_gpa_points() if p.term < current][-n:]


def build_rollup(
    *,
    course_code: str,
    course_name: str,
    term: TermLabel,
    grades: list[StudentGrade],
    car: CarData | None,
    instructors: list[str] | None = None,
    course_director: str = "",
    grade_columns: list[str] | None = None,
    grade_sources: list[str] | None = None,
    comments: str = "",
    submission_version: int = 1,
    notes: list[str] | None = None,
) -> Rollup:
    summary = summarize(grades)
    warnings: list[str] = list(notes or [])

    if not grades:
        warnings.append("No enrolled students were found in Blackboard.")
    if summary.ungraded:
        names = "; ".join(summary.ungraded[:10]) + (" ..." if len(summary.ungraded) > 10 else "")
        warnings.append(f"{len(summary.ungraded)} student(s) have no final grade: {names}")
    if summary.other_grades:
        others = ", ".join(f"{k} x{v}" for k, v in sorted(summary.other_grades.items()))
        # anything Blackboard shows that isn't A..F (IC, IU, W, a stray "93.5" in the letter column...)
        warnings.append(f"Non-standard grades excluded from GPA: {others}")

    prior_distribution: dict[str, int] = {}
    if car is None:
        warnings.append("No CAR PDF, so the historical GPA trend and previous grade breakout are unavailable.")
    else:
        warnings.extend(f"CAR: {w}" for w in car.warnings)
        if car.course_code and normalize_course_code(car.course_code) != normalize_course_code(course_code):
            warnings.append(f"Attached CAR is for {car.course_code}, not {course_code}.")
        if car.term and car.term == term:
            # The CAR is for this same offering: cross-check its numbers against Blackboard.
            if car.students is not None and car.students != summary.n:
                warnings.append(f"CAR reports {car.students} students; Blackboard has {summary.n}.")
            if car.avg_gpa is not None and summary.avg_gpa is not None and abs(car.avg_gpa - summary.avg_gpa) > 0.01:
                warnings.append(f"CAR average GPA {car.avg_gpa:.2f} differs from Blackboard {summary.avg_gpa:.3f}.")
            for letter in LETTERS:
                if car.distribution and car.distribution.get(letter, 0) != summary.distribution.get(letter, 0):
                    warnings.append("CAR grade distribution does not match Blackboard.")
                    break
        elif car.term and car.term > term:
            warnings.append(f"Attached CAR is from a later term ({car.term.long}).")
        elif car.term and car.distribution:
            prior_distribution = {k: v for k, v in car.distribution.items() if k in LETTERS}

    return Rollup(
        course_code=course_code,
        course_name=course_name,
        term=term,
        summary=summary,
        history=select_history(car, term),
        instructors=instructors or [],
        course_director=course_director,
        grade_columns=grade_columns or [],
        grade_sources=grade_sources or [],
        comments=comments,
        submission_version=submission_version,
        car_term=car.term if car else None,
        prior_distribution=prior_distribution,
        prior_term=car.term if prior_distribution else None,
        warnings=warnings,
    )


# ---- formatting shared by the PDF and the approval text -------------------

def fmt_pct(x: float | None, digits: int = 2) -> str:
    return "—" if x is None else f"{x:.{digits}f}%"


def fmt_gpa(x: float | None) -> str:
    return "—" if x is None else f"{x:.3f}"


def fmt_change(x: float | None) -> str:
    return "—" if x is None else f"{x:+.3f}"


def summary_fields(r: Rollup) -> dict:
    """Numbers written onto the SharePoint row (dashboard + approval flow)."""
    s = r.summary

    def rnd(x, d):
        return None if x is None else round(x, d)

    return {
        "Students": s.n,
        "CourseMean": rnd(s.mean, 2),
        "AvgGPA": rnd(s.avg_gpa, 3),
        "StdDev": rnd(s.std, 2),
        "DFRate": rnd(None if s.df_rate is None else s.df_rate * 100, 2),
        "PrevGPA": rnd(r.previous.gpa if r.previous else None, 3),
        "GPAChange": rnd(r.gpa_change, 3),
    }


def approval_markdown(r: Rollup, pdf_url: str = "", csv_url: str = "", bb_url: str = "") -> str:
    """Text for the Power Automate approval 'Details' field (Approvals support basic markdown)."""
    s = r.summary
    dist = " · ".join(f"{k} {s.distribution.get(k, 0)}" for k in LETTERS)
    lines = [
        f"**{r.course_code} | {r.term.short} final grades** (submission version {r.submission_version})",
        "",
        f"- **Students:** {s.n}",
        f"- **Course mean:** {fmt_pct(s.mean)}",
        f"- **Average GPA:** {fmt_gpa(s.avg_gpa)}",
        f"- **Std. deviation:** {'—' if s.std is None else f'{s.std:.2f} pp'}",
        f"- **D/F rate:** {fmt_pct(None if s.df_rate is None else s.df_rate * 100)}",
        "",
        f"**Distribution:** {dist}",
        "",
    ]
    if r.previous:
        lines += [
            f"**GPA trend:** previous ({r.previous.term.short}) {fmt_gpa(r.previous.gpa)}, "
            f"prior {len(r.history)} offerings mean {fmt_gpa(r.prior_mean)}, "
            f"change {fmt_change(r.gpa_change)}",
            "",
        ]
    if r.warnings:
        lines += ["**Review notes:**"] + [f"- {w}" for w in r.warnings] + [""]
    if r.comments:
        lines += [f"**Course director comments:** {r.comments}", ""]
    links = [f"[{label}]({url})" for label, url in
             (("Grade roll-up (PDF)", pdf_url), ("Gradebook (CSV)", csv_url), ("Blackboard course", bb_url)) if url]
    if links:
        lines.append(" | ".join(links))
    return "\n".join(lines).strip()
