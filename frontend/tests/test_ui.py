"""
Browser tests of the explorer and admin pages against a mocked API.

The real frontend files are served from /frontend; every /api call is
answered here and recorded, so the test checks what the pages send.
Run: frontend/tests/run.sh
"""
import copy, json, mimetypes, re, sys, time, importlib.util
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright, expect

FRONT = Path("/frontend")
OUT = Path("/out")
ORIGIN = "http://rfm.test"
spec = importlib.util.spec_from_file_location("defaults", "/defaults.py")
defaults = importlib.util.module_from_spec(spec); spec.loader.exec_module(defaults)
DEFAULT_RULES = defaults.default_config()["rules"]

calls = []
unknown = set()
failures = []


def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        failures.append(what)


def folder(name, directory=True):
    return {"name": name, "path": f"A:/{name}", "is_directory": directory, "size_bytes": 0,
            "modified_at": "2026-12-01T10:00:00Z"}


FOLDERS = [folder("TORBA HB0788 SILVER"), folder("BUTY AB12 BLACK"), folder("PASEK X1 BROWN"),
           folder("SKARPETY S1 WHITE"), folder("notatki.txt", False)]


def result(file, rule, severity, message):
    return {"file": file, "rule_id": rule, "rule": rule, "state": "fail", "severity": severity,
            "value": None, "expected": None, "message": message}


def images(status, run_id, results=()):
    return {"enabled": True, "run_id": run_id, "status": status, "results": list(results),
            "file_count": 4, "duration_ms": 120, "config_version": 1}


def preflight(path):
    name = path.split("/")[-1]
    content = {"valid": True, "image_count": 4, "min_required": 3, "only_photos": True,
               "skipped_files": [], "skipped_subfolders": 0}
    catalog = {"valid": True}
    if name.startswith("TORBA"):
        img = images("ok", 11)
        content["skipped_files"] = [{"name": "opis.docx", "reason": "not_a_photo"}]
        content["skipped_subfolders"] = 1
    elif name.startswith("BUTY"):
        img = images("warn", 12, [result("3.png", "icc_profile", "warn", "3.png: brak profilu ICC")])
    elif name.startswith("PASEK"):
        img = images("block", 13, [
            result("3.png", "color_mode", "block", "3.png: tryb Gray+alpha, wymagany RGB"),
            result("3.png", "photoshop_mode", "block", "3.png: tryb Photoshop 1, wymagany 3"),
            result("4.png", "dimensions", "block", "4.png: 1000×1500, wymagane 2000×3000")])
    else:
        img = images("info", 14, [result("3.jpg", "dpi", "info", "3.jpg: 300 dpi")])
    return {"ok": img["status"] != "block", "catalog": catalog, "content": content, "images": img}


PLAN = {"catalog_path": "B:/TORBA HB0788 SILVER", "removed": ["5.png", "stary.jpg"], "added": ["6.png"],
        "overwritten": ["3.png", "4.png"], "token": "tok-1",
        "backup_path": "B:/_backup/TORBA HB0788 SILVER/20261215-101500", "retention_days": 30,
        "skipped_files": [{"name": "opis.docx", "reason": "not_a_photo"}], "skipped_subfolders": 0,
        "images": images("ok", 21)}

state = {"version": "1.4.100", "role": "ADMIN", "replace_allowed": True, "rules_version": 1, "rules": copy.deepcopy(DEFAULT_RULES),
         "preview_mode": "ok", "preview_count": 0,
         "settings": {"image_rules_enabled": True, "push_only_photos": True, "replace_enabled": True,
                      "replace_allowed_roles": ["MANAGER", "ADMIN"], "replace_account_overrides": {},
                      "replace_backup_path": "B:/_backup", "replace_backup_retention_days": 30,
                      "replace_search_depth": 1}}


def api(method, path, query, body):
    if path == "/api/workers/list":
        return 200, [{"id": 4, "name": "RADIUS1", "status": "ONLINE"}]
    if path == "/api/files/list":
        p = query.get("path", ["A:"])[0]
        return 200, {"items": FOLDERS if p.startswith("A") else [], "total": 5}
    if path == "/api/files/search":
        pat = query["query"][0].lower()
        return 200, {"results": [f for f in FOLDERS if pat in f["name"].lower()]}
    if path == "/api/config/push-settings":
        return 200, {"flatten": False, "archive": True, "only_photos": True, "ignore_masks": "Thumbs.db"}
    if path in ("/api/operations/history", "/api/operations/search"):
        return 200, [] if path.endswith("history") else {"operations": [], "total": 0}
    if path == "/api/preferences/me":
        return 200, {"confirm_push": True}
    if path == "/api/operations/preflight":
        return 200, preflight(body["source_path"])
    if path == "/api/operations/push/batch":
        return 200, {"results": [{"source_path": p, "success": True, "operation_id": 100 + i}
                                 for i, p in enumerate(body["source_paths"])]}
    if path == "/api/operations/replace/access":
        return 200, {"allowed": state["replace_allowed"], "retention_days": 30}
    if path == "/api/operations/replace/preview":
        state["preview_count"] += 1
        mode = state["preview_mode"]
        if mode == "ambiguous":
            return 409, {"error": {"error": "replace_refused", "code": "catalog_ambiguous",
                                   "message": "W KATALOGU jest kilka folderów o tej nazwie.",
                                   "matches": ["B:/TORBA HB0788 SILVER", "B:/X/TORBA HB0788 SILVER"]}}
        if mode == "warn" and not body.get("accept_warnings"):
            d = preflight("A:/BUTY")
            return 422, {"error": {"error": "validation_failed", **d}}
        return 200, PLAN
    if path == "/api/operations/replace":
        if body.get("dry_run"):
            return 200, {"dry_run": True, "plan": PLAN, "operation": None}
        return 200, {"dry_run": False, "plan": PLAN, "operation": {"id": 501, "params_json": {}}}
    if path == "/api/operations/501/details":
        op = {"id": 501, "type": "REPLACE", "status": "COMPLETED", "user_name": "admin",
              "created_at": "2026-12-15T10:15:00Z", "source_path": "A:/TORBA HB0788 SILVER",
              "dest_path": "B:/TORBA HB0788 SILVER", "file_count": 3,
              "params_json": {"removed": ["5.png"], "added": ["6.png"], "overwritten": ["3.png"],
                              "backup_created": True, "backup_path": PLAN["backup_path"],
                              "skipped_files": [{"name": "opis.docx", "reason": "not_a_photo"}]}}
        return 200, {"operation": op, "push": None, "updates": [], "pull": None,
                     "image_validation": {**images("warn", 12, [result("3.png", "icc_profile", "warn", "3.png: brak profilu ICC")]),
                                          "warnings_accepted": True}}
    # Admin
    base = "/api/admin/image-rules"
    if path == base and method == "GET":
        return 200, {"version": state["rules_version"], "config": {"rules": state["rules"]},
                     "defaults": DEFAULT_RULES, "enabled": True}
    if path == base and method == "PUT":
        if body["base_version"] != state["rules_version"]:
            return 409, {"error": {"code": "version_conflict", "message": "Ktoś zapisał zmiany"}}
        bad = [r for r in body["config"]["rules"] if r["kind"] == "custom"
               and any(not c["tag"] for c in r["params"]["conditions"])]
        if bad:
            return 422, {"error": {"code": "invalid_rules", "errors": [f"Reguła „{bad[0]['name']}”: warunek 1 nie ma tagu"]}}
        state["rules"] = body["config"]["rules"]
        state["rules_version"] += 1
        return 200, {"version": state["rules_version"], "config": {"rules": state["rules"]}}
    if path == base + "/settings":
        if method == "PUT":
            state["settings"] = body
        return 200, {"settings": state["settings"], "accounts": [{"username": "admin", "role": "ADMIN"},
                                                                 {"username": "jan", "role": "USER"}]}
    if path == base + "/history":
        return 200, {"total": 2, "items": [
            {"version": state["rules_version"], "username": "admin", "created_at": "2026-12-15T09:00:00Z",
             "comment": "szersza tolerancja", "diff": [{"rule": "Wymiary", "field": "params.tolerance", "old": 0, "new": 2}]},
            {"version": 0, "username": None, "created_at": "2026-12-01T09:00:00Z", "comment": "Domyślne",
             "diff": [{"change": "added", "rule": "Wymiary"}]}]}
    if path == base + "/tags":
        return 200, [{"tag": "XMP-crs:Saturation", "example": "-100"}, {"tag": "ICC-header:ColorSpaceData", "example": "RGB"}]
    if path == base + "/test-file":
        return 200, {"file": "x.png", "tags": [{"tag": "File:ImageWidth", "value": 2000}, {"tag": "XMP-crs:Saturation", "value": -100}],
                     "results": [{"rule": "Wymiary", "state": "pass", "severity": None, "message": None},
                                 {"rule": "Desaturacja", "state": "fail", "severity": "block", "message": "x.png: odbarwione"}]}
    if path.startswith("/api/admin/"):
        return 200, [] if method == "GET" else {}
    unknown.add(f"{method} {path}")
    return 200, {}


def handle(route):
    req = route.request
    url = urlparse(req.url)
    if url.path.startswith("/api/"):
        body = None
        ctype = req.headers.get("content-type", "")
        raw = req.post_data_buffer
        if raw and "json" in ctype:
            body = json.loads(raw.decode())
        calls.append({"method": req.method, "path": url.path, "query": parse_qs(url.query),
                      "body": body, "ctype": ctype, "raw": raw})
        status, payload = api(req.method, url.path, parse_qs(url.query), body or {})
        return route.fulfill(status=status, content_type="application/json", body=json.dumps(payload))
    if url.path == "/health":
        return route.fulfill(status=200, content_type="application/json", body=json.dumps({"version": state["version"]}))
    file = FRONT / url.path.lstrip("/")
    if url.path in ("", "/") or not file.is_file():
        return route.fulfill(status=404, body="not found")
    return route.fulfill(status=200, body=file.read_bytes(),
                         content_type=mimetypes.guess_type(str(file))[0] or "application/octet-stream")


def session(role):
    user = json.dumps({"id": 1, "username": "admin" if role == "ADMIN" else "jan", "role": role})
    return f"""
        sessionStorage.setItem('auth_token', 'test');
        sessionStorage.setItem('token_expiry', String(Date.now() + 3600000));
        sessionStorage.setItem('token_lifetime', '3600000');
        sessionStorage.setItem('current_user', {json.dumps(user)});
        localStorage.setItem('rfm.locale', 'pl-PL');
    """


def last(path, method=None):
    found = [c for c in calls if c["path"] == path and (method is None or c["method"] == method)]
    return found[-1] if found else None


def open_page(browser, role, page_path, fake_clock=False):
    context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="pl-PL")
    context.add_init_script(session(role))
    page = context.new_page()
    if fake_clock:
        page.clock.install()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and "WebSocket" not in m.text
            and "Failed to load resource" not in m.text and errors.append(m.text))
    page.route(f"{ORIGIN}/**", handle)
    page.goto(f"{ORIGIN}{page_path}")
    return page, errors


def rows(page):
    return page.locator("#file-list-body-a tr")


def select(page, *names):
    page.locator("#file-list-body-a .file-select").evaluate_all("els => els.forEach(e => { if (e.checked) e.click(); })")
    for n in names:
        page.locator(f'#file-list-body-a tr:has-text("{n}") .file-select').check()


def explorer_tests(browser):
    page, errors = open_page(browser, "ADMIN", "/pages/explorer.html")
    expect(rows(page).filter(has_text="TORBA")).to_be_visible(timeout=15000)

    # Select all: folders only, counter
    page.check("#select-all-a")
    n = page.locator("#file-list-body-a .file-select:checked").count()
    check(n == 4, f"select all checks the 4 folders, not the file (got {n})")
    check("4" in page.inner_text("#selected-count-a"), "counter shows 4: " + page.inner_text("#selected-count-a"))
    page.uncheck("#select-all-a")
    check(page.locator("#file-list-body-a .file-select:checked").count() == 0, "deselect all clears")
    # With a filter: only what is listed
    page.fill("#search-a", "B")   # TORBA, BUTY, PASEK? no: TORBA (B), BUTY, notatki? no
    page.press("#search-a", "Enter")
    page.wait_for_timeout(500)
    listed = page.locator("#file-list-body-a .file-select[data-is-directory='true']").count()
    page.check("#select-all-a")
    n = page.locator("#file-list-body-a .file-select:checked").count()
    check(n == listed and listed < 4, f"select all with filter selects only the {listed} listed folders (got {n})")
    page.fill("#search-a", "")
    page.press("#search-a", "Enter")
    expect(rows(page).filter(has_text="SKARPETY")).to_be_visible()

    # Push: ok + warn + block + info
    select(page, "TORBA", "BUTY", "PASEK", "SKARPETY")
    page.click("#push-btn")
    expect(page.locator("#modal")).to_be_visible()
    confirm_text = page.inner_text("#modal-message")
    check("tylko zdjęć" in confirm_text and "zostaną w folderze źródłowym" in confirm_text,
          "push confirmation explains only-photos mode")
    page.screenshot(path=str(OUT / "push-confirm.png"))
    page.click("#modal-confirm")
    report = page.locator("#send-report-modal")
    expect(report).to_be_visible(timeout=10000)
    check(len([c for c in calls if c["path"] == "/api/operations/preflight"]) == 4, "each folder checked once")
    check(all(c["body"]["scope"] == "push" for c in calls if c["path"] == "/api/operations/preflight"), "preflight scope push")
    text = report.inner_text()
    check("Zablokowany" in text and "PASEK" in text and "tryb Gray+alpha" in text, "report shows blocked folder and messages")
    check("brak profilu ICC" in text and "300 dpi" in text, "report shows warn and info")
    go = report.locator(".modal-footer .btn-primary")
    check(go.is_disabled(), "send is disabled until warnings are accepted")
    check("(3)" in go.inner_text(), "send button counts 3 sendable folders: " + go.inner_text())
    report.screenshot(path=str(OUT / "push-report.png"))
    page.check("#accept-warnings")
    go.click()
    page.wait_for_timeout(800)
    b = last("/api/operations/push/batch")
    check(b is not None and sorted(b["body"]["source_paths"]) == sorted(["A:/TORBA HB0788 SILVER", "A:/BUTY AB12 BLACK", "A:/SKARPETY S1 WHITE"]),
          f"batch sends the three non-blocked folders: {b and b['body']['source_paths']}")
    check(b and b["body"]["accept_warnings"] == [12], f"accept_warnings carries the warn run: {b and b['body']['accept_warnings']}")
    toasts = page.locator("body").inner_text()
    check("pozostawione w folderze źródłowym: 2" in toasts, "toast names files left in source")

    # All OK: no report, straight push
    calls.clear()
    select(page, "TORBA")
    page.click("#push-btn"); page.click("#modal-confirm"); page.wait_for_timeout(800)
    check(page.locator("#send-report-modal").count() == 0 and last("/api/operations/push/batch") is not None,
          "a clean folder is pushed without a report")

    # Only blocked: report without send button
    calls.clear()
    select(page, "PASEK")
    page.click("#push-btn"); page.click("#modal-confirm")
    expect(report).to_be_visible()
    check(report.locator(".btn-primary").count() == 0, "only blocked: report offers no send")
    report.locator(".btn-secondary").click()
    check(last("/api/operations/push/batch") is None, "nothing sent when all blocked")

    # Replace section
    expect(page.locator("#replace-section")).to_be_visible()
    page.click("#replace-section > summary")
    select(page, "TORBA", "BUTY")
    check(page.locator("#replace-check").is_disabled(), "replace needs exactly one folder")
    select(page, "TORBA")
    check(page.locator("#replace-check").is_enabled(), "one folder enables replace check")
    page.click("#replace-check")
    expect(page.locator("#replace-run")).to_be_visible()
    out = page.inner_text("#replace-output")
    check("Usuwane (2)" in out and "Dodawane (1)" in out and "Nadpisywane (2)" in out, "preview lists removed/added/overwritten")
    check("B:/_backup/TORBA HB0788 SILVER/20261215-101500" in out and "30 dniach" in out, "preview shows backup path and retention")
    check("opis.docx" in page.locator("#replace-output .skipped-files").text_content(), "preview lists skipped file")
    check(page.locator("#replace-run").is_disabled(), "replace disabled until confirmed")
    page.locator("#replace-section").screenshot(path=str(OUT / "replace-preview.png"))
    page.click("#replace-dry-run"); page.wait_for_timeout(500)
    r = last("/api/operations/replace")
    check(r["body"]["dry_run"] is True and r["body"]["plan_token"] == "tok-1", "dry run sends the plan token")
    check("Próba na sucho zakończona" in page.inner_text("#replace-output"), "dry run result shown")
    page.check("#replace-confirm")
    page.click("#replace-run"); page.wait_for_timeout(800)
    r = last("/api/operations/replace")
    check(not r["body"].get("dry_run") and r["body"]["plan_token"] == "tok-1", "replace sends confirmed plan")
    check("operacja #501" in page.inner_text("#replace-output"), "replace result shown and kept after the selection clears")

    # Replace with warnings: confirm then retry with accept_warnings
    state["preview_mode"] = "warn"; calls.clear()
    select(page, "BUTY"); page.click("#replace-check")
    expect(report).to_be_visible()
    check("Kontynuuj" in report.inner_text(), "replace warnings ask to continue")
    page.check("#accept-warnings"); report.locator(".btn-primary").click()
    expect(page.locator("#replace-run")).to_be_visible()
    p = last("/api/operations/replace/preview")
    check(p["body"]["accept_warnings"] == [12], "second preview carries accepted warnings")
    page.check("#replace-confirm"); page.click("#replace-run"); page.wait_for_timeout(500)
    check(last("/api/operations/replace")["body"]["accept_warnings"] == [12], "replace carries accepted warnings")

    # Ambiguous catalog
    state["preview_mode"] = "ambiguous"
    select(page, "TORBA"); page.wait_for_timeout(100); page.click("#replace-check"); page.wait_for_timeout(500)
    out = page.inner_text("#replace-output")
    check("kilka folderów" in out and "B:/X/TORBA HB0788 SILVER" in out, "ambiguous match lists the matches")

    # Type filter and details
    check(page.locator('#queue-filter-type option[value="REPLACE"]').count() == 1, "REPLACE in type filter")
    page.evaluate("import('/js/operation-details.js').then(m => m.openOperationDetails(501))")
    expect(page.locator("#operation-details-modal")).to_be_visible()
    d = page.locator("#operation-details-body").text_content()
    print("   details:", d[:600])
    check("REPLACE" in d and "Usuwane (1): 5.png" in d and "_backup" in d and "potwierdził ostrzeżenia" in d and "opis.docx" in d,
          "details show replace lists, backup, accepted warnings, skipped")
    page.locator("#operation-details-modal .modal-content").screenshot(path=str(OUT / "replace-details.png"))
    check(not errors, f"explorer has no JS errors: {errors}")
    page.context.close()

    # A user without the permission does not see the section
    state["replace_allowed"] = False
    page, errors = open_page(browser, "USER", "/pages/explorer.html")
    expect(rows(page).filter(has_text="TORBA")).to_be_visible(timeout=15000)
    page.wait_for_timeout(500)
    check(page.locator("#replace-section").is_hidden(), "replace hidden without permission")
    page.context.close()
    state["replace_allowed"] = True


def admin_tests(browser):
    page, errors = open_page(browser, "ADMIN", "/pages/admin.html#rules")
    page.click('.tab-btn[data-tab="rules"]')
    expect(page.locator('.rule-card[data-rule="dimensions"]')).to_be_visible(timeout=10000)
    check(page.locator(".rule-card").count() == len(DEFAULT_RULES), "all built-in rules listed")
    check(page.locator("#rules-save").is_disabled(), "save disabled without changes")
    check("brak tagu: ostrzeżenie" in page.locator('.rule-card[data-rule="dpi"] summary').inner_text(),
          "list row shows what a missing tag does")
    card = page.locator('.rule-card[data-rule="dimensions"]')
    card.locator("summary strong").click()
    card.get_by_label("Tolerancja (px)").fill("2")
    check(page.locator("#rules-save").is_enabled(), "edit enables save")
    check("Niezapisane" in page.inner_text("#rules-state"), "draft state shown")
    # Reset this rule
    card.get_by_role("button", name="Przywróć domyślne").click()
    check(page.locator("#rules-save").is_disabled(), "rule reset returns to saved state")
    card = page.locator('.rule-card[data-rule="dimensions"]')
    card.get_by_label("Tolerancja (px)").fill("2")
    # Toggle desaturation off from the summary without opening
    page.locator('.rule-card[data-rule="desaturation"] summary input[type=checkbox]').uncheck()
    check(not page.locator('.rule-card[data-rule="desaturation"]').evaluate("e => e.open"), "switch does not open the card")
    # Custom rule with an empty tag: server refuses, errors shown
    page.click("#rules-add")
    custom = page.locator(".rule-card").last
    custom.get_by_label("Nazwa", exact=True).fill("Bez desaturacji")
    page.fill("#rules-comment", "test")
    page.click("#rules-save"); page.wait_for_timeout(300)
    check("warunek 1 nie ma tagu" in page.inner_text("#rules-errors"), "invalid custom rule error shown")
    custom.get_by_label("Tag", exact=True).fill("XMP-crs:Saturation")
    custom.get_by_label("Operator", exact=True).select_option("<=")
    custom.get_by_label("Wartość", exact=True).fill("-100")
    check(page.locator("#image-tags option").count() == 2, "tag suggestions loaded")
    page.locator("#tab-rules").screenshot(path=str(OUT / "admin-rules.png"))
    page.click("#rules-save"); page.wait_for_timeout(500)
    put = last("/api/admin/image-rules", "PUT")
    rules = {r["id"]: r for r in put["body"]["config"]["rules"]}
    check(put["body"]["base_version"] == 1 and put["body"]["comment"] == "test", "save sends base version and comment")
    check(rules["dimensions"]["params"]["tolerance"] == 2 and rules["desaturation"]["enabled"] is False, "edits saved")
    cond = [r for r in rules.values() if r["kind"] == "custom"][0]["params"]["conditions"][0]
    check(cond == {"tag": "XMP-crs:Saturation", "op": "<=", "value": "-100"}, f"custom condition saved: {cond}")
    check("wersja 2" in page.inner_text("#rules-state"), "saved version shown")
    # Test on a file: multipart with the draft
    card = page.locator('.rule-card[data-rule="dimensions"]')
    card.get_by_label("Tolerancja (px)").fill("5")
    page.set_input_files("#rules-test-file", files=[{"name": "x.png", "mimeType": "image/png", "buffer": b"\x89PNG\r\n\x1a\n"}])
    page.click("#rules-test-run"); page.wait_for_timeout(500)
    t = last("/api/admin/image-rules/test-file")
    raw = t["raw"].decode("latin1")
    check(t["ctype"].startswith("multipart/form-data; boundary="), f"test-file is multipart: {t['ctype']}")
    check('"tolerance": 5' in raw or '"tolerance":5' in raw, "test-file sends the unsaved draft")
    out = page.inner_text("#rules-test-output")
    check("odbarwione" in out and "XMP-crs:Saturation" in out, "test result and tags shown")
    # History
    check("szersza tolerancja" in page.inner_text("#rules-history") and "Tolerancja (px): 0 → 2" in page.inner_text("#rules-history"),
          "history shows comment and readable diff")
    # Settings
    page.locator("#photo-settings details summary").click()
    page.get_by_label("Podmiana dla konta jan").select_option("allow")
    page.locator('[data-role="USER"]').check()
    page.fill("#replace-retention", "45")
    page.click("#photo-settings-save"); page.wait_for_timeout(400)
    s = last("/api/admin/image-rules/settings", "PUT")["body"]
    check(s["replace_account_overrides"] == {"jan": "allow"} and sorted(s["replace_allowed_roles"]) == ["ADMIN", "MANAGER", "USER"]
          and s["replace_backup_retention_days"] == 45 and s["push_only_photos"] is True, f"settings saved: {s}")
    page.locator("#photo-settings").screenshot(path=str(OUT / "admin-settings.png"))
    check(not errors, f"admin has no JS errors: {errors}")
    page.context.close()


def version_tests(browser):
    page, errors = open_page(browser, "ADMIN", "/pages/explorer.html", fake_clock=True)
    expect(rows(page).filter(has_text="TORBA")).to_be_visible(timeout=15000)
    page.clock.fast_forward(5 * 60 * 1000)
    page.wait_for_timeout(300)
    check(page.locator("#version-banner").count() == 0, "no banner while the version is the same")
    state["version"] = "1.4.101"
    page.clock.fast_forward(5 * 60 * 1000)
    banner = page.locator("#version-banner")
    expect(banner).to_be_visible()
    check("Nowa wersja RFM" in banner.inner_text(), "banner asks for a reload")
    page.screenshot(path=str(OUT / "version-banner.png"))
    calls.clear()
    select(page, "TORBA")
    page.click("#push-btn"); page.click("#modal-confirm"); page.wait_for_timeout(500)
    check(last("/api/operations/preflight") is None and last("/api/operations/push/batch") is None,
          "an outdated page does not push")
    banner.get_by_role("button").click()
    expect(rows(page).filter(has_text="TORBA")).to_be_visible(timeout=15000)
    check(banner.count() == 0, "the banner is gone after the reload")
    check(not errors, f"version check has no JS errors: {errors}")
    page.context.close()


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    for test in (explorer_tests, admin_tests, version_tests):
        try:
            test(browser)
        except Exception as exc:
            failures.append(f"{test.__name__}: {exc}")
            print(f"ERROR {test.__name__}: {exc}")
    browser.close()
print("unknown endpoints:", sorted(unknown))
print(f"{len(failures)} failed" if failures else "all passed")
sys.exit(1 if failures else 0)
