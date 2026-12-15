"""
Image rules in the Admin Panel: definitions, history, test on a file, and the
settings of only-photos mode and folder replace.

Reading needs the ADMIN role; changes also need a recently typed password,
like every other system setting. The checks themselves run in the PUSH and
replace flows (see ``api.app.run_send_gates``).
"""

import json
import tempfile
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings, get_settings
from api.middleware.auth import require_admin, require_recent_auth
from api.middleware.logging import AuditLogger, get_client_ip
from api.services import replace_service
from api.services.content_validation_service import _truthy
from api.services.image_rules import engine, store
from api.services.image_rules.defaults import builtin_rules
from api.services.image_rules.metadata import MetadataError, _local_name, read_uploaded_file
from api.services.upload_service import get_upload_limits
from database import get_db
from models import Config, ConfigType, ImageRuleConfig, ImageTagSeen, User, UserRole

router = APIRouter(prefix="/api/admin/image-rules", tags=["image-rules"])

Admin = Annotated[User, Depends(require_admin)]
RecentAdmin = Annotated[User, Depends(require_recent_auth)]
Db = Annotated[AsyncSession, Depends(get_db)]


class RulesSave(BaseModel):
    config: dict[str, Any] = Field(..., description='{"rules": [...]}')
    base_version: int = Field(..., description="Version the edit started from")
    comment: Optional[str] = Field(None, max_length=500)


class RulesRestore(BaseModel):
    base_version: int


class SendSettings(BaseModel):
    """Settings of the tab that are not rules."""

    image_rules_enabled: bool
    push_only_photos: bool
    replace_enabled: bool
    replace_allowed_roles: List[Literal["USER", "MANAGER", "ADMIN"]]
    replace_account_overrides: Dict[str, Literal["allow", "deny"]]
    replace_backup_path: str = Field(..., max_length=200)
    replace_backup_retention_days: int = Field(..., ge=0, le=3650)
    replace_search_depth: int = Field(..., ge=1, le=5)


async def _save(db: AsyncSession, config: dict, user: User, base_version: int, comment: Optional[str],
                action: str, request: Request) -> dict:
    try:
        row = await store.save_config(db, config, user, base_version, comment)
    except engine.RuleConfigError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_rules", "errors": exc.errors})
    except store.RuleVersionConflict as exc:
        raise HTTPException(status_code=409, detail={
            "code": "version_conflict", "current_version": exc.current,
            "message": "Ktoś inny zapisał w tym czasie nowszą wersję reguł. Odśwież stronę i powtórz zmiany."})
    await AuditLogger.log_admin_action(
        user_id=user.id, action=action, target="image_rules",
        details={"version": row.id, "diff": row.diff, "comment": comment},
        ip_address=get_client_ip(request), user_agent=request.headers.get("user-agent"),
    )
    return {"version": row.id, "config": row.config, "diff": row.diff}


@router.get("")
async def get_rules(current_user: Admin, db: Db) -> dict:
    version, config = await store.active_config(db)
    return {"version": version, "config": config, "defaults": builtin_rules(), "enabled": await store.rules_enabled(db)}


@router.put("")
async def save_rules(body: RulesSave, request: Request, current_user: RecentAdmin, db: Db) -> dict:
    """Store a new version. 422 ``invalid_rules`` lists every problem, 409 when outdated."""
    return await _save(db, body.config, current_user, body.base_version, body.comment, "image_rules_update", request)


@router.get("/settings")
async def get_send_settings(current_user: Admin, db: Db) -> dict:
    replace = await replace_service.get_replace_config(db)
    only_photos = (await db.execute(select(Config.value).where(Config.key == "push_only_photos"))).scalar_one_or_none()
    return {
        "settings": SendSettings(
            image_rules_enabled=await store.rules_enabled(db),
            push_only_photos=_truthy(only_photos, default=True),
            replace_enabled=replace.enabled,
            replace_allowed_roles=[r for r in replace.allowed_roles if r in UserRole.__members__],
            replace_account_overrides={k: v for k, v in replace.overrides.items() if v in ("allow", "deny")},
            replace_backup_path=replace.backup_path,
            replace_backup_retention_days=replace.retention_days,
            replace_search_depth=replace.search_depth,
        ),
        "accounts": [
            {"username": u.username, "role": u.role.value}
            for u in (await db.execute(select(User).order_by(User.username))).scalars()
        ],
    }


@router.put("/settings")
async def save_send_settings(body: SendSettings, request: Request, current_user: RecentAdmin, db: Db) -> dict:
    try:
        body.replace_backup_path = replace_service.parse_backup_path(body.replace_backup_path)
    except replace_service.ReplaceError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    for key, value in body.model_dump().items():
        stored = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        kind = {bool: ConfigType.BOOLEAN, int: ConfigType.INT, str: ConfigType.STRING}.get(type(value), ConfigType.JSON)
        row = await db.get(Config, key)
        if row is None:
            db.add(Config(key=key, value=stored, type=kind))
        else:
            row.value = stored
    await db.commit()
    await AuditLogger.log_admin_action(
        user_id=current_user.id, action="send_settings_update", target="config", details=body.model_dump(),
        ip_address=get_client_ip(request), user_agent=request.headers.get("user-agent"),
    )
    return {"settings": body}


@router.get("/history")
async def rules_history(current_user: Admin, db: Db, offset: int = 0, limit: int = 20) -> dict:
    rows = (await db.execute(
        select(ImageRuleConfig).order_by(desc(ImageRuleConfig.id)).offset(max(offset, 0)).limit(min(max(limit, 1), 100))
    )).scalars().all()
    total = (await db.execute(select(func.count(ImageRuleConfig.id)))).scalar_one()
    return {"total": total, "items": [
        {"version": r.id, "username": r.username, "created_at": r.created_at, "comment": r.comment, "diff": r.diff}
        for r in rows
    ]}


@router.post("/restore/{version}")
async def restore_rules(version: int, body: RulesRestore, request: Request, current_user: RecentAdmin, db: Db) -> dict:
    """Put an old version back in force, as a new version."""
    row = await db.get(ImageRuleConfig, version)
    if row is None:
        raise HTTPException(status_code=404, detail="Nie ma takiej wersji")
    return await _save(db, row.config, current_user, body.base_version, f"Przywrócono wersję {version}",
                       "image_rules_restore", request)


@router.get("/tags")
async def seen_tags(current_user: Admin, db: Db, query: str = "", limit: int = 50) -> List[dict]:
    """Tags met in validated photos, for the rule form."""
    statement = select(ImageTagSeen).order_by(ImageTagSeen.tag).limit(min(max(limit, 1), 2000))
    if query.strip():
        statement = statement.where(ImageTagSeen.tag.icontains(query.strip(), autoescape=True))
    return [{"tag": t.tag, "example": t.example} for t in (await db.execute(statement)).scalars()]


@router.post("/test-file")
async def test_file(
    current_user: Admin,
    db: Db,
    settings: Annotated[Settings, Depends(get_settings)],
    file: Annotated[UploadFile, File()],
    folder: Annotated[str, Form()] = "",
    config: Annotated[Optional[str], Form(description="Unsaved rules to test; omitted: the rules in force")] = None,
) -> dict:
    """
    Every metadata tag of a photo and what each rule says about it.

    The file is deleted as soon as its metadata was read. ``folder`` tries the
    exceptions, which match on the folder name.
    """
    max_bytes, _ = await get_upload_limits(db, settings)
    name = Path((file.filename or "plik").replace("\\", "/")).name
    if config:
        try:
            rules = engine.check_config(json.loads(config))["rules"]
        except (ValueError, engine.RuleConfigError) as exc:
            errors = getattr(exc, "errors", ["Niepoprawny format konfiguracji reguł"])
            raise HTTPException(status_code=422, detail={"code": "invalid_rules", "errors": errors})
    else:
        rules = (await store.active_config(db))[1]["rules"]
    with tempfile.TemporaryDirectory(prefix="rfm-exif-") as directory:
        target = Path(directory) / _local_name(0, name)
        size = 0
        with open(target, "wb") as handle:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(status_code=413, detail=f"Plik jest większy niż {max_bytes // 1048576} MB")
                handle.write(chunk)
        try:
            tags = await read_uploaded_file(target)
        except MetadataError as exc:
            raise HTTPException(status_code=422, detail=f"Nie można odczytać metadanych: {exc}")
    await store.remember_tags(db, [tags])
    return {
        "file": name,
        "tags": [{"tag": tag, "value": value} for tag, value in sorted(tags.items())],
        "results": engine.evaluate_file(rules, folder.strip(), name, tags, None),
    }
