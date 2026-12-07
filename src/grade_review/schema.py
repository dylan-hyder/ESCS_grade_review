"""The SharePoint "Grade Review Tracker" list: columns, statuses, field ownership.

One row per course per term. The row is both the instructor's submission point
(attach the CAR, click Submit) and the progress tracker.
"""

from __future__ import annotations

# Workflow states, in order. Power Automate and the worker move rows between them.
STATUSES = [
    "Not Started",       # created by `grade-review sync`
    "Submitted",         # instructor attached CAR and clicked Submit
    "Processing",        # worker is building the roll-up
    "Instructor Review", # roll-up ready; approval sent to course director
    "XO Review",
    "Dept Head Review",
    "Approved",
    "Returned",          # someone rejected; see ReviewComments
    "Error",             # worker failed; see ProcessingError
]


def _text(name: str, display: str, indexed: bool = False, multiline: bool = False) -> dict:
    text = {"allowMultipleLines": multiline}
    if multiline:
        text["textType"] = "plain"
    col = {"name": name, "displayName": display, "text": text}
    if indexed:
        col["indexed"] = True
    return col


def _person(name: str, display: str) -> dict:
    return {
        "name": name,
        "displayName": display,
        "personOrGroup": {"allowMultipleSelection": False, "chooseFromType": "peopleOnly"},
    }


def _date(name: str, display: str) -> dict:
    return {"name": name, "displayName": display, "dateTime": {"format": "dateTime"}}


def _number(name: str, display: str) -> dict:
    return {"name": name, "displayName": display, "number": {"decimalPlaces": "automatic"}}


# "Title" is built in; we store the course key (e.g. "CS212") there.
COLUMNS: list[dict] = [
    _text("Term", "Term", indexed=True),
    _text("CourseName", "Course Name"),
    {
        "name": "Status",
        "displayName": "Status",
        "choice": {"choices": STATUSES, "displayAs": "dropDownMenu"},
        "defaultValue": {"value": "Not Started"},
        "indexed": True,
    },
    _person("CourseDirector", "Course Director"),
    _text("CourseDirectorEmail", "Course Director Email"),
    _text("Instructors", "Instructors (from Blackboard)", multiline=True),
    # Filled in by the course director when submitting
    _text("CourseDirectorComments", "Course Director Comments", multiline=True),
    _text("PercentColumn", "Percentage Column (gradebook column name)"),
    # Written by the worker
    _text("RollupPDF", "Roll-up PDF"),
    _text("GradebookCSV", "Gradebook CSV"),
    _number("Students", "Students"),
    _number("CourseMean", "Course Mean %"),
    _number("AvgGPA", "Avg GPA"),
    _number("StdDev", "Std Dev (pp)"),
    _number("DFRate", "D/F Rate %"),
    _number("PrevGPA", "Previous GPA"),
    _number("GPAChange", "GPA Change"),
    _text("ApprovalSummary", "Approval Summary", multiline=True),
    _number("SubmissionVersion", "Submission Version"),
    _date("LastProcessed", "Last Processed"),
    _text("ProcessingError", "Processing Error", multiline=True),
    # Written by the Power Automate approval flow
    _person("InstructorApprovedBy", "Instructor Approved By"),
    _date("InstructorApprovedOn", "Instructor Approved On"),
    _person("XOApprovedBy", "XO Approved By"),
    _date("XOApprovedOn", "XO Approved On"),
    _person("DeptHeadApprovedBy", "Dept Head Approved By"),
    _date("DeptHeadApprovedOn", "Dept Head Approved On"),
    _text("ReviewComments", "Review Comments", multiline=True),
    # Written by sync
    _text("BbCourseURL", "Blackboard Course"),
    _text("BbCoursePK", "Blackboard Course PK(s)"),
    _text("BbSections", "Blackboard Sections"),
    _text("SyncKey", "Sync Key", indexed=True),
    _date("LastSynced", "Last Synced"),
]

# Fields the sync job is allowed to overwrite on every run. Everything else
# (Status, approvals, comments, outputs) belongs to people/the workflow and is
# never touched by a re-sync.
SYNC_OWNED_FIELDS = (
    "Title",
    "Term",
    "CourseName",
    "Instructors",
    "BbCourseURL",
    "BbCoursePK",
    "BbSections",
    "SyncKey",
)
