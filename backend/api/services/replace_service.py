"""
REPLACE: make a published catalog hold exactly the photos of a Path A folder.

A PUSH over a published catalog overwrites equal names and leaves the rest, so
extra or wrongly named photos stay. REPLACE swaps the whole folder:

1. copy the new photos to a staging folder next to the backups and check them,
2. ``swap_dir`` on the worker: rename catalog -> backup, staging -> catalog,
   putting the backup back when the second rename fails,
3. check that the catalog holds exactly the new photos, else swap back,
4. take the photos out of Path A, as PUSH does.

Staging and backups are inside Path B, hence on the same share, where a rename
copies nothing. The slow copy (1) never touches the published catalog, which
is missing only between the two renames. Nothing is deleted: the old contents
stay in the backup until ``replace_backup_retention_days`` passed.
"""

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from loguru import logger
from redis.exceptions import LockError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.schemas import WorkerCommandResponse, WorkerRequest
from api.services.worker_service import (
    WorkerCommunicationError,
    unwrap_worker_data,
)
from models import Config, Operation, OperationType, User

STAGING_FOLDER = ".staging"
DEFAULT_BACKUP_PATH = "B:/_backup"

_CONFIG_KEYS = [
    'replace_enabled',
    'replace_allowed_roles',
    'replace_account_overrides',
    'replace_backup_path',
    'replace_backup_retention_days',
    'replace_search_depth',
]


class ReplaceError(Exception):
    """A refusal the user can act on; ``message`` is Polish, ``code`` for clients."""

    def __init__(self, code: str, message: str, **extra):
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(message)


@dataclass
class ReplaceConfig:
    enabled: bool
    allowed_roles: List[str]
    overrides: Dict[str, str]
    backup_path: str
    retention_days: int
    search_depth: int


def _int(value, default: int, minimum: int) -> int:
    try:
        return max(int(value), minimum)
    except (TypeError, ValueError):
        return default


def _json(value, default):
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


def parse_backup_path(value: Optional[str]) -> str:
    """
    The backup root as ``B:/...``. Only folders inside Path B are accepted:
    anywhere else the move would be a copy and delete, file by file.
    """
    path = (value or DEFAULT_BACKUP_PATH).strip().replace("\\", "/").rstrip("/")
    parts = path[2:].strip("/").split("/")
    if path[:2].upper() != "B:" or not all(parts) or any(p in (".", "..") or ":" in p for p in parts):
        raise ReplaceError(
            "backup_path_invalid",
            "Folder kopii zapasowych musi leżeć wewnątrz Ścieżki B (np. B:/_backup). Skontaktuj się z administratorem.",
        )
    return "B:/" + "/".join(parts)


async def get_replace_config(db: AsyncSession) -> ReplaceConfig:
    rows = await db.execute(select(Config.key, Config.value).where(Config.key.in_(_CONFIG_KEYS)))
    stored = {row.key: row.value for row in rows}
    overrides = _json(stored.get('replace_account_overrides'), {})
    return ReplaceConfig(
        enabled=(stored.get('replace_enabled') or 'true').strip().lower() in ('true', '1', 'yes'),
        # A broken role list must not open the feature: nobody but overrides
        allowed_roles=_json(stored.get('replace_allowed_roles', '["MANAGER", "ADMIN"]'), []),
        overrides={str(k).strip().casefold(): str(v).strip().lower() for k, v in overrides.items()},
        backup_path=stored.get('replace_backup_path') or DEFAULT_BACKUP_PATH,
        # An unreadable number keeps backups rather than deleting them
        retention_days=_int(stored.get('replace_backup_retention_days', 30), 0, 0),
        search_depth=_int(stored.get('replace_search_depth', 1), 1, 1),
    )


def may_replace(user: User, config: ReplaceConfig) -> bool:
    """The account's own setting wins over its role."""
    if not config.enabled:
        return False
    own = config.overrides.get(user.username.casefold())
    if own in ("allow", "deny"):
        return own == "allow"
    return user.role.value in config.allowed_roles


# ---------------------------------------------------------------------------
# Looking at the share
# ---------------------------------------------------------------------------

async def find_catalog(worker, name: str, config: ReplaceConfig, worker_service, db: AsyncSession) -> str:
    """The one published folder called exactly ``name``; ReplaceError otherwise."""
    backup_root = parse_backup_path(config.backup_path)
    response = await worker_service.send_command(
        worker,
        WorkerRequest(command="find_dir", source_path="B:",
                      params={"name": name, "max_depth": config.search_depth, "exclude": [backup_root]}),
        db,
    )
    found = [str(p) for p in unwrap_worker_data(response).get("matches") or []]
    # Windows compares names without case; "exact" here means exact
    exact = [p for p in found if posixpath.basename(p) == name]
    if len(exact) > 1:
        raise ReplaceError("catalog_ambiguous", f"W KATALOGU jest więcej niż jeden folder „{name}”.", matches=exact)
    if not exact:
        message = f"W KATALOGU nie ma folderu o nazwie „{name}”. Nic nie zmieniono."
        if found:
            message += f" Znaleziono nazwę różniącą się wielkością liter: {', '.join(found)}."
        raise ReplaceError("catalog_not_found", message, matches=found)
    return exact[0]


async def list_tree(worker, path: str, worker_service, db: AsyncSession) -> Dict[str, dict]:
    """Every file below ``path`` by relative path: ``{"size", "modified"}``."""
    response = await worker_service.send_command(
        worker, WorkerRequest(command="list", params={"path": path, "recursive": True}), db
    )
    prefix = path.rstrip("/") + "/"
    files = {}
    for item in unwrap_worker_data(response).get("items") or []:
        if item.get("is_directory") or item.get("type") == "directory":
            continue
        full = str(item.get("path") or "").replace("\\", "/")
        relative = full[len(prefix):] if full.lower().startswith(prefix.lower()) else str(item.get("name"))
        files[relative] = {"size": item.get("size"), "modified": item.get("modified")}
    return files


async def _exists(worker, path: str, worker_service, db: AsyncSession) -> bool:
    try:
        await worker_service.send_command(
            worker, WorkerRequest(command="list", params={"path": path, "offset": 0, "limit": 1}), db
        )
        return True
    except WorkerCommunicationError as exc:
        if "not found" in str(exc).lower():
            return False
        raise


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------

@dataclass
class ReplacePlan:
    catalog_path: str
    photos: List[str]
    removed: List[str] = field(default_factory=list)
    added: List[str] = field(default_factory=list)
    overwritten: List[str] = field(default_factory=list)
    sizes: Dict[str, int] = field(default_factory=dict)
    token: str = ""

    def to_dict(self) -> dict:
        return {
            "catalog_path": self.catalog_path,
            "removed": self.removed,
            "added": self.added,
            "overwritten": self.overwritten,
            "token": self.token,
        }


def build_plan(catalog_path: str, photos: List[str], source: Dict[str, dict], current: Dict[str, dict]) -> ReplacePlan:
    """Compare the two folders. ``token`` changes when either of them does."""
    missing = [name for name in photos if name not in source]
    if missing:
        raise ReplaceError("source_changed", f"Folder źródłowy się zmienił, brakuje: {', '.join(missing)}. Spróbuj ponownie.")
    # Names are case-insensitive on Windows: 1.JPG replaces 1.jpg
    new = {name.lower() for name in photos}
    old = {name.lower() for name in current}
    state = json.dumps(
        [catalog_path, sorted((n, source[n]["size"], source[n]["modified"]) for n in photos),
         sorted((n, f["size"], f["modified"]) for n, f in current.items())],
        ensure_ascii=False,
    )
    return ReplacePlan(
        catalog_path=catalog_path,
        photos=photos,
        removed=sorted(n for n in current if n.lower() not in new),
        added=sorted(n for n in photos if n.lower() not in old),
        overwritten=sorted(n for n in photos if n.lower() in old),
        sizes={n: source[n]["size"] for n in photos},
        token=hashlib.sha256(state.encode()).hexdigest(),
    )


async def make_plan(worker, source_path: str, photos: List[str], config: ReplaceConfig,
                    worker_service, db: AsyncSession) -> ReplacePlan:
    name = posixpath.basename(source_path.rstrip("/"))
    catalog_path = await find_catalog(worker, name, config, worker_service, db)
    source = await list_tree(worker, source_path, worker_service, db)
    current = await list_tree(worker, catalog_path, worker_service, db)
    return build_plan(catalog_path, photos, source, current)


def backup_location(config: ReplaceConfig, catalog_path: str, now: datetime) -> str:
    return f"{parse_backup_path(config.backup_path)}/{posixpath.basename(catalog_path)}/{now:%Y%m%d-%H%M%S}"


# ---------------------------------------------------------------------------
# Execution (called by OperationService._execute_single_worker)
# ---------------------------------------------------------------------------

def _differences(actual: Dict[str, dict], expected: Dict[str, int]) -> List[str]:
    have = {name.lower(): item["size"] for name, item in actual.items()}
    want = {name.lower(): size for name, size in expected.items()}
    return sorted(n for n in set(have) | set(want) if have.get(n, -1) != want.get(n, -1))


async def _swap(service, worker, source: str, catalog: str, backup: str, db: AsyncSession) -> None:
    await service.worker_service.send_command(
        worker,
        WorkerRequest(command="swap_dir", source_path=source, dest_path=catalog, params={"backup_path": backup}),
        db,
    )


async def _remove_staging(service, worker, staging: str, db: AsyncSession) -> None:
    try:
        if await _exists(worker, staging, service.worker_service, db):
            await service.worker_service.delete_file(worker, staging, db, recursive=True)
    except WorkerCommunicationError as exc:
        logger.warning(f"REPLACE staging {staging} could not be removed: {exc}")


async def _settle_swap(service, worker, staging: str, catalog: str, backup: str, db: AsyncSession) -> bool:
    """
    How a ``swap_dir`` that reported a failure, or nothing, really ended.
    True: done. False: the old catalog is in place (put back here if needed).
    """
    ws = service.worker_service
    if not await _exists(worker, backup, ws, db):
        # An unreachable share also looks like "not found": see the catalog itself
        if not await _exists(worker, catalog, ws, db):
            raise ReplaceError("state_unknown", "Nie znaleziono ani folderu, ani jego kopii zapasowej.")
        return False  # the first rename never happened
    if not await _exists(worker, catalog, ws, db):
        await ws.move_file(worker, backup, catalog, db)
        return False
    return not await _exists(worker, staging, ws, db)


async def execute_replace(service, operation: Operation, worker, db: AsyncSession) -> WorkerCommandResponse:
    """Carry out a REPLACE created by the route. The catalog is old or new, never mixed."""
    ws = service.worker_service
    params = dict(operation.params_json or {})
    catalog, backup = operation.dest_path, params["backup_path"]
    staging = f"{params['backup_root']}/{STAGING_FOLDER}/op-{operation.id}"
    photos, sizes = params["only_files"], params["sizes"]
    ignore_masks = params.get("ignore_masks") or []

    # 1. The slow part, away from the published catalog
    try:
        copied = await ws.send_command(worker, WorkerRequest(
            command="copy", source_path=operation.source_path, dest_path=staging,
            params=service._only_files_params(params, ignore_masks),
        ), db)
        wrong = _differences(await list_tree(worker, staging, ws, db), sizes)
        if wrong:
            raise ReplaceError("copy_incomplete", f"Kopia nowych plików jest niepełna: {', '.join(wrong)}.")
    except Exception as exc:
        await _remove_staging(service, worker, staging, db)
        raise ReplaceError(
            "copy_failed", f"Nie udało się skopiować nowych plików, KATALOG pozostał bez zmian. {exc}") from exc

    # 2. Two renames on the worker
    try:
        await _swap(service, worker, staging, catalog, backup, db)
    except Exception as exc:
        # The worker undoes a failed swap itself, but its answer may be lost:
        # look at the folders. It runs commands one by one, so by the time it
        # lists them the swap has ended.
        try:
            swapped = await _settle_swap(service, worker, staging, catalog, backup, db)
        except Exception as check_exc:
            raise ReplaceError(
                "state_unknown",
                f"Podmiana nie powiodła się i nie można potwierdzić stanu folderu. Sprawdź ręcznie {catalog}; "
                f"poprzednia zawartość jest tam albo w {backup}. {exc}; {check_exc}") from exc
        if not swapped:
            await _remove_staging(service, worker, staging, db)
            raise ReplaceError(
                "swap_failed", f"Podmiana nie powiodła się, w KATALOGU jest poprzednia zawartość. {exc}") from exc

    # 3. Exactly the new photos, or the old catalog again
    try:
        wrong = _differences(await list_tree(worker, catalog, ws, db), sizes)
        problem = f"zawartość różni się od oczekiwanej: {', '.join(wrong)}" if wrong else None
    except WorkerCommunicationError as exc:
        problem = f"nie można odczytać folderu po podmianie: {exc}"
    if problem:
        try:
            await _swap(service, worker, backup, catalog, staging, db)
        except Exception as exc:
            raise ReplaceError(
                "restore_failed",
                f"Po podmianie {problem}. Przywrócenie nie powiodło się, poprzednia zawartość jest w {backup}. {exc}"
            ) from exc
        await _remove_staging(service, worker, staging, db)
        raise ReplaceError("verify_failed", f"Przywrócono poprzednią zawartość: {problem}.")

    # From here the catalog is published; nothing below may undo it
    params["backup_created"] = True
    operation.params_json = params
    await db.commit()

    # 4. Path A, as PUSH does it
    try:
        await service._clear_source(operation, worker, db, ignore_masks)
    except Exception as exc:
        logger.error(f"REPLACE {operation.id}: source {operation.source_path} not cleared: {exc}")
        operation.params_json = {**params, "warnings": [
            f"Folder w KATALOGU został podmieniony, ale nie udało się usunąć wysłanych plików z "
            f"{operation.source_path}. Usuń je ręcznie."]}
        await db.commit()

    logger.info(f"REPLACE {operation.id}: {catalog} now holds {len(photos)} photo(s), old contents in {backup}")
    return WorkerCommandResponse(
        status="success", message=f"Replaced {catalog}, backup in {backup}",
        file_count=len(photos), total_size_bytes=copied.total_size_bytes,
    )


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

async def _root_visible(worker_service, worker, params: dict, db: AsyncSession) -> bool:
    try:
        return await _exists(worker, params.get("backup_root") or DEFAULT_BACKUP_PATH, worker_service, db)
    except WorkerCommunicationError:
        return False


async def delete_expired_backups(db: AsyncSession, worker_service) -> int:
    """
    Delete backups older than the retention. Only folders a completed REPLACE
    recorded are touched, never anything else found in the backup folder.
    """
    from api.services.operation_service import OperationService
    from api.services.user_events import get_redis

    config = await get_replace_config(db)
    if config.retention_days <= 0:
        return 0
    lock = get_redis().lock("rfm:replace_backup_cleanup", timeout=3600, blocking=False)
    if not await lock.acquire():
        return 0  # another API process is at it
    deleted = 0
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=config.retention_days)
        operations = (await db.execute(
            select(Operation).where(Operation.type == OperationType.REPLACE, Operation.completed_at < cutoff)
            .order_by(Operation.id)
        )).scalars().all()
        for operation in operations:
            params = operation.params_json or {}
            backup = params.get("backup_path") or ""
            if not params.get("backup_created") or params.get("backup_deleted_at"):
                continue
            # B:/<root...>/<catalog>/<YYYYMMDD-HHMMSS>
            if not re.fullmatch(r"B:/[^/].*/[^/]+/\d{8}-\d{6}", backup) or "/../" in backup:
                logger.error(f"REPLACE {operation.id}: unexpected backup path {backup!r}, not deleting it")
                continue
            workers = await OperationService(worker_service.settings, worker_service)._get_operation_workers(operation, db)
            if not workers:
                continue
            try:
                await worker_service.delete_file(workers[0], backup, db, recursive=True)
            except WorkerCommunicationError as exc:
                # "Not found" counts as deleted only while the backup folder
                # itself answers: an unreachable share looks the same
                if "not found" not in str(exc).lower() or not await _root_visible(worker_service, workers[0], params, db):
                    logger.warning(f"REPLACE {operation.id}: backup {backup} not deleted: {exc}")
                    continue
            operation.params_json = {**params, "backup_deleted_at": datetime.now(timezone.utc).isoformat()}
            await db.commit()
            deleted += 1
            logger.info(f"REPLACE {operation.id}: backup {backup} deleted after {config.retention_days} days")
    finally:
        try:
            await lock.release()
        except LockError:
            pass
    return deleted
