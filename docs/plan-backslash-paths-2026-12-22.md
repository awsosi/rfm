# Plan: fix the `Ewa\...` path quirk (mixed `/` and `\` in virtual paths)

Status: **waiting for approval**. Nothing in the repo has been changed yet.
Branch: `dev-vf` (same commit as prod, `3b0b796`).
Background and evidence: `plan-push-refusals-2026-12-22.md` (the larger plan; its other steps are on hold).
Prod state meanwhile: the owner has switched photo rule checking off; it stays off until further notice.

## Problem

A user who works in a second-level folder (`A:/DO KATALOGU/Ewa`) cannot push from the WebUI.
Every check fails with the "product name validation" error.

1. The WebUI gets folder paths like `A:/DO KATALOGU/Ewa\TORBA AW2B0T32RYY 0-0NO` from the listing.
   Probable source: the worker builds `virtualPrefix + "/" + d.Substring(prefix.Length)`
   (`workers/FileManagerWorker/FileOperations.cs:956,967`, search `1233,1243`), and
   `ResolvePath` (`:174-201`) keeps the `/` of the request, so .NET returns
   `\\srv\share\DO KATALOGU/Ewa\TORBA ...`. A folder one level down has no `/` in it and lists clean, which is why only
   this user is affected.
2. The API takes the folder name with `os.path.basename(...)` (`api/app.py:570`), which on Linux
   splits only on `/`, so PolkaSQL is asked about `Ewa\TORBA ...`.
3. PolkaSQL echoes the `\` unescaped, `polka_json` fails (`Invalid \escape`), and the error is
   reported as `catalogValidation.serviceUnavailable`.
4. Latent and worse: `published_path` (`api/app.py:460-462`) also splits only on `/`, so a push
   that got past the checks would publish to `B:/Ewa\TORBA ...`, a subfolder of a new `Ewa` folder in KATALOG.

The RFM Tray is not affected: it gets its paths from `/api/path/resolve` (`/` only).

## Fix: normalise virtual paths in the API (one place, no worker release)

1. **Helper.** A small new module `backend/api/paths.py` (`schemas.py` must not import `app.py`):
   `normalize_virtual_path(path)`: `\` -> `/`, collapse repeated `/`, strip a trailing `/`
   (keep `A:` / `B:` roots), uppercase the drive letter. Same rules as the WebUI `normalizePath`
   (`frontend/js/utils.js:222`).
   Also `folder_name(path)`: the last segment of the normalised path.
2. **Responses.** `field_validator("path")` on `FileInfo` (`api/schemas.py:192`). That covers the
   listing (`app.py:773`), Elasticsearch search (`app.py:858`) and worker search (`app.py:898`) in one place,
   so the WebUI never holds a mixed path again.
3. **Requests.** `field_validator` with the helper on every request field carrying an A:/B: path,
   so locks, gates, `published_path` and operations all see one form:
   `FileCopyRequest` (244), `FileMoveRequest` (253), `FileDeleteRequest` (262), `FileMkdirRequest` (270),
   `FilePushRequest.source_path` (281), `FileUpdateRequest.catalog_path` (356), `PreflightRequest.source_path` (446),
   `ReplaceRequest.source_path` (466), `FilePushBatchRequest.source_paths` (480, each item).
   Before editing, grep `schemas.py` and `routes/*.py` for any other `*_path` request field. Leave
   Windows paths alone (`/api/path/resolve` `windows_path`, worker prefixes).
4. **Names.** Use `folder_name()` in `run_catalog_preflight` (`app.py:570`), `published_path`
   (`app.py:460`), `published_catalog_path` (`app.py:~705`) and `image_rules/store.py:93`
   (it already does `.replace("\\", "/")`; switch it to the shared helper so this is written once).

## Tests (`backend/tests/`, pytest)

- `normalize_virtual_path` / `folder_name`: `A:/X/Y\Z`, `A:\X\Y`, `a:/x//y/`, `A:`, `A:/`, `B:/Z`.
- Preflight and batch push with `A:/DO KATALOGU/Ewa\TORBA X 0-0NO` ask PolkaSQL for `TORBA X 0-0NO`
  and publish to `B:/TORBA X 0-0NO` (fake PolkaSQL as in `test_polka_charset.py`, fake worker as in
  `test_push_and_replace.py`).
- A listing whose worker returns `A:/X/Y\Z` comes back as `A:/X/Y/Z`.
- Run the whole suite (`make test`). `tests/test_auth.py` already fails (known, `TODO.md`).

## Out of scope for now (see the larger plan if needed later)

- `polka_json` tolerating a raw `\`, and escaping it in the PolkaSQL procedure (`CHAR(92)`).
  After this fix RFM never sends a `\`, so it does not block anyone.
- Fixing the worker's path building (needs a worker build and rollout; the API now cleans up after it).
- Cache headers or a version check for the WebUI, and the rules list showing `on_missing`.

## Done when

- On dev: a push from the WebUI from a second-level folder works (path in `image_validation_runs` and
  `operations` uses `/` only).
- After promotion to prod: the user can push from `A:/DO KATALOGU/Ewa` in the WebUI, and
  `docker logs file-manager-api` has no `Catalog validation failed ... Invalid \escape`.
- `DONE.md` entry. Add to `LESSONS_LEARNED.md`: normalise virtual paths once at the API boundary,
  never per feature, and `os.path.basename` on Linux does not split on `\`.
