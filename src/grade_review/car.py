"""Parse a Course Assessment Report (CAR) PDF for the numbers grade review needs.

We use the header (course, term, course director), section 4 (final grade
distribution) and the "Average GPA for last five offerings" table, which
together give the historical GPA trend. Tables are read by their row labels;
if table extraction fails, text patterns are used as a fallback.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .grading import LETTERS
from .terms import TermLabel, parse_term


@dataclass
class HistoryPoint:
    term: TermLabel
    gpa: float
    source: str = "CAR"


@dataclass
class CarData:
    course_code: str = ""
    course_title: str = ""
    term: TermLabel | None = None
    course_director: str = ""
    other_instructors: str = ""
    students: int | None = None
    mean: float | None = None
    avg_gpa: float | None = None
    std: float | None = None
    sections: int | None = None
    distribution: dict[str, int] = field(default_factory=dict)
    history: list[HistoryPoint] = field(default_factory=list)   # the "last five offerings" table
    warnings: list[str] = field(default_factory=list)

    def all_gpa_points(self) -> list[HistoryPoint]:
        """The CAR's own offering plus its history table, oldest first, de-duplicated."""
        points = {p.term: p for p in self.history}
        if self.term and self.avg_gpa is not None:
            points[self.term] = HistoryPoint(self.term, self.avg_gpa, "CAR")
        return sorted(points.values(), key=lambda p: p.term)


def _norm(cell) -> str:
    return " ".join(str(cell or "").split()).lower()


def _num(text) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", str(text or "").replace(",", ""))
    return float(m.group()) if m else None


def normalize_course_code(code: str) -> str:
    return re.sub(r"[\s\-_]", "", code or "").upper()


def _parse_header(text: str, car: CarData) -> None:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        m = re.match(r"COURSE ASSESSMENT REPORT (?:ON|FOR)\s+(.+)", line, re.I)
        if m:
            car.course_code = m.group(1).strip()
            following = lines[i + 1 : i + 4]
            for ln in following:
                term = parse_term(ln)
                if term:
                    car.term = term
                    break
                if not car.course_title:
                    car.course_title = ln
            break
    m = re.search(r"COURSE DIRECTOR:\s*(.+)", text)
    if m:
        car.course_director = m.group(1).strip()
    m = re.search(r"OTHER INSTRUCTORS?:\s*(.+)", text)
    if m:
        car.other_instructors = m.group(1).strip()


_STAT_LABELS = {
    "number of students": "students",
    "course mean": "mean",
    "avg gpa": "avg_gpa",
    "average gpa": "avg_gpa",
    "standard deviation": "std",
    "number of sections": "sections",
}


def _parse_tables(tables: list[list[list]], car: CarData) -> None:
    for table in tables:
        if not table:
            continue
        header = _norm(table[0][0]) if table[0] else ""
        if "semester" in header or "term" == header:
            for row in table[1:]:
                term, gpa = parse_term(_norm(row[0])), _num(row[1] if len(row) > 1 else None)
                if term and gpa is not None:
                    car.history.append(HistoryPoint(term, gpa))
            continue
        grade_row = None
        for row in table:
            if not row:
                continue
            label = _norm(row[0])
            if label in _STAT_LABELS and len(row) > 1:
                value = _num(row[1])
                if value is not None:
                    setattr(car, _STAT_LABELS[label], int(value) if label.startswith("number") else value)
            elif label == "grades":
                grade_row = [str(c or "").strip().upper() for c in row[1:]]
            elif label == "number earning" and grade_row:
                for letter, count in zip(grade_row, row[1:]):
                    if letter in LETTERS and _num(count) is not None:
                        car.distribution[letter] = int(_num(count))


def _parse_text_fallback(text: str, car: CarData) -> None:
    flat = " ".join(text.split())
    patterns = {
        "students": r"Number of\s+(?:Students\s+)?(\d+)\s*(?:Students)?",
        "mean": r"Course\s+(?:Mean\s+)?([\d.]+)%\s*(?:Mean)?",
        "avg_gpa": r"Avg GPA\s+([\d.]+)",
        "std": r"Standard\s+(?:Deviation\s+)?([\d.]+)%",
    }
    for attr, pat in patterns.items():
        if getattr(car, attr) is None:
            m = re.search(pat, flat, re.I)
            if m:
                setattr(car, attr, int(m.group(1)) if attr == "students" else float(m.group(1)))
    if not car.distribution:
        # Some CARs' section-4 table doesn't extract as cells; the text still reads
        # "Grades A A- B+ ... F Number 127 23 ... 7 Earning".
        m = re.search(r"Grades\s+((?:[A-DF][+-]?\s+)+)Number\s+(?:Earning\s+)?((?:\d+\s+)*\d+)", flat)
        if m:
            letters, counts = m.group(1).split(), m.group(2).split()
            if len(letters) == len(counts) and set(letters) <= set(LETTERS):
                car.distribution = {k: int(v) for k, v in zip(letters, counts)}
    if not car.history:
        for m in re.finditer(r"^\s*((?:Spring|Summer|Fall)\s+\d{4})\s+(\d\.\d+)\s*$", text, re.I | re.M):
            car.history.append(HistoryPoint(parse_term(m.group(1)), float(m.group(2))))


def parse_car_content(text: str, tables: list[list[list]]) -> CarData:
    car = CarData()
    _parse_header(text, car)
    _parse_tables(tables, car)
    _parse_text_fallback(text, car)
    if not car.course_code:
        car.warnings.append("CAR header (course code) not found; is this a Course Assessment Report?")
    if car.term is None:
        car.warnings.append("CAR term not found in header.")
    if car.avg_gpa is None:
        car.warnings.append("CAR average GPA (section 4) not found.")
    if not car.distribution:
        car.warnings.append("CAR grade distribution (section 4, 'Number Earning') not found.")
    if not car.history:
        car.warnings.append("CAR 'Average GPA for last five offerings' table not found.")
    return car


def parse_car(source: str | Path | bytes, max_pages: int = 4) -> CarData:
    """Parse a CAR from a file path or the PDF's bytes."""
    import io

    import pdfplumber

    texts, tables = [], []
    with pdfplumber.open(io.BytesIO(source) if isinstance(source, bytes) else str(source)) as pdf:
        for page in pdf.pages[:max_pages]:
            texts.append(page.extract_text() or "")
            tables.extend(page.extract_tables() or [])
    return parse_car_content("\n".join(texts), tables)
