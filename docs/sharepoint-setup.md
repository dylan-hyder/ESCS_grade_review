# SharePoint & Power Automate setup

These are the steps that are configured by clicking rather than by code. Do them once.
Everything here uses **standard** (non-premium) connectors only: SharePoint and Approvals.

## 1. App registration for the Python scripts (ask IT)

Ask IT for an Entra ID app registration with:

- **Allow public client flows:** Yes
- **Delegated permissions** (admin consent recommended):
  - Microsoft Graph → `Sites.Manage.All` (create the list and library, read/write rows, upload files)
  - SharePoint → `AllSites.Read` (download the CAR attachment; Graph can't read list attachments)

Put `tenant_id` and `client_id` in `config.toml` and keep `auth_mode = "device"`. The first run
prints a code: open the link, sign in as yourself, done. The scripts only act with your own
SharePoint permissions, and the sign-in is cached in `%LOCALAPPDATA%\grade_review`.

**Until then**, everything except SharePoint already works: `grade-review sync --csv` and
`grade-review rollup` both run locally.

## 2. Create the list and the file library

```powershell
grade-review setup-list
```

This creates the **Grade Review Tracker** list with all columns, plus the **Grade Review Files**
document library where roll-up PDFs and gradebook CSVs go (`<term>/<course>/...`). Running it again
only adds what is missing.

Then, in settings:

- **Tracker list → Attachments:** leave enabled. This is where course directors attach the CAR.
- **Tracker list → Advanced settings → Item-level permissions:** set Read and Edit to *All items*.
  You create the rows, so the default per-user restriction would hide them from instructors.
- **Grade Review Files library → Permissions:** stop inheriting. Give access only to the course
  directors, the XO and the Dept Head (the files contain student grades). Versioning is on by default,
  so each resubmission keeps the earlier versions.

## 3. Views

| View | Filter | For |
|---|---|---|
| My Courses | `Course Director` is equal to `[Me]` | Course directors (send them this link) |
| XO Queue | `Status` = `XO Review` | XO |
| Dept Head Queue | `Status` = `Dept Head Review` | Dept Head |
| Dashboard | Group by `Status`; filter `Term`; show Students, Avg GPA, GPA Change | Everyone |
| Needs Course Director | `Course Director` is empty | Admin, after each sync |
| Errors | `Status` = `Error` | Admin |

In *My Courses*, show only: Title, Course Name, Status, Percentage Column, Course Director Comments,
Roll-up PDF, Gradebook CSV, Review Comments, Attachments.

## 4. Flow: fill the Course Director person field

The script knows the course director's email, but Graph can't easily set a *Person* field.

- Trigger: **When an item is created** (Grade Review Tracker)
- Condition: `Course Director Email` is not empty
- Action: **Update item**, `Course Director Claims` = `Course Director Email` (also pass `Title` = `Title`)

To assign a course director by hand, pick the person in the *Course Director* column.

## 5. Column formatting

*Column header → Column settings → Format this column → Advanced mode.*

**Roll-up PDF, Gradebook CSV, Blackboard Course** (clickable links):

```json
{
  "$schema": "https://developer.microsoft.com/json-schemas/sp/v2/column-formatting.schema.json",
  "elmType": "a",
  "txtContent": "=if(@currentField == '', '', 'Open')",
  "attributes": { "href": "@currentField", "target": "_blank" }
}
```

**Status** shows a **Submit** button when the row is Not Started, Returned or Error **and** the course
director has filled in *Percentage Column* (the name of their gradebook's percentage column, e.g.
`Final Grade`). Clicking it sets Status = Submitted; no flow is involved. Otherwise it shows the status as text:

```json
{
  "$schema": "https://developer.microsoft.com/json-schemas/sp/v2/column-formatting.schema.json",
  "elmType": "div",
  "children": [
    {
      "elmType": "span",
      "txtContent": "@currentField",
      "style": { "padding-right": "8px" }
    },
    {
      "elmType": "button",
      "txtContent": "Submit",
      "customRowAction": { "action": "setValue", "actionInput": { "Status": "Submitted" } },
      "attributes": { "class": "ms-bgColor-themePrimary ms-fontColor-white" },
      "style": {
        "border": "none", "padding": "4px 12px", "border-radius": "4px", "cursor": "pointer",
        "display": "=if([$PercentColumn] != '' && (@currentField == 'Not Started' || @currentField == 'Returned' || @currentField == 'Error'), 'inline-block', 'none')"
      }
    }
  ]
}
```

## 6. The worker

Run `grade-review worker` on your workstation (or a server later). Every 5 minutes it picks up rows
with Status = **Submitted** and does the following:

1. Pulls each student's percentage (from the row's *Percentage Column*) and letter grade (from the
   department's *Overall Grade* column), reading merged parent shells rather than their child sections
   and counting each student once. If a column name doesn't exist, the row goes to **Error**, and
   *Processing Error* lists the gradebook's actual columns so the course director can correct the name.
2. Reads the attached CAR for the historical GPA trend.
3. Uploads the roll-up PDF and gradebook CSV to *Grade Review Files*.
4. Writes the stats and an *Approval Summary* onto the row and sets Status = **Instructor Review**,
   which starts the approval flow.

If something fails, Status = **Error** with the reason in *Processing Error*. Fix it, then click Submit again.

## 7. Flow: approvals (Course Director → XO → Dept Head)

Create an automated cloud flow:

**Trigger:** SharePoint **When an item is created or modified** (Grade Review Tracker).
Under *Settings → Trigger conditions*, add:

```
@equals(triggerOutputs()?['body/Status/Value'], 'Instructor Review')
```

**Step 1: Course Director confirms**

- **Start and wait for an approval**: *Approve/Reject – First to respond*
  - Title: `Confirm grade roll-up: @{Title} @{Term}`
  - Assigned to: `Course Director Email`
  - Details: `Approval Summary`
  - Item link: `Roll-up PDF`, Item link description: `Open roll-up PDF`
- **Condition** `Outcome` is equal to `Approve`
  - **Yes → Update item:** Status = `XO Review`, Instructor Approved By Claims =
    `Responses Approver email`, Instructor Approved On = `utcNow()`
  - **No → Update item:** Status = `Returned`, Review Comments = `Course Director: <Responses Comments>`,
    then **Terminate** (Succeeded)

**Step 2: XO verifies against Blackboard.** The same pattern, with:

- Assigned to: the XO's email
- Details: `Please compare against Blackboard: @{Blackboard Course}` followed by a blank line, then `Approval Summary`
- Yes: Status = `Dept Head Review`, XO Approved By/On. No: Status = `Returned`, comments prefixed `XO:`

**Step 3: Department Head approves.** The same pattern, with:

- Title: `Grade approval required - @{Title} | @{Term} Final`
- Assigned to: the Dept Head's email
- Details:
  `**XO verification:** complete (@{XO approver name}, @{XO response date})`, a blank line, then `Approval Summary`
- Yes: Status = `Approved`, Dept Head Approved By/On. No: Status = `Returned`, comments prefixed `Dept Head:`

Every *Update item* action also needs `Title` = `Title` (a required field).

Approvers get an actionable email and a Teams card with Approve/Reject and a comment box, like the
prototype. Approvals render basic markdown, so the summary shows as bold labels and bullet lists.
The full visual roll-up (charts) is the linked PDF.

**On resubmission** (after Returned): the course director fixes the issue and clicks Submit. The worker
rebuilds the roll-up (Submission Version + 1), and the chain starts again from Step 1.
