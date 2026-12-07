# ESCS_grade_review

Automated departmental grade review. One SharePoint list tracks every course in a term from
submission through course director, XO and Department Head approval. Python pulls the grades from
Blackboard and builds a one-page roll-up (current grades + historical GPA trend) and a gradebook CSV.

## How it works

| Who | What they do |
|---|---|
| **Admin** | `grade-review sync`: one tracker row per course in Blackboard's *Current Courses* (sections merged) |
| **Course director** | Opens **My Courses**, enters their gradebook's percentage column name, attaches last offering's CAR, adds comments, clicks **Submit** |
| **Worker** (`grade-review worker`) | Pulls final grades from Blackboard, reads the CAR's GPA history, uploads the roll-up PDF and CSV, sets *Instructor Review* |
| **Course director → XO → Dept Head** | Approve or reject in Outlook/Teams (Power Automate Approvals); each step updates the row |

Blackboard is read with **the admin's own Blackboard session**. You log in yourself in a real browser
window (SSO as usual); the code never sees a password and keeps only the session cookies, in
`%LOCALAPPDATA%\grade_review`.

### Outputs

- **Roll-up PDF:** course snapshot (students, mean, GPA, std. dev., D/F rate), letter-grade
  distribution, GPA trend for the previous 5 offerings vs. now, review notes, course director comments.
- **Gradebook CSV:** `Last Name, First Name, Percentage, Letter Grade`.
- **Approval summary:** the same numbers as text, for the approval emails.

The **historical trend** comes from the CAR. A CAR's section 4 (its own offering) plus its
"last five offerings" table gives six data points, so last offering's CAR is all that's needed.

**Grades are read, not calculated.** The letter grade comes from each gradebook's *Overall Grade*
column; the percentage comes from the column the course director names in *Percentage Column* on
their tracker row. The review uses exactly those values, so it matches what the XO sees in Blackboard.
For Blackboard merged courses, grades are read from the parent shell (not its child sections), and
each student is counted once.
GPA points: A 4.0, A- 3.7, B+ 3.3, B 3.0, B- 2.7, C+ 2.3, C 2.0, C- 1.7, D 1.0, F 0.

## Status

- [x] Phase 1: Term → Blackboard courses → SharePoint tracker list
- [x] Phase 2: Gradebook pull, CAR parsing, roll-up PDF and CSV (`grade-review rollup`)
- [x] Phase 3: Worker that processes submitted rows (`grade-review worker`)
- [x] SharePoint access with no app registration: OneDrive-synced library + one "bridge" flow
- [ ] Phase 4: Build the bridge and approval flows by clicking (see [docs/sharepoint-setup.md](docs/sharepoint-setup.md))
- [ ] Run against live Blackboard and SharePoint

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy config.example.toml config.toml   # then edit it
```

## Usage

```powershell
grade-review login                                   # log in in the browser window when the session expires
grade-review terms                                   # list term names

# Works now, no SharePoint needed
grade-review sync --csv output\courses.csv                 # Current Courses -> CSV
grade-review rollup --course CS471 --percent-column "Final Grade" --car C:\path\CS471_CAR_S25.pdf

# Once the library is synced and the bridge flow is on (docs/sharepoint-setup.md)
grade-review bridge-test
grade-review setup-list
grade-review sync --dry-run
grade-review sync
grade-review worker                                  # leave running during grade review
```

`--term "Fall 2025"` on `sync` or `rollup` targets a specific past term instead of Current Courses.

Re-running `sync` is safe. It adds new courses and refreshes course details but **never** changes
Status, approvals, comments or a course director you assigned by hand.

## Data handling

Gradebook data is FERPA-protected. Outputs go to a restricted SharePoint library. Local `rollup`
output lands in `output\`, which is git-ignored, as are `config.toml`, `*.csv` and `*.pdf`.

## Tests

```powershell
pytest
```
