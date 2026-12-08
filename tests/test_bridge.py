"""The SharePoint bridge end to end, against an in-memory stand-in for SharePoint.

FakeSharePoint answers the same REST requests the Power Automate bridge flow
would forward, so these tests cover setup-list, sync, and the worker.
"""

from __future__ import annotations

import base64
import json
import re
import threading
from pathlib import Path
from urllib.parse import unquote

import pytest

from grade_review.blackboard import Course, Person, Term
from grade_review.bridge import INBOX, OUTBOX, Bridge, BridgeTimeout, Response
from grade_review.config import BlackboardConfig, Config, SharePointConfig
from grade_review.schema import COLUMNS
from grade_review.sharepoint import SharePoint
from grade_review.sync import CourseRecord, push_to_sharepoint
from grade_review.worker import Worker

LIST = "Grade Review Tracker"


class FakeSharePoint:
    def __init__(self):
        self.fields: set[str] | None = None        # None = list doesn't exist yet
        self.items: dict[int, dict] = {}
        self.files: dict[str, bytes] = {}
        self.users = {"jane.smith@example.edu": 11}
        self.log: list[str] = []

    def handle(self, rq: dict) -> dict:
        method, uri, body = rq["method"], unquote(rq["uri"]), rq.get("body") or {}
        merge = rq.get("headers", {}).get("X-HTTP-Method") == "MERGE"
        self.log.append(f"{method} {uri}")
        lst = f"_api/web/lists/getbytitle('{LIST}')"
        if uri.startswith("_api/web?"):
            return {"status": 200, "body": {"Title": "DFCS", "Url": "https://t.sharepoint.com/sites/dfcs"}}
        if uri == "_api/web/lists" and method == "POST":
            self.fields = {"Title", "Id"}
            return {"status": 201, "body": {"Title": body["Title"]}}
        if uri.startswith("_api/web/ensureuser"):
            email = body["logonName"].split("|")[-1]
            uid = self.users.get(email)
            return {"status": 200, "body": {"Id": uid}} if uid else {"status": 404, "body": {"odata.error": {"message": {"value": "user not found"}}}}
        m = re.match(r"_api/web/GetFileByServerRelativeUrl\('(.+)'\)/\$value", uri)
        if m:
            data = self.files[m.group(1)]
            return {"status": 200, "body": {"$content-type": "application/pdf", "$content": base64.b64encode(data).decode()}}
        if not uri.startswith(lst):
            return {"status": 400, "body": f"unexpected {uri}"}
        if self.fields is None:
            return {"status": 404, "body": {"odata.error": {"message": {"value": "List does not exist."}}}}
        rest = uri[len(lst):]
        if rest.startswith("/fields/getbyinternalnameortitle") and merge:
            return {"status": 204, "body": None}
        if rest.startswith("/fields/CreateFieldAsXml"):
            self.fields.add(re.search(r'Name="([^"]+)"', body["parameters"]["SchemaXml"]).group(1))
            return {"status": 201, "body": {}}
        if rest.startswith("/fields"):
            return {"status": 200, "body": {"value": [{"InternalName": f} for f in sorted(self.fields)]}}
        if rest.startswith("/items?"):
            rows = list(self.items.values())
            flt = re.search(r"\$filter=([^&]+)", rest)
            if flt:
                m = re.fullmatch(r"(\w+) eq (?:'([^']*)'|(\d+))", flt.group(1))
                key, val = m.group(1), m.group(2) if m.group(2) is not None else int(m.group(3))
                rows = [r for r in rows if r.get(key) == val]
            return {"status": 200, "body": {"value": [dict(r) for r in rows]}}
        if rest == "/items" and method == "POST":
            unknown = set(body) - self.fields - {"CourseDirectorId"}
            if unknown:
                return {"status": 400, "body": {"odata.error": {"message": {"value": f"unknown {unknown}"}}}}
            new_id = len(self.items) + 1
            self.items[new_id] = {"Id": new_id, "AttachmentFiles": [], **body}
            return {"status": 201, "body": self.items[new_id]}
        m = re.fullmatch(r"/items\((\d+)\)", rest)
        if m and merge:
            self.items[int(m.group(1))].update(body)
            return {"status": 204, "body": None}
        return {"status": 400, "body": f"unhandled {method} {uri}"}


class DirectBridge:
    """Answers immediately (no files): for testing everything above the transport."""

    def __init__(self, fake: FakeSharePoint):
        self.fake = fake
        self.round_trips = 0

    def call(self, requests):
        self.round_trips += 1
        return [Response(r["status"], r["body"]) for r in (self.fake.handle(rq) for rq in requests)]


def _cfg(tmp_path: Path) -> Config:
    return Config(
        BlackboardConfig(base_url="https://bb", username="me"),
        SharePointConfig(library_local_path=str(tmp_path), library_url="https://t.sharepoint.com/sites/dfcs/Grade Review Files"),
    )


# ---- transport over real files ------------------------------------------------

def test_file_bridge_round_trip(tmp_path):
    fake = FakeSharePoint()

    def flow():  # plays the part of OneDrive + the Power Automate flow
        outbox = tmp_path / OUTBOX
        for _ in range(200):
            files = list(outbox.glob("*.json")) if outbox.exists() else []
            if files:
                req = json.loads(files[0].read_text(encoding="utf-8"))
                replies = [fake.handle(r) for r in req["requests"]]
                (tmp_path / INBOX / files[0].name).write_text(json.dumps(replies), encoding="utf-8")
                files[0].unlink()
                return
            threading.Event().wait(0.02)

    t = threading.Thread(target=flow)
    t.start()
    sp = SharePoint(_cfg(tmp_path), bridge=Bridge(tmp_path, timeout=10, poll=0.02))
    assert sp.ping()["Title"] == "DFCS"
    t.join()
    assert not list((tmp_path / OUTBOX).glob("*")) and not list((tmp_path / INBOX).glob("*"))


def test_file_bridge_times_out_with_helpful_message(tmp_path):
    with pytest.raises(BridgeTimeout, match="Grade Review Bridge"):
        Bridge(tmp_path, timeout=0.1, poll=0.02).call([{"method": "GET", "uri": "_api/web"}])


def test_binary_response_decodes():
    r = Response(200, {"$content-type": "application/pdf", "$content": base64.b64encode(b"%PDF-1.4").decode()})
    assert r.content() == b"%PDF-1.4"


# ---- setup + sync ---------------------------------------------------------------

def test_setup_creates_list_then_only_missing_columns(tmp_path):
    fake = FakeSharePoint()
    sp = SharePoint(_cfg(tmp_path), bridge=DirectBridge(fake))
    created, added = sp.setup(COLUMNS)
    assert created and len(added) == len(COLUMNS)
    assert {"Status", "PercentColumn", "CourseDirector", "SyncKey"} <= fake.fields
    assert sp.setup(COLUMNS) == (False, [])


TERM = Term("F26", "", "Fall 2026")


def _record(key="CS471", director=True):
    smith = Person("jsmith", "Jane", "Smith", "jane.smith@example.edu", "Instructor")
    course = Course("_1_1", f"202620-G-DFCS-COMPSCI{key[2:]}", "AI", instructors=[smith], students=20)
    return CourseRecord(TERM, key, [course], ["https://bb/_1_1"], [smith] if director else [])


def test_sync_creates_rows_with_person_field_and_is_idempotent(tmp_path):
    fake = FakeSharePoint()
    bridge = DirectBridge(fake)
    sp = SharePoint(_cfg(tmp_path), bridge=bridge)
    sp.setup(COLUMNS)

    before = bridge.round_trips
    plan = push_to_sharepoint(sp, [_record("CS471"), _record("CS210", director=False)], log=lambda m: None)
    assert len(plan.creates) == 2 and bridge.round_trips - before == 3   # read, people, write
    row = next(r for r in fake.items.values() if r["Title"] == "CS471")
    assert row["CourseDirectorId"] == [11] and row["Status"] == "Not Started"

    plan = push_to_sharepoint(sp, [_record("CS471"), _record("CS210", director=False)], log=lambda m: None)
    assert not plan.creates and not plan.updates


def test_sync_keeps_manually_assigned_person(tmp_path):
    fake = FakeSharePoint()
    sp = SharePoint(_cfg(tmp_path), bridge=DirectBridge(fake))
    sp.setup(COLUMNS)
    push_to_sharepoint(sp, [_record("CS210", director=False)], log=lambda m: None)
    fake.items[1]["CourseDirectorId"] = [42]                  # admin picked someone in SharePoint
    plan = push_to_sharepoint(sp, [_record("CS210")], log=lambda m: None)
    assert plan.updates == [] and fake.items[1]["CourseDirectorId"] == [42]


# ---- worker -----------------------------------------------------------------

class FakeBB:
    def course_members(self, pk, roles=None):
        return [Person(f"s{i}", "F", f"L{i}", role="Student", user_id=f"s{i}") for i in range(3)]

    def gradebook_columns(self, pk):
        return [{"id": "p", "name": "Final Grade"}, {"id": "l", "name": "Overall Grade"}]

    def column_grades(self, pk, col, expected=0):
        pct, let = [95.0, 85.0, 75.0], ["A", "B", "C"]
        if col == "p":
            return [{"userId": f"s{i}", "displayGrade": {"scaleType": "Percent", "score": pct[i]}} for i in range(3)]
        return [{"userId": f"s{i}", "displayGrade": {"scaleType": "Tabular", "text": let[i]}} for i in range(3)]


def _submitted_row(fake: FakeSharePoint, **extra) -> int:
    fake.items[1] = {
        "Id": 1, "Title": "CS212", "Term": "Fall 2026", "CourseName": "Intro", "Status": "Submitted",
        "BbCoursePK": "_1_1", "BbSections": "202620-G-DFCS-COMPSCI212", "PercentColumn": "Final Grade",
        "Instructors": "Jane Smith <jane.smith@example.edu>", "CourseDirector": {"Title": "Jane Smith"},
        "AttachmentFiles": [], **extra,
    }
    return 1


def test_worker_processes_submitted_row(tmp_path):
    fake = FakeSharePoint()
    sp = SharePoint(_cfg(tmp_path), bridge=DirectBridge(fake))
    sp.setup(COLUMNS)
    car = Path("C:/Users/Dylan.Hyder/Downloads/CS212_CAR_S26.pdf")
    if car.exists():
        fake.files["/sites/dfcs/Lists/GRT/Attachments/1/CS212_CAR_S26.pdf"] = car.read_bytes()
        _submitted_row(fake, AttachmentFiles=[{"FileName": "CS212_CAR_S26.pdf",
                                               "ServerRelativeUrl": "/sites/dfcs/Lists/GRT/Attachments/1/CS212_CAR_S26.pdf"}])
    else:
        _submitted_row(fake)

    worker = Worker(_cfg(tmp_path), sp=sp, bb=FakeBB(), log=lambda m: None)
    assert worker.run_once() == 1
    row = fake.items[1]
    assert row["Status"] == "Instructor Review", row.get("ProcessingError")
    assert row["Students"] == 3 and row["AvgGPA"] == 3.0 and row["SubmissionVersion"] == 1
    assert row["RollupPDF"].endswith("/2026%20Fall/CS212/CS212_F26_GradeReview.pdf")
    assert (tmp_path / "2026 Fall" / "CS212" / "CS212_F26_GradeReview.pdf").read_bytes().startswith(b"%PDF")
    assert (tmp_path / "2026 Fall" / "CS212" / "CS212_F26_Gradebook.csv").exists()
    assert "**Students:** 3" in row["ApprovalSummary"]
    if car.exists():
        assert row["PrevGPA"] == 3.28
    assert worker.run_once() == 0                              # nothing left to do


def test_worker_marks_error_with_helpful_message(tmp_path):
    fake = FakeSharePoint()
    sp = SharePoint(_cfg(tmp_path), bridge=DirectBridge(fake))
    sp.setup(COLUMNS)
    _submitted_row(fake, PercentColumn="Final %")
    Worker(_cfg(tmp_path), sp=sp, bb=FakeBB(), log=lambda m: None).run_once()
    assert fake.items[1]["Status"] == "Error"
    assert "Columns found: 'Final Grade', 'Overall Grade'" in fake.items[1]["ProcessingError"]


def test_file_url_has_no_spaces():
    from grade_review.sharepoint import file_url
    url = file_url("https://x.sharepoint.com/sites/d/Shared Documents/Grade Review/", "2026 Fall\CS110/a b.pdf")
    assert url == "https://x.sharepoint.com/sites/d/Shared%20Documents/Grade%20Review/2026%20Fall/CS110/a%20b.pdf"
    assert file_url("https://x.sharepoint.com/sites/d/Shared%20Documents", "f.pdf").count("%2520") == 0
