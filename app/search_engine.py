from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time
from typing import Optional

from app.config import ConfigManager
from app.db import Database
from app.fuzzy.expander import QueryExpander
from app.fuzzy.scorer import rank_and_filter_videos
from app.models import (
    ScanRequest,
    ScanStatus,
    SearchRequest,
    SearchResponse,
    SourceStat,
    VideoItem,
    normalize_channel_username,
)
from app.sources.telegram_mtproto import TelegramMTProtoManager
from app.sources.web_channel import WebChannelSource
from app.sources.web_discovery import WebDiscoverySource


def _merge_video(existing: VideoItem, incoming: VideoItem) -> VideoItem:
    """Merge two VideoItem instances for the same (channel, message_id), keeping richer metadata."""
    return VideoItem(
        channel_username=existing.channel_username,
        channel_title=incoming.channel_title or existing.channel_title,
        message_id=existing.message_id,
        caption=incoming.caption if len(incoming.caption) >= len(existing.caption) else existing.caption,
        file_name=incoming.file_name or existing.file_name,
        hashtags=list(dict.fromkeys([*existing.hashtags, *incoming.hashtags])),
        duration_sec=incoming.duration_sec if incoming.duration_sec is not None else existing.duration_sec,
        width=incoming.width if incoming.width is not None else existing.width,
        height=incoming.height if incoming.height is not None else existing.height,
        file_size=incoming.file_size if incoming.file_size is not None else existing.file_size,
        published_at=incoming.published_at or existing.published_at,
        views=incoming.views if incoming.views is not None else existing.views,
        thumb_url=incoming.thumb_url or existing.thumb_url,
        direct_video_url=incoming.direct_video_url or existing.direct_video_url,
        source=incoming.source if incoming.source.startswith("mtproto") else existing.source,
    )


class HybridSearchEngine:
    """Four-layer hybrid public Telegram video search orchestrator."""

    def __init__(
        self,
        config_manager: ConfigManager,
        db: Database,
        tg_manager: TelegramMTProtoManager,
        web_channel: Optional[WebChannelSource] = None,
        web_discovery: Optional[WebDiscoverySource] = None,
    ) -> None:
        self.config_manager = config_manager
        self.db = db
        self.tg_manager = tg_manager
        self.web_channel = web_channel or WebChannelSource()
        self.web_discovery = web_discovery or WebDiscoverySource()
        self._scan_status = ScanStatus()
        self._scan_task: Optional[asyncio.Task] = None

    @property
    def scan_status(self) -> ScanStatus:
        return self._scan_status

    async def search(self, req: SearchRequest) -> SearchResponse:
        t0 = time.perf_counter()
        cfg = self.config_manager.config
        expander = QueryExpander(cfg.synonyms)
        expanded = expander.expand(req.query)

        merged: dict[tuple[str, int], VideoItem] = {}
        new_videos_to_store: list[VideoItem] = []
        sources_stats: list[SourceStat] = []
        warnings: list[str] = []
        discovered_channels: list[str] = []

        def _absorb(items: list[VideoItem], persist: bool = True) -> int:
            added = 0
            for item in items:
                key = item.unique_key
                if key in merged:
                    merged[key] = _merge_video(merged[key], item)
                else:
                    merged[key] = item
                    added += 1
                if persist:
                    new_videos_to_store.append(merged[key])
            return len(items)

        proxy_url = cfg.proxy.to_httpx_url()
        mode = req.mode

        # Layer 1: Local SQLite FTS5 + Pinyin/Fuzzy Cache (always fast)
        if mode in ("hybrid", "local_only", "web_only", "mtproto_only"):
            tl = time.perf_counter()
            local_items = await self.db.search_local_candidates(
                terms=[*expanded.search_queries, *expanded.synonym_terms[:3]],
                pinyin_full=expanded.pinyin_full,
                pinyin_abbr=expanded.pinyin_abbr,
                channel=req.filters.channel,
                limit=400,
            )
            _absorb(local_items, persist=False)
            sources_stats.append(
                SourceStat(
                    name="本地索引库",
                    count=len(local_items),
                    elapsed_ms=int((time.perf_counter() - tl) * 1000),
                    note="SQLite FTS5 + 拼音/模糊缓存",
                )
            )

        # Gather target channels from DB (seed channels first)
        db_channels = await self.db.list_channels()
        target_channels: list[str] = []
        if req.filters.channel:
            ch_norm = normalize_channel_username(req.filters.channel)
            if ch_norm:
                target_channels = [ch_norm]
        else:
            target_channels = [c.username for c in db_channels if c.is_seed][:12]
            if len(target_channels) < 8:
                for c in db_channels:
                    if c.username not in target_channels:
                        target_channels.append(c.username)
                    if len(target_channels) >= 10:
                        break

        # Layer 2 & 3: Public Web Discovery + t.me/s/ Public Web Mirror
        if mode in ("hybrid", "web_only") and expanded.normalized:
            # 3a. Discover hidden public channels via public search index
            if cfg.discovery.enable_web_discovery and not req.filters.channel:
                td = time.perf_counter()
                web_found, note = await self.web_discovery.discover_channels(
                    queries=expanded.search_queries,
                    proxy_url=proxy_url,
                    brave_api_key=cfg.discovery.brave_api_key,
                    max_channels=cfg.discovery.max_discovered_channels,
                    timeout=cfg.discovery.request_timeout_sec,
                )
                for ch in web_found:
                    if ch not in discovered_channels:
                        discovered_channels.append(ch)
                    if ch not in target_channels:
                        target_channels.append(ch)
                        try:
                            await self.db.upsert_channel(ch, is_seed=False)
                        except Exception:
                            pass
                sources_stats.append(
                    SourceStat(
                        name="公开搜索引擎发现",
                        count=len(web_found),
                        elapsed_ms=int((time.perf_counter() - td) * 1000),
                        note=note or "site:t.me/s/ 公开频道发现",
                    )
                )

            # 2. Query t.me/s/ public mirror across seed + discovered channels
            if target_channels:
                tw = time.perf_counter()
                web_items, titles = await self.web_channel.search_channels_batch(
                    usernames=target_channels[:16],
                    queries=expanded.search_queries[:2],
                    proxy_url=proxy_url,
                    concurrency=cfg.discovery.web_channel_concurrency,
                    timeout=cfg.discovery.request_timeout_sec,
                )
                for ch, title in titles.items():
                    if title:
                        try:
                            await self.db.upsert_channel(ch, title=title, is_seed=False)
                        except Exception:
                            pass
                _absorb(web_items, persist=True)
                sources_stats.append(
                    SourceStat(
                        name="t.me/s/ 公开网页镜像",
                        count=len(web_items),
                        elapsed_ms=int((time.perf_counter() - tw) * 1000),
                        note=f"免登录检索 {min(len(target_channels), 16)} 个公开频道",
                    )
                )

        # Layer 4: Official Telegram MTProto Deep Search (when logged in)
        if mode in ("hybrid", "mtproto_only") and expanded.normalized:
            tg_ready = await self.tg_manager.is_ready()
            if tg_ready:
                tm = time.perf_counter()
                mt_count = 0

                # 4a. Global public posts (hashtags + optional free-tier query)
                posts_items, post_warns = await self.tg_manager.search_public_posts(
                    hashtags=expanded.hashtags,
                    queries=expanded.search_queries,
                    enable_global_query=cfg.telegram.enable_global_query_search,
                    limit_per_call=35,
                )
                warnings.extend(post_warns)
                mt_count += _absorb(posts_items, persist=True)

                # 4b. Global public channel discovery via contacts.Search (combine query + atomic keywords)
                if not req.filters.channel:
                    disc_terms = list(dict.fromkeys([*expanded.search_queries[:2], *expanded.atomic_keywords[:2]]))[:3]
                    tg_found = await self.tg_manager.discover_public_channels(
                        queries=disc_terms,
                        limit=cfg.telegram.max_channels_per_search,
                    )
                    for uname, title in tg_found:
                        if uname not in discovered_channels:
                            discovered_channels.append(uname)
                        if uname not in target_channels:
                            target_channels.append(uname)
                        try:
                            await self.db.upsert_channel(uname, title=title, is_seed=False)
                        except Exception:
                            pass

                # 4c. Search inside public channels without joining + joined channels global search
                mt_targets = target_channels[: cfg.telegram.max_channels_per_search]
                tasks = [
                    self.tg_manager.search_channel_videos(
                        uname,
                        queries=expanded.search_queries[:2],
                        limit_per_query=cfg.telegram.max_messages_per_channel,
                    )
                    for uname in mt_targets
                ]
                joined_task = self.tg_manager.search_joined_videos(
                    queries=expanded.search_queries[:2],
                    limit_per_query=35,
                )
                results_all = await asyncio.gather(*tasks, joined_task, return_exceptions=True)

                for res in results_all[:-1]:
                    if isinstance(res, tuple):
                        ch_items, ch_title = res
                        mt_count += _absorb(ch_items, persist=True)
                joined_res = results_all[-1]
                if isinstance(joined_res, list):
                    mt_count += _absorb(joined_res, persist=True)

                sources_stats.append(
                    SourceStat(
                        name="Telegram 官方 MTProto",
                        count=mt_count,
                        elapsed_ms=int((time.perf_counter() - tm) * 1000),
                        note="全网标签 + 公开频道免加群 + 已加群组",
                    )
                )
            elif mode == "mtproto_only":
                warnings.append("尚未登录 Telegram 账号，请切换为「混合全网」或「公开镜像」模式进行免登录搜索。")
            elif not cfg.cloud.cloud_mode:
                warnings.append("当前为免登录全网公开模式（无需任何账号即可搜索与播放）。")

        # Persist newly discovered/fetched videos into SQLite FTS5 cache
        if new_videos_to_store:
            # Deduplicate before DB write
            dedup_store = {v.unique_key: v for v in new_videos_to_store}
            await self.db.upsert_videos(dedup_store.values())

        # Stage 2: Fuzzy scoring, attribute filtering & sorting
        candidates = list(merged.values())
        ranked = rank_and_filter_videos(
            candidates=candidates,
            expanded=expanded,
            flt=req.filters,
            limit=req.limit,
        )

        if expanded.normalized:
            await self.db.add_history(req.query.strip(), mode, len(ranked))

        total_ms = int((time.perf_counter() - t0) * 1000)
        return SearchResponse(
            query=req.query,
            mode=mode,
            expanded_terms=expanded.search_queries,
            hashtags=expanded.hashtags,
            discovered_channels=discovered_channels,
            total_candidates=len(candidates),
            total_returned=len(ranked),
            elapsed_ms=total_ms,
            sources=sources_stats,
            warnings=warnings,
            items=ranked,
        )

    async def start_channel_scan(self, req: ScanRequest) -> ScanStatus:
        if self._scan_status.running:
            return self._scan_status

        if req.usernames:
            targets = [normalize_channel_username(u) for u in req.usernames if normalize_channel_username(u)]
        else:
            seeds = await self.db.list_channels(seed_only=True)
            targets = [c.username for c in seeds]
            if not targets:
                all_chs = await self.db.list_channels(seed_only=False)
                targets = [c.username for c in all_chs[:15]]

        self._scan_status = ScanStatus(
            running=True,
            total_channels=len(targets),
            completed_channels=0,
            current_channel="",
            videos_added=0,
            errors=[],
            started_at=datetime.now(timezone.utc).isoformat(),
            finished_at=None,
        )

        async def _runner() -> None:
            proxy_url = self.config_manager.config.proxy.to_httpx_url()
            timeout = self.config_manager.config.discovery.request_timeout_sec
            tg_ready = req.use_mtproto_if_available and await self.tg_manager.is_ready()

            for uname in targets:
                self._scan_status.current_channel = uname
                try:
                    fetched: list[VideoItem] = []
                    title = ""

                    # Fast public web pages scan (gets thumbnails too)
                    web_items, web_title = await self.web_channel.fetch_channel_videos(
                        username=uname,
                        query="",
                        pages=req.pages_per_channel,
                        proxy_url=proxy_url,
                        timeout=timeout,
                    )
                    fetched.extend(web_items)
                    title = web_title or title

                    # Enrich with MTProto exact resolution/size/filename if logged in
                    if tg_ready:
                        mt_items, mt_title = await self.tg_manager.scan_channel_recent_videos(
                            username=uname,
                            limit=req.pages_per_channel * 30,
                        )
                        fetched.extend(mt_items)
                        title = mt_title or title

                    added = await self.db.upsert_videos(fetched)
                    self._scan_status.videos_added += added
                    await self.db.mark_channel_scanned(uname, title=title, status="active")
                except Exception as exc:
                    self._scan_status.errors.append(f"@{uname}: {exc}")
                    await self.db.mark_channel_scanned(uname, status="error")
                finally:
                    self._scan_status.completed_channels += 1

            self._scan_status.current_channel = ""
            self._scan_status.running = False
            self._scan_status.finished_at = datetime.now(timezone.utc).isoformat()

        self._scan_task = asyncio.create_task(_runner())
        return self._scan_status
