"""
"Podmiana zawartości folderu": swap a published catalog for a Path A folder.

Who may do it: ``replace_allowed_roles`` (MANAGER and ADMIN by default), with
per-account exceptions in ``replace_account_overrides``. The steps and their
safety are in ``replace_service``.
"""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings, get_settings
from api.middleware.auth import require_user
from api.middleware.logging import AuditLogger, get_client_ip
from api.schemas import OperationResponse, ReplaceRequest
from api.services import replace_service
from api.services.content_validation_service import IGNORE_CONFIG_KEYS, ignore_masks_from_config
from api.services.image_rules.store import run_summary
from api.services.operation_service import OperationService, path_lock
from api.services.worker_service import WorkerCommunicationError, WorkerService, get_worker_by_id
from database import get_db
from models import Config, OperationType, User

router = APIRouter(prefix="/api/operations/replace", tags=["replace"])


async def require_replace(
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    if not replace_service.may_replace(current_user, await replace_service.get_replace_config(db)):
        raise HTTPException(status_code=403, detail={
            "code": "replace_not_allowed", "message": "Nie masz uprawnień do podmiany zawartości folderów."})
    return current_user


Replacer = Annotated[User, Depends(require_replace)]


def _refusal(exc: replace_service.ReplaceError, status_code: int = 409) -> HTTPException:
    return HTTPException(status_code=status_code, detail={
        "error": "replace_refused", "code": exc.code, "message": exc.message, **exc.extra})


@router.get("/access")
async def replace_access(
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Whether the WebUI shows the section to this user."""
    config = await replace_service.get_replace_config(db)
    return {
        "allowed": replace_service.may_replace(current_user, config),
        "retention_days": config.retention_days,
    }


async def _run(request_data: ReplaceRequest, user: User, db: AsyncSession, settings: Settings):
    """Gates and plan shared by the preview and the replace itself."""
    from api.app import run_send_gates, validate_path_a

    validate_path_a(request_data.source_path)
    gates = await run_send_gates(
        request_data.source_path, request_data.worker_id, "replace", request_data.accept_warnings, user, db, settings
    )
    worker = await get_worker_by_id(request_data.worker_id, db)
    config = await replace_service.get_replace_config(db)
    try:
        plan = await replace_service.make_plan(
            worker, request_data.source_path, gates[1].files, config, WorkerService(settings), db
        )
    except WorkerCommunicationError as exc:
        if "Unknown command" in str(exc):
            raise replace_service.ReplaceError(
                "worker_outdated", "Worker wymaga aktualizacji do nowszej wersji, aby podmieniać foldery.")
        raise replace_service.ReplaceError("worker_error", f"Worker nie odpowiedział poprawnie: {exc}")
    return gates, config, plan


def _plan_response(gates, config, plan) -> dict:
    _, content, image_run = gates
    return {
        **plan.to_dict(),
        "backup_path": replace_service.backup_location(config, plan.catalog_path, datetime.now(timezone.utc)),
        "retention_days": config.retention_days,
        "skipped_files": content.skipped_files,
        "skipped_subfolders": content.skipped_subfolders,
        "images": run_summary(image_run),
    }


@router.post("/preview")
async def preview_replace(
    request_data: ReplaceRequest,
    current_user: Replacer,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    """What a replace would remove, add and overwrite. Changes nothing."""
    try:
        return _plan_response(*await _run(request_data, current_user, db, settings))
    except replace_service.ReplaceError as exc:
        raise _refusal(exc)


@router.post("")
async def replace_folder(
    request_data: ReplaceRequest,
    request: Request,
    current_user: Replacer,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    """
    Replace the catalog named like the source folder.

    ``plan_token`` must come from a preview of the same state: what the user
    confirmed is what happens. ``dry_run`` stops after every check.
    """
    worker_service = WorkerService(settings)
    service = OperationService(settings, worker_service)
    source_path = request_data.source_path
    name = source_path.rstrip("/").rsplit("/", 1)[-1]

    # The catalog lock is the one UPDATE takes; always source first, then catalog
    async with path_lock(source_path), path_lock(f"B:/{name}"):
        try:
            gates, config, plan = await _run(request_data, current_user, db, settings)
        except replace_service.ReplaceError as exc:
            raise _refusal(exc)
        if not request_data.dry_run and request_data.plan_token is None:
            raise HTTPException(status_code=400, detail="plan_token is required (call /preview first)")
        if request_data.plan_token is not None and request_data.plan_token != plan.token:
            raise _refusal(replace_service.ReplaceError(
                "plan_changed", "Zawartość folderu zmieniła się od czasu podglądu. Sprawdź podgląd jeszcze raz."))
        if request_data.dry_run:
            return {"dry_run": True, "plan": _plan_response(gates, config, plan), "operation": None}

        from api.app import _resolve_update_push, sent_folder_params

        catalog, content, image_run = gates
        rows = await db.execute(select(Config.key, Config.value).where(
            Config.key.in_([*IGNORE_CONFIG_KEYS, "enable_push_archive"])))
        settings_rows = {row.key: row.value for row in rows}
        archive = (settings_rows.get("enable_push_archive") or "false").lower() == "true"
        backup_path = replace_service.backup_location(config, plan.catalog_path, datetime.now(timezone.utc))
        try:
            push_id = (await _resolve_update_push(plan.catalog_path, None, db)).id
        except HTTPException:
            push_id = None  # published before RFM, or by hand

        operation = await service.create_operation(
            user=current_user,
            operation_type=OperationType.REPLACE,
            source_path=source_path,
            dest_path=plan.catalog_path,
            worker_ids=[request_data.worker_id],
            db=db,
            params={
                **sent_folder_params(catalog, content, current_user),
                "push_operation_id": push_id,
                "only_files": content.files,
                "sizes": plan.sizes,
                "removed": plan.removed,
                "added": plan.added,
                "overwritten": plan.overwritten,
                "backup_root": replace_service.parse_backup_path(config.backup_path),
                "backup_path": backup_path,
                "ignore_masks": ignore_masks_from_config(settings_rows),
            },
        )
        operation.original_path = source_path
        operation.archive_path = f"C:/{name}" if archive else None
        if image_run is not None:
            image_run.operation_id = operation.id
        await db.commit()

        async def audit(result: str, error: str = None) -> None:
            await AuditLogger.log_operation(
                user_id=current_user.id,
                operation_id=operation.id,
                action="replace",
                details={
                    "result": result, "error": error,
                    "source_directory": source_path, "target_directory": plan.catalog_path,
                    "removed_files": plan.removed, "added_files": plan.added,
                    "overwritten_files": plan.overwritten, "backup_path": backup_path,
                },
                ip_address=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                username=current_user.username,
            )

        try:
            operation = await service.execute_operation(operation, db)
        except Exception as exc:
            cause = exc.__cause__
            message = cause.message if isinstance(cause, replace_service.ReplaceError) else str(exc)
            code = cause.code if isinstance(cause, replace_service.ReplaceError) else "failed"
            logger.error(f"REPLACE {operation.id} failed ({code}): {message}")
            operation.error_msg = message
            await db.commit()
            await audit("failed", message)
            raise HTTPException(status_code=500, detail={
                "error": "replace_failed", "code": code, "message": message, "operation_id": operation.id})
        await audit("completed")
        await db.refresh(operation)
        response = OperationResponse.model_validate(operation).model_copy(update={"user_name": current_user.username})
        return {"dry_run": False, "operation": response, "plan": _plan_response(gates, config, plan) | {
            "backup_path": backup_path}}
