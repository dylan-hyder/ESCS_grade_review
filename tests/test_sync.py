from grade_review.blackboard import Course, Person, Term
from grade_review.sync import CourseRecord, course_key, match_directors, pick_course_director, plan_sync, resolve_term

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
    f = rec.owned_fields()
    assert f["BbCoursePK"] == "_10_1;_11_1"
    assert f["BbSections"] == "ESCS101-0;ESCS101-1"
    assert [p.username for p in rec.instructors] == ["jsmith", "bjones"]   # de-duplicated
    assert rec.sync_key == "_1_1|ESCS101"


def test_pick_course_director():
    assert pick_course_director([SMITH]) == SMITH
    assert pick_course_director([SMITH, JONES]) is None
    assert pick_course_director([SMITH, CD], "CourseDirector") == CD
    assert pick_course_director([SMITH], "CourseDirector") is None


def test_plan_creates_new_rows():
    plan = plan_sync([record()], [])
    assert len(plan.creates) == 1 and not plan.updates
    row = plan.creates[0]
    assert row["Title"] == "ESCS101"
    assert row["Status"] == "Not Started"
    assert row["CourseDirectorEmail"] == "jane.smith@example.edu"


def test_plan_no_change_is_noop():
    rec = record()
    existing = [{"id": "1", "fields": {**rec.owned_fields(), "CourseDirectorEmail": "x@y", "Status": "Final Review"}}]
    plan = plan_sync([rec], existing)
    assert not plan.creates and not plan.updates


def test_plan_updates_owned_fields_only_and_keeps_manual_director():
    rec = record(sections=(("_10_1", (SMITH, JONES)),), director=None)
    old = {**record().owned_fields(), "CourseDirectorEmail": "manual@example.edu", "Status": "Approved"}
    plan = plan_sync([rec], [{"id": "7", "fields": old}])
    item_id, changed = plan.updates[0]
    assert item_id == "7"
    assert "Instructors" in changed
    assert "Status" not in changed and "CourseDirectorEmail" not in changed


def test_plan_fills_blank_director():
    rec = record()
    old = {**rec.owned_fields(), "CourseDirectorEmail": ""}
    _, changed = plan_sync([rec], [{"id": "7", "fields": old}]).updates[0]
    assert changed["CourseDirectorEmail"] == "jane.smith@example.edu"


def test_plan_reports_rows_missing_from_blackboard():
    gone = {"id": "9", "fields": {"SyncKey": "_1_1|ESCS999", "Title": "ESCS999"}}
    other_term = {"id": "8", "fields": {"SyncKey": "_2_1|ESCS050", "Title": "ESCS050"}}
    plan = plan_sync([record()], [gone, other_term])
    assert [i["id"] for i in plan.missing_in_bb] == ["9"]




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
    old = {**rec.owned_fields(), "CourseDirectorEmail": "someone.else@example.edu"}
    _, changed = plan_sync([rec], [{"id": "7", "fields": old}]).updates[0]
    assert changed["CourseDirectorEmail"] == "jane.smith@example.edu;bob.jones@example.edu"
    same = {**rec.owned_fields(), "CourseDirectorEmail": "bob.jones@example.edu;jane.smith@example.edu"}
    assert plan_sync([rec], [{"id": "7", "fields": same}]).updates == []     # order doesn't matter
