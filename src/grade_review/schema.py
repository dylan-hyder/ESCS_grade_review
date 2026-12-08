"""The SharePoint "Grade Review Tracker" list: columns, statuses, field ownership.

One row per course per term. The row is both the course director's submission
form (percentage column name, comments, CAR attachment, Submit) and the tracker.
"""

from __future__ import annotations

from dataclasses import dataclass
from xml.sax.saxutils import escape, quoteattr

# Workflow states, in order. Power Automate and the worker move rows between them.
STATUSES = [
    "Not Started",       # created by `grade-review sync`
    "Submitted",         # course director filled in the row and clicked Submit
    "Processing",        # worker is building the roll-up
    "Instructor Review", # roll-up ready; approval sent to course director
    "Final Review",      # XO and Dept Head approving in parallel
    "Approved",
    "Returned",          # someone rejected; see ReviewComments
    "Error",             # worker failed; see ProcessingError
]


@dataclass(frozen=True)
class Column:
    name: str                 # internal name (what the code and flows use)
    display: str
    kind: str                 # text | note | number | datetime | person | people | choice
    indexed: bool = False

    def schema_xml(self) -> str:
        attrs = f"Name={quoteattr(self.name)} StaticName={quoteattr(self.name)} DisplayName={quoteattr(self.display)}"
        if self.indexed:
            attrs += ' Indexed="TRUE"'
        if self.kind == "text":
            return f'<Field Type="Text" {attrs} MaxLength="255" />'
        if self.kind == "note":
            return f'<Field Type="Note" {attrs} RichText="FALSE" NumLines="6" />'
        if self.kind == "number":
            return f'<Field Type="Number" {attrs} />'
        if self.kind == "datetime":
            return f'<Field Type="DateTime" {attrs} Format="DateTime" />'
        if self.kind == "people":    # several people allowed
            return f'<Field Type="UserMulti" {attrs} Mult="TRUE" UserSelectionMode="PeopleOnly" List="UserInfo" ShowField="ImnName" />'
        if self.kind == "person":
            return f'<Field Type="User" {attrs} UserSelectionMode="PeopleOnly" List="UserInfo" ShowField="ImnName" />'
        if self.kind == "choice":
            choices = "".join(f"<CHOICE>{escape(s)}</CHOICE>" for s in STATUSES)
            return (f'<Field Type="Choice" {attrs} Format="Dropdown" FillInChoice="FALSE">'
                    f"<Default>{escape(STATUSES[0])}</Default><CHOICES>{choices}</CHOICES></Field>")
        raise ValueError(f"unknown column kind {self.kind!r}")


# "Title" is built in; it holds the course key (e.g. "CS471").
COLUMNS: list[Column] = [
    Column("Term", "Term", "text", indexed=True),
    Column("CourseName", "Course Name", "text"),
    Column("Status", "Status", "choice", indexed=True),
    Column("CourseDirector", "Course Director(s)", "people"),
    Column("CourseDirectorEmail", "Course Director Email(s) (set by sync)", "text"),
    Column("Instructors", "Instructors (from Blackboard)", "note"),
    # Filled in by the course director when submitting
    Column("PercentColumn", "Percentage Column (gradebook column name)", "text"),
    Column("CourseDirectorComments", "Course Director Comments", "note"),
    # Written by the worker
    Column("RollupPDF", "Roll-up PDF", "text"),
    Column("GradebookCSV", "Gradebook CSV", "text"),
    Column("Students", "Students", "number"),
    Column("CourseMean", "Course Mean %", "number"),
    Column("AvgGPA", "Avg GPA", "number"),
    Column("StdDev", "Std Dev (pp)", "number"),
    Column("DFRate", "D/F Rate %", "number"),
    Column("PrevGPA", "Previous GPA", "number"),
    Column("GPAChange", "GPA Change", "number"),
    Column("ApprovalSummary", "Approval Summary", "note"),
    Column("SubmissionVersion", "Submission Version", "number"),
    Column("LastProcessed", "Last Processed", "datetime"),
    Column("ProcessingError", "Processing Error", "note"),
    # Written by the Power Automate approval flow
    Column("InstructorApprovedBy", "Instructor Approved By", "person"),
    Column("InstructorApprovedOn", "Instructor Approved On", "datetime"),
    Column("XOApprovedBy", "XO Approved By", "person"),
    Column("XOApprovedOn", "XO Approved On", "datetime"),
    Column("DeptHeadApprovedBy", "Dept Head Approved By", "person"),
    Column("DeptHeadApprovedOn", "Dept Head Approved On", "datetime"),
    Column("XODecision", "XO Decision", "text"),              # Pending / Approved – name / Rejected – name: comments
    Column("DeptHeadDecision", "Dept Head Decision", "text"),
    Column("ReviewComments", "Review Comments", "note"),
    # Written by sync
    Column("BbCourseURL", "Blackboard Course", "text"),
    Column("BbCoursePK", "Blackboard Course PK(s)", "note"),
    Column("BbSections", "Blackboard Sections", "note"),
    Column("SyncKey", "Sync Key", "text", indexed=True),
    Column("LastSynced", "Last Synced", "datetime"),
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
