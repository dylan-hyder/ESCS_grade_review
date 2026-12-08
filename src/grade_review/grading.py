"""Letter grades, GPA points and the course statistics shown in the roll-up."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

LETTERS = ["A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D", "F"]

# Verified against real data: reproduces the CS212 S26 CAR (3.28) and the
# CS 330 prototype (3.538).
GPA_POINTS = {
    "A": 4.0, "A-": 3.7, "B+": 3.3, "B": 3.0, "B-": 2.7,
    "C+": 2.3, "C": 2.0, "C-": 1.7, "D": 1.0, "F": 0.0,
}


@dataclass
class StudentGrade:
    last_name: str
    first_name: str
    username: str
    percent: float | None
    letter: str
    section: str = ""          # Course ID of the student's own section (merged courses: the child shell)
    middle_name: str = ""
    points: float | None = None    # points earned, as Blackboard's gradebook shows them
    possible: float | None = None  # points possible for this student (exempt items drop out)


@dataclass
class GradeSummary:
    n: int                                   # students with a standard letter grade
    mean: float | None                       # course mean, percent
    std: float | None                        # sample std dev, percentage points
    avg_gpa: float | None
    df_rate: float | None                    # (D + F) / n, as a fraction
    distribution: dict[str, int] = field(default_factory=dict)
    other_grades: dict[str, int] = field(default_factory=dict)   # e.g. IC / IU
    ungraded: list[str] = field(default_factory=list)           # names with no final grade


def summarize(grades: list[StudentGrade]) -> GradeSummary:
    dist = {letter: 0 for letter in LETTERS}
    other: dict[str, int] = {}
    ungraded: list[str] = []
    graded: list[StudentGrade] = []

    for g in grades:
        letter = (g.letter or "").strip().upper()
        if letter in GPA_POINTS:
            dist[letter] += 1
            graded.append(g)
        elif letter:
            other[letter] = other.get(letter, 0) + 1
        else:
            ungraded.append(f"{g.last_name}, {g.first_name}")

    n = len(graded)
    pcts = [g.percent for g in graded if g.percent is not None]
    return GradeSummary(
        n=n,
        mean=statistics.fmean(pcts) if pcts else None,
        std=statistics.stdev(pcts) if len(pcts) > 1 else None,
        avg_gpa=statistics.fmean(GPA_POINTS[g.letter.strip().upper()] for g in graded) if n else None,
        df_rate=(dist["D"] + dist["F"]) / n if n else None,
        distribution=dist,
        other_grades=other,
        ungraded=ungraded,
    )
