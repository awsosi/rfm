# Plan: select all, image rules, folder replace

Status: **waiting for approval**. Nothing except this file has been changed.
Branch: `feature/rfm-validation-and-replace` (from `dev-vf` at `d1d491e`, the same commit as `vf`).

## 1. What exploration found

| Topic | Finding |
|---|---|
| Who touches files | Only the **Windows worker** (C# .NET 4.8). The API container has no share mounted; it queues commands in `worker_commands` and the worker polls for them. |
| Push today | `explorer.html` / `app.js` -> `POST /api/operations/push/batch` -> `run_catalog_preflight` (PolkaSQL name + `validate_dir` on the worker) -> worker `copy` A: -> B: (merges into an existing folder) -> `delete` of the source, or `move` to C: when archiving is on. |
| Other push clients | RFM Tray uses `POST /api/operations/push`. It pushes unattended, so it cannot answer a confirmation. |
| Stack | FastAPI, async SQLAlchemy, PostgreSQL 16, Redis; vanilla JS served by Flask. Migrations run in `entrypoint.sh` (`alembic upgrade head`); head is `023`. |
| Roles | USER < MANAGER < ADMIN. Admin system settings also require a recent password (`require_recent_auth`). |
| Tests | pytest with an in-memory `FakeWorkerService`. No frontend test setup. `tests/test_auth.py` already fails (known, in `TODO.md`). |
| DEV paths | The DEV database has worker `RADIUS1` with `C:\PathA`, `C:\PathB`, `C:\PathC`. `.env` `PATH_B` is `\\192.168.100.10\Zasoby-test\KATALOG`. **Neither is the production share.** |

The paths in the database are what the worker sent when it registered, and an admin can edit them;
the worker uses its own copy. RADIUS1 also serves the production share, so before any write test I
will read the live prefixes with the worker's read-only `get_status` command, and stop if they
differ from `C:\Path*`.

## 2. Main design decision: where ExifTool runs

**Proposal: ExifTool runs in the API container. The worker sends only the metadata bytes.**

1. New read-only worker command `read_headers`: for each image it returns the file size and the byte
   ranges that are not pixel data (PNG: every chunk except `IDAT` payloads; JPEG: everything up to
   the scan, plus the end marker; TIFF: header, IFDs and tag values without strips/tiles; WebP:
   non-image chunks). It seeks over pixel data and never reads or decodes it.
2. The API recreates each file as a *sparse* file of the same length in a temporary directory and
   runs one `exiftool -j -n -G1` process per folder (argument list, no shell).

Why not `exiftool.exe` next to the worker: the worker reads network shares by impersonating the
share account on its thread. A child process does not inherit that and would run as Network Service,
without access to the share. It would also mean one more program to install and update on Windows.

Tested with a prototype (ExifTool 13.25, the Debian 13 version; synthetic 2000x3000 files):

- Metadata from the rebuilt files was **identical** to that from the full files: 2 PNG, 2 JPEG
  (one progressive), including XMP placed *after* the pixel data.
- 2-4 KB sent per file instead of 5-9 MB. Real files with more XMP or thumbnails will be larger.
- 100 files: 1.4-1.8 s in ExifTool. Reading 100 full files took 2.0-2.4 s, and 27 s on the first,
  uncached run. The final report will measure the whole path.
- TIFF and WebP range selection is not prototyped yet. If one cannot be parsed, the file is
  reported as unreadable and handled by `on_missing`; it is never silently passed.

`-fast` is not used: the gain is small and it may skip metadata stored after the pixels.

**Consequence: Features 2 and 3 need a new worker build.** This host has no Windows toolchain. I can
compile and test the C# file code under Mono in a container, but you must build and install the DEV
worker before the features can be tried in the DEV UI.

### Tag names confirmed with `exiftool -G1 -n`

| In the request | Actual name |
|---|---|
| `PNG:PixelsPerUnitX`, `PNG:PixelUnits` | `PNG-pHYs:PixelsPerUnitX`, `PNG-pHYs:PixelUnits` |
| `ICC_Profile:ColorSpaceData` | `ICC-header:ColorSpaceData` (value `"RGB "`, so values are trimmed) |
| `File:FileSize` | `System:FileSize` |
| `File:ImageWidth/Height` | JPEG as given; PNG `PNG:ImageWidth/Height`; TIFF `IFD0:ImageWidth/Height` |
| Others in the table | as given |

I had no real product files; please test a few with "Testuj na pliku".

## 3. Feature 1: "Zaznacz wszystkie"

Files: `explorer.html`, `ui.js`, `app.js`, `pl-PL.json`, `en-US.json`, `style.css`.

- Checkbox in the list header (checked / partly checked / unchecked) and "Zaznaczono: N".
- It selects folders only, never files or `..`, and only the rows shown. The list loads 50 rows at a
  time and search returns at most 100, so "all" means all *loaded* rows; the counter will say
  "N z M widocznych" so this is clear.
- **Existing bug to fix with it:** push builds the path as current folder + name. Search is recursive,
  so a result from a subfolder gets the wrong path. Push will use the row's own path.

## 4. Feature 2: image rules

### Database (migration `024`)

| Object | Purpose |
|---|---|
| `image_rule_configs` | One row per saved version: full `config` JSON, `diff` JSON, user, time, comment. The newest row is active; restoring adds a new row. Version 1 is seeded with the defaults. |
| `image_validation_runs` | One row per validated folder: user, scope, path, rule version, results JSON, duration, file fingerprint, `operation_id` once pushed, who accepted the warnings. |
| `image_tags_seen` | Tag name, example value, last seen. For autocomplete. |
| `operationtype` + `REPLACE` | Feature 3. |
| `config` rows | `image_rules_enabled`, `replace_*` (section 5). Existing values are kept. |

This is a separate revision, like 012-023, because 001 is already applied on live databases.

### Engine: `backend/api/services/image_rules/`

- `defaults.py`: built-in rules, also used by the seed and "Przywróć domyślne".
- `engine.py`: pure functions, metadata + config -> results. No I/O.
- `metadata.py`: `read_headers`, sparse files, ExifTool.

Details the request leaves open:

- **DPI:** the value is rounded to the configured precision (default 0 decimals) and then compared,
  so 2835 px/m = 72.009 becomes 72 and passes 70-72. X and Y are both checked. JFIF dots/cm are
  converted. JFIF without a unit counts as missing. For TIFF the container *is* `IFD0`.
- **Severity:** `block` for all built-in rules.
- **`on_missing`:** ICC `warn`, as requested. DPI `warn`, because JPEGs saved without a JFIF header
  have no container DPI. Photoshop mode, desaturation and file size `skip`. Dimensions, colour mode
  and format `block`.
- **`formats`** is matched against the real file type, so a JPEG named `.png` gets the JPEG checks.
- **Custom regexes** have a length limit and are compiled on save.
- The existing checks (minimum count, file names, magic bytes) stay. The magic-byte check already
  blocks a `.png` that is a JPEG; disabling the new format rule does not disable it.

### Endpoints

| Endpoint | Access |
|---|---|
| `GET /api/admin/image-rules`, `/history`, `/tags` | ADMIN |
| `PUT /api/admin/image-rules`; `POST .../reset`, `.../restore/{version}` | ADMIN + recent password |
| `POST /api/admin/image-rules/test-file` | ADMIN |
| `POST /api/operations/validate` (one folder, scope) | USER |
| `push`, `push/batch`: new optional `accept_warnings` (run ids) | USER |

Saving sends the version it was based on; if someone else saved first, the answer is 409.

### Push flow

1. The UI validates the selected folders one by one, with progress, and shows the report: folder,
   then file, then rule, severity and message.
2. Blocked folders are excluded. Folders with warnings need a tick. Then the push starts.
3. **The server enforces the same result.** It reuses a run only if the file names, sizes and dates,
   and the rule version, are unchanged; otherwise it validates again.
4. The run is linked to the operation and shown in the operation details.

RFM Tray: a folder with blocks or unaccepted warnings is refused as a validation failure, and the
user finishes it in the WebUI. The installed Tray does not know the new reason texts; I will add
them, which needs a new MSI. Until then it shows a less clear message.

**Not covered:** files added to a catalog by UPDATE are not checked by the new rules, since the
request defines the scopes as push and replace.

## 5. Feature 3: "Podmiana zawartości folderu"

### Steps per folder

1. Lock the source and the catalog (the existing Redis `path_lock`). Run the product name check, the
   existing content checks and the image rules (scope `replace`).
2. New worker command `find_dir`: exact, case-sensitive name match under B:, backup folder excluded.
   0 or more than 1 match is an error; several matches are listed.
3. Preview: files to remove, add and overwrite, with a token for the state of both folders. A dry run
   stops here. Running needs the token; if anything has changed since, 409 and a new preview.
4. **Copy the new files to a staging folder on the same share**, then compare names and sizes. The
   catalog is untouched during this slow part.
5. New worker command `swap_dir`: rename catalog -> backup, then staging -> catalog. If the second
   rename fails, the worker immediately renames the backup back.
6. Check that the catalog holds exactly the new files; otherwise restore the backup.
7. Remove or archive the source, using the existing push code. If that fails, the new catalog stays
   and the user is told, as push does now.
8. Operation record, and an audit entry with user, time, folder, removed and added files, backup path.

### Why this order

You asked for "move the old files out, then copy the new ones in". Copying first gives the same
result, but a failed or interrupted copy never touches the live catalog, and the catalog is missing
only between two renames instead of for the whole copy. This needs backup and staging to be on the
**same share as KATALOG**: a rename there does not copy data. Across shares Windows copies and
deletes file by file, so such a backup path is refused when it is saved.

If the worker times out, the API does not guess: it lists the catalog, staging and backup, finishes
or reverts if the state is clear, and otherwise marks the operation failed with the backup path.
A file held open by another program makes the first rename fail, with nothing changed.

### Settings

| Key | Default |
|---|---|
| `replace_enabled` | `true` on DEV |
| `replace_backup_path` | `B:/_backup` -> `_backup/<folder>/<YYYYMMDD-HHMMSS>/` |
| `replace_backup_retention_days` | `30`; `0` = keep forever |
| `replace_search_depth` | `1` (directly under KATALOG, where push writes) |

Cleanup deletes only backups recorded by a REPLACE operation that are past retention.

### Other effects

- PIM receives the `updated` event with the full new file list, as for UPDATE. PIM is off on DEV.
- REPLACE gets its own type in the history, filters, manager view and operation details.
- There is no "restore this backup" button in this version; it would be a manual move.
- Endpoints: `POST /api/operations/replace/preview` and `POST /api/operations/replace`.
- UI: a separate section in the explorer, visible only to the permitted role.

## 6. Tests

- **Rules and API:** pytest in the dev API container, fixtures made with Pillow + ExifTool. The image
  gets ExifTool; Pillow is for tests only. Every case in the request is covered.
- **Database:** a separate `filemanager_test` database on the DEV PostgreSQL; the DEV data is not used.
- **Replace:** the extended `FakeWorkerService`, then the real C# file code under Mono on a temporary
  sandbox directory: extras, 0 and several matches, failure mid-copy, failure between renames, dry run.
- **`read_headers`:** the C# output must give the same ExifTool JSON as the full file, for each format.
- **Select all:** browser test with mocked API answers, with and without a filter.
- **Mono is not Windows:** SMB, file locks and impersonation must be tested on the DEV worker by hand.

## 7. Work order and main files

1. Feature 1: frontend only, usable straight away.
2. Migration, models, engine, ExifTool in `backend/Dockerfile`: `models.py`, `024_*.py`, `image_rules/`.
3. Worker: `CommandHandler.cs`, `FileOperations.cs`, new `ImageHeaderReader.cs`, the `.csproj`.
4. Admin API and panel: new `routes/image_rules.py`, `js/admin-image-rules.js`, `admin.html`.
5. Push integration: `app.py`, `schemas.py`, `app.js`, `operation-details.js`, Tray texts.
6. Replace: new `replace_service.py`, `routes/replace.py`, `js/replace.js`, `background_tasks.py`.
7. Docs (`DONE.md`, `TODO.md`, `LESSONS_LEARNED.md`) and the final report.

## 8. Promotion

`promote-dev-to-prod.sh` fast-forwards `vf` to `dev-vf`, backs up the source tree, database and `.env`,
rebuilds the **api** and **webui** images, and recreates them. The API start applies migrations.

| Change | Carried? |
|---|---|
| Code, migration 024, default rules, config rows | Yes |
| ExifTool in `backend/Dockerfile` | Yes, the image is rebuilt |
| `.env` | No, by design. No new variables are planned |
| Admin Panel settings changed on DEV, including edited rules | **No.** Prod gets the defaults |
| Windows worker, RFM Tray | **No.** Manual |
| MANAGER accounts | **No.** Assigned in the Admin Panel |

Also needed:

- The script requires DEV to be on `dev-vf` and pushed, so the feature branch must be merged first.
- **Install the new worker on prod before promoting.** The new commands are additions, so the current
  API works with it. The other way round, every push is refused while `image_rules_enabled` is on.
- **Rollback gap:** older code cannot load `REPLACE` operations, so after a rollback the history
  fails if any exist. The script's rollback text covers only the similar `OFFLINE` case.
- The script does not check ExifTool or the new routes. The final report will include a suggested diff.

## 9. Decisions (answered 2026-12-14)

1. Yes: ExifTool in the API; the owner builds and installs the worker on DEV.
2. Nothing scans KATALOG: backup and staging stay in `B:/_backup`.
3. Replace permission per **role** and per account: default MANAGER and ADMIN; an account's
   allow/deny overrides its role (`replace_allowed_roles`, `replace_account_overrides`).
4. Product folders sit directly under KATALOG (depth 1). **"Only photos" is the default push
   mode:** only photos matching the name rules are copied; other files are ignored, not blocking.
   They and subfolders stay in the source and are listed (never destroyed).
5. Retention is a setting, 30 days on DEV and prod.

Files as built: the admin tab is `js/admin-rules.js`; the check report shared by push and replace
is `js/send-report.js`.

### Original questions

1. **Approach:** ExifTool in the API plus a new worker build that you compile and install on DEV?
2. **Backup location:** does anything scan KATALOG (image host sync, PIM, ERP)? It would see
   `_backup` and the staging folder. If so, the worker needs a separate backup path on the same share.
3. **Who may use replace:** proposed MANAGER and ADMIN.
4. **Nested catalogs:** are folders in KATALOG ever deeper than the first level? With depth 1,
   "several matches" cannot occur on Windows. A deeper search is slower on a large share.
5. **Retention:** is 30 days right, and what should it be for prod?
