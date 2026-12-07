# SharePoint & Power Automate setup

No app registration and no premium connectors. The scripts reach SharePoint through two
standard tools:

- **OneDrive sync** of a SharePoint folder. Roll-up PDFs and CSVs are saved into the synced
  folder, and OneDrive uploads them.
- **The "Grade Review Bridge" flow.** Python drops a request file into `_bridge/outbox` inside that
  folder. The flow runs each request with *Send an HTTP request to SharePoint* (as you) and writes
  the answers to `_bridge/inbox`.

Each bridge round trip takes about 1–3 minutes (sync plus flow trigger). A `sync` or a worker
pass needs three round trips.

## 1. Choose a folder, restrict it, and sync it

The scripts need one SharePoint folder, synced to your PC, to hold the roll-up files and the
`_bridge` subfolder. Use **either** option.

**Option A: an existing folder** (e.g. `Grade Review` in the site's *Documents* library)

1. **Restrict access:** on the folder, **Manage access → Advanced → Stop inheriting permissions**,
   then remove everyone except you, the course directors, the XO and the Dept Head. The folder will
   hold student grades, and without this anyone with access to the library could see them.
2. **Sync:** if the library is already synced on your PC, the folder is already in File Explorer.
   Otherwise open the folder in SharePoint and click **Sync** (or **Add shortcut to My files**).
3. **Note its two addresses for `config.toml`:**
   ```toml
   [sharepoint]
   library_local_path = 'C:\Users\you\Your Org\DFCS - Documents\Grade Review'   # single quotes
   library_url = "https://yourtenant.sharepoint.com/sites/DFCS/Shared Documents/Grade Review"
   ```
   - `library_local_path`: in File Explorer, right-click the folder → **Copy as path**.
   - `library_url`: the plain address site → library → folder. The built-in *Documents* library's
     address is `Shared Documents`. Don't use a "Copy link" sharing link.
4. Note the **library name** (e.g. *Documents*) and the **folder path** within the site
   (e.g. `/Shared Documents/Grade Review`). You'll need both in step 2.

**Option B: a new library**

1. On the department site: **New → Document library**, named **Grade Review Files**.
2. **Settings → Library settings → Permissions:** stop inheriting, and grant access only to you, the
   course directors, the XO and the Dept Head.
3. Open the library and click **Sync**.
4. In `config.toml`:
   ```toml
   [sharepoint]
   library_local_path = 'C:\Users\you\Your Org\DFCS - Grade Review Files'
   library_url = "https://yourtenant.sharepoint.com/sites/DFCS/Grade Review Files"
   ```
   The library name is *Grade Review Files* and the folder path is `/Grade Review Files`.

**Either way:** right-click the synced folder → **Always keep on this device**, so bridge replies
arrive promptly.

## 2. Build the "Grade Review Bridge" flow (once)

Power Automate → **Create → Automated cloud flow**, named `Grade Review Bridge`.

**Trigger:** SharePoint **When a file is created (properties only)**
- Site Address: the department site
- Library Name: the library from step 1 (e.g. *Documents*, or *Grade Review Files*)
- **Settings → Trigger conditions → + Add:**
  ```
  @contains(triggerOutputs()?['body/{Path}'], '_bridge/outbox/')
  ```
  Without this, every other file saved to the library would start a run.

**Action 1:** SharePoint **Get file content**
- Site Address: the department site; File Identifier: `Identifier` (from the trigger)

**Action 2:** **Compose**, renamed to `Requests`, with this expression in *Inputs*:
```
if(contains(string(body('Get_file_content')), '$content'), json(base64ToString(body('Get_file_content')?['$content'])), body('Get_file_content'))?['requests']
```

**Action 3:** **Initialize variable**: Name `responses`, Type **Array**, Value `[]`

**Action 4:** **Apply to each** (the new designer calls it **For each**; rename it to exactly
`Apply to each`, because the expressions below use that name), over `outputs('Requests')`. Leave
concurrency **off**, because requests must run in order. Inside it:

- **Send an HTTP request to SharePoint**
  - Site Address: the department site
  - Method: *Enter custom value* → `items('Apply_to_each')?['method']`
  - Uri: `items('Apply_to_each')?['uri']`
  - Headers: switch to text mode → `items('Apply_to_each')?['headers']`
  - Body: `items('Apply_to_each')?['body']`
- **Append to array variable**: Name `responses`, Value (one expression):
  ```
  addProperty(addProperty(json('{}'), 'status', outputs('Send_an_HTTP_request_to_SharePoint')?['statusCode']), 'body', body('Send_an_HTTP_request_to_SharePoint'))
  ```
  **Configure run after:** tick both *is successful* and *has failed*, so errors are reported back
  instead of stopping the flow.

**Action 5:** SharePoint **Create file**
- Site Address: the department site; Folder Path: your folder path from step 1 + `/_bridge/inbox`
  (e.g. `/Shared Documents/Grade Review/_bridge/inbox`, or `/Grade Review Files/_bridge/inbox`)
- File Name: `{FilenameWithExtension}` (from the trigger)
- File Content: `string(variables('responses'))`
- **Configure run after:** *Apply to each* is successful **or** has failed

**Action 6:** SharePoint **Delete file**: File Identifier = `Identifier` (from the trigger)

Save and turn the flow on.

## 3. Test the bridge, then create the list

```powershell
grade-review bridge-test     # should print: Bridge works: connected to site '...'
grade-review setup-list      # creates "Grade Review Tracker" with all columns
grade-review sync --dry-run  # shows what would be created
grade-review sync            # fills the list (Course Director set when Blackboard makes it unambiguous)
```

If `bridge-test` times out:
- Check that OneDrive shows the folder as synced.
- Check that a file appeared in `_bridge/outbox` on the website.
- Look at the flow's run history for errors.

## 4. List settings

- **Attachments:** leave enabled. Course directors attach the CAR there.
- **Advanced settings → Item-level permissions:** set Read and Edit to *All items*.

## 5. Views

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

## 6. Column formatting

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
    { "elmType": "span", "txtContent": "@currentField", "style": { "padding-right": "8px" } },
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

## 7. The worker

Run `grade-review worker` on your workstation during grade review. OneDrive must be running and
you must be signed in to Blackboard. Every 5 minutes it does the following:

1. Finds rows with Status = **Submitted**, marks them **Processing** and downloads the attached CARs.
2. Pulls each student's percentage (from the row's *Percentage Column*) and letter grade (from
   *Overall Grade*), reading merged parent shells rather than their child sections and counting
   each student once.
3. Saves the roll-up PDF and gradebook CSV to `<your folder>/<year> <season>/<course>/` (e.g. `2026 Fall/CS471/`).
4. Writes the stats and *Approval Summary* to the row and sets Status = **Instructor Review**,
   which starts the approval flow.

If something fails, Status = **Error** with the reason in *Processing Error*. For example, a wrong
column name produces a list of the gradebook's actual columns. The course director fixes it and
clicks Submit again.

## 8. Flow: approvals (Course Director → XO → Dept Head)

Create an automated cloud flow:

**Trigger:** SharePoint **When an item is created or modified** (Grade Review Tracker).
Under *Settings → Trigger conditions*, add:

```
@equals(triggerOutputs()?['body/Status/Value'], 'Instructor Review')
```

**Step 1: Course Director confirms**

- **Start and wait for an approval**: *Approve/Reject – First to respond*
  - Title: `Confirm grade roll-up: @{Title} @{Term}`
  - Assigned to: `Course Director Email` (the Person column's email)
  - Details: `Approval Summary`
  - Item link: `Roll-up PDF`, Item link description: `Open roll-up PDF`
- **Condition** `Outcome` is equal to `Approve`
  - **Yes → Update item:** Status = `XO Review`, Instructor Approved By Claims =
    `Responses Approver email`, Instructor Approved On = `utcNow()`
  - **No → Update item:** Status = `Returned`, Review Comments = `Course Director: <Responses Comments>`,
    then **Terminate** (Succeeded)

**Step 2: XO verifies against Blackboard.** The same pattern, with:

- Assigned to: the XO's email
- Details: `Please compare against Blackboard: @{Blackboard Course}`, then a blank line, then `Approval Summary`
- Yes: Status = `Dept Head Review`, XO Approved By/On. No: Status = `Returned`, comments prefixed `XO:`

**Step 3: Department Head approves.** The same pattern, with:

- Title: `Grade approval required - @{Title} | @{Term} Final`
- Assigned to: the Dept Head's email
- Details: `**XO verification:** complete (@{XO approver name}, @{XO response date})`, a blank line,
  then `Approval Summary`
- Yes: Status = `Approved`, Dept Head Approved By/On. No: Status = `Returned`, comments prefixed `Dept Head:`

Every *Update item* action also needs `Title` = `Title` (a required field).

**On resubmission** (after Returned): the course director fixes the issue and clicks Submit. The worker
rebuilds the roll-up (Submission Version + 1), and the chain starts again from Step 1.
