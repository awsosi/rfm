"""
Background tasks for maintenance and cleanup.

Includes:
- Worker command queue cleanup
- Stale worker detection
- UPDATE upload garbage collection
- PIM event delivery with retries
- Image host synchronization checks
- Nightly classification reports
- Replace backups past their retention, old image validation runs
- Metrics collection
"""

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from api.config import Settings
from api.services.command_queue_service import CommandQueueService
from database import get_db_session


class BackgroundTaskManager:
    """
    Manages background maintenance tasks.

    Tasks run periodically to clean up old data and maintain system health.
    """

    def __init__(self, settings: Settings):
        """
        Initialize background task manager.

        Args:
            settings: Application settings
        """
        self.settings = settings
        self.command_queue = CommandQueueService(settings)
        self._tasks: list[asyncio.Task] = []
        self._running = False

    async def start(self):
        """Start all background tasks."""
        if self._running:
            logger.warning("Background tasks already running")
            return

        self._running = True

        # Start cleanup tasks
        self._tasks.append(asyncio.create_task(self._command_cleanup_loop()))
        self._tasks.append(asyncio.create_task(self._worker_health_check_loop()))
        self._tasks.append(asyncio.create_task(self._upload_cleanup_loop()))
        self._tasks.append(asyncio.create_task(self._pim_delivery_loop()))
        self._tasks.append(asyncio.create_task(self._remote_sync_loop()))
        self._tasks.append(asyncio.create_task(self._reports_loop()))
        self._tasks.append(asyncio.create_task(self._replace_cleanup_loop()))

        logger.info("Background tasks started")

    async def stop(self):
        """Stop all background tasks."""
        self._running = False

        # Cancel all tasks
        for task in self._tasks:
            task.cancel()

        # Wait for tasks to complete
        await asyncio.gather(*self._tasks, return_exceptions=True)

        self._tasks.clear()
        logger.info("Background tasks stopped")

    async def _command_cleanup_loop(self):
        """
        Periodic cleanup of old worker commands.

        Runs every 6 hours and removes completed/failed commands older than 7 days.
        """
        interval = 6 * 60 * 60  # 6 hours
        retention_days = 7

        while self._running:
            try:
                await asyncio.sleep(interval)

                if not self._running:
                    break

                logger.info("Running command queue cleanup...")

                async with get_db_session() as db:
                    count = await self.command_queue.cleanup_old_commands(
                        db,
                        days=retention_days
                    )

                if count > 0:
                    logger.info(f"Cleaned up {count} old commands")
                else:
                    logger.debug("No old commands to clean up")

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in command cleanup loop: {exc}")

    async def _worker_health_check_loop(self):
        """
        Periodic worker health check.

        Marks ACTIVE workers as OFFLINE when their last heartbeat is older than
        the worker_heartbeat_timeout config value. OFFLINE workers return to
        ACTIVE on their own when they check in again; SUSPENDED is reserved for
        administrators and is never set here.
        """
        from api.middleware.logging import AuditLogger
        from api.services.worker_service import (
            get_worker_heartbeat_timeout,
            mark_stale_workers_offline,
        )

        interval = 60  # Check every minute

        while self._running:
            try:
                await asyncio.sleep(interval)

                if not self._running:
                    break

                logger.debug("Checking worker health...")

                async with get_db_session() as db:
                    heartbeat_timeout = await get_worker_heartbeat_timeout(db)
                    offline_workers = await mark_stale_workers_offline(db, heartbeat_timeout)

                for worker_id, worker_name, last_heartbeat in offline_workers:
                    logger.warning(
                        f"Worker {worker_name} marked as OFFLINE "
                        f"(last heartbeat: {last_heartbeat}, timeout: {heartbeat_timeout}s)"
                    )
                    await AuditLogger.log_admin_action(
                        user_id=None,
                        action="worker_offline",
                        target="worker",
                        details={
                            "worker_id": worker_id,
                            "worker_name": worker_name,
                            "last_heartbeat": last_heartbeat.isoformat() if last_heartbeat else None,
                            "heartbeat_timeout": heartbeat_timeout,
                        },
                    )

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in worker health check loop: {exc}")

    async def _upload_cleanup_loop(self):
        """
        Periodic garbage collection of UPDATE uploads.

        UPDATE releases its uploads itself when it finishes; this catches the
        rest: uploads never used before their TTL, and uploads left behind by
        an interrupted request or process. Runs shortly after start (to clear
        whatever a restart interrupted), then every 15 minutes.
        """
        from api.services.upload_service import collect_garbage

        interval = 15 * 60
        delay = 60

        while self._running:
            try:
                await asyncio.sleep(delay)
                delay = interval

                if not self._running:
                    break

                async with get_db_session() as db:
                    await collect_garbage(db, self.settings)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in upload cleanup loop: {exc}")

    async def _pim_delivery_loop(self):
        """
        Deliver due PIM events: retries after backoff, events queued by a
        process that died, and events held back while PIM was disabled.
        Every API process runs this; rows are claimed with SKIP LOCKED.
        """
        from api.services.pim_service import deliver_due_events

        while self._running:
            try:
                await asyncio.sleep(5)
                if not self._running:
                    break
                await deliver_due_events()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in PIM delivery loop: {exc}")

    async def _remote_sync_loop(self):
        """Advance due image host synchronization checks (see remote_sync_service)."""
        from api.services.remote_sync_service import process_due_checks

        while self._running:
            try:
                await asyncio.sleep(10)
                if not self._running:
                    break
                await process_due_checks()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in remote sync loop: {exc}")


    async def _reports_loop(self):
        """
        Nightly classification reports (see report_service). Every API process
        ticks once a minute; a report_runs row decides which one writes a report.
        """
        from api.services.report_service import run_scheduled_reports

        while self._running:
            try:
                await asyncio.sleep(60)
                if not self._running:
                    break
                await run_scheduled_reports()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in reports loop: {exc}")

    async def _replace_cleanup_loop(self):
        """
        Hourly: delete folder replace backups past their retention, and image
        validation runs that led to no operation.
        """
        from api.services.image_rules.store import delete_old_runs
        from api.services.replace_service import delete_expired_backups
        from api.services.worker_service import WorkerService

        delay = 5 * 60

        while self._running:
            try:
                await asyncio.sleep(delay)
                delay = 60 * 60
                if not self._running:
                    break
                async with get_db_session() as db:
                    await delete_old_runs(db)
                    await delete_expired_backups(db, WorkerService(self.settings))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in replace cleanup loop: {exc}")


# Global background task manager instance
_task_manager: Optional[BackgroundTaskManager] = None


async def start_background_tasks(settings: Settings):
    """
    Start background task manager.

    Args:
        settings: Application settings
    """
    global _task_manager

    if _task_manager is None:
        _task_manager = BackgroundTaskManager(settings)

    await _task_manager.start()


async def stop_background_tasks():
    """Stop background task manager."""
    global _task_manager

    if _task_manager:
        await _task_manager.stop()
