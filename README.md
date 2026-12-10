# ESCS_grade_review

Departmental grade review. A small web app tracks every course in a term from roll-up through
course director, XO and Department Head approval. Python pulls final grades from Blackboard and
builds a one-page roll-up PDF (current grades, last offering's breakout, historical GPA trend) and
a gradebook CSV.

## How it works

| Who | What they do |
|---|---|
| **Admin** | **Refresh courses from Blackboard**: one row per course in Blackboard's *Current Courses* (sections merged). Refreshing loads the course list, instructors and course directors, not grades; grades are read when the course director builds the roll-up |
| **Course director** | Opens the course, picks the gradebook's percentage column, attaches last offering's CAR, adds comments, clicks **Build roll-up**, checks it and **confirms** |
| **XO and Dept Head** | Approve or return, in parallel. Returned courses go back to the course director to rebuild |

Blackboard is read with **the admin's own Blackboard session**. The admin logs in to Blackboard in
a real browser window (SSO as usual); the code never sees a password and keeps only the session
cookies, in the app's data folder (see *Data handling*). When the session expires, the admin signs in
again from the banner in the app or with `grade-review login`. Course directors, the XO and the
Dept Head never sign in to Blackboard through the app; it reads their courses through the admin's
session.

### Outputs

- **Roll-up PDF:** course snapshot (number of students, mean, GPA, std. dev., D/F rate), letter-grade
  distribution with this term's and last offering's percentages, GPA trend for the previous
  5 offerings vs. now, review notes, course director comments, and a routing status block
  (Course Director, XO, Dept Head: *Pending*, or *Approved* with the date and time). The PDF is
  updated as each approval comes in.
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

Works on **Windows** and **macOS** with Python 3.11 or newer (macOS's built-in Python is too old:
install one from python.org or `brew install python`). Google Chrome (or Microsoft Edge, set
`browser = "edge"` in `config.toml`) is needed for the Blackboard sign-in window.

Windows (PowerShell):

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
copy config.example.toml config.toml   # then edit it
```

macOS (Terminal):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
cp config.example.toml config.toml     # then edit it
```

PowerShell may block `Activate.ps1`; running the tools from the virtual environment directly, as
below, avoids it. On macOS you can `source .venv/bin/activate` and drop the `.venv/bin/` prefix.

## Usage

- Windows: `.venv\Scripts\grade-review.exe <command>`
- macOS: `.venv/bin/grade-review <command>`

```text
grade-review serve        # the review app: http://127.0.0.1:8000
grade-review login        # sign in to Blackboard (the window closes by itself)
grade-review terms        # list term names
grade-review courses --csv output/courses.csv                # courses Blackboard finds
grade-review rollup --course CS471 --percent-column "Final Grade" --car path/to/CS471_CAR_S25.pdf
```

`--term "Fall 2025"` on `courses` or `rollup` targets a specific past term instead of Current Courses.

Refreshing courses is safe. It adds new courses and refreshes course details but **never** changes
status, approvals or comments.

### Getting ready for a grading period (admin)

Before you start, finish *Setup* and fill in `config.toml`: your Blackboard address and username,
and the admin, XO and Dept Head emails under `[app]`. Then paste the block for your computer into a
terminal opened in this folder. It runs three commands in order:

1. `login` opens a browser window: sign in to Blackboard there. The window closes by itself.
2. `courses` lists the courses Blackboard finds. Check they're the ones you expect.
3. `serve` starts the app. Leave the terminal open while the app is in use.

Windows (PowerShell):

```powershell
.venv\Scripts\grade-review.exe login
.venv\Scripts\grade-review.exe courses
.venv\Scripts\grade-review.exe serve
```

macOS (Terminal):

```bash
.venv/bin/grade-review login
.venv/bin/grade-review courses
.venv/bin/grade-review serve
```

Then, in a browser:

1. Open <http://127.0.0.1:8000> and sign in with your admin email.
2. Click **Refresh courses from Blackboard**. Each course gets a row and its course director.
3. Check that every course has a course director. For any that don't (usually courses with several
   instructors), choose one from the drop-down in the *Course director* column and click **Save**.
   If Blackboard shows no instructors for a course, type in the course director's name and email
   instead; the email is what they sign in to the app with. Either way the choice is saved in
   `config.toml` under `[course_directors]`, so you won't have to choose again next time.

The app is ready when every course has a course director. Course directors can then sign in, build
their roll-ups and confirm them.

## Data handling

Gradebook data is FERPA-protected. The app keeps its Blackboard session, database, roll-ups,
CSVs and CARs in a per-user folder outside the repository: `%LOCALAPPDATA%\grade_review` on
Windows, `~/Library/Application Support/grade_review` on macOS (`GRADE_REVIEW_DATA_DIR`
overrides it). Local `rollup` output lands in `output/`. `config.toml`, `output/`, `*.csv` and
`*.pdf` are git-ignored (except the PDF guide in `docs/`).

## Tests

```text
python -m pytest          # from the virtual environment, on Windows or macOS
```

GitHub runs the tests on Windows and macOS for every push (`.github/workflows/tests.yml`).
