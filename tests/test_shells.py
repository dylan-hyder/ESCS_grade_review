"""Merged parent shells: read grades from the parent, not from its child sections."""

from grade_review.blackboard import Person
from grade_review.gradebook import fetch_grades, plan_shells


def _ids(prefix, n, start=0):
    return {f"{prefix}{i}" for i in range(start, start + n)}


def test_parent_covers_children_like_cs210():
    m1a, m3a, t5a = _ids("a", 19), _ids("b", 14), _ids("c", 23)
    rosters = {"COMPSCI210": m1a | m3a | t5a, "COMPSCI210-M1A": m1a, "COMPSCI210-M3A": m3a, "COMPSCI210-T5A": t5a}
    plan = plan_shells(rosters)
    assert plan.read == ["COMPSCI210"]
    assert sorted(plan.children["COMPSCI210"]) == ["COMPSCI210-M1A", "COMPSCI210-M3A", "COMPSCI210-T5A"]


def test_independent_shell_outside_parent_is_also_read_like_cs471():
    m3a, t2a, ind = _ids("a", 21), _ids("b", 21), _ids("z", 3)
    rosters = {"COMPSCI471": m3a | t2a, "COMPSCI471-800": ind, "COMPSCI471-M3A": m3a, "COMPSCI471-T2A": t2a}
    assert plan_shells(rosters).read == ["COMPSCI471", "COMPSCI471-800"]


def test_empty_and_identical_shells():
    same = _ids("a", 5)
    plan = plan_shells({"P": same, "C": set(same), "E": set()})
    assert plan.read == ["P"] and plan.children == {"P": ["C"]} and plan.empty == ["E"]


def test_partial_overlap_reads_both():
    plan = plan_shells({"A": {"x", "y"}, "B": {"y", "z"}})
    assert plan.read == ["A", "B"]


class FakeBB:
    """Parent has the department columns; child sections have none (as in Ultra merged courses)."""
    ROSTERS = {"_p": ["s1", "s2", "s3"], "_c1": ["s1", "s2"], "_c2": ["s3"], "_x": ["s9"]}
    PCT = {"s1": 95.0, "s2": 81.0, "s3": 72.0, "s9": 88.0}
    LET = {"s1": "A", "s2": "B-", "s3": "C-", "s9": "B+"}

    def course_members(self, pk, roles=None):
        return [Person(u, "F", f"L{u}", role="Student", user_id=u) for u in self.ROSTERS[pk]] +                [Person("prof", "P", "Prof", role="Instructor", user_id="prof")]

    def gradebook_columns(self, pk):
        if pk in ("_c1", "_c2"):
            return [{"id": "x", "name": "Lab 1"}]
        return [{"id": "cp", "name": "Final Percentage"}, {"id": "cl", "name": "Final Letter Grade"}]

    def column_grades(self, pk, col, expected=0):
        if col == "cp":
            return [{"userId": u, "displayGrade": {"scaleType": "Percent", "score": self.PCT[u]}} for u in self.ROSTERS[pk]]
        return [{"userId": u, "displayGrade": {"text": self.LET[u]}} for u in self.ROSTERS[pk]]


def test_fetch_grades_reads_parent_and_independent_shell_only():
    shells = [("_p", "CS210"), ("_c1", "CS210-M1A"), ("_c2", "CS210-M3A"), ("_x", "CS210-800")]
    pull = fetch_grades(FakeBB(), shells, "Final Percentage", "Final Letter Grade")
    assert [(g.username, g.letter) for g in pull.grades] == [("s1", "A"), ("s2", "B-"), ("s3", "C-"), ("s9", "B+")]
    assert pull.notes == []
    assert pull.sources == ["CS210 (merged parent of 2 section(s))", "CS210-800"]


def _cfg(**bb):
    from grade_review.config import BlackboardConfig, Config, SharePointConfig
    return Config(BlackboardConfig(base_url="https://bb", username="me", **bb), SharePointConfig())


def test_build_review_uses_row_percent_column_and_overall_grade_letter():
    import pytest
    from grade_review.terms import parse_term
    from grade_review.worker import build_review

    class OverallGradeBB(FakeBB):
        def gradebook_columns(self, pk):
            return [{"id": "cp", "name": "Final Grade"}, {"id": "cl", "name": "Overall Grade"}]

    shells = dict(course_pks=["_p"], section_labels=["CS210"])
    out = build_review(OverallGradeBB(), _cfg(), term=parse_term("Fall 2026"), course_code="CS210",
                       course_name="x", percent_column="Final Grade", **shells)
    assert out.rollup.summary.n == 3
    assert out.rollup.grade_columns == ["Final Grade", "Overall Grade"]

    with pytest.raises(ValueError, match="Percentage Column"):
        build_review(OverallGradeBB(), _cfg(), term=parse_term("Fall 2026"), course_code="CS210", course_name="x", **shells)
    with pytest.raises(Exception, match="no percentage column named 'Final %'.*Columns found: 'Final Grade'"):
        build_review(OverallGradeBB(), _cfg(), term=parse_term("Fall 2026"), course_code="CS210",
                     course_name="x", percent_column="Final %", **shells)


def test_letter_column_showing_percent_is_a_clear_error():
    import pytest
    from grade_review.gradebook import check_letter_display
    pct = [{"displayGrade": {"scaleType": "Percent", "score": 91.0}}] * 3
    with pytest.raises(ValueError, match="showing percentages"):
        check_letter_display(pct, "Overall Grade")
    check_letter_display([{"displayGrade": {"scaleType": "Tabular", "text": "A"}}], "Overall Grade")
    check_letter_display([], "Overall Grade")


def test_non_pdf_car_is_reported():
    from grade_review.worker import pick_car_attachment
    choice, notes = pick_car_attachment([{"FileName": "CS110 CAR.docx"}])
    assert choice is None and "must be a PDF" in notes[0]
    assert pick_car_attachment([]) == (None, [])
