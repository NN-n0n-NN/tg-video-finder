from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
from typing import Optional

import httpx

from app.config import ConfigManager
from app.db import Database

logger = logging.getLogger("tg_video_finder.cloud_sync")


class CloudSyncManager:
    """Seeds default channels from env and optionally syncs index.db to a private Hugging Face Dataset."""

    def __init__(self, config_manager: ConfigManager) -> None:
        self.config_manager = config_manager
        self._backup_lock = asyncio.Lock()

    @property
    def is_backup_configured(self) -> bool:
        c = self.config_manager.config.cloud
        return bool(c.hf_backup_token.strip() and c.hf_backup_repo.strip())

    async def restore_db_if_configured(self, db_path: Path) -> bool:
        """Download latest index.db from private HF Dataset on container cold start."""
        if not self.is_backup_configured:
            return False
        c = self.config_manager.config.cloud
        repo = c.hf_backup_repo.strip().strip("/")
        token = c.hf_backup_token.strip()
        url = f"https://huggingface.co/datasets/{repo}/resolve/main/index.db"
        proxy_url = self.config_manager.config.proxy.to_httpx_url()

        try:
            async with httpx.AsyncClient(proxy=proxy_url, follow_redirects=True, timeout=30.0) as client:
                resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 200 and len(resp.content) > 4096:
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = db_path.with_suffix(".restore.tmp")
                    tmp.write_bytes(resp.content)
                    tmp.replace(db_path)
                    logger.info("Restored index.db from HF Dataset %s (%d bytes)", repo, len(resp.content))
                    return True
        except Exception as exc:
            logger.warning("Cloud DB restore skipped: %s", exc)
        return False

    async def seed_channels_from_env(self, db: Database) -> int:
        """Ensure all SEED_CHANNELS from environment are present in DB on startup."""
        seeds = self.config_manager.config.cloud.seed_channels
        added = 0
        for raw in seeds:
            try:
                await db.upsert_channel(raw, is_seed=True)
                added += 1
            except Exception:
                continue
        return added

    async def backup_db_if_configured(self, db_path: Path) -> bool:
        """Upload snapshot of index.db back to private HF Dataset using pure HTTP Commit API."""
        if not self.is_backup_configured or not db_path.exists():
            return False
        if self._backup_lock.locked():
            return False

        async with self._backup_lock:
            c = self.config_manager.config.cloud
            repo = c.hf_backup_repo.strip().strip("/")
            token = c.hf_backup_token.strip()
            proxy_url = self.config_manager.config.proxy.to_httpx_url()

            try:
                content_b64 = base64.b64encode(db_path.read_bytes()).decode("ascii")
                ndjson_body = (
                    json.dumps({"key": "header", "value": {"summary": "Auto backup index.db"}})
                    + "\n"
                    + json.dumps(
                        {
                            "key": "file",
                            "value": {
                                "content": content_b64,
                                "path": "index.db",
                                "encoding": "base64",
                            },
                        }
                    )
                    + "\n"
                )
                async with httpx.AsyncClient(proxy=proxy_url, timeout=45.0) as client:
                    resp = await client.post(
                        f"https://huggingface.co/api/datasets/{repo}/commit/main",
                        content=ndjson_body.encode("utf-8"),
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/x-ndjson",
                        },
                    )
                    if resp.status_code in (200, 201):
                        logger.info("Backed up index.db to HF Dataset %s", repo)
                        return True
                    logger.warning("HF backup status %s: %s", resp.status_code, resp.text[:200])
            except Exception as exc:
                logger.warning("HF backup failed: %s", exc)
            return False
