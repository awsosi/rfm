"""
Image rules in the Admin Panel: definitions, history, test on a file.

Reading needs the ADMIN role; changes also need a recently typed password,
like every other system setting. The checks themselves run in the PUSH and
replace flows (see ``api.app.run_send_gates``).
"""

import tempfile
from pathlib import Path
from typing import Annotated, Any, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings, get_settings
from api.middleware.auth import require_admin, require_recent_auth
from api.middleware.logging import AuditLogger, get_client_ip
from api.services.image_rules import engine, store
from api.services.image_rules.defaults import builtin_rules, default_config
from api.services.image_rules.metadata import MetadataError, _local_name, read_uploaded_file
from api.services.upload_service import get_upload_limits
from database import get_db
from models import ImageRuleConfig, ImageTagSeen, User

router = APIRouter(prefix="/api/admin/image-rules", tags=["image-rules"])

Admin = Annotated[User, Depends(require_admin)]
RecentAdmin = Annotated[User, Depends(require_recent_auth)]
Db = Annotated[AsyncSession, Depends(get_db)]


class RulesSave(BaseModel):
    config: dict[str, Any] = Field(..., description='{"rules": [...]}')
    base_version: int = Field(..., description="Version the edit started from")
    comment: Optional[str] = Field(None, max_length=500)


class RulesReset(BaseModel):
    base_version: int
    rule_id: Optional[str] = Field(None, description="One built-in rule; omitted: every built-in rule")


class RulesRestore(BaseModel):
    base_version: int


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


@router.post("/reset")
async def reset_rules(body: RulesReset, request: Request, current_user: RecentAdmin, db: Db) -> dict:
    """Built-in rules back to their defaults; custom rules are kept."""
    _, config = await store.active_config(db)
    defaults = {rule["id"]: rule for rule in default_config()["rules"]}
    if body.rule_id is not None and body.rule_id not in defaults:
        raise HTTPException(status_code=404, detail="Nie ma takiej wbudowanej reguły")
    wanted = {body.rule_id} if body.rule_id else set(defaults)
    rules = [defaults[r["id"]] if r["id"] in wanted else r for r in config["rules"]]
    comment = f"Przywrócono domyślne: {defaults[body.rule_id]['name']}" if body.rule_id else "Przywrócono domyślne"
    return await _save(db, {"rules": rules}, current_user, body.base_version, comment, "image_rules_reset", request)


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
) -> dict:
    """
    Every metadata tag of a photo and what each rule says about it.

    The file is deleted as soon as its metadata was read. ``folder`` tries the
    exceptions, which match on the folder name.
    """
    max_bytes, _ = await get_upload_limits(db, settings)
    name = Path((file.filename or "plik").replace("\\", "/")).name
    _, config = await store.active_config(db)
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
        "results": engine.evaluate_file(config["rules"], folder.strip(), name, tags, None),
    }
