# Plan: refused PUSHes after the 15 Dec release (image rules / name check)

Status: **waiting for approval**. Nothing in the repo has been changed yet.
Branch: `dev-vf` (same commit as prod: `3b0b796`, deployed to prod 2026-12-21).
Found: 2026-12-22, from one remote user (`vzwe`, works in `A:/DO KATALOGU/Ewa`).
Evidence lives in the session scratchpad only: prod `docker logs file-manager-api`
(WARNING+ only, INFO is not logged on prod) and `image_validation_runs` for that user.

## 1. What happened (evidence)

The user reported a "product name validation" error on PUSH from the WebUI, only them.
The names themselves are fine: every push that reached `run_send_gates` had
`catalog_valid=True`, including `TORBA AW2B0T32RYY 0-0NO` and
`SPODNIE M1S153100007 S0547-V0029`.

From 08:37 to 10:04 UTC: 172 `image_validation_runs` rows, `operation_id` empty on all of them.

| Rows | Path form | What they are | Outcome |
|---|---|---|---|
| 142 | clean, `A:/DO KATALOGU/Ewa/<folder>` | PUSH, `run_send_gates` | 130 `PUSH refused ... images=warn`, 12 `images=block` |
| 30 | mixed, `A:/DO KATALOGU/Ewa\<folder>` | dry-run check, `/api/operations/preflight` | catalog check broke, `Invalid \escape: line 1 column 67` |

Example, SPODNIE: pushes at 09:21, 09:43, 09:56 and 10:03 each found the same 5 warnings
(missing DPI on the JPGs, missing ICC profile on `1.png`), `warnings_accepted=false`, and
**no dry-run check row before any of them**. At 10:04:03 a dry-run check with the mixed path.

### The 142 refusals: RFM Tray, by design (not a bug); confirm with the access log
- First guess was an outdated WebUI tab (the pre-`0bf88f3` WebUI pushed without a check or
  `accept_warnings`). **Ruled out:** closing every tab and reopening with Ctrl+F5 did not help.
- What fits instead is RFM Tray watching `DO KATALOGU\Ewa`. It pushes through `POST /api/operations/push` with no check and
  no `accept_warnings` (`clients/windows/Tray/RfmClient.cs:206`). It scans every 10 s and pushes finished
  folders one after another (the 08:37 burst, ~5 s apart) and pushes again later (`CatalogWatcher.cs:388,407`).
  It gets its path from `/api/path/resolve`, which always returns `/` (the clean paths).
- By design, the Tray refuses a folder with photo warnings and the user finishes it in the WebUI
  (`docs/plan-validation-replace.md:132`). So these refusals are expected; **the bug is that the
  WebUI cannot finish them** (Bug B).
- **Confirmed by the owner (2026-12-22):** the user has RFM Tray installed, watching that folder.
  Could not be proven per request from prod: uvicorn access lines and `Preflight for ...` are INFO, and prod
  logs WARNING+ only (the grep for `POST /api/operations/...` returned nothing). If ever needed, the
  user's `%LOCALAPPDATA%\RFM\Logs\RFMTray.log` has `PUSH <path> ... -> <status>` per push (`RfmClient.cs:204,293`).
- Optional, ask the owner: log a refused preflight at WARNING (like `PUSH refused` in `run_send_gates`,
  `api/app.py:661`), so the next incident shows the WebUI side in prod logs too.
- Side finding, still worth hardening (Step 3, lower priority): `pages/explorer.html:407-408` and
  `frontend/server.py:97-119` have no cache control or version, so a tab left open across a
  deploy runs old JS against a new API.

### Bug B: name check on a path with `\` (the 30 broken checks): **the reported error**
Sequence on 2026-12-22: the Tray refuses at 08:37 (warnings), the user opens the same folders in the WebUI at
08:45, and the WebUI check fails with the "product name validation" error. It does so for every folder
in `A:/DO KATALOGU/Ewa`, so the user cannot finish anything. A reload does not help.
- `run_catalog_preflight` (`api/app.py:570`) takes
  `os.path.basename(path.rstrip('/\\'))`. On Linux, basename only splits on `/`, so
  `A:/DO KATALOGU/Ewa\TORBA ...` gives `Ewa\TORBA ...`, which is sent to PolkaSQL.
  `image_rules/store.py:93` already does `.replace("\\", "/")` first; the name check does not.
- PolkaSQL echoes the name back without escaping the backslash, so `polka_json`
  (`api/services/polka.py`) raises `JSONDecodeError`, caught by the catch-all in
  `catalog_validation_service.py:280` and reported as `catalogValidation.serviceUnavailable`.
- Probable cause on the Polka side: `docs/polkasql/RFM_ValidateProductName.sql:100,101,105,156,166,178`
  escape with `REPLACE(x, '\', '\\')`. In SQL Anywhere the literal `'\\'` is **one** backslash,
  so that replace does nothing. To verify on PolkaSQL (`SELECT LENGTH('\\')`), and check that the
  deployed procedure matches the file.
- Also a mismatch with Bug A's guard: a check on `...\X` and a push on `.../X` are different
  `path` values, so a confirmation from one never matches the other (`store.py:138`).

### Where the mixed paths come from (probable; reproduce in Step 4)
The WebUI listing is the only source of `file.path` (`ui.js:221` reads `input.dataset.path`). The clean
pushes were the Tray's (`/api/path/resolve`), so nothing contradicts the worker theory any more.
Why only this user: likely they are the only one working in a **second-level** folder. Listing `A:/DO KATALOGU`
resolves to a path with no `/` in it and comes back clean; listing `A:/DO KATALOGU/Ewa` has a `/` and comes back mixed.
Suspect: the worker builds child paths with
`virtualPrefix + "/" + d.Substring(prefixToRemove.Length)` (`workers/FileManagerWorker/FileOperations.cs:956,967`;
search: `1233,1243`; also `1541`), and `ResolvePath` (`:174-201`) keeps the `/` of the request.
Then `Path.Combine(prefix, "DO KATALOGU/Ewa")` -> `Directory.GetDirectories` returns
`\\srv\share\DO KATALOGU/Ewa\TORBA ...` (.NET Framework keeps the caller's separators and joins
with `\`), so the virtual path becomes `A:/DO KATALOGU/Ewa\TORBA ...`. That fits the logged name
exactly, but not the clean old pushes from the same folder. Reproduce before fixing (step 4).

## 2. Fixes, in order

### Step 1: one virtual-path normaliser at the API boundary (fixes B, protects A's guard)
- Add `normalize_virtual_path(path)` next to `validate_path_a`/`validate_path_b`
  (`api/app.py:465,500`), or in a small shared module if `schemas.py` cannot import from
  `app.py`: `\` -> `/`, collapse `//`, strip a trailing `/`, uppercase the drive letter.
  Same rules as the WebUI `normalizePath` (`frontend/js/utils.js:222`).
- Apply it with a Pydantic `field_validator` on every request field that carries an A:/B: path,
  so all gates, locks (`_get_path_lock`), `published_path`, image runs and operations see one form:
  `FileCopyRequest` (244), `FileMoveRequest` (253), `FileDeleteRequest` (262),
  `FileMkdirRequest` (270), `FilePushRequest.source_path` (281), `FileUpdateRequest.catalog_path` (356),
  `PreflightRequest.source_path` (446), `ReplaceRequest.source_path` (466),
  `FilePushBatchRequest.source_paths` (480). Grep `schemas.py` and `routes/*.py` for any other
  `*_path` request field (e.g. `routes/replace.py`, `routes/path.py`).
- Also make the folder-name extraction itself separator-proof (DRY with `store.py:93`):
  one helper `folder_name(path)` used by `run_catalog_preflight` (`app.py:570`),
  `published_catalog_path` (`app.py:~710`) and `image_rules/store.py:93`.
- Normalise `item.path` in the list endpoint (`app.py:~790`) and the worker-search fallback
  (`app.py:~885`), so the WebUI never holds a mixed path even before the worker is fixed.
- Tests (`backend/tests/`): preflight and batch push with `A:/X/Y\Z` reach PolkaSQL as `Z`;
  a warning confirmed from a check on `A:/X/Y\Z` is accepted by a push on `A:/X/Y/Z`;
  the listing returns `/` only.

### Step 2: tolerate a raw backslash from PolkaSQL (defence) and fix the procedure
- `polka_json` (`api/services/polka.py`): on `JSONDecodeError`, retry once after doubling every
  backslash that does not start a valid JSON escape (`re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', text)`).
  Keep the cp1250 fallback order. Test in the style of `tests/test_polka_charset.py`
  (local server answering `{"catalog_name": "Ewa\TORBA ..."}`).
- `catalog_validation_service.py:280`: report a parse failure as its own reason
  (e.g. `catalogValidation.invalidResponse`, with i18n in `frontend/locales/en-US.json` and `pl-PL.json`
  and the Tray outage list in `clients/windows/Tray/RfmClient.cs:62-67`) and log the first ~200
  bytes of the body, not "service unavailable". Ask the owner whether this is wanted (KISS).
- `docs/polkasql/RFM_ValidateProductName.sql` (and `RFM_ProductDetails.sql`, same pattern?): escape with
  `CHAR(92)`: `REPLACE(REPLACE(x, CHAR(92), CHAR(92) || CHAR(92)), '"', CHAR(92) || '"')`.
  Hand the change to whoever deploys PolkaSQL procedures; RFM must not depend on it (Step 2's first bullet).

### Step 3 (lower priority, hardening): outdated WebUI tabs and cache
Not the cause of this incident (see section 1), but a real gap when a deploy changes the API contract.
- `frontend/server.py:97-119`: send `Cache-Control: no-cache` for pages, JS, CSS and locales, so
  every load revalidates (ETag/Last-Modified from `send_from_directory`). ES module imports
  (`import ... from './api.js'`) are covered too, unlike a `?v=` on the entry script only.
- Version check in the WebUI: `server.py` already injects `API_URL_PUBLIC` into every page; inject the RFM
  version the same way (or read `/health` at load), then compare with `/health` on WebSocket
  reconnect and every few minutes. On mismatch show a banner that can't be dismissed, "Nowa wersja RFM - odśwież stronę"
  (i18n), and block PUSH/UPDATE/REPLACE until reload. Version source: `api/version.py`
  / `/app/RFM_VERSION`; never hard-code (CLAUDE.md "Versioning").
- Tabs already open on the old code will not get this banner. Optional server-side guard, decide with the owner:
  the WebUI sends `X-RFM-Client: webui/<version>` on mutating calls; `push/batch`, `push`,
  `update`, `replace` answer 409 `client_outdated` to a browser call with no or older header.
  The Tray and Launcher send their own versions; don't break them (check `RfmClient.cs` headers first).
- Playwright test (`frontend/tests/run.sh`): banner appears when the mocked `/health` version differs.

### Step 4: find and fix the mixed paths at the source (worker)
- Reproduce with the Mono sandbox (`backend/tests/sandbox_worker.py`, `workers/TestDriver/`):
  list `A:/X/Y` and `A:/X`, search under `A:/X`, print the returned `path`s. Mono may join
  differently from .NET Framework on Windows; if it cannot reproduce, check on DEV worker `RADIUS1`
  with a read-only `list` of a two-level folder (read-only commands only; RADIUS1 also serves the
  production share, see `docs/plan-validation-replace.md` section 1).
- Fix in `FileOperations.cs`: in `ResolvePath` (174-201) replace `/` with `\` in `relativePath`
  before `Path.Combine`; when building virtual paths (956, 967, 1233, 1243, 1541) replace `\` with
  `/` in the relative part. Keep `ValidatePath` traversal checks working on the normalised path.
- If the reproduction does not show mixed paths, the mixed path came from elsewhere (Launcher hand-off `handlePrepareAction`
  `app.js:3139`, `/api/path/resolve` `routes/path.py:100-132`, search results), fix there instead.
- Needs a worker build and rollout (version stamped by `Version.targets`). Step 1 covers prod until then.

### Step 4b: the rules list hides `on_missing` (Admin Panel -> Reguły zdjęć)
On 2026-12-22 the owner set every rule to "Informacja" (v3), yet the user's pushes still warned. The list shows only
`severity`, which applies when a value **fails**. A **missing** tag uses `on_missing` (`engine.py:463-464`, only
skip/warn/block; DPI and ICC default to `warn`), and it is visible only inside the rule editor
("Gdy w pliku brak potrzebnego tagu"). All 331 warnings under v3 were `state: missing` (DPI on JPGs, ICC on PNGs).
Fix in `frontend/js/admin-rules.js`: show both settings on the list row, e.g. "Informacja • brak tagu: ostrzeżenie".
Ask the owner whether `on_missing` should also accept `info`.

### Step 5: docs
- `LESSONS_LEARNED.md`: (1) a server-side gate that needs a new client field breaks every
  already-open tab: cache headers and a version check must ship before or with such a gate;
  (2) normalise virtual paths once at the boundary, never per feature; (3) SQL Anywhere `'\\'` is one character.
- `DONE.md` entry; `TODO.md`: remove the ACTIVE BUGS line for this plan.

## 3. Checks after deploy (prod, read-only)
- `image_validation_runs` for active users: every push row is preceded by a check row on the
  **same** `path`, no `path` with `\`, and `warnings_accepted=true` where the user confirmed.
- `docker logs file-manager-api`: no `Catalog validation failed ... Invalid \escape`, and
  `PUSH refused ... images=warn` only when the user really did not confirm.

## 4. Not in scope
- Whether the DPI / ICC profile warnings themselves are right (the 12 `block` rows and
  `brak danych dpi` on JPGs). Review separately in Admin Panel -> Reguły zdjęć if users disagree.
