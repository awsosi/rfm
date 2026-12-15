"""
"Only photos" PUSH, image rules in the PUSH flow, and folder replace, through
the real endpoints on a sandbox folder (see sandbox_worker.py). Needs
TEST_DATABASE_URL, like test_update_uploads.py.
"""

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import select

import api.app as app_module
import api.routes.image_rules as rules_routes
import api.routes.replace as replace_routes
from api.schemas import FilePullRequest, FilePushBatchRequest, FilePushRequest, PreflightRequest, ReplaceRequest
from api.services import replace_service
from api.services.image_rules import store
from api.services.image_rules.defaults import default_config
from api.services.worker_service import WorkerCommunicationError, WorkerTimeoutError
from models import AuditLog, ImageValidationRun, Operation, OperationStatus, OperationType, UserRole
from tests.photo_fixtures import make_photo, valid_photo
from tests.sandbox_worker import SandboxWorkerService
from tests.test_update_uploads import (  # noqa: F401  (fixtures)
    TEST_DATABASE_URL, add_user, add_worker, db_manager, fake_request, migrated_database, session, set_config, settings,
)

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL or not shutil.which("exiftool"), reason="needs TEST_DATABASE_URL and ExifTool")

SOURCE, CATALOG = "A:/Lena/KURTKA AB12 0-BLACK", "B:/KURTKA AB12 0-BLACK"


@pytest.fixture
async def rfm(session, settings, tmp_path, monkeypatch):  # noqa: F811
    """A user, a worker on the sandbox, and the endpoints bound to both."""
    box = SandboxWorkerService(settings, os.getenv("TEST_SANDBOX") or tmp_path / "box")
    for module in (app_module, replace_routes):
        monkeypatch.setattr(module, "WorkerService", lambda _settings: box)
    user, worker = await add_user(session, "lena"), await add_worker(session)
    worker.path_b_prefix, worker.path_c_prefix = "C:\\PathB", "C:\\PathC"
    await set_config(session, catalog_validation_enabled="false")
    common = {"db": session, "settings": settings}

    async def push(path=SOURCE, accept=()):
        return await app_module.push_operation(
            FilePushRequest(source_path=path, worker_id=worker.id, accept_warnings=list(accept)),
            request=fake_request(), current_user=user, **common)

    async def replace(path=SOURCE, token=None, accept=(), dry_run=False, preview=False):
        body = ReplaceRequest(source_path=path, worker_id=worker.id, plan_token=token,
                              accept_warnings=list(accept), dry_run=dry_run)
        if preview:
            return await replace_routes.preview_replace(body, current_user=user, **common)
        return await replace_routes.replace_folder(body, request=fake_request(), current_user=user, **common)

    async def confirmed(path=SOURCE):
        return await replace(path, token=(await replace(path, preview=True))["token"])

    return SimpleNamespace(box=box, user=user, worker=worker, push=push, replace=replace, confirmed=confirmed,
                           session=session, common=common)


def fill(box, names=("KURTKA_1.jpg", "KURTKA_2.jpg"), folder=SOURCE):
    for name in names:
        valid_photo(box.path(f"{folder}/{name}"), size=(2000, 3000))


NAMES = ["1.jpg", "2.jpg"]


# ---------------------------------------------------------------------------
# Only photos
# ---------------------------------------------------------------------------

async def test_push_sends_matching_photos_and_leaves_the_rest(rfm):
    fill(rfm.box, NAMES)
    leftovers = {"notes.txt": b"n", "3.psd": b"p", "IMG_0077.jpg": b"j", "4..jpg": b"d", "raw/5.jpg": b"r"}
    for name, content in leftovers.items():
        rfm.box.write(f"{SOURCE}/{name}", content)
    rfm.box.write(f"{SOURCE}/Thumbs.db", b"t")

    operation = await rfm.push()

    assert operation.status == OperationStatus.COMPLETED
    assert sorted(rfm.box.tree(CATALOG)) == NAMES
    assert rfm.box.tree(SOURCE) == {**leftovers, "Thumbs.db": b"t"}
    params = operation.params_json
    assert sorted(params["files"]) == sorted(params["only_files"]) == NAMES
    assert {f["name"]: f["reason"] for f in params["skipped_files"]} == {
        "notes.txt": "not_a_photo", "3.psd": "not_a_photo", "IMG_0077.jpg": "file_name", "4..jpg": "double_dots"}
    assert params["skipped_subfolders"] == 1


async def test_undo_brings_the_photos_back_next_to_the_leftovers(rfm):
    fill(rfm.box, NAMES)
    rfm.box.write(f"{SOURCE}/notes.txt", b"n")
    before = rfm.box.tree(SOURCE)
    pushed = await rfm.push()

    await app_module.pull_operation(
        FilePullRequest(operation_id=pushed.id, worker_id=rfm.worker.id),
        request=fake_request(), current_user=rfm.user, **rfm.common)

    assert rfm.box.tree(SOURCE) == before
    assert not rfm.box.path(CATALOG).exists()


async def test_folder_without_leftovers_disappears_from_the_source(rfm):
    fill(rfm.box, NAMES)
    rfm.box.write(f"{SOURCE}/Thumbs.db")
    await rfm.push()
    assert not rfm.box.path(SOURCE).exists()


@pytest.mark.parametrize("leftover", [True, False])
async def test_archive_gets_the_photos_only(rfm, leftover):
    await set_config(rfm.session, enable_push_archive="true")
    fill(rfm.box, NAMES)
    if leftover:
        rfm.box.write(f"{SOURCE}/notes.txt", b"n")

    await rfm.push()

    assert sorted(rfm.box.tree("C:/KURTKA AB12 0-BLACK")) == NAMES
    assert rfm.box.path(SOURCE).exists() is leftover


async def test_too_few_matching_photos_is_refused(rfm):
    fill(rfm.box, ["1.jpg", "IMG_2.jpg"])
    with pytest.raises(HTTPException) as exc:
        await rfm.push()
    assert exc.value.status_code == 422
    assert exc.value.detail["content"]["image_count"] == 1
    assert sorted(rfm.box.tree(SOURCE)) == ["1.jpg", "IMG_2.jpg"]


async def test_switched_off_everything_is_sent_as_before(rfm):
    await set_config(rfm.session, push_only_photos="false", image_rules_enabled="false")
    fill(rfm.box, NAMES)
    rfm.box.write(f"{SOURCE}/3.psd", b"p")
    await rfm.push()
    assert sorted(rfm.box.tree(CATALOG)) == ["1.jpg", "2.jpg", "3.psd"]
    assert not rfm.box.path(SOURCE).exists()


async def test_older_worker_never_deletes_leftovers(rfm):
    await set_config(rfm.session, image_rules_enabled="false")
    rfm.box.unknown = {"remove_files"}
    fill(rfm.box, NAMES)
    rfm.box.write(f"{SOURCE}/notes.txt", b"n")

    with pytest.raises(HTTPException):
        await rfm.push()

    assert sorted(rfm.box.tree(SOURCE)) == ["1.jpg", "2.jpg", "notes.txt"]
    assert not rfm.box.path(CATALOG).exists()

    rfm.box.path(f"{SOURCE}/notes.txt").unlink()
    assert (await rfm.push()).status == OperationStatus.COMPLETED
    assert not rfm.box.path(SOURCE).exists()


# ---------------------------------------------------------------------------
# Image rules in the flow
# ---------------------------------------------------------------------------

async def test_blocked_folder_is_not_pushed_and_the_others_are(rfm):
    bad = "A:/Lena/SPODNIE 1"
    fill(rfm.box, NAMES)
    fill(rfm.box, NAMES, bad)
    make_photo(rfm.box.path(f"{bad}/2.jpg"), size=(1500, 2000))

    answer = await app_module.push_operation_batch(
        FilePushBatchRequest(source_paths=[bad, SOURCE], worker_id=rfm.worker.id),
        request=fake_request(), current_user=rfm.user, **rfm.common)

    refused, sent = answer.results
    assert not refused.success and refused.error == "validation_failed"
    assert [r["message"] for r in refused.validation["images"]["results"]] == [
        "2.jpg: wymiary 1500×2000 px, wymagane 2000×3000 px"]
    assert sent.success
    assert rfm.box.path(bad).exists() and not rfm.box.path("B:/SPODNIE 1").exists()


async def test_warnings_need_confirmation_of_exactly_those(rfm):
    fill(rfm.box, NAMES)
    make_photo(rfm.box.path(f"{SOURCE}/2.jpg"), icc=None)
    checked = await app_module.preflight_catalog(
        PreflightRequest(source_path=SOURCE, worker_id=rfm.worker.id), current_user=rfm.user, **rfm.common)
    assert checked.ok and checked.images["status"] == "warn"

    with pytest.raises(HTTPException) as exc:
        await rfm.push()
    assert exc.value.detail["images"]["status"] == "warn"

    # A second photo lost its profile after the user looked: ask again
    make_photo(rfm.box.path(f"{SOURCE}/1.jpg"), icc=None)
    with pytest.raises(HTTPException) as exc:
        await rfm.push(accept=[checked.images["run_id"]])

    operation = await rfm.push(accept=[exc.value.detail["images"]["run_id"]])
    run = (await rfm.session.execute(
        select(ImageValidationRun).where(ImageValidationRun.operation_id == operation.id))).scalar_one()
    assert run.warnings_accepted and len(run.results) == 2 and run.username == "lena"
    details = await app_module.get_operation_details(operation.id, current_user=rfm.user, db=rfm.session)
    assert details.image_validation["status"] == "warn"


async def test_older_worker_blocks_with_a_clear_reason(rfm):
    fill(rfm.box, NAMES)
    rfm.box.unknown = {"read_headers"}
    with pytest.raises(HTTPException) as exc:
        await rfm.push()
    assert exc.value.detail["images"]["results"][0]["message"] == (
        "Nie można odczytać metadanych zdjęć: worker wymaga aktualizacji do nowszej wersji.")


async def test_custom_rule_saved_through_the_api_is_enforced(rfm):
    admin = await add_user(rfm.session, "admin")
    request = fake_request()
    current = await rules_routes.get_rules(admin, rfm.session)
    rule = {"id": "iso", "name": "ISO", "enabled": True, "severity": "block", "scope": "both", "on_missing": "skip",
            "formats": [], "exceptions": [], "message": "{file}: za wysokie ISO ({value})",
            "params": {"conditions": [{"tag": "ExifIFD:ISO", "op": ">", "value": 3200}]}}
    saved = await rules_routes.save_rules(
        rules_routes.RulesSave(config={"rules": current["config"]["rules"] + [rule]}, base_version=current["version"]),
        request, admin, rfm.session)
    assert saved["diff"] == [{"rule_id": "iso", "rule": "ISO", "change": "added"}]

    fill(rfm.box, NAMES)
    valid_photo(rfm.box.path(f"{SOURCE}/1.jpg"), tags=["-ExifIFD:ISO=6400"])
    with pytest.raises(HTTPException) as exc:
        await rfm.push()
    assert [r["message"] for r in exc.value.detail["images"]["results"]] == [
        "1.jpg: za wysokie ISO (ExifIFD:ISO=6400)"]
    assert "ExifIFD:ISO" in [t["tag"] for t in await rules_routes.seen_tags(admin, rfm.session, "iso")]

    # Outdated edit, bad definition, history, restore
    with pytest.raises(HTTPException) as exc:
        await rules_routes.save_rules(rules_routes.RulesSave(config=current["config"], base_version=0),
                                      request, admin, rfm.session)
    assert exc.value.status_code == 409
    version = saved["version"]
    with pytest.raises(HTTPException) as exc:
        await rules_routes.save_rules(rules_routes.RulesSave(config={"rules": [rule]}, base_version=version),
                                      request, admin, rfm.session)
    assert exc.value.status_code == 422 and len(exc.value.detail["errors"]) == 8
    changed = saved["config"]
    changed["rules"][0]["params"]["width"] = 1000
    second = await rules_routes.save_rules(rules_routes.RulesSave(config=changed, base_version=version),
                                           request, admin, rfm.session)
    restored = await rules_routes.restore_rules(version, rules_routes.RulesRestore(base_version=second["version"]),
                                                request, admin, rfm.session)
    assert restored["config"]["rules"][0]["params"]["width"] == 2000
    history = await rules_routes.rules_history(admin, rfm.session)
    assert history["total"] == 3 and history["items"][0]["username"] == "admin"


# ---------------------------------------------------------------------------
# Folder replace
# ---------------------------------------------------------------------------

@pytest.fixture
async def published(rfm):
    """A catalog with two extra photos, and a new version of it in Path A."""
    await set_config(rfm.session, replace_allowed_roles='["USER"]')
    for name in ("1.jpg", "3.jpg", "STARE.jpg"):
        rfm.box.write(f"{CATALOG}/{name}", b"old " + name.encode())
    fill(rfm.box, NAMES)
    rfm.before = rfm.box.tree("B:")
    rfm.source = rfm.box.tree(SOURCE)
    return rfm


async def test_replace_removes_extras_and_keeps_a_backup(published):
    rfm = published
    rfm.box.write(f"{SOURCE}/notes.txt", b"n")
    old = rfm.box.tree(CATALOG)
    plan = await rfm.replace(preview=True)
    assert (plan["removed"], plan["added"], plan["overwritten"]) == (["3.jpg", "STARE.jpg"], ["2.jpg"], ["1.jpg"])
    assert plan["catalog_path"] == CATALOG and [f["name"] for f in plan["skipped_files"]] == ["notes.txt"]
    assert rfm.box.tree("B:") == rfm.before  # a preview changes nothing

    answer = await rfm.replace(token=plan["token"])

    operation = answer["operation"]
    assert operation.type == OperationType.REPLACE and operation.status == OperationStatus.COMPLETED
    assert rfm.box.tree(CATALOG) == rfm.source
    assert rfm.box.tree(operation.params_json["backup_path"]) == old
    assert operation.params_json["backup_path"].startswith("B:/_backup/KURTKA AB12 0-BLACK/")
    assert rfm.box.tree(SOURCE) == {"notes.txt": b"n"}
    assert not list(rfm.box.path("B:/_backup/.staging").iterdir())
    logs = [log for log in (await rfm.session.execute(select(AuditLog))).scalars() if log.action == "replace"]
    details = logs[0].details_json
    assert details["removed_files"] == ["3.jpg", "STARE.jpg"] and details["added_files"] == ["2.jpg"]
    assert details["backup_path"] == operation.params_json["backup_path"]
    assert logs[0].user_id == rfm.user.id

    # A second replace needs no special case, although the backup has the same folder name
    fill(rfm.box, ["5.jpg", "6.jpg"])
    rfm.box.path(f"{SOURCE}/notes.txt").unlink()
    await set_config(rfm.session, replace_search_depth="3")
    with pytest.raises(HTTPException) as exc:
        await rfm.replace(token=plan["token"])
    assert exc.value.detail["code"] == "plan_changed"
    answer = await rfm.confirmed()
    assert sorted(rfm.box.tree(CATALOG)) == ["5.jpg", "6.jpg"]
    assert not rfm.box.path(SOURCE).exists()


async def test_replace_needs_an_exact_match(published):
    rfm = published
    other = "A:/Lena/NOWY 1"
    fill(rfm.box, NAMES, other)
    with pytest.raises(HTTPException) as exc:
        await rfm.replace(other, preview=True)
    assert exc.value.detail["code"] == "catalog_not_found"
    assert "Nic nie zmieniono" in exc.value.detail["message"]
    assert rfm.box.tree("B:") == rfm.before and len(rfm.box.tree(other)) == 2
    # Never a fallback to PUSH
    assert (await rfm.session.execute(select(Operation))).first() is None


async def test_several_matches_are_listed(published):
    rfm = published
    await set_config(rfm.session, replace_search_depth="2")
    rfm.box.write("B:/ARCHIWUM/KURTKA AB12 0-BLACK/1.jpg")
    with pytest.raises(HTTPException) as exc:
        await rfm.replace(preview=True)
    assert exc.value.detail["code"] == "catalog_ambiguous"
    assert sorted(exc.value.detail["matches"]) == ["B:/ARCHIWUM/KURTKA AB12 0-BLACK", CATALOG]


async def test_dry_run_changes_nothing(published):
    rfm = published
    answer = await rfm.replace(dry_run=True)
    assert answer["dry_run"] and answer["plan"]["removed"] == ["3.jpg", "STARE.jpg"]
    assert rfm.box.tree("B:") == rfm.before and rfm.box.tree(SOURCE) == rfm.source
    assert set(rfm.box.commands) <= {"validate_dir", "read_headers", "find_dir", "list"}
    assert (await rfm.session.execute(select(Operation))).first() is None


async def test_replace_is_refused_for_blocked_photos(published):
    rfm = published
    make_photo(rfm.box.path(f"{SOURCE}/2.jpg"), dpi=300)
    with pytest.raises(HTTPException) as exc:
        await rfm.replace(preview=True)
    assert exc.value.status_code == 422 and exc.value.detail["images"]["status"] == "block"


def fails_on(command, dest=None, error=WorkerCommunicationError, times=99):
    left = [times]

    def check(sent):
        if sent.command == command and (dest is None or (sent.dest_path or "").startswith(dest)) and left[0]:
            left[0] -= 1
            raise error("The specified network name is no longer available.")
    return check


async def refused(rfm, code):
    token = (await rfm.replace(preview=True))["token"]
    rfm.box.before, rfm.box.after = rfm.inject
    with pytest.raises(HTTPException) as exc:
        await rfm.replace(token=token)
    assert exc.value.detail["code"] == code
    rfm.box.before = rfm.box.after = None
    operation = (await rfm.session.execute(select(Operation))).scalar_one()
    assert operation.status == OperationStatus.FAILED
    return exc.value.detail["message"]


async def test_failure_mid_copy_leaves_the_catalog_alone(published):
    rfm = published

    def half_copy(sent):
        if sent.command == "copy":  # one file arrived, then the connection broke
            rfm.box.write(f"{sent.dest_path}/1.jpg", rfm.source["1.jpg"])
            raise WorkerCommunicationError("The specified network name is no longer available.")

    rfm.inject = (half_copy, None)
    assert "KATALOG pozostał bez zmian" in await refused(rfm, "copy_failed")
    assert rfm.box.tree("B:") == rfm.before and rfm.box.tree(SOURCE) == rfm.source


async def test_incomplete_copy_is_noticed(published):
    rfm = published

    def truncate(sent):
        if sent.command == "copy":
            rfm.box.write(f"{sent.dest_path}/2.jpg", b"half")

    rfm.inject = (None, truncate)
    assert "2.jpg" in await refused(rfm, "copy_failed")
    assert rfm.box.tree("B:") == rfm.before


async def test_failed_swap_restores_the_catalog(published):
    rfm = published
    rfm.inject = (fails_on("swap_dir"), None)
    await refused(rfm, "swap_failed")
    assert rfm.box.tree("B:") == rfm.before and rfm.box.tree(SOURCE) == rfm.source


async def test_worker_lost_between_the_two_renames(published):
    rfm = published

    def half_swap(sent):
        if sent.command == "swap_dir":
            backup = rfm.box.path(sent.params["backup_path"])
            backup.parent.mkdir(parents=True)
            rfm.box.path(CATALOG).rename(backup)
            raise WorkerTimeoutError("timed out")

    rfm.inject = (half_swap, None)
    await refused(rfm, "swap_failed")
    assert rfm.box.tree("B:") == rfm.before and rfm.box.tree(SOURCE) == rfm.source


async def test_lost_answer_of_a_finished_swap_is_a_success(published):
    rfm = published
    token = (await rfm.replace(preview=True))["token"]
    rfm.box.after = fails_on("swap_dir", error=WorkerTimeoutError)
    answer = await rfm.replace(token=token)
    assert answer["operation"].status == OperationStatus.COMPLETED
    assert rfm.box.tree(CATALOG) == rfm.source


async def test_unreachable_share_is_reported_as_unknown_state(published):
    rfm = published
    down = []

    def outage(sent):
        if sent.command == "swap_dir":
            down.append(True)
        if down:
            raise WorkerCommunicationError("Directory not found: B")  # how Windows reports a lost share

    rfm.inject = (outage, None)
    assert "Sprawdź ręcznie" in await refused(rfm, "state_unknown")
    assert rfm.box.tree(SOURCE) == rfm.source


async def test_wrong_contents_after_the_swap_are_undone(published):
    rfm = published
    done = []

    def foreign_file(sent):
        if sent.command == "swap_dir" and not done:
            done.append(True)
            rfm.box.write(f"{CATALOG}/obcy.jpg")

    rfm.inject = (None, foreign_file)
    assert "obcy.jpg" in await refused(rfm, "verify_failed")
    assert rfm.box.tree("B:") == rfm.before and rfm.box.tree(SOURCE) == rfm.source


async def test_source_that_cannot_be_cleared_does_not_undo_the_replace(published):
    rfm = published
    token = (await rfm.replace(preview=True))["token"]
    rfm.box.before = fails_on("remove_files")
    answer = await rfm.replace(token=token)
    assert answer["operation"].status == OperationStatus.COMPLETED
    assert "Usuń je ręcznie" in answer["operation"].params_json["warnings"][0]
    assert rfm.box.tree(CATALOG) == rfm.source and rfm.box.tree(SOURCE) == rfm.source


async def test_permission_by_role_and_account(session):  # noqa: F811
    async def allowed(role, name="ewa"):
        config = await replace_service.get_replace_config(session)
        return replace_service.may_replace(SimpleNamespace(username=name, role=role), config)

    assert [await allowed(r) for r in (UserRole.USER, UserRole.MANAGER, UserRole.ADMIN)] == [False, True, True]
    await set_config(session, replace_account_overrides='{"Ewa": "allow", "jan": "deny"}')
    assert await allowed(UserRole.USER) and not await allowed(UserRole.MANAGER, "jan")
    await set_config(session, replace_allowed_roles='broken')
    assert not await allowed(UserRole.ADMIN, "olga")
    await set_config(session, replace_enabled="false")
    assert not await allowed(UserRole.USER)


@pytest.mark.parametrize("path, ok", [("B:/_backup", True), ("B:\\kopie\\rfm\\", True), ("C:/x", False), ("B:/", False),
                                      ("B:/a/../..", False), ("\\\\host\\share", False), ("", True)])
def test_backup_must_stay_inside_path_b(path, ok):
    if ok:
        assert replace_service.parse_backup_path(path).startswith("B:/")
    else:
        with pytest.raises(replace_service.ReplaceError):
            replace_service.parse_backup_path(path)


async def test_expired_backups_are_deleted_and_nothing_else(published):
    rfm = published
    operation = await rfm.session.get(Operation, (await rfm.confirmed())["operation"].id)
    backup = operation.params_json["backup_path"]
    rfm.box.write("B:/_backup/wlasne/20200101-000000/1.jpg")
    assert await replace_service.delete_expired_backups(rfm.session, rfm.box) == 0

    operation.completed_at = datetime.now(timezone.utc) - timedelta(days=31)
    await rfm.session.commit()
    await set_config(rfm.session, replace_backup_retention_days="0")
    assert await replace_service.delete_expired_backups(rfm.session, rfm.box) == 0
    await set_config(rfm.session, replace_backup_retention_days="30")

    # The share is down: not found does not mean deleted
    rfm.box.before = lambda sent: (_ for _ in ()).throw(WorkerCommunicationError("Path not found"))
    assert await replace_service.delete_expired_backups(rfm.session, rfm.box) == 0
    rfm.box.before = None

    assert await replace_service.delete_expired_backups(rfm.session, rfm.box) == 1
    assert not rfm.box.path(backup).exists()
    assert rfm.box.path("B:/_backup/wlasne/20200101-000000/1.jpg").exists()
    assert rfm.box.tree(CATALOG) == rfm.source
    assert await replace_service.delete_expired_backups(rfm.session, rfm.box) == 0


async def test_old_unused_validation_runs_are_dropped(rfm):
    for age, operation_id in ((100, None), (1, None)):
        rfm.session.add(ImageValidationRun(scope="push", path="A:/X", status="ok", results=[], operation_id=operation_id,
                                           created_at=datetime.now(timezone.utc) - timedelta(days=age)))
    await rfm.session.commit()
    assert await store.delete_old_runs(rfm.session) == 1


async def test_settings_tab(rfm):
    admin = await add_user(rfm.session, "admin")
    current = (await rules_routes.get_send_settings(admin, rfm.session))["settings"]
    assert current.replace_allowed_roles == ["MANAGER", "ADMIN"] and current.replace_backup_retention_days == 30
    assert current.push_only_photos and current.image_rules_enabled

    current.replace_account_overrides = {"lena": "allow"}
    current.replace_backup_path = "B:\\kopie\\"
    await rules_routes.save_send_settings(current, fake_request(), admin, rfm.session)
    stored = await replace_service.get_replace_config(rfm.session)
    assert stored.backup_path == "B:/kopie" and replace_service.may_replace(rfm.user, stored)

    current.replace_backup_path = "C:/kopie"
    with pytest.raises(HTTPException) as exc:
        await rules_routes.save_send_settings(current, fake_request(), admin, rfm.session)
    assert exc.value.status_code == 422


async def test_a_file_can_be_tested_against_unsaved_rules(rfm, tmp_path):
    photo = make_photo(tmp_path / "1.jpg", size=(100, 200))

    async def outcome(config=None):
        with open(photo, "rb") as handle:
            answer = await rules_routes.test_file(None, rfm.session, rfm.common["settings"],
                                                  UploadFile(handle, filename="C:\\zdjecia\\1.jpg"), "X", config)
        return answer["file"], {r["rule_id"]: r["state"] for r in answer["results"]}, answer["tags"]

    name, states, tags = await outcome()
    assert name == "1.jpg" and states["dimensions"] == "fail" and states["dpi"] == "pass"
    assert states["desaturation"] == "missing" and states["file_size"] == "skip"
    assert {"tag": "File:ImageWidth", "value": 100} in tags
    draft = default_config()
    draft["rules"][0]["params"].update(width=100, height=200)
    assert (await outcome(json.dumps(draft)))[1]["dimensions"] == "pass"
    with pytest.raises(HTTPException):
        await outcome('{"rules": []}')
