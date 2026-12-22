# Lessons Learned - RFM (Remote File Manager)

> **Critical patterns and anti-patterns discovered during development**
> **Purpose:** Prevent recurring bugs and document invisible failure modes
> **Last Updated:** 2026-12-22

---

## Virtual Paths: Normalise Once, at the API Boundary

**Problem:** The worker answered with `A:/DO KATALOGU/Ewa\TORBA ...`. `os.path.basename` on Linux does not split on `\`, so the "folder name" was `Ewa\TORBA ...`, and PolkaSQL refused every push from that folder.

**Why it is invisible:** A folder one level down lists with `/` only. The mixed form appears from the second level, and the error blames the PolkaSQL connection.

**Rules:**
1. A schema field holding an A:/B: path has the type `VirtualPath` (`api/paths.py`), in requests and in responses. Never clean paths per feature.
2. Take the folder name with `folder_name()`, not `os.path.basename` or `rsplit("/")`.
3. Real Windows paths (`/api/path/resolve`, worker prefixes) are not virtual paths; leave them alone.

## A Deploy Does Not Reach Tabs That Are Already Open

**Problem:** A server-side gate that needs a new client field (`accept_warnings`) refuses every tab still running the old JavaScript, and the user cannot tell why.

**Rules:**
1. `frontend/js/version.js` covers this for every page that imports `api.js`. A new endpoint that changes a catalog belongs in its `CHANGES_CATALOGS`.
2. Compare with the version seen at page load, not one baked into the WebUI image: after rebuilding only the API, a baked version would never match and no reload would help.

## SQL Anywhere: `'\\'` Is One Backslash

**Problem:** `REPLACE(x, '\', '\\')` was meant to double backslashes for JSON but appears to do nothing: PolkaSQL answered `"Ewa\TORBA ..."`, which is not valid JSON.

**Rule:** Write a backslash as `CHAR(92)` in PolkaSQL procedures, and read their answers only with `polka_json()`.

## On a Windows Share, "Not Found" Does Not Mean "Gone"

**Problem:** Folder replace and backup cleanup ask the worker whether a folder exists. When the share is unreachable, `Directory.Exists` returns `false` and listing reports "not found", exactly as for a folder that is really missing.

**Why it is invisible:** In tests the share is always there. A short outage would make the API believe a swap never started (and retry it), or record a backup as deleted while it still exists.

**Rules:**
1. Never conclude from "not found" alone. Confirm with something that must exist: `_settle_swap` decides only when the catalog itself is seen, otherwise `state_unknown`; cleanup marks a backup deleted only when its parent folder answers.
2. When the state is unclear, stop and report the paths; do not guess.

## Metadata Checks: Send the Headers, Not the Photos

**Problem:** Checking photos with ExifTool needs the files on the API host; copying 100 product photos (690 MB) for each push would take minutes on the share.

**Rules:**
1. The worker sends only the byte ranges outside the pixel data (`ImageHeaderReader.cs`, under 40 kB per photo); the API writes them into sparse files of the original size and runs one ExifTool process per folder. Tests compare the result with ExifTool on the complete file, per format.
2. Never decode pixels for a rule. A rule needing pixels does not belong in this engine.

## PolkaSQL Answers in Windows-1250, Not UTF-8

**Problem:** PUSH of `RĘKAWICZKI 7X000310 AF29587-UC001` was refused with "cannot connect to PolkaSQL". PolkaSQL had answered `valid: true`, but SQL Anywhere sends RAW web service bodies in the database character set (cp1250, `Ę` = byte `0xCA`), and `httpx.Response.json()` always decodes UTF-8. The `UnicodeDecodeError` landed in the catch-all `except` and was reported as `catalogValidation.serviceUnavailable`.

**Why it is invisible:** Only names with Polish letters fail, and the message blames the network. Every ASCII product name works.

**Rules:**
1. Decode PolkaSQL bodies with `api/services/polka.py:polka_json()` (declared charset or UTF-8, falling back to cp1250) and send `POLKA_HEADERS`; never `response.json()`.
4. Never send `Accept-Charset` to PolkaSQL. With `Accept-Charset: utf-8`, `RĘKAWICZKI 104458 0-12L` stopped matching, although it matches without the header. The reply also said `charset=UTF-8`, so the label is not proof of the body's encoding.
5. Reproduce a PolkaSQL problem with the request RFM really sends (same headers), not a bare browser URL: the browser test said `valid: true` while RFM was refused.
6. Every miss runs the suggestion query, so a broken suggestion query fails every mistyped name with `catalogValidation.serviceError`. Test the procedure with a name that does not exist, and time it: a miss takes about 7 s, so `catalog_validation_timeout` must stay well above that (20 s; set in the Admin Panel, or forced by `CATALOG_VALIDATION_TIMEOUT` in `.env`).
2. Test external services with non-ASCII data in the encoding they really use (`tests/test_polka_charset.py`).
3. A catch-all that maps every exception to "unreachable" hides bugs; the log line (`'utf-8' codec can't decode byte 0xca`) was the only clue.

## `ws_manager` Only Reaches Sockets of Its Own Process

**Problem:** The API runs `API_WORKERS` (4) uvicorn processes, each with its own `WebSocketManager`. A message sent from a request only reaches tabs connected to the process that took the request, about one in four.

**Why it is invisible:** With one worker in development everything arrives. The explorer also polls operation history every 10 s, which hides missed `operation_update` broadcasts.

**Rules:**
1. Anything that must reach a specific user's tab goes through Redis: `api/services/user_events.py:publish_to_user()`; every process relays it to its own sockets.
2. When exactly one party must act (a tab or the launcher), claim with one atomic `SET NX`, never "check, then act" (`api/routes/client_actions.py`).
3. The same goes for locks: an `asyncio.Lock` only excludes requests in its own process. The per-path operation lock was one, so two PUSHes of one folder ran at once (prod, 2026-10-01) and the loser's rollback deleted the winner's catalog. Path locks are Redis locks now (`operation_service.path_lock`).

## UI State Derived From a Selection Must Be Recomputed After Every Re-render

**Problem:** The explorer enabled Push/Pull/Update from `change` events on checkboxes and radios. A re-render that removes the selected row fires no event: after a PUSH the folder leaves Path A, `clearSelection()` sets `checked = false` directly, and a PULL hides the radio of its PUSH. The buttons stayed enabled with nothing selected. Clicking them then only showed "Select a directory".

**Why it is invisible:** Every click-driven path works; the stale state appears only after the list changes under the user.

**Rules:**
1. Recompute derived state (`updateVFButtonStates()`) right after each render of the list it depends on, not only in event handlers.
2. Setting `checked` programmatically does not fire `change`; call the state update yourself.
3. Every menu item needs a handler: `contextMenu.push` was rendered and translated, but `handleContextMenuAction` had no `case 'push'`.

## Session Lifetime Must Come From the Server, and Only One Redirect Wins

**Problem:** Users were logged out every 30 minutes although the API issued 30-day tokens. `frontend/js/auth.js` ignored `expires_in` and hard-coded a 30-minute client expiry in `sessionStorage`; the Admin Panel's "Session Lifetime (days)" (`session_lifetime_days`) was saved to the config table but no code read it. Separately, when every API call of a page answered 401, each one called the login redirect: the first cleared the token, the next no longer saw a session and overwrote `location.href` without `expired=1`, so the "session expired" notice never showed.

**Why it is invisible:** Every piece worked on its own: the token was valid, the setting saved, the redirect reached the login page. Nothing errors; the user just logs in again.

**Rules:**
1. The client stores the expiry the server returns (`expires_in`), never its own constant.
2. A setting shown in the Admin Panel needs a test that changes it and observes the behaviour (`tests/test_session_policy.py`).
3. `location.href` assignments do not stop the script; the last one wins. Guard redirect helpers so the first call decides (`redirectToLogin`).

## `showDialog` Resolves an Object: `!await showDialog()` Is Always False

**Problem:** A "Stop sending to PIM" button asked `if (!await showDialog({...})) return;`. `showDialog` (`frontend/js/utils.js`) resolves `{ confirmed, value, dontAskAgain }`, an object, which is always truthy, so Cancel went ahead and stopped the job.

**Why it is invisible:** Confirm works, the dialog looks right, and nobody clicks Cancel in a demo. Found only by a browser check that clicked Cancel and asserted no request was sent.

**Rules:**
1. Destructure: `const { confirmed } = await showDialog(...)`. For a plain yes/no use `showConfirm`/`showModal`, which return booleans.
2. Every confirmation needs a test that clicks Cancel and asserts nothing was sent.

## What You Validate Must Be What You Ship

**Problem:** PUSH stored the preflight listing (`validate_dir`, every file) as the PIM `files` array, but the copy skips `push_ignore_file_masks`. `Thumbs.db` was announced to PIM without ever reaching Path B, and PIM rejected its name with 422, after the operation had already completed.

**Why it is invisible:** The operation succeeds and shows the right file count (the copy's). The mismatch only shows up in a downstream system, asynchronously, and retries resend the same stored payload, so they look like a PIM outage.

**Rules:**
1. Apply every filter the operation applies (ignore masks, flatten, ...) to the list you validate and hand downstream, in one place.
2. Check a downstream system's input rules (here PIM's `<number>.<extension>`) in preflight, before anything irreversible, not after.
3. A test that pins the payload must include the files real users have (`Thumbs.db`), not only the happy set.

## Verifying Publication Through a CDN: Status Codes Lie

**Problem:** A sync check for pushed images needs "is `https://img.vitkac.com/uploads/product_thumb/<catalog>/up/1.jpg` served yet?".

**What the CDN actually did (measured 2026-09-16):** Cloudflare served a cached `200 image/jpeg` with a **0-byte body** for a file the origin answers 404 for, and cached real 404s with `max-age=3600`.

**Why it is invisible:** A `status == 200` check reports the missing file as synced, and a newly published file as missing for up to an hour. Both look like plausible sync timing.

**Rules:**
1. Bypass the cache for verification (unique query parameter), unless the host rejects it.
2. Count a resource as present only with the right content type **and** a non-empty body; read one chunk, not the whole file.
3. Before designing a check against a third-party host, probe both an existing and a missing resource, with and without cache-busting.

---

## Pydantic: `model_copy(update=...)` Does Not Validate

**Problem:** Operation history rows got `pim_delivery` merged in with `op.model_copy(update={"pim_delivery": {...}})`. The field is typed `Optional[PimDeliveryResponse]`, but the row held a plain `dict`: `row.pim_delivery.status` raised `AttributeError`. Serialization only emitted a warning, so the HTTP response looked fine.

**Rule:** Pass model instances (not dicts) to `model_copy(update=...)`, or rebuild with `model_validate`. Test the Python object, not just the JSON.

---

## API Errors: Client and Exception Handler Must Agree on the Body Shape

**Problem:** The UPDATE button showed only "Request failed with status 400". The server had sent a precise message, and a structured 422 that the WebUI had code to render as a localised popup.

**Root Cause:** `app.py`'s `HTTPException` handler returns `{"error": detail}`. `frontend/js/api.js` read only `errorData.detail`, which is FastAPI's *default* shape. Every server-side explanation was dropped, and the validation popup branch (`error.detail.error === 'validation_failed'`) could never run.

**Why it was invisible:** The fallback text looks like a real error message, and FastAPI's own 422 for malformed request bodies *does* use `detail`, so some errors displayed correctly.

**Rules:**
1. When a custom exception handler changes the error body, grep every client that parses errors and change them in the same commit.
2. Test the rendered message of a failure path, not just its status code.

---

## Multi-Step File Changes: Stage, Check, Swap, Delete Last

**Problem:** Replacing files in a live catalog mixes reversible steps (moves) with irreversible ones (overwrites, deletes) across several worker round-trips, any of which can fail.

**Rules:**
1. Bring every new byte onto the target share *before* changing anything visible (a working folder inside the target, so later swaps are same-volume renames).
2. Inspect what was staged (type, "is it a file at all") before the first visible change. A rejection then costs nothing.
3. Replace = move the old file aside, then move the new one in. Never overwrite in place: the old version is the undo.
4. Irreversible steps run last. Post-success housekeeping (cleanup, removing sources) is best-effort and recorded as warnings; it must not fail an operation whose result is already correct.
5. A recursive delete is not atomic. It removes file after file and can stop halfway: a file that Explorer or Adobe Bridge holds or re-creates (`Thumbs.db`, `.BridgeSort`) gives "in use" or "The directory is not empty." So after a failed delete, never assume the source is untouched. PUSH used to roll back its catalog copy after such a failure, and the photos were then gone from both places (prod, 2026-09-30). Before removing the other copy, check that the source is still complete (`_handle_push_step2_failure`).

---

## Worker Status: Don't Let "Offline" and "Suspended by an Admin" Share a Value

**Problem:** A worker host rebooted for a Windows update. The worker came back, registered and heartbeated normally, and was refused every command indefinitely with `403 (status: SUSPENDED)`. Only an administrator could fix it.

**Root Cause:** The heartbeat health check and the administrator's suspend action both wrote `SUSPENDED`. Once two causes share one status, the server can never undo the automatic one without also undoing the deliberate one, so neither gets undone. Meanwhile the heartbeat endpoint kept recording fresh heartbeats from the "suspended" worker and threw that evidence away.

**Why it was invisible:** The worker misreported it. It logged "Worker status is PENDING - awaiting admin approval" after every registration regardless of the real status, and "certificate has been revoked" on every 403. Both messages pointed away from the actual state.

**Rules:**
1. Model *why* a resource is unavailable, not just *that* it is. An automatic, self-healing condition needs a status (or reason) that an automatic process is allowed to clear.
2. Log the state the server reported, never an assumed one. A hardcoded "PENDING" in a log line is a bug that looks like documentation.
3. A rejection is not a reason to re-register. Re-registering on 403 rewrote the stored public key every 30 seconds and changed nothing.

---

## Worker Status, Server Side: Making Automatic Transitions Safe

Follows the lesson above. The fix introduced `OFFLINE` (health check only) next to administrator-only `SUSPENDED`, and moves a worker back to ACTIVE when it checks in. Getting that edge right needed more than a new enum value.

**Rules:**
1. Design both edges of an automatic state together. If a state can be entered automatically, define now what automatically leaves it.
2. Automatic transitions use conditional updates (`UPDATE ... WHERE status = <expected>`), never read-modify-write. A human decision committed in between must win.
3. Background loops run once per process. With `uvicorn --workers 4` a select-then-update loop applies and audits every transition 4 times; `UPDATE ... RETURNING` lets exactly one process own each transition.
4. A config key that exists but is never read is worse than none: `worker_heartbeat_timeout=90` sat in the table while 300s was hardcoded. When touching such code, wire the key or delete it.
5. Before cancelling work on a liveness timeout, check whether liveness and work share a thread. The worker heartbeats on its own task, so "no heartbeat" means "no contact", not "no work"; cancelling its SENT commands would fail operations it still completes.

---

## Windows Event Log: One Line Is One Event

**Problem:** One worker wrote 3,146 entries to the Windows Application log in a few hours. A single failed registration produced about 15 separate Error events.

**Root Cause:**
- NLog's `eventlog` target received everything from Info up, including every command and every registration.
- Diagnostic "banners" were written as a dozen consecutive `Logger.Error(...)` calls (separator, title, blank line, each bullet). In a console that reads as one block; in Event Viewer each call is its own event, with its own timestamp and level, interleaved with everything else.
- Retry loops logged the same warning on every attempt (every 5s during an API redeploy).

**Rules:**
1. Event Viewer gets Warn and above, plus a small, named lifecycle stream (started, stopped, recovered). Route it with a dedicated logger, not by raising Info to Warn.
2. One condition, one log call. Put the diagnosis and the fix in the same message.
3. In a retry loop, log on state change: one entry when it breaks, one when it recovers.
4. Measure it: count the events a realistic scenario produces (`Get-WinEvent -FilterHashtable @{LogName='Application'; ProviderName='...'; StartTime=...}`) and assert the exact sequence.

---

## Long Polls: Server Timeout Must Be Shorter Than the Client's

**Problem:** An empty poll response (`200`, `command_id: null`) was treated as a real command, failed with "Command ID is missing", and posted a response for command 0.

**Why it was invisible:** It almost never happened. The worker requested a 30s long poll with a 30s `HttpClient.Timeout`, so on an idle queue the client gave up first, and the resulting `TaskCanceledException` was swallowed as a "normal cancellation". The bug only fired when the server won the race.

**Rules:**
1. Ask the server to hold the poll for less than the client timeout (here 25s vs 30s), so an idle poll ends in a real answer, not an exception.
2. Handle the empty answer explicitly. A swallowed timeout can hide a broken code path that only runs when timing shifts.

---

## Generic Data Channels: Unwrap Once, In One Place

**Problem:** A catalog holding 4 valid images was rejected with "0 of 2 required image files - 0 files in total". The worker log for the very same directory read `7 file(s), 4 image(s), 1 non-image, 2 mismatched`. Nothing errored anywhere; the command round trip reported `success`.

**Root Cause:** The worker's result payload rides on `CommandResponse.error_details` - a field whose name says "errors" but which doubles as the generic data channel for every read-only command (`list`, `search`, `get_status`, `validate_dir`). It gets wrapped twice on the way in:

```
worker                     CommandResponse.error_details = payload
api/routes/worker.py       response_dict["error_details"] = payload      # nested
api/services/worker_service.py
                           WorkerCommandResponse.error_details = response_dict
```

So consumers receive `{"file_count": .., "total_size_bytes": .., "error_details": {...the real payload...}}`. `api/app.py` already unwrapped this in two places, with a comment naming the trap. The newer `validate_directory_content` did not - it read `data.get("files")` off the wrapper, got `None`, and computed `0`.

**Why it was invisible:** `0` is a legal value. Every layer succeeded, the worker was healthy, the command returned `success`, and the UI rendered a confident, specific, *wrong* number. A dropped payload and a genuinely empty directory are indistinguishable downstream - the failure mode is a plausible lie, not an exception.

**Rules:**
1. A field that carries real data must not be named `error_details`. If a channel is generic, name it generically (`data`, `result`) - the misleading name is why each new consumer re-learns the shape the hard way.
2. Unwrap at the seam, once. Every consumer that re-implements the unwrap is a future consumer that will forget it.
3. When a decoded payload yields a falsy count, distinguish "absent" from "zero". `data.get("image_count", 0)` silently turns a structural mismatch into a business verdict.
4. When adding a consumer to an existing channel, grep for how current consumers read it before assuming the obvious shape - in this codebase the existing unwrap was already documented in a comment.
5. Cross-check against the producer's own logs. The worker said 7 files and the server said 0; that contradiction is the fastest possible diagnosis and it was sitting in the log the whole time.

---

## Polling Loops: Never Let the Server Be Your Only Pacing

**Problem:** A single worker awaiting admin approval generated ~6 registrations + polls per second against the API. Nothing errored, nothing was logged as a failure, and the worker reported itself healthy the whole time.

**Root Cause:** `WorkerService.PollingLoop` delayed only in its `catch` block. On the success path it looped straight back into the next poll. That was survivable *only* because `/commands/poll?timeout=30` is a long poll — the server's 30s hold was the loop's sole rate limit.

Two cases break that assumption, and both answer instantly:
- Worker is `PENDING` approval → immediate `403`. `ApiClient` sets `_isRegistered = false` on 403, so each spin **also** re-registered.
- Worker is approved but no command is queued → immediate `204 No Content`.

`PollingIntervalSeconds` existed in config, was parsed, and was logged at startup — but was never referenced by the loop. It looked configured while doing nothing.

**Why it was invisible:** Every individual request *succeeded*. There was no exception, no error log, and no failing operation — just a correct-looking worker quietly saturating the API. It only surfaced because a log file grew 175 KB in 15 seconds.

**Correct Pattern:**
```csharp
var command = await _apiClient.PollForCommandAsync(cancellationToken);

if (command != null)
{
    // ... handle it ...
    continue;               // drain a backlog without an artificial wait
}

// Nothing waiting: pace the loop ourselves. Never assume the server's
// long poll is holding the connection - it does not when it rejects us
// (403 while PENDING) or when it has nothing to send (204).
await Task.Delay(
    _apiClient.IsRegistered
        ? TimeSpan.FromSeconds(_config.PollingIntervalSeconds)
        : TimeSpan.FromSeconds(UnauthorizedRetrySeconds),
    cancellationToken);
```

**Rules:**
1. A polling loop owns its own pacing. Server-side long-poll timeouts are an optimization, not a rate limit.
2. If a config value names an interval, the loop must actually use it — otherwise delete it rather than log it.
3. Treat "auth rejected" as a distinct, slower backoff. Retrying an authorization decision at full speed can never help; only an admin action changes it.
4. Watch log growth rate, not just log contents. An all-`INFO` log growing at 10 KB/s is an incident.

---

## Windows Client Integration: Credential Storage and Path Mapping

**Problem:** Windows client required authentication every time despite implementing OAuth device flow. Additionally, deep links only worked for root-level folders, not nested directory structures.

**Root Cause 1 - Token Refresh Bug:** Refresh token was saved to `Credential.Description` field (line 311 in AuthenticationManager.cs: `cred.Description = refreshToken`) but loaded from `Credential.SecurePassword` field (line 106: `string refreshToken = cred.SecurePassword?.ToString()`). This mismatch meant the refresh token was never actually loaded, causing token refresh to fail silently. When the access token expired (typically after 1 hour), the launcher couldn't refresh it and had to fall back to device flow authentication every time.

**Root Cause 2 - Missing Path Mapping:** The Windows launcher sent real Windows paths (e.g., `\\server\share\path\to\nested\MyFolder`), but the frontend only extracted the last folder name (`MyFolder`) and looked for it in the current directory. There was no:
- API endpoint to convert Windows paths → virtual paths
- Navigation to the correct parent directory
- Usage of worker's `path_a_prefix` configuration for path resolution

**Correct Pattern:**
```csharp
// AuthenticationManager.cs - CORRECT token loading
public string GetValidToken()
{
    var cred = LoadCredential(_config.CredentialTargetPrefix);
    if (cred == null) return null;

    string accessToken = cred.Password;

    if (IsTokenExpired(accessToken))
    {
        // Load refresh token from Description field (matches save location)
        string refreshToken = cred.Description;
        if (!string.IsNullOrEmpty(refreshToken))
        {
            string newToken = RefreshToken(refreshToken);
            if (newToken != null)
            {
                SaveCredential(_config.CredentialTargetPrefix, cred.Username, newToken, refreshToken);
                return newToken;
            }
        }
        return null;
    }
    return accessToken;
}
```

**Path Resolution API:**
```python
# Backend: POST /api/path/resolve
@router.post("/resolve", response_model=PathResolveResponse)
async def resolve_path(request: PathResolveRequest):
    # Get worker's path_a_prefix (e.g., \\server\share)
    worker = await db.get(Worker, request.worker_id)

    # Strip prefix from Windows path
    windows_path = request.windows_path  # \\server\share\path\to\folder
    path_a_prefix = worker.path_a_prefix  # \\server\share
    relative_path = windows_path[len(path_a_prefix):].replace('\\', '/')

    # Convert to virtual path
    virtual_path = f"A:/{relative_path}"  # A:/path/to/folder
    parent_path = '/'.join(virtual_path.split('/')[:-1])  # A:/path/to
    folder_name = virtual_path.split('/')[-1]  # folder

    return PathResolveResponse(
        virtual_path=virtual_path,
        parent_path=parent_path,
        folder_name=folder_name
    )
```

**Frontend Deep Link Handling:**
```javascript
// Frontend: Call API, navigate to parent, select folder
async function handlePrepareAction(targetPath) {
    // 1. Resolve Windows path to virtual path
    const response = await fetch('/api/path/resolve', {
        method: 'POST',
        body: JSON.stringify({ windows_path: targetPath, worker_id: state.workerId })
    });
    const pathInfo = await response.json();

    // 2. Navigate to parent directory
    await loadDirectory('a', pathInfo.parent_path);

    // 3. Select folder in file list
    setTimeout(() => {
        const rows = document.querySelectorAll('#file-list-body-a tr');
        for (const row of rows) {
            const nameCell = row.querySelector('.file-name');
            if (nameCell?.textContent.trim() === pathInfo.folder_name) {
                row.querySelector('input[type="radio"]').checked = true;
                break;
            }
        }
    }, 800);
}
```

**Wrong Patterns:**
```csharp
// WRONG 1 - Loading from wrong field
string refreshToken = cred.SecurePassword?.ToString();  // Always null!

// WRONG 2 - No path resolution, only extracting folder name
const folderName = targetPath.split(/[\\\/]/).pop();
// Looks for "MyFolder" in current directory (A:/)
// Fails if folder is at A:/path/to/nested/MyFolder
```

**Prevention Checklist:**
- When storing related data in Windows Credential Manager across different fields (Password, Description, etc.), document the field mapping clearly and ensure save/load operations use matching fields
- Always add integration tests that verify token refresh works after token expiration
- For path-based integrations, implement proper path mapping/resolution rather than simple string manipulation
- Worker configuration (`path_a_prefix`) must be documented and properly utilized for Windows path → virtual path conversion
- Test deep links with nested folder structures, not just root-level folders

**Why it's invisible:**
- The refresh token mismatch causes no errors at save or load time. The credential is saved successfully, and `cred.SecurePassword` returns null without error (it's a valid but empty field). Token refresh silently fails and falls back to device flow, which works but creates a poor user experience (authentication required every hour).
- The path mapping issue only manifests when testing with nested folders. Root-level folder selection appears to work, giving a false sense of completeness. Hours wasted debugging "why doesn't this work for nested paths?" when the root cause is the lack of any path resolution system.

---

## Multi-Handler Init Must Be Fault-Isolated Per Handler

**Problem:** Remote syslog never delivered any messages despite correct configuration (enabled, host set, port set). Settings persisted across restart. No errors visible anywhere.

**Root Cause:** `setup_logging()` in `logging_module/logger.py` initialized handlers sequentially without error isolation. When `FileHandler` init failed (e.g. can't create `/var/log/file-manager/` — permission issue, missing volume, running on Windows), the exception propagated, `_global_handler` was never set, and stayed `None`. Downstream code (`_reconfigure_logging_from_db()`, admin UI, `create_audit_log()`) all checked `if _global_handler is not None` and silently skipped. The catch-all `except Exception: pass` in `create_audit_log()` hid the failure completely.

**Anti-pattern:**
```python
# BAD - One handler failure breaks ALL handlers
handler = MultiHandler()
rotator = LogRotator(config)           # If THIS fails...
file_handler = FileHandler(path, rotator)
handler.add_handler(file_handler)
handler.add_handler(SyslogHandler(...))  # ...this never runs
_global_handler = handler               # ...and this is never reached
```

**Correct pattern:**
```python
# GOOD - Each handler isolated
handler = MultiHandler()
try:
    handler.add_handler(FileHandler(path, LogRotator(config)))
except Exception as exc:
    logger.warning(f"File handler failed: {exc}")
try:
    handler.add_handler(SyslogHandler(...))
except Exception as exc:
    logger.warning(f"Syslog handler failed: {exc}")
_global_handler = handler  # Always set — some handlers may work even if others fail
```

**Additional rule:** When a global singleton (`_global_handler`) can be None, any code that needs to SET it must use `import module` (not `from module import var`), because `from X import Y` only copies the reference and can't update the module-level variable.

**Why it's invisible:** Five layers of silent swallowing: (1) `setup_logging()` exception caught by lifespan with just a warning, (2) `_reconfigure_logging_from_db()` silently returns on None, (3) admin UI reconfiguration silently skips on None, (4) `create_audit_log()` catches all exceptions with `pass`, (5) UDP socket sends "succeed" locally even if no server receives them. No single layer produces a visible error.

---

## WebSocket Query Parameters Must Be Manually Parsed

**Problem:** WebSocket connections failing with 400 Bad Request during handshake. Token parameter sent in URL (`/ws/operations?token=xyz`) but backend receives `None` or validation fails, immediately rejects connection, client sees "Unexpected response code: 400".

**Root Cause:** FastAPI does NOT automatically parse query parameters for WebSocket endpoints the same way it does for HTTP endpoints. Using `Query()` annotation can cause validation errors that result in 400 responses BEFORE the endpoint function is even called. The only reliable way is to manually parse the query string from `websocket.scope`.

**Correct Pattern:**
```python
from fastapi import WebSocket
from urllib.parse import parse_qs

@app.websocket("/ws/endpoint")
async def websocket_endpoint(websocket: WebSocket):
    # Accept connection first
    await websocket.accept()

    # Manually extract query parameters from scope
    query_string = websocket.scope.get("query_string", b"").decode()
    query_params = parse_qs(query_string)
    token = query_params.get("token", [None])[0]

    if not token:
        await websocket.close(code=1008, reason="Authentication required")
        return

    # Token is now correctly extracted from ?token=xyz
```

**Wrong Patterns:**
```python
# WRONG 1 - Parameter without annotation (always None)
@app.websocket("/ws/endpoint")
async def websocket_endpoint(websocket: WebSocket, token: Optional[str] = None):
    # token is ALWAYS None

# WRONG 2 - Using Query() annotation (causes 400 validation errors)
@app.websocket("/ws/endpoint")
async def websocket_endpoint(websocket: WebSocket, token: Optional[str] = Query(None)):
    # FastAPI validation can fail before function is called → 400 error
```

**Prevention Checklist:**
- When adding query parameters to WebSocket endpoints, ALWAYS manually parse from `websocket.scope["query_string"]`
- Never use function parameters (with or without `Query()`) for WebSocket query params
- Always accept the connection BEFORE parsing and validating query parameters
- Test WebSocket endpoints with query params immediately after implementation

**Why it's invisible:** Using `Query()` causes FastAPI to validate parameters during the handshake phase. If validation fails (or for any reason the parameter extraction fails), FastAPI returns 400 BEFORE your endpoint function is called. No logs, no error messages, just "Unexpected response code: 400" on the client.

---

## WebSocket Accept-Before-Close Pattern

**Problem:** WebSocket connections failing with 400 Bad Request when trying to close on authentication failure.

**Root Cause:** FastAPI WebSocket endpoints MUST call `await websocket.accept()` before they can call `await websocket.close()`. Attempting to close an unaccepted WebSocket results in a 400 error during the handshake - the client sees "Unexpected response code: 400" with no indication it's an accept/close ordering issue.

**Correct Pattern:**
```python
@app.websocket("/ws/endpoint")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(None)):
    # 1. ALWAYS accept first
    await websocket.accept()

    # 2. THEN validate auth
    if not token or not is_valid(token):
        await websocket.close(code=1008, reason="Invalid token")
        return

    # 3. Then register and handle messages
    await ws_manager.register_connection(websocket, ...)
```

**Wrong Pattern (causes 400 error):**
```python
@app.websocket("/ws/endpoint")
async def websocket_endpoint(websocket: WebSocket, token: str = Query(None)):
    # WRONG - validate before accept
    if not token or not is_valid(token):
        await websocket.close(code=1008, reason="Invalid token")  # FAILS - not accepted yet!
        return

    await ws_manager.connect(websocket, ...)  # Accepts here - too late
```

**Prevention Checklist:**
- When adding WebSocket auth, accept the connection FIRST, then validate and close if needed
- If using a manager that calls accept(), either accept in the endpoint and use a separate register method, or ensure validation happens after the manager's accept() call
- Never call `websocket.close()` before `websocket.accept()` - this is the #1 cause of WebSocket 400 errors
- Test WebSocket endpoints with invalid auth to ensure they fail gracefully (close with proper error code, not 400)

---

> **See TODO.md for additional rules and checklists**
> **See DONE.md for implementation history and bug fixes**
