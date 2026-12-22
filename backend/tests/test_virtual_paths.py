"""
Virtual paths have one spelling in the API.

Regression: the worker listed a second-level folder as
``A:/DO KATALOGU/Ewa\\TORBA ...``. On Linux ``os.path.basename`` does not split
on a backslash, so PolkaSQL was asked about ``Ewa\\TORBA ...`` and every push
from that folder was refused.
"""

from types import SimpleNamespace

import fakeredis
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import api.app as app_module
import api.services.catalog_validation_service as catalog_validation_service
import api.services.content_validation_service as content_validation_service
import api.services.elasticsearch_service as elasticsearch_service
import api.services.user_events as user_events
from api.config import get_settings
from api.paths import folder_name, normalize_virtual_path
from api.schemas import (
    FileCopyRequest,
    FileDeleteRequest,
    FileInfo,
    FileMkdirRequest,
    FileMoveRequest,
    FilePushBatchRequest,
    FilePushRequest,
    FileUpdateRequest,
    PreflightRequest,
    ReplaceRequest,
)
from api.services.catalog_validation_service import CatalogValidationResult
from api.services.content_validation_service import ContentValidationResult
from api.services.operation_service import OperationService
from api.services.worker_service import WorkerService

NAME = "TORBA X 0-0NO"
MIXED = "A:/DO KATALOGU/Ewa\\" + NAME
CLEAN = "A:/DO KATALOGU/Ewa/" + NAME


@pytest.mark.parametrize("path, normalized, name", [
    ("A:/X/Y\\Z", "A:/X/Y/Z", "Z"),
    ("A:\\X\\Y", "A:/X/Y", "Y"),
    ("a:/x//y/", "A:/x/y", "y"),
    ("A:", "A:", "A:"),
    ("A:/", "A:", "A:"),
    ("B:/Z", "B:/Z", "Z"),
    ("b:\\\\Z\\", "B:/Z", "Z"),
    ("A:/ĄĘ 1. ", "A:/ĄĘ 1. ", "ĄĘ 1. "),
    ("", "", ""),
])
def test_normalize_and_folder_name(path, normalized, name):
    assert normalize_virtual_path(path) == normalized
    assert normalize_virtual_path(normalized) == normalized
    assert folder_name(path) == name


@pytest.mark.parametrize("model, field, extra", [
    (FileInfo, "path", {"name": NAME, "is_directory": True}),
    (FileCopyRequest, "source_path", {"dest_path": "A:/Z", "worker_ids": [1]}),
    (FileCopyRequest, "dest_path", {"source_path": "A:/Z", "worker_ids": [1]}),
    (FileMoveRequest, "source_path", {"dest_path": "A:/Z", "worker_ids": [1]}),
    (FileMoveRequest, "dest_path", {"source_path": "A:/Z", "worker_ids": [1]}),
    (FileDeleteRequest, "path", {"worker_id": 1}),
    (FileMkdirRequest, "path", {"worker_id": 1}),
    (FilePushRequest, "source_path", {"worker_id": 1}),
    (FileUpdateRequest, "catalog_path", {"worker_id": 1, "actions": [{"action": "delete", "source": "1.jpg"}]}),
    (PreflightRequest, "source_path", {"worker_id": 1}),
    (ReplaceRequest, "source_path", {"worker_id": 1}),
])
def test_schemas_normalize_their_paths(model, field, extra):
    assert getattr(model(**{field: MIXED}, **extra), field) == CLEAN


def test_batch_normalizes_every_path():
    assert FilePushBatchRequest(source_paths=[MIXED, CLEAN], worker_id=1).source_paths == [CLEAN, CLEAN]


def test_empty_path_is_still_refused():
    with pytest.raises(ValidationError):
        FilePushRequest(source_path="", worker_id=1)


@pytest.fixture
def rfm(monkeypatch):
    """Endpoints with a fake PolkaSQL lookup, content check, worker and copy."""
    state = SimpleNamespace(asked=[], checked=[], locks=[], pushed=[], items=[])

    async def get_worker_by_id(worker_id, db):
        return SimpleNamespace(id=worker_id)

    async def validate_catalog_name(name, db):
        state.asked.append(name)
        return CatalogValidationResult(valid=True, catalog_name=name, matched_name=name)

    async def validate_directory_content(worker, path, *args, **kwargs):
        state.checked.append(path)
        return ContentValidationResult(valid=True, path=path, files=["1.jpg", "2.jpg"])

    async def validate_photos(*args, **kwargs):
        return None

    async def list_directory(self, worker, path, db, offset=0, limit=1000):
        return SimpleNamespace(status="success", error_details={"items": state.items, "total": len(state.items)})

    async def search_files(self, worker, path, query, db, recursive=True):
        return SimpleNamespace(status="success", error_details={"items": state.items})

    async def get_elasticsearch_service():
        return SimpleNamespace(is_enabled=False)

    async def create_push(self, *args, **kwargs):
        state.pushed.append(kwargs["source_dir"])
        raise HTTPException(status_code=418, detail="stop before the copy")

    get_path_lock = OperationService._get_path_lock

    def recording_lock(self, path):
        state.locks.append(path)
        return get_path_lock(self, path)

    monkeypatch.setattr(app_module, "get_worker_by_id", get_worker_by_id)
    monkeypatch.setattr(catalog_validation_service, "validate_catalog_name", validate_catalog_name)
    monkeypatch.setattr(content_validation_service, "validate_directory_content", validate_directory_content)
    monkeypatch.setattr(app_module.image_rules_store, "validate_photos", validate_photos)
    monkeypatch.setattr(WorkerService, "list_directory", list_directory)
    monkeypatch.setattr(WorkerService, "search_files", search_files)
    monkeypatch.setattr(elasticsearch_service, "get_elasticsearch_service", get_elasticsearch_service)
    monkeypatch.setattr(OperationService, "create_push_operation", create_push)
    monkeypatch.setattr(OperationService, "_get_path_lock", recording_lock)
    monkeypatch.setattr(user_events, "_redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    state.common = {"current_user": SimpleNamespace(id=1, username="ewa"), "db": None, "settings": get_settings()}
    return state


async def test_preflight_asks_for_the_folder_name_only(rfm):
    await app_module.preflight_catalog(PreflightRequest(source_path=MIXED, worker_id=1), **rfm.common)
    assert rfm.asked == [NAME]
    assert rfm.checked == [CLEAN]


async def test_batch_push_publishes_to_the_catalog_root(rfm):
    await app_module.push_operation_batch(
        FilePushBatchRequest(source_paths=[MIXED, CLEAN], worker_id=1), request=None, **rfm.common)
    assert rfm.asked == [NAME]  # the two spellings are one folder
    assert sorted(rfm.locks) == sorted([CLEAN, "B:/" + NAME])
    assert rfm.pushed == [CLEAN]


async def test_listing_and_search_return_clean_paths(rfm):
    rfm.items = [{"name": "Z", "path": "A:/X/Y\\Z", "is_directory": True}]
    listed = await app_module.list_directory(worker_id=1, path="A:/X/Y", **rfm.common)
    rfm.items = [{"name": "Z", "path": "A:/X/Y\\Z", "is_directory": True}]
    found = await app_module.search_files(worker_id=1, path="A:/X", query="Z", **rfm.common)
    assert [i.path for i in listed.items] == [i.path for i in found.results] == ["A:/X/Y/Z"]
