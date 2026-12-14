"""
FastAPI application for Modular File Manager.

Complete REST API with authentication, file operations, worker management,
and admin functionality.
"""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Dict, List, Optional, Any

from fastapi import FastAPI, Depends, HTTPException, status, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import select, desc, or_, func
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import get_settings, Settings
from api.version import RFM_VERSION
from api.middleware.auth import get_current_user, require_admin, require_user
from api.middleware.logging import (
    RequestLoggingMiddleware,
    setup_logging,
    AuditLogger,
    get_client_ip,
)
from api.schemas import *
from api.services.worker_service import (
    WorkerCommunicationError,
    WorkerService,
    get_worker_by_id,
    get_active_workers,
    reactivate_offline_worker,
    unwrap_worker_data,
)
from api.services.operation_service import (
    OperationService,
    get_integration_status,
    get_update_ids_for_pushes,
)
from api.services.image_rules import store as image_rules_store
from database import init_database, close_database, get_db, health_check
from models import (
    User, Worker, Operation, Config, AuditLog, ImageValidationRun, WorkerStatus, OperationType, OperationStatus,
)

# Import routes
from api.routes.auth import router as auth_router
from api.routes.admin import router as admin_router
from api.routes.admin_system import router as admin_system_router
from api.routes.preferences import router as preferences_router
from api.routes.worker import router as worker_router
from api.routes.path import router as path_router
from api.routes.uploads import router as uploads_router
from api.routes.client_actions import router as client_actions_router
from api.routes.manager import router as manager_router
from api.routes.image_rules import router as image_rules_router
from api.routes.replace import router as replace_router


async def _sync_env_config_to_db(settings: Settings) -> None:
    """
    Sync environment-driven config into the DB config table on every startup.

    This ensures .env changes take effect after restart without touching
    the admin panel.  DB becomes the single source of truth at runtime.
    """
    from database import DatabaseManager
    from sqlalchemy import text

    env_configs = {
        "polka_auth_enabled": str(settings.polka_auth_enabled).lower(),
        "polka_auth_url": settings.polka_auth_url or "",
        "polka_auth_api_key": settings.polka_auth_api_key or "",
        "polka_auth_timeout": str(settings.polka_auth_timeout),
        # Syslog
        "enable_syslog": str(settings.enable_syslog).lower(),
        "syslog_host": settings.syslog_host or "",
        "syslog_port": str(settings.syslog_port),
        "syslog_protocol": settings.syslog_protocol or "UDP",
        "syslog_format": settings.syslog_format or "RFC5424",
        "syslog_hostname": settings.syslog_hostname or "",
        # ROSAPI
        "rosapi_enabled": str(settings.rosapi_enabled).lower(),
        "rosapi_base_url": settings.rosapi_base_url or "",
        # Authentication
        "rosapi_auth_base_url": settings.rosapi_auth_base_url or "",
        "rosapi_auth_login_endpoint": settings.rosapi_auth_login_endpoint or "/api/v1/auth/login",
        "rosapi_auth_refresh_endpoint": settings.rosapi_auth_refresh_endpoint or "/api/v1/auth/refresh",
        "rosapi_auth_email": settings.rosapi_auth_email or "",
        "rosapi_auth_password": settings.rosapi_auth_password or "",
        "rosapi_timeout": str(settings.rosapi_timeout),
        # PUSH
        "rosapi_push_enabled": str(settings.rosapi_push_enabled).lower(),
        "rosapi_push_base_url": settings.rosapi_push_base_url or "",
        "rosapi_push_endpoint": settings.rosapi_push_endpoint or "",
        "rosapi_push_method": settings.rosapi_push_method or "POST",
        "rosapi_push_payload": settings.rosapi_push_payload or "{}",
        # PULL
        "rosapi_pull_enabled": str(settings.rosapi_pull_enabled).lower(),
        "rosapi_pull_base_url": settings.rosapi_pull_base_url or "",
        "rosapi_pull_endpoint": settings.rosapi_pull_endpoint or "",
        "rosapi_pull_method": settings.rosapi_pull_method or "POST",
        "rosapi_pull_payload": settings.rosapi_pull_payload or "{}",
        # Verification
        "rosapi_verify_base_url": settings.rosapi_verify_base_url or "",
        "rosapi_verify_endpoint": settings.rosapi_verify_endpoint or "",
        # PUSH operation settings
        "enable_push_flatten": str(settings.enable_push_flatten).lower(),
        "enable_push_archive": str(settings.enable_push_archive).lower(),
        "push_ignore_file_masks": settings.push_ignore_file_masks or "Thumbs.db",
    }

    # Keys below are synced ONLY when their environment variable is actually
    # present. The block above overwrites the DB on every boot, which silently
    # reverts Admin Panel edits; for PIM, catalog validation and content
    # validation the panel must stay authoritative once an operator has set a
    # value, while .env can still seed or force one.
    import os as _os

    optional_env_configs = {
        # Session policy
        "session_lifetime_days": (("SESSION_LIFETIME_DAYS",), str(settings.session_lifetime_days)),
        "session_remember_me_days": (("SESSION_REMEMBER_ME_DAYS",), str(settings.session_remember_me_days)),
        "admin_reauth_minutes": (("ADMIN_REAUTH_MINUTES",), str(settings.admin_reauth_minutes)),
        # PIM signalling
        "pim_enabled": (("ENABLE_PIM", "PIM_ENABLED"), str(settings.pim_enabled).lower()),
        "pim_base_url": (("PIM_BASE_URL",), settings.pim_base_url or ""),
        "pim_endpoint": (("PIM_ENDPOINT",), settings.pim_endpoint or ""),
        "pim_method": (("PIM_METHOD",), settings.pim_method or "POST"),
        "pim_api_token": (("PIM_API_TOKEN",), settings.pim_api_token or ""),
        "pim_timeout": (("PIM_TIMEOUT",), str(settings.pim_timeout)),
        "pim_push_enabled": (("PIM_PUSH_ENABLED",), str(settings.pim_push_enabled).lower()),
        "pim_push_event_type": (("PIM_PUSH_EVENT_TYPE",), settings.pim_push_event_type or "created"),
        "pim_pull_enabled": (("PIM_PULL_ENABLED",), str(settings.pim_pull_enabled).lower()),
        "pim_pull_event_type": (("PIM_PULL_EVENT_TYPE",), settings.pim_pull_event_type or "deleted"),
        "pim_update_enabled": (("PIM_UPDATE_ENABLED",), str(settings.pim_update_enabled).lower()),
        "pim_update_event_type": (("PIM_UPDATE_EVENT_TYPE",), settings.pim_update_event_type or "updated"),
        "pim_payload_template": (("PIM_PAYLOAD_TEMPLATE",), settings.pim_payload_template or ""),
        "pim_retry_base_seconds": (("PIM_RETRY_BASE_SECONDS",), str(settings.pim_retry_base_seconds)),
        "pim_retry_max_delay_seconds": (
            ("PIM_RETRY_MAX_DELAY_SECONDS",),
            str(settings.pim_retry_max_delay_seconds),
        ),
        "pim_retry_max_hours": (("PIM_RETRY_MAX_HOURS",), str(settings.pim_retry_max_hours)),
        # Image host synchronization verification
        "remote_sync_check_enabled": (
            ("ENABLE_REMOTE_SYNC_CHECK", "REMOTE_SYNC_CHECK_ENABLED"),
            str(settings.remote_sync_check_enabled).lower(),
        ),
        "remote_sync_check_url_template": (
            ("REMOTE_SYNC_CHECK_URL_TEMPLATE",),
            settings.remote_sync_check_url_template,
        ),
        "remote_sync_check_wait_for_pim": (
            ("REMOTE_SYNC_CHECK_WAIT_FOR_PIM",),
            str(settings.remote_sync_check_wait_for_pim).lower(),
        ),
        "remote_sync_check_initial_delay_seconds": (
            ("REMOTE_SYNC_CHECK_INITIAL_DELAY_SECONDS",),
            str(settings.remote_sync_check_initial_delay_seconds),
        ),
        "remote_sync_check_interval_seconds": (
            ("REMOTE_SYNC_CHECK_INTERVAL_SECONDS",),
            str(settings.remote_sync_check_interval_seconds),
        ),
        "remote_sync_check_timeout_minutes": (
            ("REMOTE_SYNC_CHECK_TIMEOUT_MINUTES",),
            str(settings.remote_sync_check_timeout_minutes),
        ),
        "remote_sync_check_request_timeout": (
            ("REMOTE_SYNC_CHECK_REQUEST_TIMEOUT",),
            str(settings.remote_sync_check_request_timeout),
        ),
        "remote_sync_check_cache_bust": (
            ("REMOTE_SYNC_CHECK_CACHE_BUST",),
            str(settings.remote_sync_check_cache_bust).lower(),
        ),
        # PolkaSQL catalog name validation
        "catalog_validation_enabled": (
            ("ENABLE_CATALOG_VALIDATION", "CATALOG_VALIDATION_ENABLED"),
            str(settings.catalog_validation_enabled).lower(),
        ),
        "catalog_validation_url": (("CATALOG_VALIDATION_URL",), settings.catalog_validation_url or ""),
        "catalog_validation_api_key": (("CATALOG_VALIDATION_API_KEY",), settings.catalog_validation_api_key or ""),
        "catalog_validation_timeout": (("CATALOG_VALIDATION_TIMEOUT",), str(settings.catalog_validation_timeout)),
        "catalog_validation_max_suggestions": (
            ("CATALOG_VALIDATION_MAX_SUGGESTIONS",),
            str(settings.catalog_validation_max_suggestions),
        ),
        "catalog_validation_fail_open": (
            ("CATALOG_VALIDATION_FAIL_OPEN",),
            str(settings.catalog_validation_fail_open).lower(),
        ),
        # PUSH/UPDATE content validation
        "push_validation_enabled": (("PUSH_VALIDATION_ENABLED",), str(settings.push_validation_enabled).lower()),
        "push_validation_min_files": (("PUSH_VALIDATION_MIN_FILES",), str(settings.push_validation_min_files)),
        "push_validation_allowed_extensions": (
            ("PUSH_VALIDATION_ALLOWED_EXTENSIONS",),
            settings.push_validation_allowed_extensions or "",
        ),
        "push_validation_verify_content": (
            ("PUSH_VALIDATION_VERIFY_CONTENT",),
            str(settings.push_validation_verify_content).lower(),
        ),
        "push_ignore_system_files": (
            ("ENABLE_PUSH_IGNORE_SYSTEM_FILES", "PUSH_IGNORE_SYSTEM_FILES"),
            str(settings.push_ignore_system_files).lower(),
        ),
        "push_validation_file_names": (
            ("ENABLE_PUSH_VALIDATION_FILE_NAMES", "PUSH_VALIDATION_FILE_NAMES"),
            str(settings.push_validation_file_names).lower(),
        ),
        "push_validation_name_suffixes": (
            ("PUSH_VALIDATION_NAME_SUFFIXES",),
            settings.push_validation_name_suffixes or "",
        ),
        "push_validation_reject_double_dots": (
            ("ENABLE_PUSH_VALIDATION_REJECT_DOUBLE_DOTS", "PUSH_VALIDATION_REJECT_DOUBLE_DOTS"),
            str(settings.push_validation_reject_double_dots).lower(),
        ),
        # UPDATE behaviour
        "enable_update_archive_mirror": (
            ("ENABLE_UPDATE_ARCHIVE_MIRROR",),
            str(settings.enable_update_archive_mirror).lower(),
        ),
        "update_upload_max_mb": (("UPDATE_UPLOAD_MAX_MB",), str(settings.update_upload_max_mb)),
        "update_upload_ttl_hours": (("UPDATE_UPLOAD_TTL_HOURS",), str(settings.update_upload_ttl_hours)),
    }

    for _key, (_env_names, _value) in optional_env_configs.items():
        if any(name in _os.environ for name in _env_names):
            env_configs[_key] = _value

    try:
        async with DatabaseManager.session() as session:
            for key, value in env_configs.items():
                await session.execute(
                    text("UPDATE config SET value = :value WHERE key = :key"),
                    {"key": key, "value": value},
                )
        logger.info(
            "Synced env config to DB: polka_auth_enabled={}, rosapi_enabled={}",
            env_configs["polka_auth_enabled"],
            env_configs["rosapi_enabled"],
        )
    except Exception as exc:
        logger.warning(f"Failed to sync env config to DB: {exc}")


async def _reconfigure_logging_from_db() -> None:
    """
    Reconfigure the structured logging module from DB config.

    At startup, setup_structured_logging() runs before the DB is available,
    so it only reads env vars.  If syslog was enabled via the admin UI
    (stored in DB), this function picks up those settings and adds the
    SyslogHandler to the global MultiHandler.
    """
    from database import DatabaseManager
    from sqlalchemy import select
    import logging_module.logger as lm_logger
    from logging_module.handlers import SyslogHandler, MultiHandler

    # Create MultiHandler if it doesn't exist (e.g. setup_structured_logging
    # was skipped or failed).  Without this, syslog can never be added.
    if lm_logger._global_handler is None:
        lm_logger._global_handler = MultiHandler()
        logger.info("Created MultiHandler for logging reconfiguration (was None)")

    handler = lm_logger._global_handler

    async with DatabaseManager.session() as session:
        config_keys = [
            'enable_syslog', 'syslog_host', 'syslog_port', 'syslog_protocol',
            'syslog_format', 'syslog_hostname',
        ]
        config_values = {}
        for key in config_keys:
            stmt = select(Config).where(Config.key == key)
            result = await session.execute(stmt)
            cfg = result.scalar_one_or_none()
            if cfg:
                config_values[key] = cfg.value

    is_enabled = config_values.get('enable_syslog', 'false').lower() == 'true'
    host = config_values.get('syslog_host')
    port = int(config_values.get('syslog_port', '514'))
    protocol = config_values.get('syslog_protocol', 'UDP')
    syslog_format = config_values.get('syslog_format', 'RFC5424')
    syslog_hostname = config_values.get('syslog_hostname') or None

    # Check if syslog handler already exists (from env vars)
    has_syslog = any(isinstance(h, SyslogHandler) for h in handler.handlers)

    if is_enabled and host and not has_syslog:
        syslog_handler = SyslogHandler(
            host=host, port=port, protocol=protocol,
            syslog_format=syslog_format, hostname=syslog_hostname,
        )
        handler.add_handler(syslog_handler)
        logger.info(f"Syslog handler configured from DB: {host}:{port}/{protocol} format={syslog_format}")
    elif not is_enabled and has_syslog:
        # DB says disabled but env started it — remove
        handler.handlers = [
            h for h in handler.handlers
            if not isinstance(h, SyslogHandler)
        ]
        logger.info("Syslog handler removed (disabled in DB config)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    # Startup
    settings = get_settings()

    # Setup logging
    setup_logging(settings.log_level, settings.enable_json_logs)

    # Initialize structured logging module (for syslog, file rotation, etc.)
    try:
        from logging_module import setup_logging as setup_structured_logging
        await setup_structured_logging()
        logger.info("Structured logging module initialized")
    except Exception as exc:
        logger.warning(f"Failed to initialize structured logging module: {exc}")

    # Initialize database
    await init_database(
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        echo=settings.db_echo,
    )

    # Sync env-driven config into DB so .env changes take effect on restart
    await _sync_env_config_to_db(settings)

    # Reconfigure structured logging from DB config (syslog may have been
    # enabled via admin UI and stored in DB, but setup_structured_logging()
    # above only reads env vars since DB wasn't initialized yet)
    try:
        await _reconfigure_logging_from_db()
    except Exception as exc:
        logger.warning(f"Failed to reconfigure logging from DB: {exc}")

    # Initialize Elasticsearch
    from api.services.elasticsearch_service import get_elasticsearch_service
    es_service = await get_elasticsearch_service()

    # Start WebSocket manager
    from api.websocket_manager import ws_manager
    await ws_manager.start()

    # Relay per-user events (client action hand-off) from any API process
    from api.services.user_events import forward_user_events
    user_events_task = asyncio.create_task(forward_user_events())

    # Start background tasks (command cleanup, worker health checks)
    from api.background_tasks import start_background_tasks
    await start_background_tasks(settings)

    yield

    # Shutdown
    # Stop background tasks
    from api.background_tasks import stop_background_tasks
    await stop_background_tasks()

    user_events_task.cancel()

    # Stop WebSocket manager
    from api.websocket_manager import ws_manager
    await ws_manager.stop()

    # Close Elasticsearch
    from api.services.elasticsearch_service import close_elasticsearch_service
    await close_elasticsearch_service()

    # Close structured logging module
    try:
        from logging_module import close_logging
        close_logging()
        logger.info("Structured logging module closed")
    except Exception:
        pass

    await close_database()


# Create FastAPI app
app = FastAPI(
    title="Modular File Manager API",
    description="Enterprise file operations management API",
    version=RFM_VERSION,
    lifespan=lifespan,
)

# Add middleware
settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Report downloads: the file name and the report's row count / warning
    expose_headers=["Content-Disposition", "X-Report-Rows", "X-Report-Warning"],
)
app.add_middleware(RequestLoggingMiddleware)

# Include routers
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(admin_system_router)
app.include_router(preferences_router)
app.include_router(worker_router)
app.include_router(path_router)
app.include_router(uploads_router)
app.include_router(client_actions_router)
app.include_router(manager_router)
app.include_router(image_rules_router)
app.include_router(replace_router)


# =============================================================================
# Health Check
# =============================================================================

@app.get("/health", response_model=HealthCheckResponse)
async def health_check_endpoint():
    """Health check endpoint."""
    db_healthy = await health_check()

    try:
        import redis.asyncio as aioredis
        settings = get_settings()
        r = aioredis.from_url(settings.redis_url, socket_connect_timeout=3)
        redis_healthy = bool(await r.ping())
        await r.aclose()
    except Exception:
        redis_healthy = False

    all_healthy = db_healthy and redis_healthy
    return HealthCheckResponse(
        status="healthy" if all_healthy else "degraded",
        version=RFM_VERSION,
        database=db_healthy,
        redis=redis_healthy,
    )


# =============================================================================
# File Operations
# =============================================================================

def published_path(source_path: str) -> str:
    """Where a PUSH of this Path A folder is published."""
    return "B:/" + source_path.rstrip("/").rsplit("/", 1)[-1]


def validate_path_a(path: str) -> None:
    """
    Validate that path is a valid Path A path.

    Path A paths must:
    - Start with 'A:' or 'a:'
    - Not contain other drive letters (B:, C:, etc.)
    - Be treated as relative paths from Path A root

    Raises HTTPException if validation fails.
    """
    if not path:
        raise HTTPException(status_code=400, detail="Path cannot be empty")

    # Normalize path to uppercase for comparison
    path_upper = path.upper()

    # Path must start with A:
    if not path_upper.startswith('A:'):
        raise HTTPException(
            status_code=400,
            detail="Path A operations must use paths starting with 'A:'. Other drive letters (B:, C:) are not allowed."
        )

    # Check for other drive letters in the path (B:, C:, D:, etc.)
    # This prevents paths like "A:/some/B:/path"
    path_after_a = path[2:]  # Remove "A:" prefix
    for letter in 'BCDEFGHIJKLMNOPQRSTUVWXYZ':
        if f'{letter}:' in path_after_a.upper():
            raise HTTPException(
                status_code=400,
                detail=f"Invalid path: Drive letter '{letter}:' not allowed in Path A. Use relative paths only."
            )


def validate_path_b(path: str) -> None:
    """
    Validate that path is a valid Path B path.

    UPDATE operates on catalogs that already live in PATH_B, so it uses the
    same shape of guard as validate_path_a but anchored on 'B:'.

    Raises HTTPException if validation fails.
    """
    if not path:
        raise HTTPException(status_code=400, detail="Path cannot be empty")

    path_upper = path.upper()

    if not path_upper.startswith('B:'):
        raise HTTPException(
            status_code=400,
            detail=(
                "UPDATE operations must use paths starting with 'B:'. "
                "Other drive letters (A:, C:) are not allowed."
            ),
        )

    path_after_b = path[2:]
    for letter in 'ACDEFGHIJKLMNOPQRSTUVWXYZ':
        if f'{letter}:' in path_after_b.upper():
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid path: Drive letter '{letter}:' not allowed in Path B. "
                    "Use relative paths only."
                ),
            )


async def run_catalog_preflight(
    path: str,
    worker_id: int,
    db: AsyncSession,
    settings: Settings,
    update_actions: Optional[list] = None,
) -> tuple:
    """
    Run both gates that guard PUSH and UPDATE.

    1. The catalog name must match a real product in PolkaSQL.
    2. The directory must hold at least the configured number of genuine
       image files and, while ``push_validation_file_names`` is on, only files
       named ``<number>[<suffix>].<extension>`` (the forms PIM accepts, where
       the suffixes come from ``push_validation_name_suffixes``).

    Returns ``(catalog_result, content_result)``. Both gates are evaluated even
    when the first fails, so the user sees every problem at once instead of
    fixing them one round-trip at a time.

    ``update_actions``, when given, makes the content gate judge the state the
    catalog will be in *after* those actions apply rather than its current
    state — so an UPDATE can never leave a catalog below the minimum, and an
    UPDATE that repairs an already-short catalog is not blocked by it.
    """
    import os as _os
    from api.services.catalog_validation_service import validate_catalog_name
    from api.services.content_validation_service import (
        validate_directory_content,
        count_image_files,
        invalid_files_after_actions,
        judge_file_names,
        predict_files_after_actions,
    )

    catalog_name = _os.path.basename(path.rstrip('/\\'))

    catalog_result = await validate_catalog_name(catalog_name, db)

    worker_service = WorkerService(settings)
    worker = await get_worker_by_id(worker_id, db)
    if not worker:
        raise HTTPException(status_code=404, detail=f"Worker {worker_id} not found")

    content_result = await validate_directory_content(
        worker, path, worker_service, db, sending=update_actions is None
    )

    # For UPDATE, judge the state the catalog will be in after the actions:
    # the minimum is counted on the post-action file list, and content
    # mismatches follow their files (a deleted or replaced file no longer
    # counts; a rename to the right extension fixes one), and so do names (a
    # rename to "3.png" fixes one, an added "front.jpg" breaks the catalog).
    # Worker/listing failures keep their own reason.
    if (
        update_actions is not None
        and not content_result.skipped
        and content_result.reason in (
            None,
            "contentValidation.tooFewImages",
            "contentValidation.typeMismatch",
            "contentValidation.doubleDotNames",
            "contentValidation.invalidFileNames",
        )
    ):
        _check_update_targets(update_actions, content_result.files)
        content_result.files = predict_files_after_actions(
            content_result.files, update_actions
        )
        content_result.invalid_files = invalid_files_after_actions(
            content_result.invalid_files, update_actions
        )
        mismatched = [f.get("name") for f in content_result.invalid_files]
        content_result.image_count = count_image_files(
            content_result.files, content_result.allowed_extensions, excluded=mismatched
        )
        content_result.total_files = len(content_result.files)
        name_reason = judge_file_names(content_result)
        if content_result.image_count < content_result.min_required:
            content_result.valid = False
            content_result.reason = "contentValidation.tooFewImagesAfterUpdate"
        elif content_result.invalid_files:
            content_result.valid = False
            content_result.reason = "contentValidation.typeMismatch"
        elif name_reason:
            content_result.valid = False
            content_result.reason = name_reason
        else:
            content_result.valid = True
            content_result.reason = None

    return catalog_result, content_result


async def run_send_gates(
    path: str,
    worker_id: int,
    scope: str,
    accept_warnings: List[int],
    user: User,
    db: AsyncSession,
    settings: Settings,
) -> tuple:
    """
    Every gate before a Path A folder reaches KATALOG: product name, content,
    and the image rules (``scope`` push or replace).

    Returns ``(catalog_result, content_result, image_run)``; raises 422
    ``validation_failed`` when a gate blocks, or when the image rules warn
    and the user has not confirmed exactly those warnings.
    """
    catalog_result, content_result = await run_catalog_preflight(path, worker_id, db, settings)
    image_run = None
    refused = not (catalog_result.valid and content_result.valid)
    if not refused:
        worker = await get_worker_by_id(worker_id, db)
        image_run = await image_rules_store.validate_photos(
            worker, path, content_result.files, scope, user, WorkerService(settings), db
        )
        if image_run is not None and image_run.status == "warn":
            image_run.warnings_accepted = await image_rules_store.warnings_accepted(image_run, accept_warnings, db)
            await db.commit()
        refused = image_run is not None and (
            image_run.status == "block" or (image_run.status == "warn" and not image_run.warnings_accepted)
        )
    if refused:
        logger.warning(
            f"{scope.upper()} refused for {path!r} (user={user.username}): "
            f"catalog_valid={catalog_result.valid} content_valid={content_result.valid} "
            f"images={image_run.status if image_run else '-'} "
            f"reason={catalog_result.reason or content_result.reason}"
        )
        raise HTTPException(
            status_code=422, detail=preflight_failure_detail(catalog_result, content_result, image_run)
        )
    return catalog_result, content_result, image_run


def sent_folder_params(catalog_result, content_result, user: User) -> dict:
    """What an operation keeps about the folder it sends (PIM, history, Step 2 of PUSH)."""
    params = {
        "files": content_result.files,
        "catalog_name": catalog_result.matched_name or catalog_result.catalog_name,
        "tg_id": catalog_result.tg_id,
        "username": user.username,
    }
    if content_result.only_photos:
        params.update(
            only_files=content_result.files,
            skipped_files=content_result.skipped_files,
            skipped_subfolders=content_result.skipped_subfolders,
        )
    return params


def preflight_failure_detail(catalog_result, content_result, image_run=None) -> dict:
    """
    Build the machine-readable body returned when a preflight gate rejects.

    The frontend renders ``reason`` through i18n and offers ``suggestions``
    as replacements, so no user-facing English is produced here.
    """
    return {
        "error": "validation_failed",
        "catalog": catalog_result.to_dict(),
        "content": content_result.to_dict(),
        # Image rules, with their Polish messages; null when they did not run
        "images": image_rules_store.run_summary(image_run) if image_run is not None else None,
    }


async def published_catalog_path(
    source_path: str, worker_id: int, db: AsyncSession, settings: Settings
) -> Optional[str]:
    """``B:/<name>`` when the catalog of a Path A directory is already published, else None."""
    import os as _os

    worker = await get_worker_by_id(worker_id, db)
    if not worker:
        raise HTTPException(status_code=404, detail=f"Worker {worker_id} not found")

    catalog_path = f"B:/{_os.path.basename(source_path.rstrip('/'))}"
    try:
        response = await WorkerService(settings).list_directory(worker, catalog_path, db, 0, 1)
    except WorkerCommunicationError as exc:
        # The worker reports a missing directory as a failed command
        # ("Directory not found: ..."): the usual case, a new catalog. Any
        # other failure (offline, timeout) still fails the push.
        if "not found" in str(exc).lower():
            return None
        raise
    return catalog_path if response.status == "success" else None


@app.get("/api/files/list", response_model=DirectoryListResponse)
async def list_directory(
    worker_id: int,
    path: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    offset: int = 0,
    limit: int = 1000,
):
    """List directory contents on worker."""
    # Path A for the explorer; Path B for the UPDATE modal, which lists an
    # already-pushed catalog before offering rename/delete actions.
    if path.upper().startswith('B:'):
        validate_path_b(path)
    else:
        validate_path_a(path)

    worker = await get_worker_by_id(worker_id, db)
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")

    worker_service = WorkerService(settings)

    try:
        response = await worker_service.list_directory(
            worker, path, db, offset, limit
        )

        # Parse response into FileInfo objects. The worker's payload is nested
        # inside error_details by the worker route; unwrap_worker_data handles
        # that (and the flat shape) in one place.
        items = []
        data = unwrap_worker_data(response)

        if data and "items" in data:
            # Transform worker response format to FileInfo format
            for item in data["items"]:
                # Convert 'size' to 'size_bytes' for backward compatibility
                if "size" in item and "size_bytes" not in item:
                    item["size_bytes"] = item.pop("size")
                # Convert 'modified' to 'modified_at' for backward compatibility
                if "modified" in item and "modified_at" not in item:
                    item["modified_at"] = item.pop("modified")
                items.append(FileInfo(**item))
        else:
            logger.warning(f"No items in response. error_details={response.error_details}")

        total_count = data.get("total") if data else len(items)

        # Index files in Elasticsearch in background (non-blocking)
        try:
            from api.services.elasticsearch_service import get_elasticsearch_service
            import os

            es_service = await get_elasticsearch_service()
            if es_service.is_enabled and items:
                # Prepare file documents for indexing
                file_docs = []
                for item in items:
                    file_docs.append({
                        "path": item.path,
                        "name": item.name,
                        "parent_path": path,
                        "is_directory": item.is_directory,
                        "size": item.size_bytes,
                        "modified_at": item.modified_at.isoformat() if item.modified_at else None,
                        "worker_id": worker_id,
                    })

                # Index in background (don't await)
                asyncio.create_task(es_service.bulk_index_files(file_docs))
        except Exception as e:
            # Log error but don't fail the request
            logger.warning(f"Failed to index files in Elasticsearch: {e}")

        return DirectoryListResponse(
            path=path,
            items=items,
            total_count=total_count,
            offset=offset,
            limit=limit,
            has_more=(offset + len(items)) < total_count,
        )
    except Exception as exc:
        logger.error(f"List directory failed: {exc}", exc_info=True)
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/api/files/search", response_model=FileSearchResponse)
async def search_files(
    worker_id: int,
    path: str,
    query: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    recursive: bool = True,
    offset: int = 0,
    limit: int = 100,
):
    """Search for files on worker using Elasticsearch or worker service."""
    # Validate Path A
    validate_path_a(path)

    worker = await get_worker_by_id(worker_id, db)
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")

    try:
        # Try Elasticsearch first
        from api.services.elasticsearch_service import get_elasticsearch_service

        es_service = await get_elasticsearch_service()
        if es_service.is_enabled:
            # Use Elasticsearch for search
            result = await es_service.search_files(
                query=query,
                worker_id=worker_id,
                parent_path=path,
                is_directory=None,
                offset=offset,
                limit=limit,
            )

            # Convert ES results to FileInfo objects
            results = []
            for hit in result["hits"]:
                from datetime import datetime
                results.append(FileInfo(
                    name=hit.get("name", ""),
                    path=hit.get("path", ""),
                    is_directory=hit.get("is_directory", False),
                    size=hit.get("size", 0),
                    modified_at=datetime.fromisoformat(hit["modified_at"]) if hit.get("modified_at") else None,
                ))

            return FileSearchResponse(
                query=query,
                results=results,
                total_count=result["total"],
                offset=offset,
                limit=limit,
            )
        else:
            # Fall back to worker service search
            worker_service = WorkerService(settings)
            response = await worker_service.search_files(
                worker, path, query, db, recursive
            )

            results = []
            # Worker payload is nested inside error_details by the worker route
            data = unwrap_worker_data(response)

            if data:
                # Handle both 'files', 'results', and 'items' keys
                files_data = data.get("files") or data.get("results") or data.get("items") or []
                # Transform worker response format to FileInfo format
                for item in files_data:
                    # Convert 'size' to 'size_bytes' for backward compatibility
                    if "size" in item and "size_bytes" not in item:
                        item["size_bytes"] = item.pop("size")
                    # Convert 'modified' to 'modified_at' for backward compatibility
                    if "modified" in item and "modified_at" not in item:
                        item["modified_at"] = item.pop("modified")
                    # Add is_directory field if missing (defaults to False for files)
                    if "is_directory" not in item:
                        item["is_directory"] = False
                    results.append(FileInfo(**item))
            else:
                logger.warning(f"Search returned no data for query: {query} in path: {path}")

            return FileSearchResponse(
                query=query,
                results=results,
                total_count=len(results),
                offset=offset,
                limit=limit,
            )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/api/files/copy", response_model=OperationResponse)
async def copy_file(
    request_data: FileCopyRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Copy file operation."""
    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    # Create operation
    operation = await operation_service.create_operation(
        user=current_user,
        operation_type=OperationType.COPY,
        source_path=request_data.source_path,
        dest_path=request_data.dest_path,
        worker_ids=request_data.worker_ids,
        db=db,
        params={"overwrite": request_data.overwrite},
    )

    # Log operation
    await AuditLogger.log_operation(
        user_id=current_user.id,
        operation_id=operation.id,
        action="file_copy",
        details={
            "source": request_data.source_path,
            "dest": request_data.dest_path,
            "workers": request_data.worker_ids,
        },
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    # Execute operation asynchronously
    # In production, this would be handled by a background task queue
    try:
        operation = await operation_service.execute_operation(operation, db)
        # Refresh operation to ensure all attributes are loaded after commit
        await db.refresh(operation)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    # Use model_copy to update immutable Pydantic model
    op_response = OperationResponse.model_validate(operation)
    return op_response.model_copy(update={"user_name": current_user.username})


@app.post("/api/files/move", response_model=OperationResponse)
async def move_file(
    request_data: FileMoveRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Move file operation."""
    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    operation = await operation_service.create_operation(
        user=current_user,
        operation_type=OperationType.MOVE,
        source_path=request_data.source_path,
        dest_path=request_data.dest_path,
        worker_ids=request_data.worker_ids,
        db=db,
        params={"overwrite": request_data.overwrite},
    )

    await AuditLogger.log_operation(
        user_id=current_user.id,
        operation_id=operation.id,
        action="file_move",
        details={
            "source": request_data.source_path,
            "dest": request_data.dest_path,
            "workers": request_data.worker_ids,
        },
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    try:
        operation = await operation_service.execute_operation(operation, db)
        # Refresh operation to ensure all attributes are loaded after commit
        await db.refresh(operation)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    # Use model_copy to update immutable Pydantic model
    op_response = OperationResponse.model_validate(operation)
    return op_response.model_copy(update={"user_name": current_user.username})


@app.post("/api/files/delete", response_model=OperationResponse)
async def delete_file(
    request_data: FileDeleteRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Delete file operation."""
    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    operation = await operation_service.create_operation(
        user=current_user,
        operation_type=OperationType.DELETE,
        source_path=request_data.path,
        dest_path=None,
        worker_ids=[request_data.worker_id],
        db=db,
        params={"recursive": request_data.recursive},
    )

    await AuditLogger.log_operation(
        user_id=current_user.id,
        operation_id=operation.id,
        action="file_delete",
        details={
            "path": request_data.path,
            "recursive": request_data.recursive,
        },
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    try:
        operation = await operation_service.execute_operation(operation, db)
        # Refresh operation to ensure all attributes are loaded after commit
        await db.refresh(operation)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    # Use model_copy to update immutable Pydantic model
    op_response = OperationResponse.model_validate(operation)
    return op_response.model_copy(update={"user_name": current_user.username})


@app.post("/api/files/mkdir", response_model=OperationResponse)
async def create_directory(
    request_data: FileMkdirRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """Create directory operation."""
    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    operation = await operation_service.create_operation(
        user=current_user,
        operation_type=OperationType.MKDIR,
        source_path=request_data.path,
        dest_path=None,
        worker_ids=[request_data.worker_id],
        db=db,
        params={"parents": request_data.parents},
    )

    await AuditLogger.log_operation(
        user_id=current_user.id,
        operation_id=operation.id,
        action="directory_create",
        details={
            "path": request_data.path,
            "parents": request_data.parents,
        },
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    try:
        operation = await operation_service.execute_operation(operation, db)
        # Refresh operation to ensure all attributes are loaded after commit
        await db.refresh(operation)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    # Use model_copy to update immutable Pydantic model
    op_response = OperationResponse.model_validate(operation)
    return op_response.model_copy(update={"user_name": current_user.username})


@app.post("/api/operations/push", response_model=OperationResponse)
async def push_operation(
    request_data: FilePushRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """
    PUSH operation: Copy directory to PATH_B and archive to PATH_C.

    VF Redesign: This replaces the dual-pane copy operation.
    """
    # Validate Path A
    validate_path_a(request_data.source_path)

    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    # Acquire path lock BEFORE creating the operation to prevent race conditions
    # where two users try to push the same directory concurrently
    # The catalog is locked too: a folder replace may be swapping it right now.
    # Always the Path A folder first, then the catalog, so no two wait for each other.
    catalog_lock = operation_service._get_path_lock(published_path(request_data.source_path))
    async with operation_service._get_path_lock(request_data.source_path), catalog_lock:
        try:
            # A second PUSH of a published catalog would merge into it
            # unannounced; RFM Tray asks for a refusal so the user updates it.
            if request_data.refuse_existing:
                catalog_path = await published_catalog_path(
                    request_data.source_path, request_data.worker_id, db, settings
                )
                if catalog_path:
                    raise HTTPException(
                        status_code=409,
                        detail={"error": "catalog_exists", "catalog_path": catalog_path},
                    )

            # Product name, content and image rules. Hard block.
            catalog_result, content_result, image_run = await run_send_gates(
                request_data.source_path, request_data.worker_id, "push",
                request_data.accept_warnings, current_user, db, settings,
            )

            # Create and execute PUSH operation
            operation = await operation_service.create_push_operation(
                user=current_user,
                source_dir=request_data.source_path,
                worker_id=request_data.worker_id,
                db=db,
            )

            # Carry the validated listing onto the operation so PIM signalling
            # needs no second worker round-trip.
            operation.params_json = {
                **(operation.params_json or {}),
                **sent_folder_params(catalog_result, content_result, current_user),
            }
            if image_run is not None:
                image_run.operation_id = operation.id
            await db.commit()

            # Log operation
            await AuditLogger.log_operation(
                user_id=current_user.id,
                operation_id=operation.id,
                action="push",
                details={
                    "source_directory": request_data.source_path,
                    "target_directory": operation.dest_path,
                    "archive_directory": operation.archive_path,
                },
                ip_address=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                username=current_user.username,
            )

            # Execute operation
            operation = await operation_service.execute_operation(operation, db)

            # Refresh operation to ensure all attributes are loaded after commit
            await db.refresh(operation)

            # Broadcast to WebSocket clients (don't fail request if broadcast fails)
            try:
                from api.websocket_manager import ws_manager
                await ws_manager.broadcast(
                    {
                        "type": "operation_update",
                        "operation_id": operation.id,
                        "status": operation.status.value,
                        "user": current_user.username,
                    },
                    topic="operations"
                )
            except Exception as ws_exc:
                logger.warning(f"Failed to broadcast operation update: {ws_exc}")

            # Use model_copy to update immutable Pydantic model
            op_response = OperationResponse.model_validate(operation)
            return op_response.model_copy(update={"user_name": current_user.username})

        except HTTPException:
            # Preflight rejections carry their own status and body
            raise
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/operations/push/batch", response_model=FilePushBatchResponse)
async def push_operation_batch(
    request_data: FilePushBatchRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """
    Batch PUSH operation: Copy directories to PATH_B and archive to PATH_C.

    Executes individual PUSH operations sequentially for safety and rollback parity.
    """
    if not request_data.source_paths:
        raise HTTPException(status_code=400, detail="source_paths cannot be empty")

    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    # Deduplicate while preserving order
    seen = set()
    source_paths = []
    for path in request_data.source_paths:
        if not path:
            continue
        if path in seen:
            continue
        seen.add(path)
        source_paths.append(path)

    if not source_paths:
        raise HTTPException(status_code=400, detail="source_paths cannot be empty")

    results: list[FilePushBatchResult] = []

    for source_path in source_paths:
        try:
            validate_path_a(source_path)
        except HTTPException as exc:
            results.append(
                FilePushBatchResult(
                    source_path=source_path,
                    success=False,
                    error=str(exc.detail),
                )
            )
            continue

        # Acquire path lock per directory to prevent concurrent pushes
        catalog_lock = operation_service._get_path_lock(published_path(source_path))
        async with operation_service._get_path_lock(source_path), catalog_lock:
            try:
                # Same gates as the single-directory push. This is the
                # endpoint the WebUI actually calls, so it must enforce them.
                try:
                    catalog_result, content_result, image_run = await run_send_gates(
                        source_path, request_data.worker_id, "push",
                        request_data.accept_warnings, current_user, db, settings,
                    )
                except HTTPException as exc:
                    if exc.status_code != 422:
                        raise
                    results.append(
                        FilePushBatchResult(
                            source_path=source_path,
                            success=False,
                            error="validation_failed",
                            validation=exc.detail,
                        )
                    )
                    continue

                operation = await operation_service.create_push_operation(
                    user=current_user,
                    source_dir=source_path,
                    worker_id=request_data.worker_id,
                    db=db,
                )

                operation.params_json = {
                    **(operation.params_json or {}),
                    **sent_folder_params(catalog_result, content_result, current_user),
                }
                if image_run is not None:
                    image_run.operation_id = operation.id
                await db.commit()

                await AuditLogger.log_operation(
                    user_id=current_user.id,
                    operation_id=operation.id,
                    action="push",
                    details={
                        "source_directory": source_path,
                        "target_directory": operation.dest_path,
                        "archive_directory": operation.archive_path,
                    },
                    ip_address=get_client_ip(request),
                    user_agent=request.headers.get("user-agent"),
                    username=current_user.username,
                )

                operation = await operation_service.execute_operation(operation, db)
                await db.refresh(operation)

                try:
                    from api.websocket_manager import ws_manager
                    await ws_manager.broadcast(
                        {
                            "type": "operation_update",
                            "operation_id": operation.id,
                            "status": operation.status.value,
                            "user": current_user.username,
                        },
                        topic="operations"
                    )
                except Exception as ws_exc:
                    logger.warning(f"Failed to broadcast operation update: {ws_exc}")

                results.append(
                    FilePushBatchResult(
                        source_path=source_path,
                        success=True,
                        operation_id=operation.id,
                    )
                )
            except Exception as exc:
                results.append(
                    FilePushBatchResult(
                        source_path=source_path,
                        success=False,
                        error=str(exc),
                    )
                )

    return FilePushBatchResponse(results=results)


@app.post("/api/operations/pull", response_model=OperationResponse)
async def pull_operation(
    request_data: FilePullRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """
    PULL operation: Revert PUSH operation by copying from PATH_B to original location.

    VF Redesign: Any authenticated user can revert any operation.
    """
    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    # Fetch original operation to get the lock path
    from sqlalchemy import select
    from models import Operation as OperationModel
    stmt = select(OperationModel).where(OperationModel.id == request_data.operation_id)
    result = await db.execute(stmt)
    original_op = result.scalar_one_or_none()

    if not original_op or not original_op.original_path:
        raise HTTPException(status_code=400, detail="Original operation not found or has no original path")

    # Acquire path lock on the destination (original_path) to prevent race conditions
    catalog_lock = operation_service._get_path_lock(original_op.dest_path)
    async with operation_service._get_path_lock(original_op.original_path), catalog_lock:
        try:
            # Create and execute PULL operation
            operation = await operation_service.create_pull_operation(
                user=current_user,
                original_operation_id=request_data.operation_id,
                worker_id=request_data.worker_id,
                db=db,
            )

            # Log operation
            await AuditLogger.log_operation(
                user_id=current_user.id,
                operation_id=operation.id,
                action="pull",
                details={
                    "original_operation_id": request_data.operation_id,
                    "source_directory": operation.source_path,
                    "target_directory": operation.dest_path,
                    "archive_directory": original_op.archive_path,
                },
                ip_address=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                username=current_user.username,
            )

            # Execute operation
            operation = await operation_service.execute_operation(operation, db)

            # Refresh operation to ensure all attributes are loaded after commit
            await db.refresh(operation)

            # Broadcast to WebSocket clients (don't fail request if broadcast fails)
            try:
                from api.websocket_manager import ws_manager
                await ws_manager.broadcast(
                    {
                        "type": "operation_update",
                        "operation_id": operation.id,
                        "status": operation.status.value,
                        "user": current_user.username,
                    },
                    topic="operations"
                )
            except Exception as ws_exc:
                logger.warning(f"Failed to broadcast operation update: {ws_exc}")

            # Use model_copy to update immutable Pydantic model
            op_response = OperationResponse.model_validate(operation)
            return op_response.model_copy(update={"user_name": current_user.username})

        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/operations/preflight", response_model=PushPreflightResponse)
async def preflight_catalog(
    request_data: PreflightRequest,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """
    Dry-run every PUSH gate, image rules included, without performing any operation.

    Lets the WebUI show name suggestions and content problems before the user
    commits to a push. Returns 200 with ``ok: false`` on a rejection rather
    than an error status, because a failed preflight is a normal answer here.
    """
    validate_path_a(request_data.source_path)

    catalog_result, content_result = await run_catalog_preflight(
        request_data.source_path, request_data.worker_id, db, settings
    )

    # Photos are judged even when the name or content fails, so the user sees
    # every problem at once
    image_run = None
    if content_result.files:
        worker = await get_worker_by_id(request_data.worker_id, db)
        image_run = await image_rules_store.validate_photos(
            worker, request_data.source_path, content_result.files, request_data.scope,
            current_user, WorkerService(settings), db,
        )

    logger.info(
        f"Preflight for {request_data.source_path!r} by user "
        f"'{current_user.username}': catalog_valid={catalog_result.valid}, "
        f"content_valid={content_result.valid}, "
        f"images={content_result.image_count}/{content_result.min_required}"
    )

    return PushPreflightResponse(
        ok=catalog_result.valid and content_result.valid and (image_run is None or image_run.status != "block"),
        catalog=CatalogValidationResponse(**catalog_result.to_dict()),
        content=ContentValidationResponse(**content_result.to_dict()),
        images=image_rules_store.run_summary(image_run),
    )


async def _resolve_update_push(
    catalog_path: str, push_operation_id: Optional[int], db: AsyncSession
) -> Operation:
    """
    Find the PUSH an UPDATE belongs to: completed, not yet pulled, same catalog.

    With no id given, the most recent such PUSH of ``catalog_path`` is used.
    """
    stmt = select(Operation).where(
        Operation.type == OperationType.PUSH,
        Operation.status == OperationStatus.COMPLETED,
    )
    if push_operation_id is not None:
        stmt = stmt.where(Operation.id == push_operation_id)
    else:
        stmt = stmt.where(Operation.dest_path == catalog_path).order_by(desc(Operation.id)).limit(1)
    push = (await db.execute(stmt)).scalars().first()

    if not push or push.dest_path != catalog_path:
        raise HTTPException(
            status_code=400,
            detail=f"No completed PUSH found for catalog {catalog_path}",
        )

    pulled = await db.execute(
        select(Operation.id).where(
            Operation.rollback_operation_id == push.id,
            Operation.type == OperationType.PULL,
            Operation.status == OperationStatus.COMPLETED,
        )
    )
    if pulled.first():
        raise HTTPException(
            status_code=400,
            detail=f"PUSH {push.id} has already been pulled; its catalog cannot be updated",
        )
    return push


def _check_update_targets(actions: list, current_files: list) -> None:
    """
    Refuse replace/add actions that cannot succeed, before anything runs.

    Only top-level files are known from the listing; nested targets are left
    to the worker, whose failure is reverted like any other.
    """
    present = set(current_files)
    for action in actions:
        if action["action"] == "replace" and '/' not in action["source"] and action["source"] not in present:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot replace {action['source']}: no such file in the catalog",
            )
        if action["action"] == "add" and '/' not in action["dest"] and action["dest"] in present:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot add {action['dest']}: a file with that name already exists; replace it instead",
            )


@app.post("/api/operations/update", response_model=OperationResponse)
async def update_operation(
    request_data: FileUpdateRequest,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
):
    """
    UPDATE operation: rename, move, replace, add or delete entries inside a
    pushed catalog.

    Operates in place on the PATH_B copy and, when
    ``enable_update_archive_mirror`` is on, replays the same changes against
    the PATH_C archive. Subject to the same two gates as PUSH, with the
    content gate judging the post-update state; new content is additionally
    inspected once staged on the worker (422 if it is not what it claims).
    """
    from api.services.content_validation_service import (
        validate_update_actions,
        UpdateActionError,
    )
    from api.services.operation_service import UpdateContentRejected
    from api.services.upload_service import (
        UploadError,
        attach_uploads,
        load_uploads_for_update,
        release_operation_uploads,
    )

    validate_path_b(request_data.catalog_path)

    try:
        actions = validate_update_actions(
            [a.model_dump() for a in request_data.actions]
        )
    except UpdateActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    push = await _resolve_update_push(
        request_data.catalog_path, request_data.push_operation_id, db
    )

    upload_ids = [a["upload_id"] for a in actions if a.get("upload_id")]
    if len(set(upload_ids)) != len(upload_ids):
        raise HTTPException(status_code=400, detail="Each uploaded file can be used by one action only")
    try:
        uploads = await load_uploads_for_update(upload_ids, current_user, db)
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    for action in actions:
        if action.get("upload_id"):
            upload = uploads[action["upload_id"]]
            # Recorded on the operation: the history shows exactly what was uploaded
            action["upload"] = {
                "filename": upload.original_filename,
                "size_bytes": upload.size_bytes,
                "sha256": upload.sha256,
            }

    worker_service = WorkerService(settings)
    operation_service = OperationService(settings, worker_service)

    async with operation_service._get_path_lock(request_data.catalog_path):
        operation = None
        try:
            catalog_result, content_result = await run_catalog_preflight(
                request_data.catalog_path,
                request_data.worker_id,
                db,
                settings,
                update_actions=actions,
            )
            if not (catalog_result.valid and content_result.valid):
                logger.warning(
                    f"UPDATE refused for {request_data.catalog_path!r} "
                    f"(user={current_user.username}): "
                    f"catalog_valid={catalog_result.valid} "
                    f"content_valid={content_result.valid} "
                    f"reason={catalog_result.reason or content_result.reason}"
                )
                raise HTTPException(
                    status_code=422,
                    detail=preflight_failure_detail(catalog_result, content_result),
                )

            operation = await operation_service.create_update_operation(
                user=current_user,
                catalog_path=request_data.catalog_path,
                actions=actions,
                worker_id=request_data.worker_id,
                db=db,
                catalog_name=catalog_result.matched_name or catalog_result.catalog_name,
                predicted_files=content_result.files,
                push_operation_id=push.id,
                tg_id=catalog_result.tg_id or (push.params_json or {}).get("tg_id"),
            )

            try:
                await attach_uploads(upload_ids, operation.id, db, settings)
            except UploadError as exc:
                operation.status = OperationStatus.FAILED
                operation.error_msg = str(exc)
                operation.completed_at = datetime.now(timezone.utc)
                await db.commit()
                raise HTTPException(status_code=409, detail=str(exc))

            await AuditLogger.log_operation(
                user_id=current_user.id,
                operation_id=operation.id,
                action="update",
                details={
                    "catalog_path": request_data.catalog_path,
                    "catalog_name": operation.params_json.get("catalog_name"),
                    "push_operation_id": push.id,
                    "actions": actions,
                    "action_count": len(actions),
                    "archive_mirror": bool(operation.archive_path),
                    "resulting_files": content_result.files,
                },
                ip_address=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                username=current_user.username,
            )

            try:
                operation = await operation_service.execute_operation(operation, db)
            except Exception as exc:
                if isinstance(exc.__cause__, UpdateContentRejected):
                    rejected = exc.__cause__
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "error": "validation_failed",
                            "catalog": {"valid": True},
                            "content": {
                                "valid": False,
                                "staged": True,
                                "reason": (
                                    "contentValidation.stagedNotAFile"
                                    if rejected.missing and not rejected.invalid_files
                                    else "contentValidation.stagedTypeMismatch"
                                ),
                                "missing": rejected.missing,
                                "invalid_files": rejected.invalid_files,
                                "operation_id": operation.id,
                            },
                        },
                    )
                raise
            await db.refresh(operation)

            try:
                from api.websocket_manager import ws_manager
                await ws_manager.broadcast(
                    {
                        "type": "operation_update",
                        "operation_id": operation.id,
                        "status": operation.status.value,
                        "user": current_user.username,
                    },
                    topic="operations",
                )
            except Exception as ws_exc:
                logger.warning(f"Failed to broadcast operation update: {ws_exc}")

            op_response = OperationResponse.model_validate(operation)
            return op_response.model_copy(update={"user_name": current_user.username})

        except HTTPException:
            raise
        except Exception as exc:
            logger.error(
                f"UPDATE operation failed for {request_data.catalog_path!r} "
                f"(user={current_user.username}): {exc}",
                exc_info=True,
            )
            raise HTTPException(status_code=500, detail=str(exc))
        finally:
            # Uploaded bytes are only needed while the operation runs
            if operation is not None and upload_ids:
                try:
                    await release_operation_uploads(operation.id, db, settings)
                except Exception as exc:
                    logger.warning(
                        f"Could not release uploads of operation {operation.id} "
                        f"(garbage collection will retry): {exc}"
                    )


@app.get("/api/operations/history", response_model=List[OperationResponse])
async def get_operations_history(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = 100,
    offset: int = 0,
    operation_type: Optional[str] = None,
    status: Optional[str] = None,
):
    """
    Get operation history for all users (VF redesign).

    Returns paginated list of all operations with filters.
    """
    try:
        # Build query with User join to get username
        query = select(Operation, User).join(User, Operation.user_id == User.id).order_by(desc(Operation.created_at))

        # Apply filters
        if operation_type:
            query = query.where(Operation.type == operation_type.upper())
        if status:
            query = query.where(Operation.status == status.upper())

        # Pagination
        query = query.limit(limit).offset(offset)

        result = await db.execute(query)
        rows = result.all()

        update_ids = await get_update_ids_for_pushes(
            db, [op.id for op, _ in rows if op.type == OperationType.PUSH]
        )
        integration = await get_integration_status(db, [op.id for op, _ in rows])

        # Build response with username and check if PUSH operations have been pulled
        responses = []
        for operation, user in rows:
            op_response = OperationResponse.model_validate(operation)

            # Check if this PUSH operation has been pulled
            has_been_pulled = False
            if operation.type == OperationType.PUSH and operation.status == OperationStatus.COMPLETED:
                # Query for a completed PULL operation that references this PUSH
                pull_check_query = select(Operation).where(
                    Operation.rollback_operation_id == operation.id,
                    Operation.type == OperationType.PULL,
                    Operation.status == OperationStatus.COMPLETED
                )
                pull_result = await db.execute(pull_check_query)
                has_been_pulled = pull_result.scalar_one_or_none() is not None

            # Use model_copy to update immutable Pydantic model
            op_response = op_response.model_copy(update={
                "user_name": user.username,
                "has_been_pulled": has_been_pulled,
                "update_operation_ids": update_ids.get(operation.id, []),
                **integration.get(operation.id, {}),
            })
            responses.append(op_response)

        return responses

    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/operations/{operation_id}/details", response_model=OperationDetailsResponse)
async def get_operation_details(
    operation_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    One operation plus the operations linked to its catalog.

    Drives the history details view: for a PUSH, every UPDATE and REPLACE of its
    catalog (who, when, what, outcome) and its PULL; for those, the PUSH each
    belongs to.
    """
    async def load(stmt) -> list:
        rows = (await db.execute(stmt.join(User, Operation.user_id == User.id))).all()
        integration = await get_integration_status(db, [op.id for op, _ in rows])
        return [
            OperationResponse.model_validate(op).model_copy(update={
                "user_name": user.username,
                **integration.get(op.id, {}),
            })
            for op, user in rows
        ]

    base = select(Operation, User)
    found = await load(base.where(Operation.id == operation_id))
    if not found:
        raise HTTPException(status_code=404, detail=f"Operation {operation_id} not found")
    operation = found[0]

    if operation.type == OperationType.PUSH:
        push_id = operation.id
    elif operation.type == OperationType.PULL:
        push_id = operation.rollback_operation_id
    else:
        push_id = (operation.params_json or {}).get("push_operation_id")

    push = updates = pull = None
    if push_id is not None:
        pushes = await load(base.where(Operation.id == push_id, Operation.type == OperationType.PUSH))
        push = pushes[0] if pushes else None
        updates = await load(
            base.where(
                Operation.type.in_((OperationType.UPDATE, OperationType.REPLACE)),
                Operation.params_json["push_operation_id"].as_integer() == push_id,
            ).order_by(Operation.id)
        )
        pulls = await load(
            base.where(
                Operation.type == OperationType.PULL,
                Operation.rollback_operation_id == push_id,
            ).order_by(desc(Operation.id))
        )
        pull = next((p for p in pulls if p.status == OperationStatus.COMPLETED), pulls[0] if pulls else None)

    if push is not None:
        push = push.model_copy(update={
            "has_been_pulled": bool(pull and pull.status == OperationStatus.COMPLETED),
            "update_operation_ids": [u.id for u in updates if u.status == OperationStatus.COMPLETED],
        })
        if operation.type == OperationType.PUSH:
            operation = push

    image_run = (await db.execute(
        select(ImageValidationRun).where(ImageValidationRun.operation_id == operation.id)
        .order_by(desc(ImageValidationRun.id)).limit(1)
    )).scalar_one_or_none()

    return OperationDetailsResponse(
        image_validation=(
            {**image_rules_store.run_summary(image_run), "warnings_accepted": image_run.warnings_accepted}
            if image_run else None
        ),
        operation=operation,
        push=push if operation.type != OperationType.PUSH else None,
        updates=updates or [],
        pull=pull,
    )


@app.post("/api/operations/{operation_id}/pim/retry", response_model=PimDeliveryResponse)
async def retry_pim_delivery(
    operation_id: int,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Send an operation's PIM event again now: a FAILED event gets a fresh retry
    window, a PENDING one skips the rest of its backoff delay.
    """
    from api.services.pim_service import kick_delivery, retry_event

    event = await retry_event(operation_id, db)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Operation {operation_id} has no PIM event")
    if event.status != "DELIVERED":
        await AuditLogger.log_operation(
            user_id=current_user.id,
            operation_id=operation_id,
            action="pim_retry",
            details={"attempts": event.attempts, "catalog_name": event.catalog_name},
            ip_address=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            username=current_user.username,
        )
        kick_delivery()
    status_map = await get_integration_status(db, [operation_id])
    return status_map[operation_id]["pim_delivery"]


@app.post("/api/operations/{operation_id}/remote-sync/recheck", response_model=RemoteSyncResponse)
async def recheck_remote_sync(
    operation_id: int,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Check a PUSH's images on the image host again now, with a fresh timeout."""
    from api.services.remote_sync_service import get_sync_config, is_enabled, recheck

    if not is_enabled(await get_sync_config(db)):
        raise HTTPException(status_code=409, detail="Remote sync verification is disabled")
    check = await recheck(operation_id, db)
    if check is None:
        raise HTTPException(status_code=404, detail=f"Operation {operation_id} has no remote sync check")
    logger.info(
        f"Remote sync check of PUSH {operation_id} restarted by '{current_user.username}' "
        f"(status {check.status})"
    )
    status_map = await get_integration_status(db, [operation_id])
    return status_map[operation_id]["remote_sync"]


@app.post("/api/operations/{operation_id}/pim/stop", response_model=PimDeliveryResponse)
async def stop_pim_delivery(
    operation_id: int,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Stop an operation's PIM event that is waiting to be sent or retrying. It
    is not attempted again unless sent again by hand. 409 when it is not
    pending (already delivered, failed or stopped).
    """
    from api.services.pim_service import notify_integration_update, stop_pending_events

    stopped = await stop_pending_events(db, current_user.username, operation_id=operation_id)
    status_map = await get_integration_status(db, [operation_id])
    pim = status_map.get(operation_id, {}).get("pim_delivery")
    if pim is None:
        raise HTTPException(status_code=404, detail=f"Operation {operation_id} has no PIM event")
    if not stopped:
        raise HTTPException(status_code=409, detail=f"PIM notification is not pending (status {pim.status})")
    await AuditLogger.log_operation(
        user_id=current_user.id,
        operation_id=operation_id,
        action="pim_stop",
        details={"attempts": pim.attempts, "last_error": pim.last_error},
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        username=current_user.username,
    )
    await notify_integration_update(operation_id)
    return pim


@app.post("/api/operations/{operation_id}/remote-sync/stop", response_model=RemoteSyncResponse)
async def stop_remote_sync(
    operation_id: int,
    request: Request,
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Stop a PUSH's image host check that is waiting for PIM or checking. It can
    be started again with "check again". Works while verification is disabled,
    so leftovers can be cleared. 409 when the check is not active.
    """
    from api.services.pim_service import notify_integration_update
    from api.services.remote_sync_service import stop_active_checks

    stopped = await stop_active_checks(db, current_user.username, push_operation_id=operation_id)
    status_map = await get_integration_status(db, [operation_id])
    sync = status_map.get(operation_id, {}).get("remote_sync")
    if sync is None:
        raise HTTPException(status_code=404, detail=f"Operation {operation_id} has no remote sync check")
    if not stopped:
        raise HTTPException(status_code=409, detail=f"Image host check is not active (status {sync.status})")
    await AuditLogger.log_operation(
        user_id=current_user.id,
        operation_id=operation_id,
        action="remote_sync_stop",
        details={"synced_files": sync.synced_files, "total_files": sync.total_files},
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        username=current_user.username,
    )
    await notify_integration_update(operation_id)
    return sync


@app.get("/api/operations/search", response_model=Dict[str, Any])
async def search_operations(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    operation_type: Optional[str] = None,
    status: Optional[str] = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
):
    """
    Search operations using Elasticsearch.

    Provides full-text search across operation paths, usernames, and error messages.
    Falls back to database query if Elasticsearch is disabled.
    """
    try:
        from api.services.elasticsearch_service import get_elasticsearch_service, search_terms

        es_service = await get_elasticsearch_service()

        if es_service.is_enabled and q:
            # Use Elasticsearch for search
            filters = {}
            if operation_type:
                filters["operation_type"] = operation_type.upper()
            if status:
                filters["status"] = status.upper()

            result = await es_service.search_operations(
                query=q,
                filters=filters,
                offset=offset,
                limit=limit,
                sort_by=sort_by,
                sort_order=sort_order,
            )

            # Convert hits to OperationResponse format
            # Collect PUSH COMPLETED operation IDs to check has_been_pulled from DB
            push_completed_ids = [
                hit["operation_id"]
                for hit in result["hits"]
                if hit.get("operation_type") == "PUSH" and hit.get("status") == "COMPLETED"
            ]

            pulled_ids = set()
            if push_completed_ids:
                pull_check = select(Operation.rollback_operation_id).where(
                    Operation.rollback_operation_id.in_(push_completed_ids),
                    Operation.type == OperationType.PULL,
                    Operation.status == OperationStatus.COMPLETED,
                )
                pull_result = await db.execute(pull_check)
                pulled_ids = {row[0] for row in pull_result.fetchall()}

            update_ids = await get_update_ids_for_pushes(db, push_completed_ids)
            integration = await get_integration_status(
                db, [hit["operation_id"] for hit in result["hits"]]
            )

            operations = []
            for hit in result["hits"]:
                op_id = hit["operation_id"]
                has_been_pulled = op_id in pulled_ids
                operations.append({
                    "id": op_id,
                    "user_id": hit["user_id"],
                    "user_name": hit.get("user_name"),
                    "type": hit["operation_type"],
                    "source_path": hit.get("source_path"),
                    "dest_path": hit.get("dest_path"),
                    "original_path": hit.get("original_path"),
                    "archive_path": hit.get("archive_path"),
                    "status": hit["status"],
                    "started_at": hit.get("started_at"),
                    "completed_at": hit.get("completed_at"),
                    "error_msg": hit.get("error_msg"),
                    "file_count": hit.get("file_count"),
                    "total_size_bytes": hit.get("total_size_bytes"),
                    "params_json": None,
                    "created_at": hit["created_at"],
                    "_score": hit.get("_score"),
                    "has_been_pulled": has_been_pulled,
                    "update_operation_ids": update_ids.get(op_id, []),
                    **integration.get(op_id, {}),
                })

            return {
                "total": result["total"],
                "operations": operations,
                "offset": result["offset"],
                "limit": result["limit"],
            }
        else:
            # Fall back to database query (no full-text search)
            query = select(Operation, User).join(User, Operation.user_id == User.id).order_by(desc(Operation.created_at))

            # Apply filters
            if operation_type:
                query = query.where(Operation.type == operation_type.upper())
            if status:
                query = query.where(Operation.status == status.upper())
            # Same rule as Elasticsearch: every word inside one of the fields
            for term in search_terms(q):
                pattern = "%" + re.sub(r"[\\%_]", r"\\\g<0>", term) + "%"
                query = query.where(
                    or_(*(
                        column.ilike(pattern, escape="\\")
                        for column in (
                            Operation.source_path,
                            Operation.dest_path,
                            Operation.original_path,
                            Operation.archive_path,
                            User.username,
                        )
                    ))
                )

            # Total of what matched, before pagination
            count_result = await db.execute(select(func.count()).select_from(query.subquery()))
            total = count_result.scalar()

            # Pagination
            query = query.limit(limit).offset(offset)

            result = await db.execute(query)
            rows = result.all()

            # Collect PUSH COMPLETED operation IDs to check has_been_pulled
            push_completed_ids_db = [
                operation.id
                for operation, _ in rows
                if operation.type == OperationType.PUSH and operation.status == OperationStatus.COMPLETED
            ]
            pulled_ids_db = set()
            if push_completed_ids_db:
                pull_check_db = select(Operation.rollback_operation_id).where(
                    Operation.rollback_operation_id.in_(push_completed_ids_db),
                    Operation.type == OperationType.PULL,
                    Operation.status == OperationStatus.COMPLETED,
                )
                pull_result_db = await db.execute(pull_check_db)
                pulled_ids_db = {row[0] for row in pull_result_db.fetchall()}

            update_ids_db = await get_update_ids_for_pushes(db, push_completed_ids_db)
            integration_db = await get_integration_status(db, [op.id for op, _ in rows])

            # Build response
            operations = []
            for operation, user in rows:
                op_response = OperationResponse.model_validate(operation)
                has_been_pulled_db = operation.id in pulled_ids_db
                # Use model_copy to update immutable Pydantic model
                op_response = op_response.model_copy(update={
                    "user_name": user.username,
                    "has_been_pulled": has_been_pulled_db,
                    "update_operation_ids": update_ids_db.get(operation.id, []),
                    **integration_db.get(operation.id, {}),
                })
                operations.append(op_response.model_dump())

            return {
                "total": total,
                "operations": operations,
                "offset": offset,
                "limit": limit,
            }

    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# =============================================================================
# Workers
# =============================================================================

@app.get("/api/workers/list", response_model=List[WorkerResponse])
async def list_workers(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """List all active workers."""
    workers = await get_active_workers(db)
    return [WorkerResponse.model_validate(w) for w in workers]


@app.post("/api/workers/register", response_model=WorkerResponse)
async def register_worker(
    worker_data: WorkerRegister,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Register new worker (self-registration with PENDING status).

    Workers can register themselves using mTLS authentication.
    Status is set to PENDING and requires admin approval to become active.
    """
    # Check if worker with same hostname already exists
    stmt = select(Worker).where(Worker.hostname == worker_data.hostname)
    result = await db.execute(stmt)
    existing_worker = result.scalar_one_or_none()

    if existing_worker:
        # Update existing worker
        existing_worker.name = worker_data.name
        existing_worker.public_key = worker_data.public_key
        existing_worker.path_a_prefix = worker_data.path_a_prefix
        existing_worker.path_b_prefix = worker_data.path_b_prefix
        existing_worker.path_c_prefix = worker_data.path_c_prefix
        existing_worker.version = worker_data.version
        existing_worker.last_heartbeat = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(existing_worker)

        # Re-registration after a restart proves an OFFLINE worker is alive.
        # SUSPENDED and PENDING workers keep their status.
        await reactivate_offline_worker(existing_worker, db, "register", get_client_ip(request))

        return WorkerResponse.model_validate(existing_worker)

    # Create new worker with pending status
    worker = Worker(
        name=worker_data.name,
        hostname=worker_data.hostname,
        public_key=worker_data.public_key,
        path_a_prefix=worker_data.path_a_prefix,
        path_b_prefix=worker_data.path_b_prefix,
        path_c_prefix=worker_data.path_c_prefix,
        version=worker_data.version,
        status=WorkerStatus.PENDING,
        last_heartbeat=datetime.now(timezone.utc),
    )

    db.add(worker)
    await db.commit()
    await db.refresh(worker)

    await AuditLogger.log_admin_action(
        user_id=None,
        action="worker_register",
        target="worker",
        details={"worker_id": worker.id, "worker_name": worker.name, "hostname": worker.hostname},
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    return WorkerResponse.model_validate(worker)


# =============================================================================
# Admin
# =============================================================================

@app.get("/api/admin/users", response_model=List[UserResponse])
async def list_users(
    current_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """List all users."""
    stmt = select(User)
    result = await db.execute(stmt)
    users = result.scalars().all()
    return [UserResponse.model_validate(u) for u in users]


@app.get("/api/config/push-settings")
async def get_push_settings(
    current_user: Annotated[User, Depends(require_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Get PUSH operation settings for confirmation dialog."""
    from api.services.content_validation_service import IGNORE_CONFIG_KEYS, ignore_masks_from_config

    keys = ['enable_push_flatten', 'enable_push_archive', 'push_only_photos', *IGNORE_CONFIG_KEYS]
    stmt = select(Config).where(Config.key.in_(keys))
    result = await db.execute(stmt)
    configs = {c.key: c.value for c in result.scalars()}
    return {
        "flatten": configs.get("enable_push_flatten", "false").lower() == "true",
        "archive": configs.get("enable_push_archive", "false").lower() == "true",
        "only_photos": configs.get("push_only_photos", "true").lower() == "true",
        "ignore_masks": ", ".join(ignore_masks_from_config(configs)),
    }


@app.get("/api/admin/config", response_model=List[ConfigResponse])
async def list_config(
    current_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """List all configuration entries."""
    stmt = select(Config)
    result = await db.execute(stmt)
    configs = result.scalars().all()
    return [ConfigResponse.model_validate(c) for c in configs]


@app.get("/api/admin/logs", response_model=List[AuditLogResponse])
async def list_audit_logs(
    current_user: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    offset: int = 0,
    limit: int = 100,
):
    """List audit logs."""
    stmt = (
        select(AuditLog)
        .order_by(desc(AuditLog.timestamp))
        .offset(offset)
        .limit(limit)
    )
    result = await db.execute(stmt)
    logs = result.scalars().all()
    return [AuditLogResponse.model_validate(log) for log in logs]


@app.get("/api/operations/list", response_model=List[OperationResponse])
async def list_operations(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    status: Optional[str] = None,
    offset: int = 0,
    limit: int = 100,
):
    """List operations with optional status filter."""
    from models import OperationStatus

    stmt = select(Operation, User).join(User, Operation.user_id == User.id).where(Operation.user_id == current_user.id)

    # Apply status filter if provided
    if status:
        try:
            status_enum = OperationStatus(status.upper())
            stmt = stmt.where(Operation.status == status_enum)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid status: {status}. Valid values: pending, in_progress, completed, failed, rolled_back"
            )

    # Order by most recent first
    stmt = stmt.order_by(desc(Operation.created_at)).offset(offset).limit(limit)

    result = await db.execute(stmt)
    rows = result.all()

    # Build response with username
    responses = []
    for operation, user in rows:
        op_response = OperationResponse.model_validate(operation)
        # Use model_copy to update immutable Pydantic model
        op_response = op_response.model_copy(update={"user_name": user.username})
        responses.append(op_response)

    return responses


# =============================================================================
# WebSocket
# =============================================================================

@app.websocket("/ws/operations")
async def websocket_operations(websocket: WebSocket):
    """
    WebSocket endpoint for real-time updates.

    Supports:
    - Operation progress updates
    - Worker status changes
    - System alerts
    - Log streaming

    Usage:
        ws://localhost:8000/ws/operations?token=<jwt_token>
    """
    from api.websocket_manager import ws_manager
    from api.middleware.auth import verify_token
    from api.config import get_settings
    from fastapi import WebSocketDisconnect
    from loguru import logger
    from datetime import datetime, timezone
    import uuid
    from urllib.parse import parse_qs

    connection_id = str(uuid.uuid4())
    user_id = None

    # Accept WebSocket connection first (must accept before we can close on auth failure)
    await websocket.accept()

    # Extract token from query string manually
    query_string = websocket.scope.get("query_string", b"").decode()
    query_params = parse_qs(query_string)
    token = query_params.get("token", [None])[0]

    # Authenticate token (required for this endpoint)
    if not token:
        await websocket.close(code=1008, reason="Authentication required")
        return

    try:
        settings = get_settings()
        token_data = await verify_token(token, settings)
        user_id = token_data.user_id
    except Exception as e:
        logger.warning(f"WebSocket auth failed: {e}")
        await websocket.close(code=1008, reason="Invalid token")
        return

    # Register connection with WebSocket manager (connection already accepted above)
    await ws_manager.register_connection(
        websocket,
        connection_id,
        user_id=user_id,
        topics=["operations", "workers", "alerts", "logs", "file_changes"],
    )

    try:
        # Listen for messages from client
        while True:
            message = await websocket.receive_json()

            # Handle client messages
            if message.get("type") == "subscribe":
                topic = message.get("topic")
                if topic:
                    await ws_manager.subscribe(connection_id, topic)

            elif message.get("type") == "unsubscribe":
                topic = message.get("topic")
                if topic:
                    await ws_manager.unsubscribe(connection_id, topic)

            elif message.get("type") == "ping":
                await ws_manager.send_to_connection(
                    connection_id,
                    {"type": "pong", "timestamp": datetime.now(timezone.utc).isoformat()},
                )

    except WebSocketDisconnect:
        await ws_manager.disconnect(connection_id)
    except Exception as exc:
        logger.error(f"WebSocket error for {connection_id}: {exc}")
        await ws_manager.disconnect(connection_id)


# =============================================================================
# Error Handlers
# =============================================================================

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Handle HTTP exceptions."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.detail},
    )


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    """Handle general exceptions."""
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "detail": str(exc)},
    )
