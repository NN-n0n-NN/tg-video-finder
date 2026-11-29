from __future__ import annotations

import asyncio
import logging
from typing import Optional

from app.cloud_sync import CloudSyncManager
from app.db import Database
from app.models import ScanRequest
from app.search_engine import HybridSearchEngine

logger = logging.getLogger("tg_video_finder.scheduler")


class AutoMaintenanceScheduler:
    """Zero-maintenance background scheduler: auto-scans seed channels on fresh cloud boot & every 24h."""

    def __init__(
        self,
        db: Database,
        engine: HybridSearchEngine,
        cloud_sync: CloudSyncManager,
        interval_hours: float = 24.0,
    ) -> None:
        self.db = db
        self.engine = engine
        self.cloud_sync = cloud_sync
        self.interval_sec = max(3600.0, interval_hours * 3600.0)
        self._task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self) -> None:
        await self.stop()
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._task = None

    async def _run_once_if_needed(self, only_if_empty: bool = False) -> None:
        seeds = await self.db.list_channels(seed_only=True)
        if not seeds:
            return
        if only_if_empty:
            stats = await self.db.get_stats()
            if stats.get("total_videos", 0) > 0:
                return
        if self.engine.scan_status.running:
            return

        logger.info("Auto-maintenance scanning %d seed channel(s)...", len(seeds))
        await self.engine.start_channel_scan(ScanRequest(pages_per_channel=2, use_mtproto_if_available=True))
        while self.engine.scan_status.running and self._running:
            await asyncio.sleep(2.0)
        await self.cloud_sync.backup_db_if_configured(self.db.path)

    async def _loop(self) -> None:
        try:
            # Gentle delay after boot so startup stays instant
            await asyncio.sleep(8.0)
            if self._running:
                await self._run_once_if_needed(only_if_empty=True)

            while self._running:
                await asyncio.sleep(self.interval_sec)
                if self._running:
                    await self._run_once_if_needed(only_if_empty=False)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Auto-maintenance scheduler error: %s", exc)
