"""
Image rules in the database: versions, seen tags and validation runs.
"""

import posixpath
import time
from datetime import datetime, timezone
from typing import Iterable, List, Optional

from loguru import logger
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import Config, ImageRuleConfig, ImageTagSeen, ImageValidationRun, User

from . import engine
from .defaults import default_config
from .metadata import MetadataError, read_folder_metadata

# pg_advisory_xact_lock key: one configuration save at a time
_SAVE_LOCK = 0x52464D01


class RuleVersionConflict(Exception):
    """Somebody saved a newer version meanwhile."""

    def __init__(self, current: int):
        self.current = current
        super().__init__(f"current version is {current}")


async def active_config(db: AsyncSession) -> tuple[int, dict]:
    """(version, config) in force: the newest row, else the built-in defaults."""
    row = (await db.execute(
        select(ImageRuleConfig.id, ImageRuleConfig.config).order_by(ImageRuleConfig.id.desc()).limit(1)
    )).first()
    return (row.id, row.config) if row else (0, default_config())


async def save_config(db: AsyncSession, config: dict, user: User, base_version: int,
                      comment: Optional[str] = None) -> ImageRuleConfig:
    """Store a checked configuration as the new active version."""
    checked = engine.check_config(config)
    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _SAVE_LOCK})
    version, current = await active_config(db)
    if version != base_version:
        raise RuleVersionConflict(version)
    row = ImageRuleConfig(config=checked, diff=engine.diff_configs(current, checked),
                          user_id=user.id, username=user.username, comment=comment)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def rules_enabled(db: AsyncSession) -> bool:
    value = (await db.execute(select(Config.value).where(Config.key == "image_rules_enabled"))).scalar_one_or_none()
    return value is None or value.strip().lower() in ("true", "1", "yes")


async def remember_tags(db: AsyncSession, tag_sets: Iterable[Optional[dict]]) -> None:
    """Keep every tag name with an example value, for the rule form's suggestions."""
    seen = {}
    for tags in tag_sets:
        for tag, value in (tags or {}).items():
            if ":" in tag and len(tag) <= 200:
                seen[tag] = str(value).replace("\x00", "")[:200]
    if not seen:
        return
    now = datetime.now(timezone.utc)
    rows = [{"tag": tag, "example": seen[tag], "last_seen": now} for tag in sorted(seen)]
    for start in range(0, len(rows), 1000):
        statement = insert(ImageTagSeen).values(rows[start:start + 1000])
        await db.execute(statement.on_conflict_do_update(
            index_elements=["tag"],
            set_={"example": statement.excluded.example, "last_seen": statement.excluded.last_seen},
        ))
    await db.commit()


async def validate_photos(worker, path: str, names: List[str], scope: str, user: User,
                          worker_service, db: AsyncSession) -> Optional[ImageValidationRun]:
    """
    Run the image rules on photos of a folder and store the run.

    None while the rules are switched off. Fails closed: when the metadata
    cannot be read, the run is blocked with the reason.
    """
    if not await rules_enabled(db):
        return None
    version, config = await active_config(db)
    folder = posixpath.basename(path.rstrip("/\\").replace("\\", "/"))
    started = time.monotonic()
    files = []
    try:
        files = await read_folder_metadata(worker, path, names, worker_service, db)
        outcome = engine.evaluate_folder(config, folder, files, scope)
    except Exception as exc:
        logger.error(f"Image rules could not run for {path!r}: {exc}")
        if isinstance(exc, MetadataError):
            reason = str(exc)
        elif "Unknown command" in str(exc):
            reason = "worker wymaga aktualizacji do nowszej wersji"
        else:
            reason = "worker nie odpowiedział poprawnie"
        rule = {"id": "metadata", "name": "Odczyt metadanych"}
        outcome = {"status": "block", "results": [engine._result(
            rule, None, "fail", "block", None, None, f"Nie można odczytać metadanych zdjęć: {reason}.")]}
    run = ImageValidationRun(
        user_id=user.id, username=user.username, scope=scope, path=path, config_version=version or None,
        status=outcome["status"], results=outcome["results"], file_count=len(names),
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    try:
        await remember_tags(db, [f["tags"] for f in files])
    except Exception as exc:
        await db.rollback()
        await db.refresh(run)
        logger.warning(f"Could not store seen image tags: {exc}")
    logger.info(f"Image rules v{version} for {path!r} ({scope}): {run.status}, "
                f"{len(run.results)} result(s), {run.file_count} photo(s), {run.duration_ms} ms")
    return run


async def warnings_accepted(run: ImageValidationRun, accepted_ids: List[int], db: AsyncSession) -> bool:
    """
    Whether the user already confirmed these warnings: an accepted run of the
    same folder and scope must have shown every warning of ``run``.
    """
    if not accepted_ids:
        return False
    shown = (await db.execute(select(ImageValidationRun).where(
        ImageValidationRun.id.in_(accepted_ids),
        ImageValidationRun.path == run.path,
        ImageValidationRun.scope == run.scope,
        ImageValidationRun.user_id == run.user_id,
    ))).scalars()
    wanted = engine.warning_keys(run.results)
    return any(wanted <= engine.warning_keys(other.results) for other in shown)


def run_summary(run: Optional[ImageValidationRun]) -> dict:
    """What the WebUI and the Tray receive about a run."""
    if run is None:
        return {"enabled": False, "status": "ok", "results": []}
    return {
        "enabled": True, "run_id": run.id, "status": run.status, "results": run.results,
        "file_count": run.file_count, "duration_ms": run.duration_ms, "config_version": run.config_version,
    }


async def delete_old_runs(db: AsyncSession, days: int = 90) -> int:
    """Drop runs that led to no operation; those of operations are kept as their log."""
    result = await db.execute(
        ImageValidationRun.__table__.delete().where(
            ImageValidationRun.operation_id.is_(None),
            ImageValidationRun.created_at < func.now() - text(f"interval '{int(days)} days'"),
        )
    )
    await db.commit()
    return result.rowcount
