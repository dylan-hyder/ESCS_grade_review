import pytest

from datetime import datetime, timezone

from grade_review.blackboard import (
    BlackboardClient, BlackboardError, Course, SessionExpired, Term, filter_courses, is_current, match_term,
)

TERMS = [
    Term("_1_1", "2026FA", "Fall 2026"),
    Term("_2_1", "2026SP", "Spring 2026"),
    Term("_3_1", "2027SP", "Spring 2027"),
]


def test_match_term_by_name_external_id_and_id():
    assert match_term(TERMS, "fall 2026").id == "_1_1"
    assert match_term(TERMS, "2026SP").id == "_2_1"
    assert match_term(TERMS, "_3_1").id == "_3_1"
    assert match_term(TERMS, "2027").id == "_3_1"  # unique substring


def test_match_term_ambiguous_and_missing():
    with pytest.raises(BlackboardError, match="ambiguous"):
        match_term(TERMS, "Spring")
    with pytest.raises(BlackboardError, match="No Blackboard term"):
        match_term(TERMS, "Summer")


def test_filter_courses():
    courses = [Course("_1", "ESCS101-01", "A"), Course("_2", "MATH141-01", "B"), Course("_3", "ESCS-SANDBOX", "C")]
    out = filter_courses(courses, include="^ESCS", exclude="SANDBOX")
    assert [c.course_id for c in out] == ["ESCS101-01"]


class FakeResponse:
    def __init__(self, status=200, json_data=None, content_type="application/json"):
        self.status_code = status
        self._json = json_data
        self.headers = {"Content-Type": content_type}
        self.text = str(json_data)

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._json


class FakeSession:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url, params=None, **_):
        self.calls.append(url)
        return self.responses.pop(0)


def test_paging_follows_next_page():
    session = FakeSession([
        FakeResponse(json_data={"results": [{"id": "_1_1", "name": "A"}], "paging": {"nextPage": "/learn/api/public/v1/terms?offset=1"}}),
        FakeResponse(json_data={"results": [{"id": "_2_1", "name": "B"}]}),
    ])
    client = BlackboardClient("https://bb.example.edu/", session)
    assert [t.id for t in client.terms()] == ["_1_1", "_2_1"]
    assert session.calls[1] == "https://bb.example.edu/learn/api/public/v1/terms?offset=1"


@pytest.mark.parametrize("resp", [
    FakeResponse(status=401, json_data={}),
    FakeResponse(status=302, json_data=None),
    FakeResponse(json_data=None, content_type="text/html"),
])
def test_expired_session_detected(resp):
    client = BlackboardClient("https://bb.example.edu", FakeSession([resp]))
    with pytest.raises(SessionExpired):
        client.terms()


def test_memberships_filtered_to_term():
    session = FakeSession([FakeResponse(json_data={"results": [
        {"courseId": "_10_1", "course": {"id": "_10_1", "courseId": "ESCS101", "name": "Intro", "termId": "_1_1", "availability": {}}},
        {"courseId": "_11_1", "course": {"id": "_11_1", "courseId": "ESCS201", "name": "Old", "termId": "_2_1", "availability": {}}},
    ]})])
    client = BlackboardClient("https://bb.example.edu", session)
    courses = client.courses_for_term(TERMS[0], "me")
    assert [c.course_id for c in courses] == ["ESCS101"]


NOW = datetime(2026, 3, 1, tzinfo=timezone.utc)
SPRING = {"id": "_s_1", "availability": {"duration": {"type": "DateRange", "start": "2026-01-05T00:00:00.000Z", "end": "2026-05-30T00:00:00.000Z"}}}
FALL = {"id": "_f_1", "availability": {"duration": {"type": "DateRange", "start": "2025-08-01T00:00:00Z", "end": "2025-12-20T00:00:00Z"}}}
TERMS_RAW = {t["id"]: t for t in (SPRING, FALL)}


@pytest.mark.parametrize("course,expected", [
    ({"termId": "_s_1", "availability": {"available": "Yes", "duration": {"type": "Term"}}}, True),
    ({"termId": "_f_1", "availability": {"available": "Yes", "duration": {"type": "Term"}}}, False),
    ({"termId": "_s_1", "availability": {"available": "Disabled"}}, False),
    ({"availability": {"duration": {"type": "DateRange", "start": "2026-02-01T00:00:00Z", "end": "2026-02-20T00:00:00Z"}}}, False),
    ({"availability": {"duration": {"type": "DateRange", "start": "2026-02-01T00:00:00Z"}}}, True),
    ({"availability": {"available": "No", "duration": {"type": "Continuous"}}}, True),   # private but current
])
def test_is_current(course, expected):
    assert is_current(course, TERMS_RAW, NOW) is expected


def test_current_courses_uses_memberships_and_term_dates():
    session = FakeSession([
        FakeResponse(json_data={"results": [SPRING, FALL]}),
        FakeResponse(json_data={"results": [
            {"courseId": "_1_1", "course": {"id": "_1_1", "courseId": "202620-G-DFCS-COMPSCI471-800", "termId": "_s_1",
                                            "availability": {"available": "Yes", "duration": {"type": "Term"}}}},
            {"courseId": "_2_1", "course": {"id": "_2_1", "courseId": "202610-G-DFCS-COMPSCI110", "termId": "_f_1",
                                            "availability": {"available": "Yes", "duration": {"type": "Term"}}}},
        ]}),
    ])
    client = BlackboardClient("https://bb.example.edu", session)
    assert [c.course_id for c in client.current_courses("me", NOW)] == ["202620-G-DFCS-COMPSCI471-800"]


def test_courses_in_term_includes_unenrolled_current_shells():
    session = FakeSession([
        FakeResponse(json_data={"results": [SPRING, FALL]}),
        FakeResponse(json_data={"results": [
            {"id": "_9_1", "courseId": "202620-G-DFCS-COMPSCI314", "termId": "_s_1",
             "availability": {"available": "Yes", "duration": {"type": "Term"}}},
            {"id": "_8_1", "courseId": "202620-G-DFCS-COMPSCI999", "termId": "_s_1",
             "availability": {"available": "Disabled"}},
        ]}),
    ])
    client = BlackboardClient("https://bb.example.edu", session)
    assert [c.course_id for c in client.courses_in_term("_s_1", NOW)] == ["202620-G-DFCS-COMPSCI314"]


def test_grace_days_keep_ended_courses_current():
    ended = {"availability": {"duration": {"type": "DateRange", "start": "2026-08-06T00:00:00Z", "end": "2026-12-10T07:00:00Z"}}}
    after = datetime(2026, 12, 20, tzinfo=timezone.utc)
    assert is_current(ended, {}, after) is False
    assert is_current(ended, {}, after, grace_days=45) is True
    assert is_current(ended, {}, datetime(2027, 2, 1, tzinfo=timezone.utc), grace_days=45) is False
