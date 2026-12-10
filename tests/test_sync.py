from grade_review.blackboard import Course, Person, Term
from grade_review.sync import CourseRecord, course_key, match_directors, pick_course_director, resolve_term

TERM = Term("_1_1", "2026FA", "Fall 2026")
SMITH = Person("jsmith", "Jane", "Smith", "jane.smith@example.edu", "Instructor")
JONES = Person("bjones", "Bob", "Jones", "bob.jones@example.edu", "Instructor")
CD = Person("cdir", "Cara", "Dir", "cara.dir@example.edu", "CourseDirector")


def record(key="ESCS101", sections=(("_10_1", (SMITH,)),), director=SMITH):
    courses = [Course(pk, f"{key}-{i}", "Intro", TERM.id, instructors=list(ins)) for i, (pk, ins) in enumerate(sections)]
    return CourseRecord(TERM, key, courses, [f"https://bb/{c.pk}" for c in courses], [director] if director else [])


DFCS = r"^\d{6}-[A-Z]+-[A-Z]+-([A-Z]+\d+[A-Z]?)"


def test_course_key_dfcs_examples():
    aliases = {"COMPSCI": "CS", "CYBERSCI": "CyS"}
    assert course_key("202620-G-DFCS-COMPSCI471-800", DFCS, aliases) == "CS471"
    assert course_key("202620-G-DFCS-COMPSCI467-800", DFCS, aliases) == "CS467"
    assert course_key("202620-G-DFCS-CYBERSCI435-915", DFCS, aliases) == "CyS435"
    assert course_key("202620-G-DFCS-COMPSCI110", DFCS, aliases) == "CS110"


def test_course_key_overrides_split_honors_section():
    aliases, overrides = {"COMPSCI": "CS"}, {"COMPSCI110-KBRAUN": "CS110H"}
    assert course_key("202620-G-DFCS-COMPSCI110-KBRAUN", DFCS, aliases, overrides) == "CS110H"
    assert course_key("202720-G-DFCS-compsci110-kbraun", DFCS, aliases, overrides) == "CS110H"   # any term, any case
    assert course_key("202620-G-DFCS-COMPSCI110", DFCS, aliases, overrides) == "CS110"
    assert course_key("202620-G-DFCS-COMPSCI110-801", DFCS, aliases, overrides) == "CS110"
    assert course_key("202620-G-DFCS-COMPSCI471-800", DFCS) == "COMPSCI471"
    assert course_key("202620-G-DFCS-DATASCI364-M2A", DFCS, {"DATASCI": "DS"}) == "DS364"


def test_course_key_separate_sections():
    aliases, separate = {"COMPSCI": "CS"}, ["CS499", "cs499c"]
    assert course_key("202620-G-DFCS-COMPSCI499-101", DFCS, aliases, None, separate) == "CS499-101"
    assert course_key("202620-G-DFCS-COMPSCI499-103", DFCS, aliases, None, separate) == "CS499-103"
    assert course_key("202620-G-DFCS-COMPSCI499C-102", DFCS, aliases, None, separate) == "CS499C-102"  # any case
    assert course_key("202620-G-DFCS-COMPSCI499A-101", DFCS, aliases, None, separate) == "CS499A"      # not listed
    assert course_key("202620-G-DFCS-COMPSCI499", DFCS, aliases, None, separate) == "CS499"            # no section
    assert course_key("202620-G-DFCS-COMPSCI471-800", DFCS, aliases, None, separate) == "CS471"


def test_resolve_term_prefers_blackboard_name():
    c = Course("_1", "202620-G-DFCS-COMPSCI471-800", "x", term_id="_9_1")
    assert resolve_term(c, {"_9_1": Term("_9_1", "", "2026 FALL")}).name == "Fall 2026"
    assert resolve_term(c, {"_9_1": Term("_9_1", "X", "Academic Year 2026")}).name == "Fall 2026"   # falls back to prefix
    t = resolve_term(c, {})
    assert (t.id, t.name) == ("F26", "Fall 2026")


def test_course_key_grouping():
    pattern = r"^([A-Z]+\s?\d+)"
    assert course_key("CS212-T1A-S27", pattern) == "CS212"
    assert course_key("CS 330 M2", pattern) == "CS 330"
    assert course_key("ORIENTATION", pattern) == "ORIENTATION"   # no match -> unchanged
    assert course_key("CS212-T1A-S27") == "CS212-T1A-S27"        # no pattern


def test_multi_section_record_fields():
    rec = record(sections=(("_10_1", (SMITH,)), ("_11_1", (SMITH, JONES))), director=None)
    assert [c.pk for c in rec.courses] == ["_10_1", "_11_1"]
    assert [c.course_id for c in rec.courses] == ["ESCS101-0", "ESCS101-1"]
    assert [p.username for p in rec.instructors] == ["jsmith", "bjones"]   # de-duplicated
    assert rec.sync_key == "_1_1|ESCS101"


def test_pick_course_director():
    assert pick_course_director([SMITH]) == SMITH
    assert pick_course_director([SMITH, JONES]) is None
    assert pick_course_director([SMITH, CD], "CourseDirector") == CD
    assert pick_course_director([SMITH], "CourseDirector") is None


def test_match_directors_by_last_name_full_name_email_or_all():
    team = [SMITH, JONES, CD]
    assert match_directors("Smith", team) == ([SMITH], [])
    assert match_directors("bob jones", team) == ([JONES], [])
    assert match_directors(["cara.dir@example.edu", "Jones"], team) == ([CD, JONES], [])
    assert match_directors("*", team) == (team, [])
    found, missing = match_directors("Hyder", team)
    assert found == [] and "not an instructor" in missing[0]


def test_configured_directors_override_and_join_emails():
    rec = record(sections=(("_10_1", (SMITH, JONES)),), director=None)
    rec.course_directors, rec.directors_from_config = [SMITH, JONES], True
    assert rec.course_director_email == "jane.smith@example.edu;bob.jones@example.edu"
    assert rec.course_director_emails == ["jane.smith@example.edu", "bob.jones@example.edu"]


def test_match_directors_entered_by_admin():
    ann = Person("ann", "Ann", "Able", "ann@x.edu", "Instructor")
    found, missing = match_directors({"name": "Jane Doe", "email": "Jane@X.edu"}, [ann])
    assert [(p.display_name, p.email) for p in found] == [("Jane Doe", "jane@x.edu")] and not missing
    found, _ = match_directors({"name": "Whoever", "email": "ann@x.edu"}, [ann])   # really an instructor
    assert found == [ann]
    found, missing = match_directors({"name": "No Email"}, [ann])
    assert not found and "needs an email" in missing[0]
    found, _ = match_directors(["Able", {"name": "Jane Doe", "email": "jane@x.edu"}], [ann])
    assert [p.email for p in found] == ["ann@x.edu", "jane@x.edu"]
