from __future__ import annotations

import asyncio
from collections import OrderedDict
import inspect
import re
from typing import Any, AsyncIterator, Optional

from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession
from telethon.utils import get_peer_id

from app.config import ConfigManager, DATA_DIR
from app.models import TgStatusResponse, VideoItem, normalize_channel_username


def _is_video_message(msg: Any) -> bool:
    if getattr(msg, "video", None) is not None:
        return True
    doc = getattr(msg, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        if mime.startswith("video/"):
            return True
        for attr in getattr(doc, "attributes", []) or []:
            if isinstance(attr, types.DocumentAttributeVideo):
                return True
    return False


def _extract_video_item(msg: Any, entity: Any, source: str) -> Optional[VideoItem]:
    if not _is_video_message(msg):
        return None

    username = getattr(entity, "username", None)
    if not username:
        return None
    norm_ch = normalize_channel_username(username)
    if not norm_ch:
        return None

    channel_title = getattr(entity, "title", "") or ""
    caption = (getattr(msg, "message", None) or getattr(msg, "text", None) or "").strip()
    hashtags = list(dict.fromkeys(re.findall(r"#([\w\u4e00-\u9fff]+)", caption)))

    duration_sec: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    file_size: Optional[int] = None
    file_name = ""

    doc = getattr(msg, "document", None)
    if doc is not None:
        file_size = getattr(doc, "size", None)
        for attr in getattr(doc, "attributes", []) or []:
            if isinstance(attr, types.DocumentAttributeVideo):
                dur = getattr(attr, "duration", None)
                duration_sec = int(dur) if dur is not None else duration_sec
                width = getattr(attr, "w", None) or width
                height = getattr(attr, "h", None) or height
            elif isinstance(attr, types.DocumentAttributeFilename):
                file_name = getattr(attr, "file_name", "") or file_name

    published_at = msg.date.isoformat() if getattr(msg, "date", None) else None
    views = getattr(msg, "views", None)

    return VideoItem(
        channel_username=norm_ch,
        channel_title=channel_title,
        message_id=int(msg.id),
        caption=caption,
        file_name=file_name,
        hashtags=hashtags,
        duration_sec=duration_sec,
        width=width,
        height=height,
        file_size=file_size,
        published_at=published_at,
        views=views,
        source=source,
    )


class TelegramMTProtoManager:
    """Manages official Telethon MTProto user client for deep public video search."""

    def __init__(self, config_manager: ConfigManager) -> None:
        self.config_manager = config_manager
        self._client: Optional[TelegramClient] = None
        self._lock = asyncio.Lock()
        self._req_sem = asyncio.Semaphore(3)
        self._pending_phone_hashes: dict[str, str] = {}
        self._thumb_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()

    def _build_client(self) -> Optional[TelegramClient]:
        tg_cfg = self.config_manager.config.telegram
        if not tg_cfg.is_configured:
            return None
        proxy = self.config_manager.config.proxy.to_telethon_proxy()
        session: Any = (
            StringSession(tg_cfg.string_session.strip())
            if tg_cfg.string_session.strip()
            else tg_cfg.session_file(DATA_DIR)
        )
        return TelegramClient(
            session,
            int(tg_cfg.api_id),
            tg_cfg.api_hash.strip(),
            proxy=proxy,
            connection_retries=2,
            retry_delay=1,
            timeout=15,
        )

    async def export_string_session(self) -> str:
        """Export current authorized session as a portable StringSession for cloud deployment."""
        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            raise ValueError("尚未登录 Telegram 账号，无法导出 StringSession")
        return StringSession.save(client.session)

    async def ensure_connected(self) -> Optional[TelegramClient]:
        async with self._lock:
            if not self.config_manager.config.telegram.is_configured:
                return None
            if self._client is None:
                self._client = self._build_client()
            if self._client is None:
                return None
            if not self._client.is_connected():
                await self._client.connect()
            return self._client

    async def reconnect(self) -> None:
        async with self._lock:
            if self._client is not None:
                try:
                    await self._client.disconnect()
                except Exception:
                    pass
                self._client = None

    async def disconnect(self) -> None:
        await self.reconnect()

    async def status(self, bot_running: bool = False) -> TgStatusResponse:
        tg_cfg = self.config_manager.config.telegram
        if not tg_cfg.is_configured:
            return TgStatusResponse(
                configured=False,
                authorized=False,
                connected=False,
                bot_running=bot_running,
                message="尚未配置 api_id / api_hash（免登录模式仍可正常搜索公开频道与网页索引）",
            )
        try:
            client = await self.ensure_connected()
            if client is None:
                return TgStatusResponse(configured=True, authorized=False, connected=False, bot_running=bot_running)
            authorized = await client.is_user_authorized()
            if authorized:
                me = await client.get_me()
                display = f"{getattr(me, 'first_name', '') or ''} (@{getattr(me, 'username', '') or me.id})".strip()
                return TgStatusResponse(
                    configured=True,
                    authorized=True,
                    connected=True,
                    user_display=display,
                    user_id=me.id,
                    bot_running=bot_running,
                    message="已登录 Telegram 官方接口，全量深度检索已解锁",
                )
            return TgStatusResponse(
                configured=True,
                authorized=False,
                connected=True,
                bot_running=bot_running,
                message="已连接 Telegram 服务器，请完成手机号验证码登录",
            )
        except Exception as exc:
            return TgStatusResponse(
                configured=True,
                authorized=False,
                connected=False,
                bot_running=bot_running,
                message=f"连接失败：{exc}（请检查代理设置）",
            )

    async def send_code(self, phone: str) -> str:
        client = await self.ensure_connected()
        if client is None:
            raise ValueError("请先在设置中保存 Telegram api_id 和 api_hash")
        sent = await client.send_code_request(phone.strip())
        self._pending_phone_hashes[phone.strip()] = sent.phone_code_hash
        return "验证码已发送到您的 Telegram 客户端或短信"

    async def verify_code(self, phone: str, code: str, password: Optional[str] = None) -> TgStatusResponse:
        client = await self.ensure_connected()
        if client is None:
            raise ValueError("请先在设置中保存 Telegram api_id 和 api_hash")
        p = phone.strip()
        phone_code_hash = self._pending_phone_hashes.get(p)
        try:
            if password:
                await client.sign_in(password=password)
            else:
                await client.sign_in(phone=p, code=code.strip(), phone_code_hash=phone_code_hash)
        except errors.SessionPasswordNeededError:
            if password:
                await client.sign_in(password=password)
            else:
                raise ValueError("NEED_2FA_PASSWORD")
        self._pending_phone_hashes.pop(p, None)
        return await self.status()

    async def logout(self) -> None:
        client = await self.ensure_connected()
        if client is not None and await client.is_user_authorized():
            await client.log_out()
        await self.disconnect()

    async def is_ready(self) -> bool:
        try:
            client = await self.ensure_connected()
            return bool(client and await client.is_user_authorized())
        except Exception:
            return False

    async def search_public_posts(
        self,
        hashtags: list[str],
        queries: list[str],
        enable_global_query: bool = False,
        limit_per_call: int = 35,
    ) -> tuple[list[VideoItem], list[str]]:
        """Global public channel post search via channels.searchPosts (hashtag + optional free-tier query)."""
        warnings: list[str] = []
        items: list[VideoItem] = []

        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return items, warnings

        sig = inspect.signature(functions.channels.SearchPostsRequest.__init__)
        supports_query = "query" in sig.parameters
        supports_paid = "allow_paid_stars" in sig.parameters

        async def _run_posts_req(kwargs: dict[str, Any], label: str) -> None:
            async with self._req_sem:
                try:
                    res = await client(functions.channels.SearchPostsRequest(**kwargs))
                    entities = {get_peer_id(en): en for en in list(res.chats) + list(res.users)}
                    for msg in res.messages:
                        msg._finish_init(client, entities, msg.peer_id)
                        ent = entities.get(get_peer_id(msg.peer_id))
                        vid = _extract_video_item(msg, ent, source="mtproto_posts")
                        if vid is not None:
                            items.append(vid)
                except errors.FloodWaitError as fw:
                    warnings.append(f"Telegram 全局帖子接口触发频率限制，已自动避让（冷却 {fw.seconds}s）")
                except Exception as exc:
                    msg_str = str(exc)
                    if "STARS" in msg_str.upper() or "PAID" in msg_str.upper():
                        warnings.append(f"{label} 今日免费全网配额已用尽（已保护不扣 Stars），自动切换其他免费通道")
                    else:
                        warnings.append(f"{label} 跳过：{type(exc).__name__}")
                await asyncio.sleep(0.25)

        # 1. Free global public hashtag search
        for tag in hashtags[:2]:
            req_kwargs: dict[str, Any] = {
                "hashtag": tag.lstrip("#"),
                "offset_rate": 0,
                "offset_peer": types.InputPeerEmpty(),
                "offset_id": 0,
                "limit": limit_per_call,
            }
            if supports_paid:
                req_kwargs["allow_paid_stars"] = None
            await _run_posts_req(req_kwargs, f"全网标签 #{tag}")

        # 2. Optional global full-text public post search (strictly free quota only: allow_paid_stars=None)
        if enable_global_query and supports_query and queries:
            req_kwargs = {
                "query": queries[0],
                "offset_rate": 0,
                "offset_peer": types.InputPeerEmpty(),
                "offset_id": 0,
                "limit": limit_per_call,
            }
            if supports_paid:
                req_kwargs["allow_paid_stars"] = None
            await _run_posts_req(req_kwargs, "全网公开正文搜索")

        return items, warnings

    async def discover_public_channels(self, queries: list[str], limit: int = 12) -> list[tuple[str, str]]:
        """Discover public channels/groups globally via contacts.SearchRequest."""
        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return []

        found: list[tuple[str, str]] = []
        seen: set[str] = set()
        for q in queries[:3]:
            async with self._req_sem:
                try:
                    res = await client(functions.contacts.SearchRequest(q=q, limit=limit))
                    for chat in getattr(res, "chats", []) or []:
                        uname = getattr(chat, "username", None)
                        if not uname:
                            continue
                        norm = normalize_channel_username(uname)
                        if norm and norm not in seen:
                            seen.add(norm)
                            found.append((norm, getattr(chat, "title", "") or ""))
                except errors.FloodWaitError:
                    break
                except Exception:
                    continue
                await asyncio.sleep(0.2)
        return found

    async def search_channel_videos(
        self,
        username: str,
        queries: list[str],
        limit_per_query: int = 20,
    ) -> tuple[list[VideoItem], str]:
        """Search video messages inside any public channel WITHOUT joining it."""
        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return [], ""

        norm = normalize_channel_username(username)
        items: list[VideoItem] = []
        seen_ids: set[int] = set()
        title = ""

        async with self._req_sem:
            try:
                entity = await client.get_entity(norm)
                title = getattr(entity, "title", "") or ""
                for q in (queries[:2] if queries else [""]):
                    async for msg in client.iter_messages(
                        entity,
                        search=q or None,
                        filter=types.InputMessagesFilterVideo(),
                        limit=limit_per_query,
                    ):
                        vid = _extract_video_item(msg, entity, source="mtproto_channel")
                        if vid and vid.message_id not in seen_ids:
                            seen_ids.add(vid.message_id)
                            items.append(vid)
                    await asyncio.sleep(0.2)
            except errors.FloodWaitError:
                pass
            except Exception:
                pass
        return items, title

    async def scan_channel_recent_videos(self, username: str, limit: int = 80) -> tuple[list[VideoItem], str]:
        return await self.search_channel_videos(username, queries=[""], limit_per_query=limit)

    async def search_joined_videos(self, queries: list[str], limit_per_query: int = 30) -> list[VideoItem]:
        """Search public videos across all channels/groups the user has already joined."""
        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return []

        items: list[VideoItem] = []
        seen: set[tuple[str, int]] = set()
        for q in queries[:2]:
            async with self._req_sem:
                try:
                    async for msg in client.iter_messages(
                        None,
                        search=q,
                        filter=types.InputMessagesFilterVideo(),
                        limit=limit_per_query,
                    ):
                        chat = await msg.get_chat()
                        vid = _extract_video_item(msg, chat, source="mtproto_global")
                        if vid and vid.unique_key not in seen:
                            seen.add(vid.unique_key)
                            items.append(vid)
                except errors.FloodWaitError:
                    break
                except Exception:
                    continue
                await asyncio.sleep(0.2)
        return items

    async def get_video_stream_info(self, username: str, message_id: int) -> Optional[tuple[Any, int, str]]:
        """Resolve a Telegram public video message and return (document, file_size, mime_type) for Range streaming."""
        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return None
        norm = normalize_channel_username(username)
        async with self._req_sem:
            try:
                entity = await client.get_entity(norm)
                msg = await client.get_messages(entity, ids=int(message_id))
                if not msg or not _is_video_message(msg):
                    return None
                doc = getattr(msg, "document", None)
                if not doc:
                    return None
                size = int(getattr(doc, "size", 0) or 0)
                mime = getattr(doc, "mime_type", None) or "video/mp4"
                return doc, size, mime
            except Exception:
                return None

    async def iter_video_chunks(
        self,
        document: Any,
        offset: int,
        length: int,
        chunk_size: int = 256 * 1024,
    ) -> AsyncIterator[bytes]:
        """Stream exact byte range directly from Telegram MTProto DC without saving to disk."""
        client = await self.ensure_connected()
        if client is None or length <= 0:
            return
        remaining = length
        async for chunk in client.iter_download(
            document,
            offset=offset,
            request_size=chunk_size,
            limit=length,
        ):
            if not chunk or remaining <= 0:
                break
            if len(chunk) > remaining:
                yield chunk[:remaining]
                break
            yield chunk
            remaining -= len(chunk)

    async def download_video_thumbnail(self, username: str, message_id: int) -> Optional[bytes]:
        """Fetch and LRU-cache the JPEG cover thumbnail of a Telegram video message."""
        norm = normalize_channel_username(username)
        key = (norm, int(message_id))
        if key in self._thumb_cache:
            self._thumb_cache.move_to_end(key)
            return self._thumb_cache[key]

        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return None

        async with self._req_sem:
            try:
                entity = await client.get_entity(norm)
                msg = await client.get_messages(entity, ids=int(message_id))
                if not msg or not _is_video_message(msg):
                    return None
                data = await client.download_media(msg, thumb=-1, file=bytes)
                if isinstance(data, (bytes, bytearray)) and len(data) > 100:
                    raw = bytes(data)
                    self._thumb_cache[key] = raw
                    if len(self._thumb_cache) > 128:
                        self._thumb_cache.popitem(last=False)
                    return raw
            except Exception:
                return None
        return None

    async def forward_video_to_saved(self, username: str, message_id: int) -> bool:
        """Forward the original video directly to the user's Telegram Saved Messages ('me')."""
        client = await self.ensure_connected()
        if client is None or not await client.is_user_authorized():
            return False
        norm = normalize_channel_username(username)
        async with self._req_sem:
            try:
                entity = await client.get_entity(norm)
                await client.forward_messages("me", int(message_id), from_peer=entity)
                return True
            except Exception:
                return False
