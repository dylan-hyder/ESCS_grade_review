from grade_review.car import CarData, HistoryPoint
from grade_review.grading import StudentGrade
from grade_review.rollup import approval_markdown, build_rollup, summary_fields
from grade_review.rollup_pdf import render_pdf
from grade_review.terms import TermLabel
from grade_review.worker import pick_car_attachment

S = lambda y: TermLabel.of("spring", y)  # noqa: E731


def _car(term=S(2026), code="CS212") -> CarData:
    return CarData(
        course_code=code, term=term, students=3, avg_gpa=3.28,
        distribution={"A": 1, "B": 2},
        history=[HistoryPoint(S(y), g) for y, g in [(2025, 3.257), (2024, 3.236), (2023, 3.26), (2022, 3.07), (2021, 3.2)]],
    )


GRADES = [
    StudentGrade("Doe", "Jane", "jd", 95.0, "A"),
    StudentGrade("Roe", "Rich", "rr", 84.0, "B"),
    StudentGrade("Poe", "Pat", "pp", 61.0, "D"),
]


def _rollup(**kw):
    args = dict(course_code="CS212", course_name="Intro", term=S(2027), grades=GRADES, car=_car())
    args.update(kw)
    return build_rollup(**args)


def test_history_uses_last_five_prior_offerings():
    r = _rollup()
    assert [p.term.short for p in r.history] == ["S22", "S23", "S24", "S25", "S26"]
    assert r.previous.gpa == 3.28
    assert round(r.prior_mean, 3) == round((3.07 + 3.26 + 3.236 + 3.257 + 3.28) / 5, 3)
    assert round(r.gpa_change, 3) == round((4 + 3 + 1) / 3 - 3.28, 3)
    assert r.warnings == []


def test_warnings_for_wrong_or_missing_car():
    assert any("not CS212" in w for w in _rollup(car=_car(code="CS330")).warnings)
    assert any("No CAR" in w for w in _rollup(car=None).warnings)
    assert any("later term" in w for w in _rollup(car=_car(term=S(2028))).warnings)


def test_same_term_car_is_cross_checked():
    r = _rollup(term=S(2026))   # CAR for this same offering: 3 students, but distribution differs
    assert any("distribution does not match" in w for w in r.warnings)
    assert all(p.term < S(2026) for p in r.history)


def test_summary_fields_and_markdown():
    r = _rollup()
    f = summary_fields(r)
    assert f["Students"] == 3 and f["PrevGPA"] == 3.28 and f["DFRate"] == 33.33
    md = approval_markdown(r, "https://pdf", "https://csv", "https://bb")
    assert "**Students:** 3" in md and "[Grade roll-up (PDF)](https://pdf)" in md


def test_pdf_renders():
    pdf = render_pdf(_rollup(comments="Looks good <ok> & fine"))
    assert pdf.startswith(b"%PDF") and len(pdf) > 2000
    assert render_pdf(_rollup(car=None, grades=[])).startswith(b"%PDF")   # empty/edge case still renders


def test_pick_car_attachment():
    files = [{"FileName": "notes.pdf"}, {"FileName": "CS212_CAR_S26.pdf"}, {"FileName": "x.docx"}]
    choice, notes = pick_car_attachment(files)
    assert choice["FileName"] == "CS212_CAR_S26.pdf" and notes
    assert pick_car_attachment([{"FileName": "a.docx"}])[0] is None


def test_cys_car_matches_course_key_regardless_of_case():
    r = build_rollup(course_code="CyS435", course_name="x", term=S(2027), grades=GRADES, car=_car(code="CYS435"))
    assert not any("not CyS435" in w for w in r.warnings)


def test_course_label_prefers_sync_key_over_editable_title():
    from grade_review.worker import course_label
    assert course_label({"Title": "Confirm grades ready: (F26) INTRO", "SyncKey": "_1_1|CS110"}) == "CS110"
    assert course_label({"Title": "CS110"}) == "CS110"


def test_pdf_names_course_director_but_not_instructors():
    import io
    import pdfplumber
    from grade_review.rollup_pdf import render_pdf
    r = build_rollup(course_code="CS110", course_name="x", term=S(2027), grades=GRADES, car=None,
                     instructors=["Jane Smith", "Bob Jones"], course_director="Dylan Hyder")
    text = pdfplumber.open(io.BytesIO(render_pdf(r))).pages[0].extract_text()
    assert "Course Director: Dylan Hyder" in text
    assert "Jane Smith" not in text and "Instructors" not in text


def test_previous_offering_breakout_from_car():
    r = _rollup()                                   # S27 review with the S26 CAR (A: 1, B: 2)
    assert r.prior_term.short == "S26"
    assert r.prior_share("A") == 1 / 3 and r.prior_share("B") == 2 / 3 and r.prior_share("F") == 0
    assert _rollup(car=None).prior_share("A") is None
    same = _rollup(term=S(2026))                    # CAR for this same offering is not "previous"
    assert same.prior_term is None and same.prior_share("A") is None
    assert render_pdf(r).startswith(b"%PDF")
