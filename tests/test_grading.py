import pytest

from grade_review.gradebook import find_column, grades_csv, merge_sections, read_letter, read_percent
from grade_review.grading import StudentGrade, summarize
from grade_review.terms import TermLabel, decode_term_code, parse_term


def _grades_from_distribution(dist: dict[str, int]) -> list[StudentGrade]:
    out = []
    for letter, count in dist.items():
        out += [StudentGrade(f"L{letter}{i}", "F", "u", 85.0, letter) for i in range(count)]
    return out


def test_gpa_matches_cs212_car():
    s = summarize(_grades_from_distribution({"A": 9, "A-": 4, "B+": 3, "B": 15, "B-": 1, "C+": 1, "D": 1}))
    assert s.n == 34
    # True GPA is 3.2853; the CAR reports it truncated to 3.28.
    assert round(s.avg_gpa, 4) == 3.2853
    assert int(s.avg_gpa * 100) / 100 == 3.28


def test_gpa_and_df_rate_match_prototype():
    s = summarize(_grades_from_distribution(
        {"A": 83, "A-": 15, "B+": 6, "B": 16, "B-": 7, "C+": 4, "C": 8, "C-": 0, "D": 3, "F": 0}))
    assert s.n == 142
    assert round(s.avg_gpa, 3) == 3.538
    assert round(s.df_rate * 100, 2) == 2.11


def test_summary_separates_incompletes_and_missing():
    grades = [
        StudentGrade("A", "x", "a", 95, "A"),
        StudentGrade("B", "x", "b", 85, "B"),
        StudentGrade("C", "x", "c", None, "IC"),
        StudentGrade("D", "y", "d", None, ""),
    ]
    s = summarize(grades)
    assert s.n == 2
    assert s.mean == 90
    assert s.other_grades == {"IC": 1}
    assert s.ungraded == ["D, y"]


def test_read_percent_and_letter():
    col = {"id": "1", "score": {"possible": 200}}
    assert read_percent({"displayGrade": {"scaleType": "Percent", "score": 91.25}}, col) == 91.25
    assert read_percent({"score": 150}, col) == 75.0
    assert read_percent({"text": "88.5%"}, {"id": "2"}) == 88.5
    assert read_percent(None, col) is None
    assert read_letter({"displayGrade": {"scaleType": "Tabular", "text": "A-"}}) == "A-"
    assert read_letter({"text": " IC "}) == "IC"
    assert read_letter(None) == ""


def test_find_column_by_department_name():
    cols = [{"id": "1", "name": "PEX 1"}, {"id": "2", "name": "Final Percentage"}, {"id": "3", "name": "final letter grade"}]
    assert find_column(cols, "Final Letter Grade", "letter")["id"] == "3"
    with pytest.raises(Exception, match="no percentage column named 'Overall'.*PEX 1"):
        find_column(cols, "Overall", "percentage")


def test_merge_sections_counts_students_once():
    parent = [StudentGrade("Doe", "Jane", "JDOE", 91.0, "A-", "COMPSCI110"),
              StudentGrade("Roe", "Rich", "rroe", 80.0, "B-", "COMPSCI110")]
    child = [StudentGrade("Doe", "Jane", "jdoe", 91.0, "A-", "COMPSCI110-KBRAUN"),
             StudentGrade("Roe", "Rich", "rroe", 79.0, "C+", "COMPSCI110-KBRAUN"),
             StudentGrade("Ann", "Al", "aann", 85.0, "B", "COMPSCI110-KBRAUN")]
    grades, notes = merge_sections([parent, child])
    assert [g.username for g in grades] == ["aann", "JDOE", "rroe"]
    assert len(notes) == 1 and "Roe, Rich" in notes[0] and "B- vs C+" in notes[0]


def test_csv_columns():
    data = grades_csv([StudentGrade("Roe", "Rich", "rr", None, "", "CS110-T1A"),
                       StudentGrade("Doe", "Jane", "jd", 91.234, "A-", "CS110-T1A", "Q", 671.5, 736.0)])
    lines = data.decode("utf-8-sig").splitlines()
    assert lines == ["CourseID,Last Name,First Name,Middle Name,Overall Grade,Score,Percentage",
                     "CS110-T1A,Doe,Jane,Q,A-,671.50 / 736,91.23", "CS110-T1A,Roe,Rich,,,,"]


def test_read_points_from_blackboard_grades():
    from grade_review.gradebook import fmt_points, read_points
    # Real shapes from a Blackboard Ultra calculated Overall Grade / Final Percent pair.
    letter = {"displayGrade": {"scaleType": "Tabular", "score": 618.07561, "possible": 736.0, "text": "B"}}
    pct = {"displayGrade": {"scaleType": "Percent", "score": 83.97766, "possible": 736.0}}
    assert read_points(letter, pct) == (618.07561, 736.0)
    earned, possible = read_points({"displayGrade": None}, pct)        # letter column has no points
    assert possible == 736.0 and abs(earned - 618.0756) < 0.001
    assert read_points(None, None) == (None, None)
    assert fmt_points(618.07561, 736.0) == "618.08 / 736"
    assert fmt_points(10, 12.5) == "10.00 / 12.50" and fmt_points(None, 736) == ""


@pytest.mark.parametrize("text,short", [
    ("Spring 2026", "S26"), ("Fall '24", "F24"), ("2026 Fall", "F26"), ("2026FA", "F26"),
    ("26F", "F26"), ("S27", "S27"), ("Summer 2025", "U25"), ("Spring 2026 (Cadet Wing)", "S26"),
])
def test_parse_term(text, short):
    assert parse_term(text).short == short


def test_term_ordering():
    assert TermLabel.of("spring", 2026) < TermLabel.of("summer", 2026) < TermLabel.of("fall", 2026) < TermLabel.of("spring", 2027)
    assert parse_term("Orientation") is None


def test_decode_term_code():
    assert decode_term_code("202620-G-DFCS-COMPSCI471-800").long == "Fall 2026"     # Blackboard: "2026 FALL"
    assert decode_term_code("202730-G-DFCS-COMPSCI110-KBRAUN").long == "Spring 2027"  # Blackboard: "Spring 2027"
    assert decode_term_code("202610-X").long == "Summer 2026"
    assert decode_term_code("COMPSCI110") is None
    assert decode_term_code("202699-G-DFCS-X") is None


def test_students_are_labelled_with_their_own_section():
    from grade_review.blackboard import Person
    from grade_review.gradebook import fetch_course_grades

    class BB:
        def gradebook_columns(self, pk):
            return [{"id": "p", "name": "Final Percent"}, {"id": "l", "name": "Overall Grade"}]

        def column_grades(self, pk, col, expected=0):
            if col == "p":
                return [{"userId": u, "displayGrade": {"scaleType": "Percent", "score": 90.0}} for u in ("a", "b")]
            return [{"userId": u, "displayGrade": {"scaleType": "Tabular", "text": "A-"}} for u in ("a", "b")]

        def section_course_ids(self, pk, wanted=()):
            return {"_9_1": "202620-G-DFCS-COMPSCI110-T6C"}

    students = [Person("a", "Ann", "Ames", role="Student", user_id="a", middle_name="Q", child_course_pk="_9_1"),
                Person("b", "Bo", "Burr", role="Student", user_id="b")]       # enrolled in the parent itself
    rows = fetch_course_grades(BB(), "_1_1", students, "Final Percent", "Overall Grade", "202620-G-DFCS-COMPSCI110")
    assert [(r.section, r.middle_name) for r in rows] == [
        ("202620-G-DFCS-COMPSCI110-T6C", "Q"), ("202620-G-DFCS-COMPSCI110", "")]
