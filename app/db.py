from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

import aiosqlite
from pypinyin import Style, lazy_pinyin
import zhconv

from app.config import DATA_DIR
from app.models import ChannelInfo, VideoItem, normalize_channel_username

DB_PATH = DATA_DIR / "index.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_for_index(text: str) -> str:
    if not text:
        return ""
    simplified = zhconv.convert(text, "zh-cn").lower()
    return re.sub(r"\s+", " ", simplified).strip()


def text_to_pinyin(text: str) -> tuple[str, str]:
    if not text:
        return "", ""
    simplified = zhconv.convert(text, "zh-cn").lower()
    # Keep ASCII words + Chinese pinyin
    full_parts = lazy_pinyin(simplified, style=Style.NORMAL, errors="default")
    abbr_parts = lazy_pinyin(simplified, style=Style.FIRST_LETTER, errors="default")
    full = "".join(full_parts)
    abbr = "".join(abbr_parts)
    full = re.sub(r"[^a-z0-9]+", " ", full).strip()
    abbr = re.sub(r"[^a-z0-9]+", "", abbr).strip()
    return full, abbr


def build_index_fields(video: VideoItem) -> tuple[str, str, str]:
    combined = " ".join(
        part
        for part in [
            video.caption,
            video.file_name,
            video.channel_title,
            video.channel_username,
            " ".join(video.hashtags),
        ]
        if part
    )
    norm_text = normalize_for_index(combined)
    pinyin_full, pinyin_abbr = text_to_pinyin(combined)
    return norm_text, pinyin_full, pinyin_abbr


class Database:
    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[aiosqlite.Connection] = None

    async def init(self) -> None:
        if self._conn is not None:
            return
        self._conn = await aiosqlite.connect(str(self.path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_username TEXT NOT NULL,
                channel_title TEXT DEFAULT '',
                message_id INTEGER NOT NULL,
                caption TEXT DEFAULT '',
                file_name TEXT DEFAULT '',
                hashtags TEXT DEFAULT '[]',
                duration_sec INTEGER,
                width INTEGER,
                height INTEGER,
                file_size INTEGER,
                published_at TEXT,
                views INTEGER,
                thumb_url TEXT,
                direct_video_url TEXT,
                source TEXT DEFAULT 'local',
                norm_text TEXT DEFAULT '',
                pinyin_full TEXT DEFAULT '',
                pinyin_abbr TEXT DEFAULT '',
                updated_at TEXT NOT NULL,
                UNIQUE(channel_username, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_videos_channel ON videos(channel_username);
            CREATE INDEX IF NOT EXISTS idx_videos_published ON videos(published_at DESC);

            CREATE VIRTUAL TABLE IF NOT EXISTS videos_fts USING fts5(
                norm_text,
                pinyin_full,
                channel_username,
                content='videos',
                content_rowid='id',
                tokenize='unicode61'
            );

            CREATE TABLE IF NOT EXISTS channels (
                username TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                is_seed INTEGER DEFAULT 0,
                last_scanned_at TEXT,
                video_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'active',
                added_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                query TEXT NOT NULL,
                mode TEXT DEFAULT 'hybrid',
                result_count INTEGER DEFAULT 0,
                searched_at TEXT NOT NULL
            );
            """
        )
        # Safe schema migration for existing index.db
        cols = {
            r["name"]
            for r in await (await self._conn.execute("PRAGMA table_info(videos)")).fetchall()
        }
        if "direct_video_url" not in cols:
            await self._conn.execute("ALTER TABLE videos ADD COLUMN direct_video_url TEXT")
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized. Call await db.init() first.")
        return self._conn

    async def upsert_videos(self, videos: Iterable[VideoItem]) -> int:
        count = 0
        now = _utc_now()
        touched_channels: set[str] = set()

        for item in videos:
            if not item.channel_username or not item.message_id:
                continue
            norm_text, pinyin_full, pinyin_abbr = build_index_fields(item)
            hashtags_json = json.dumps(item.hashtags, ensure_ascii=False)

            existing = await (
                await self.conn.execute(
                    "SELECT id, channel_title, caption, file_name, hashtags, duration_sec, width, height, file_size, published_at, views, thumb_url, direct_video_url, norm_text, pinyin_full, channel_username FROM videos WHERE channel_username=? AND message_id=?",
                    (item.channel_username, item.message_id),
                )
            ).fetchone()

            if existing:
                row_id = existing["id"]
                # Remove old FTS entry first
                await self.conn.execute(
                    "INSERT INTO videos_fts(videos_fts, rowid, norm_text, pinyin_full, channel_username) VALUES('delete', ?, ?, ?, ?)",
                    (row_id, existing["norm_text"], existing["pinyin_full"], existing["channel_username"]),
                )

                merged_title = item.channel_title or existing["channel_title"]
                merged_caption = item.caption if len(item.caption) >= len(existing["caption"]) else existing["caption"]
                merged_file_name = item.file_name or existing["file_name"]
                merged_hashtags = hashtags_json if item.hashtags else existing["hashtags"]
                merged_duration = item.duration_sec if item.duration_sec is not None else existing["duration_sec"]
                merged_width = item.width if item.width is not None else existing["width"]
                merged_height = item.height if item.height is not None else existing["height"]
                merged_size = item.file_size if item.file_size is not None else existing["file_size"]
                merged_pub = item.published_at or existing["published_at"]
                merged_views = item.views if item.views is not None else existing["views"]
                merged_thumb = item.thumb_url or existing["thumb_url"]
                merged_direct_vid = item.direct_video_url or existing["direct_video_url"]

                merged_item = VideoItem(
                    channel_username=item.channel_username,
                    channel_title=merged_title,
                    message_id=item.message_id,
                    caption=merged_caption,
                    file_name=merged_file_name,
                    hashtags=json.loads(merged_hashtags or "[]"),
                )
                norm_text, pinyin_full, pinyin_abbr = build_index_fields(merged_item)

                await self.conn.execute(
                    """
                    UPDATE videos
                    SET channel_title=?, caption=?, file_name=?, hashtags=?,
                        duration_sec=?, width=?, height=?, file_size=?,
                        published_at=?, views=?, thumb_url=?, direct_video_url=?, source=?,
                        norm_text=?, pinyin_full=?, pinyin_abbr=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        merged_title,
                        merged_caption,
                        merged_file_name,
                        merged_hashtags,
                        merged_duration,
                        merged_width,
                        merged_height,
                        merged_size,
                        merged_pub,
                        merged_views,
                        merged_thumb,
                        merged_direct_vid,
                        item.source,
                        norm_text,
                        pinyin_full,
                        pinyin_abbr,
                        now,
                        row_id,
                    ),
                )
                await self.conn.execute(
                    "INSERT INTO videos_fts(rowid, norm_text, pinyin_full, channel_username) VALUES(?, ?, ?, ?)",
                    (row_id, norm_text, pinyin_full, item.channel_username),
                )
            else:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO videos (
                        channel_username, channel_title, message_id, caption, file_name,
                        hashtags, duration_sec, width, height, file_size, published_at,
                        views, thumb_url, direct_video_url, source, norm_text, pinyin_full, pinyin_abbr, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.channel_username,
                        item.channel_title,
                        item.message_id,
                        item.caption,
                        item.file_name,
                        hashtags_json,
                        item.duration_sec,
                        item.width,
                        item.height,
                        item.file_size,
                        item.published_at,
                        item.views,
                        item.thumb_url,
                        item.direct_video_url,
                        item.source,
                        norm_text,
                        pinyin_full,
                        pinyin_abbr,
                        now,
                    ),
                )
                row_id = cursor.lastrowid
                await self.conn.execute(
                    "INSERT INTO videos_fts(rowid, norm_text, pinyin_full, channel_username) VALUES(?, ?, ?, ?)",
                    (row_id, norm_text, pinyin_full, item.channel_username),
                )
                count += 1

            touched_channels.add(item.channel_username)

        # Refresh video counts for touched channels
        for ch in touched_channels:
            await self.conn.execute(
                """
                INSERT INTO channels(username, title, is_seed, video_count, added_at)
                VALUES(?, '', 0, (SELECT COUNT(*) FROM videos WHERE channel_username=?), ?)
                ON CONFLICT(username) DO UPDATE SET
                    video_count = (SELECT COUNT(*) FROM videos WHERE channel_username=?)
                """,
                (ch, ch, now, ch),
            )

        await self.conn.commit()
        return count

    def _row_to_video(self, row: aiosqlite.Row) -> VideoItem:
        return VideoItem(
            channel_username=row["channel_username"],
            channel_title=row["channel_title"] or "",
            message_id=row["message_id"],
            caption=row["caption"] or "",
            file_name=row["file_name"] or "",
            hashtags=json.loads(row["hashtags"] or "[]"),
            duration_sec=row["duration_sec"],
            width=row["width"],
            height=row["height"],
            file_size=row["file_size"],
            published_at=row["published_at"],
            views=row["views"],
            thumb_url=row["thumb_url"],
            direct_video_url=row["direct_video_url"] if "direct_video_url" in row.keys() else None,
            source=row["source"] or "local",
        )

    async def get_video(self, channel_username: str, message_id: int) -> Optional[VideoItem]:
        norm = normalize_channel_username(channel_username)
        cur = await self.conn.execute(
            "SELECT * FROM videos WHERE channel_username=? AND message_id=?",
            (norm, int(message_id)),
        )
        row = await cur.fetchone()
        return self._row_to_video(row) if row else None

    async def search_local_candidates(
        self,
        terms: list[str],
        pinyin_full: str = "",
        pinyin_abbr: str = "",
        channel: Optional[str] = None,
        limit: int = 400,
    ) -> list[VideoItem]:
        """Broad high-recall local candidate fetch (FTS5 + LIKE + Pinyin + recent fallback)."""
        seen_ids: set[int] = set()
        results: list[VideoItem] = []

        ch_norm = normalize_channel_username(channel) if channel else None

        def _append_rows(rows: list[aiosqlite.Row]) -> None:
            for r in rows:
                rid = r["id"]
                if rid not in seen_ids:
                    seen_ids.add(rid)
                    results.append(self._row_to_video(r))

        # 1. If no query terms, return newest videos
        clean_terms = [t.strip() for t in terms if t and t.strip()]
        if not clean_terms and not pinyin_full:
            if ch_norm:
                cur = await self.conn.execute(
                    "SELECT * FROM videos WHERE channel_username=? ORDER BY published_at DESC, id DESC LIMIT ?",
                    (ch_norm, limit),
                )
            else:
                cur = await self.conn.execute(
                    "SELECT * FROM videos ORDER BY published_at DESC, id DESC LIMIT ?",
                    (limit,),
                )
            _append_rows(await cur.fetchall())
            return results

        # 2. FTS5 query across expanded terms
        fts_tokens = []
        for term in clean_terms[:8]:
            safe = re.sub(r'["\'*():\-^]+', " ", normalize_for_index(term)).strip()
            if safe:
                for tok in safe.split():
                    if len(tok) >= 1:
                        fts_tokens.append(f'"{tok}"')
        if fts_tokens:
            fts_expr = " OR ".join(dict.fromkeys(fts_tokens))
            try:
                sql = """
                    SELECT v.* FROM videos v
                    JOIN videos_fts f ON v.id = f.rowid
                    WHERE videos_fts MATCH ?
                """
                params: list = [fts_expr]
                if ch_norm:
                    sql += " AND v.channel_username = ?"
                    params.append(ch_norm)
                sql += " LIMIT ?"
                params.append(limit)
                cur = await self.conn.execute(sql, params)
                _append_rows(await cur.fetchall())
            except Exception:
                pass

        # 3. Substring LIKE & Pinyin LIKE (critical for Chinese partial matches & homophones)
        like_clauses: list[str] = []
        like_params: list = []
        for term in clean_terms[:6]:
            norm_t = normalize_for_index(term)
            if norm_t:
                like_clauses.append("norm_text LIKE ?")
                like_params.append(f"%{norm_t}%")
        if pinyin_full and len(pinyin_full) >= 2:
            for ptok in pinyin_full.split()[:4]:
                if len(ptok) >= 2:
                    like_clauses.append("pinyin_full LIKE ?")
                    like_params.append(f"%{ptok}%")
        if pinyin_abbr and len(pinyin_abbr) >= 2:
            like_clauses.append("pinyin_abbr LIKE ?")
            like_params.append(f"%{pinyin_abbr}%")

        if like_clauses and len(results) < limit:
            where = "(" + " OR ".join(like_clauses) + ")"
            if ch_norm:
                where = f"channel_username = ? AND {where}"
                like_params = [ch_norm, *like_params]
            like_params.append(limit - len(results))
            cur = await self.conn.execute(
                f"SELECT * FROM videos WHERE {where} ORDER BY published_at DESC, id DESC LIMIT ?",
                like_params,
            )
            _append_rows(await cur.fetchall())

        # 4. Typo fallback: pull recent records for RapidFuzz typo tolerance (up to 250 total)
        if len(results) < min(limit, 250):
            rem = min(limit, 250) - len(results)
            if ch_norm:
                cur = await self.conn.execute(
                    "SELECT * FROM videos WHERE channel_username=? ORDER BY updated_at DESC LIMIT ?",
                    (ch_norm, rem),
                )
            else:
                cur = await self.conn.execute(
                    "SELECT * FROM videos ORDER BY updated_at DESC LIMIT ?",
                    (rem,),
                )
            _append_rows(await cur.fetchall())

        return results[:limit]

    async def upsert_channel(self, username: str, title: str = "", is_seed: bool = True) -> ChannelInfo:
        norm = normalize_channel_username(username)
        if not norm:
            raise ValueError("Invalid channel username")
        now = _utc_now()
        await self.conn.execute(
            """
            INSERT INTO channels(username, title, is_seed, added_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE channels.title END,
                is_seed = CASE WHEN excluded.is_seed = 1 THEN 1 ELSE channels.is_seed END
            """,
            (norm, title, 1 if is_seed else 0, now),
        )
        await self.conn.commit()
        cur = await self.conn.execute("SELECT * FROM channels WHERE username=?", (norm,))
        row = await cur.fetchone()
        return ChannelInfo(
            username=row["username"],
            title=row["title"] or "",
            is_seed=bool(row["is_seed"]),
            last_scanned_at=row["last_scanned_at"],
            video_count=row["video_count"] or 0,
            status=row["status"] or "active",
            added_at=row["added_at"],
        )

    async def mark_channel_scanned(self, username: str, title: str = "", status: str = "active") -> None:
        norm = normalize_channel_username(username)
        now = _utc_now()
        await self.conn.execute(
            """
            UPDATE channels
            SET last_scanned_at=?,
                status=?,
                title=CASE WHEN ?!='' THEN ? ELSE title END,
                video_count=(SELECT COUNT(*) FROM videos WHERE channel_username=?)
            WHERE username=?
            """,
            (now, status, title, title, norm, norm),
        )
        await self.conn.commit()

    async def list_channels(self, seed_only: bool = False) -> list[ChannelInfo]:
        sql = "SELECT * FROM channels"
        if seed_only:
            sql += " WHERE is_seed=1"
        sql += " ORDER BY is_seed DESC, video_count DESC, added_at DESC"
        cur = await self.conn.execute(sql)
        rows = await cur.fetchall()
        return [
            ChannelInfo(
                username=r["username"],
                title=r["title"] or "",
                is_seed=bool(r["is_seed"]),
                last_scanned_at=r["last_scanned_at"],
                video_count=r["video_count"] or 0,
                status=r["status"] or "active",
                added_at=r["added_at"],
            )
            for r in rows
        ]

    async def delete_channel(self, username: str) -> bool:
        norm = normalize_channel_username(username)
        cur = await self.conn.execute("DELETE FROM channels WHERE username=?", (norm,))
        await self.conn.commit()
        return cur.rowcount > 0

    async def add_history(self, query: str, mode: str, result_count: int) -> None:
        q = query.strip()
        if not q:
            return
        await self.conn.execute(
            "INSERT INTO search_history(query, mode, result_count, searched_at) VALUES(?, ?, ?, ?)",
            (q, mode, result_count, _utc_now()),
        )
        await self.conn.commit()

    async def get_history(self, limit: int = 20) -> list[dict]:
        cur = await self.conn.execute(
            """
            SELECT query, mode, result_count, MAX(searched_at) AS searched_at
            FROM search_history
            GROUP BY query
            ORDER BY searched_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def clear_history(self) -> None:
        await self.conn.execute("DELETE FROM search_history")
        await self.conn.commit()

    async def get_stats(self) -> dict:
        v_cnt = (await (await self.conn.execute("SELECT COUNT(*) AS c FROM videos")).fetchone())["c"]
        c_cnt = (await (await self.conn.execute("SELECT COUNT(*) AS c FROM channels")).fetchone())["c"]
        s_cnt = (await (await self.conn.execute("SELECT COUNT(*) AS c FROM channels WHERE is_seed=1")).fetchone())["c"]
        return {
            "total_videos": v_cnt,
            "total_channels": c_cnt,
            "seed_channels": s_cnt,
        }
