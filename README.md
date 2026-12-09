# ESCS_grade_review

Departmental grade review. A small web app tracks every course in a term from roll-up through
course director, XO and Department Head approval. Python pulls final grades from Blackboard and
builds a one-page roll-up PDF (current grades, last offering's breakout, historical GPA trend) and
a gradebook CSV.

## How it works

| Who | What they do |
|---|---|
| **Admin** | **Refresh courses from Blackboard**: one row per course in Blackboard's *Current Courses* (sections merged) |
| **Course director** | Opens the course, picks the gradebook's percentage column, attaches last offering's CAR, adds comments, clicks **Build roll-up**, checks it and **confirms** |
| **XO and Dept Head** | Approve or return, in parallel. Returned courses go back to the course director to rebuild |

Blackboard is read with **the admin's own Blackboard session**. You log in yourself in a real browser
window (SSO as usual); the code never sees a password and keeps only the session cookies, in
`%LOCALAPPDATA%\grade_review`. When the session expires, sign in again from the banner in the app
or with `grade-review login`.

### Outputs

- **Roll-up PDF:** course snapshot (students, mean, GPA, std. dev., D/F rate), letter-grade
  distribution with this term's and last offering's percentages, GPA trend for the previous
  5 offerings vs. now, review notes, course director comments.
- **Gradebook CSV:** `CourseID, Last Name, First Name, Middle Name, Overall Grade, Score, Percentage`.

The **historical trend** comes from the CAR. A CAR's section 4 (its own offering) plus its
"last five offerings" table gives six data points, so last offering's CAR is all that's needed.

**Grades are read, not calculated.** The letter grade comes from each gradebook's *Overall Grade*
column; the percentage comes from the column the course director picks. The review uses exactly
those values, so it matches what the XO sees in Blackboard. For Blackboard merged courses, grades
are read from the parent shell (not its child sections), and each student is counted once.
GPA points: A 4.0, A- 3.7, B+ 3.3, B 3.0, B- 2.7, C+ 2.3, C 2.0, C- 1.7, D 1.0, F 0.

Instructions for course directors and instructors: [docs/Grade_Submission_Guide.pdf](docs/Grade_Submission_Guide.pdf).

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
copy config.example.toml config.toml   # then edit it
```

PowerShell may block `Activate.ps1`; run the tools from `.venv\Scripts\` directly as below.

## Usage

```powershell
.venv\Scripts\grade-review.exe serve      # the review app: http://127.0.0.1:8000
.venv\Scripts\grade-review.exe login      # sign in to Blackboard (window closes by itself)
.venv\Scripts\grade-review.exe terms      # list term names
.venv\Scripts\grade-review.exe courses --csv output\courses.csv          # courses Blackboard finds
.venv\Scripts\grade-review.exe rollup --course CS471 --percent-column "Final Grade" --car C:\path\CS471_CAR_S25.pdf
```

`--term "Fall 2025"` on `courses` or `rollup` targets a specific past term instead of Current Courses.

Refreshing courses is safe. It adds new courses and refreshes course details but **never** changes
status, approvals or comments.

## Data handling

Gradebook data is FERPA-protected. The app keeps its database, roll-ups, CSVs and CARs in
`%LOCALAPPDATA%\grade_review\app`, outside the repository. Local `rollup` output lands in `output\`.
`config.toml`, `output\`, `*.csv` and `*.pdf` are git-ignored (except the PDF guide in `docs\`).

## Tests

```powershell
.venv\Scripts\python.exe -m pytest
```
