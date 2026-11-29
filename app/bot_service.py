from __future__ import annotations

import asyncio
import html
import logging
from typing import Callable, Optional
from urllib.parse import quote

import httpx

from app.config import ConfigManager
from app.db import Database
from app.models import ScanRequest, SearchFilter, SearchRequest, VideoItem
from app.search_engine import HybridSearchEngine
from app.sources.telegram_mtproto import TelegramMTProtoManager

logger = logging.getLogger("tg_video_finder.bot")

PAGE_SIZE = 5


def _format_duration(sec: Optional[int]) -> str:
    if sec is None:
        return "未知时长"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _format_size(size_bytes: Optional[int]) -> str:
    if not size_bytes:
        return ""
    mb = size_bytes / (1024 * 1024)
    return f"{mb:.1f}MB" if mb < 1024 else f"{mb / 1024:.2f}GB"


def _format_results_message(
    query: str,
    items: list[VideoItem],
    page: int,
    hd_only: bool,
    mode: str,
    web_app_url: Optional[str] = None,
    can_forward: bool = False,
) -> tuple[str, dict]:
    total = len(items)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    mode_label = "本地极速" if mode == "local_only" else "全网混合"
    hd_label = " · 仅1080p+" if hd_only else ""
    header = (
        f"🎬 <b>搜索：{html.escape(query)}</b>（已按关键词命中率排序）\n"
        f"模式：{mode_label}{hd_label} ｜ 共 <b>{total}</b> 条 ｜ 第 {page + 1}/{total_pages} 页\n"
        f"━━━━━━━━━━━━━━━━"
    )

    lines = [header]
    kb_rows: list[list[dict]] = []

    if not chunk:
        lines.append("\n未找到匹配的公开视频，试试更短的关键词、拼音，或用 /addchannel 添加更多公开频道源。")
    else:
        for idx, item in enumerate(chunk, start=page * PAGE_SIZE + 1):
            hit_str = (
                f"命中率 {int(item.keyword_hit_rate)}% ({item.matched_keyword_count}/{item.total_keyword_count}词)"
                if item.total_keyword_count > 0
                else f"匹配 {int(item.fuzzy_score)}分"
            )
            meta_parts = [hit_str, _format_duration(item.duration_sec)]
            if item.resolution_label != "未知":
                meta_parts.append(item.resolution_label)
            sz = _format_size(item.file_size)
            if sz:
                meta_parts.append(sz)
            meta_str = " · ".join(meta_parts)

            title_raw = (item.caption or item.file_name or f"视频 #{item.message_id}").replace("\n", " ").strip()
            snippet = title_raw[:80] + ("…" if len(title_raw) > 80 else "")
            ch_label = item.channel_title or f"@{item.channel_username}"
            lines.append(
                f"\n<b>{idx}.</b> {html.escape(snippet)}\n"
                f"   📺 {html.escape(ch_label)} (<code>@{html.escape(item.channel_username)}</code>)\n"
                f"   🎯 {html.escape(meta_str)}"
            )

            btn_row: list[dict] = [{"text": f"▶ #{idx} 原频道看", "url": item.web_url}]
            if web_app_url and web_app_url.startswith("https://"):
                play_url = f"{web_app_url.rstrip('/')}/?play={quote(item.channel_username)}/{item.message_id}"
                btn_row.append({"text": "🎬 直接播放", "web_app": {"url": play_url}})
            if can_forward:
                cb = f"fwd:{item.channel_username}:{item.message_id}"
                if len(cb.encode("utf-8")) <= 64:
                    btn_row.append({"text": "📥 存收藏夹", "callback_data": cb})
            kb_rows.append(btn_row)

    nav_row: list[dict] = []
    if page > 0:
        nav_row.append({"text": "⬅ 上一页", "callback_data": f"p:{page - 1}:{int(hd_only)}:{mode}"})
    if page + 1 < total_pages:
        nav_row.append({"text": "下一页 ➡", "callback_data": f"p:{page + 1}:{int(hd_only)}:{mode}"})
    if nav_row:
        kb_rows.append(nav_row)

    filter_row = [
        {
            "text": "✅ 仅1080p+" if hd_only else "🔍 仅看1080p+",
            "callback_data": f"p:0:{int(not hd_only)}:{mode}",
        },
        {
            "text": "⚡ 切全网混合" if mode == "local_only" else "⚡ 切本地极速",
            "callback_data": f"p:0:{int(hd_only)}:{'hybrid' if mode == 'local_only' else 'local_only'}",
        },
    ]
    kb_rows.append(filter_row)

    if web_app_url and web_app_url.startswith("https://"):
        kb_rows.append([{"text": "📱 打开极简大图搜视频面板", "web_app": {"url": web_app_url}}])

    return "\n".join(lines), {"inline_keyboard": kb_rows}


class PrivateTelegramBotService:
    """Private Telegram Bot supporting Cloud Webhook, Local Polling, Inline Mode & Direct Video Playback."""

    def __init__(
        self,
        config_manager: ConfigManager,
        db: Database,
        engine: HybridSearchEngine,
        tg_manager: Optional[TelegramMTProtoManager] = None,
        get_web_urls: Optional[Callable[[], tuple[Optional[str], Optional[str]]]] = None,
        get_webhook_secret: Optional[Callable[[], str]] = None,
    ) -> None:
        self.config_manager = config_manager
        self.db = db
        self.engine = engine
        self.tg_manager = tg_manager
        self.get_web_urls = get_web_urls
        self.get_webhook_secret = get_webhook_secret
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._webhook_active = False
        self._offset = 0
        self._last_query: dict[int, str] = {}

    @property
    def is_running(self) -> bool:
        return self._webhook_active or (self._running and self._task is not None and not self._task.done())

    @property
    def is_webhook_mode(self) -> bool:
        cfg = self.config_manager.config
        return bool(cfg.cloud.cloud_mode and cfg.cloud.public_base_url.startswith("https://"))

    def _current_web_urls(self) -> tuple[Optional[str], Optional[str]]:
        if self.get_web_urls:
            return self.get_web_urls()
        return None, None

    async def start(self) -> None:
        await self.stop()
        cfg = self.config_manager.config
        if not cfg.bot.is_ready:
            return

        asyncio.create_task(self._configure_bot_ui_and_transport())

        if self.is_webhook_mode:
            self._webhook_active = True
            self._running = True
        else:
            self._webhook_active = False
            self._running = True
            self._task = asyncio.create_task(self._poll_loop())

    async def _configure_bot_ui_and_transport(self) -> None:
        cfg = self.config_manager.config
        if not cfg.bot.is_ready:
            return
        token = cfg.bot.bot_token.strip()
        owner_id = cfg.bot.owner_user_id
        proxy_url = cfg.proxy.to_httpx_url()
        public_url, _ = self._current_web_urls()

        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=15.0) as client:
                await self._api_call(
                    client,
                    token,
                    "setMyCommands",
                    {
                        "commands": [
                            {"command": "web", "description": "打开内置搜视频界面"},
                            {"command": "addchannel", "description": "添加公开频道源 (@频道名)"},
                            {"command": "scan", "description": "扫描频道沉淀视频"},
                            {"command": "stats", "description": "查看索引库统计"},
                            {"command": "myid", "description": "查看我的数字 User ID"},
                            {"command": "help", "description": "使用帮助"},
                        ]
                    },
                )

                if public_url and public_url.startswith("https://"):
                    # Set global default bottom-left Mini App button so it appears IMMEDIATELY in Telegram!
                    await self._api_call(
                        client,
                        token,
                        "setChatMenuButton",
                        {
                            "menu_button": {
                                "type": "web_app",
                                "text": "🎬 搜视频",
                                "web_app": {"url": public_url},
                            },
                        },
                    )
                    if owner_id:
                        await self._api_call(
                            client,
                            token,
                            "setChatMenuButton",
                            {
                                "chat_id": int(owner_id),
                                "menu_button": {
                                    "type": "web_app",
                                    "text": "🎬 搜视频",
                                    "web_app": {"url": public_url},
                                },
                            },
                        )

                if self.is_webhook_mode:
                    webhook_url = f"{cfg.cloud.public_base_url.rstrip('/')}/api/bot/webhook"
                    payload = {
                        "url": webhook_url,
                        "allowed_updates": ["message", "callback_query", "inline_query"],
                    }
                    if self.get_webhook_secret:
                        payload["secret_token"] = self.get_webhook_secret()
                    res = await self._api_call(client, token, "setWebhook", payload)
                    logger.info("Configured Telegram Bot Webhook %s -> ok=%s", webhook_url, res.get("ok"))
                else:
                    await self._api_call(client, token, "deleteWebhook", {"drop_pending_updates": False})
        except Exception as exc:
            logger.warning("Bot UI/transport configuration skipped: %s", exc)

    async def stop(self) -> None:
        self._running = False
        self._webhook_active = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._task = None

    async def _api_call(self, client: httpx.AsyncClient, token: str, method: str, payload: dict) -> dict:
        resp = await client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload)
        return resp.json()

    async def process_webhook_update(self, upd: dict) -> bool:
        """Process a single incoming Telegram Webhook update safely."""
        cfg = self.config_manager.config
        if not cfg.bot.is_ready:
            return False
        token = cfg.bot.bot_token.strip()
        owner_id = cfg.bot.owner_user_id
        proxy_url = cfg.proxy.to_httpx_url()
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=30.0) as client:
                await self._handle_update(client, token, owner_id, upd)
            return True
        except Exception as exc:
            logger.warning("Webhook update handling error: %s", exc)
            return False

    async def notify_tunnel_ready(self, public_url: str, magic_url: str, passcode: str) -> None:
        cfg = self.config_manager.config
        if not cfg.bot.is_ready or not cfg.remote.notify_bot_on_tunnel:
            return
        token = cfg.bot.bot_token.strip()
        owner_id = int(cfg.bot.owner_user_id)
        proxy_url = cfg.proxy.to_httpx_url()
        kb_rows = []
        if public_url.startswith("https://"):
            kb_rows.append([{"text": "📱 在 Telegram 内一键打开 (Mini App)", "web_app": {"url": public_url}}])
            kb_rows.append([{"text": "🌐 在手机浏览器免密打开", "url": magic_url}])
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=15.0) as client:
                await self._api_call(
                    client,
                    token,
                    "setChatMenuButton",
                    {
                        "chat_id": owner_id,
                        "menu_button": {
                            "type": "web_app",
                            "text": "🎬 搜视频",
                            "web_app": {"url": public_url},
                        },
                    },
                )
                await self._api_call(
                    client,
                    token,
                    "sendMessage",
                    {
                        "chat_id": owner_id,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                        "text": (
                            "🌍 <b>TG Video Finder 跨网公网通道已上线！</b>\n\n"
                            f"🔗 公网地址：<code>{html.escape(public_url)}</code>\n"
                            f"🔑 访问口令：<code>{html.escape(passcode)}</code>\n\n"
                            "点下方按钮或左下角「🎬 搜视频」即可直接跨网络使用。"
                        ),
                        "reply_markup": {"inline_keyboard": kb_rows} if kb_rows else None,
                    },
                )
        except Exception as exc:
            logger.warning("Failed to push tunnel URL to Telegram Bot: %s", exc)

    async def _poll_loop(self) -> None:
        cfg = self.config_manager.config
        token = cfg.bot.bot_token.strip()
        owner_id = cfg.bot.owner_user_id
        proxy_url = cfg.proxy.to_httpx_url()

        async with httpx.AsyncClient(proxy=proxy_url, timeout=35.0) as client:
            while self._running:
                try:
                    data = await self._api_call(
                        client,
                        token,
                        "getUpdates",
                        {
                            "offset": self._offset,
                            "timeout": 25,
                            "allowed_updates": ["message", "callback_query", "inline_query"],
                        },
                    )
                    if not data.get("ok"):
                        await asyncio.sleep(5)
                        continue
                    for upd in data.get("result", []):
                        self._offset = upd["update_id"] + 1
                        await self._handle_update(client, token, owner_id, upd)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("Bot polling error: %s", exc)
                    await asyncio.sleep(4)

    async def _handle_update(self, client: httpx.AsyncClient, token: str, owner_id: Optional[int], upd: dict) -> None:
        can_forward = bool(self.tg_manager and await self.tg_manager.is_ready())

        def _is_allowed(sender_id: Optional[int]) -> bool:
            if owner_id is None:
                return sender_id is not None
            return sender_id == int(owner_id)

        # --- 1. Inline Mode (@your_bot 关键词 in ANY Telegram chat on Android/iPhone/iPad!) ---
        if "inline_query" in upd:
            iq = upd["inline_query"]
            sender = (iq.get("from") or {}).get("id")
            iq_id = iq.get("id")
            if not _is_allowed(sender) or not iq_id:
                if iq_id:
                    await self._api_call(client, token, "answerInlineQuery", {"inline_query_id": iq_id, "results": [], "cache_time": 5})
                return
            q = (iq.get("query") or "").strip()
            res = await self.engine.search(SearchRequest(query=q, mode="local_only" if not q else "hybrid", limit=15))
            articles = []
            for v in res.items[:15]:
                title_raw = (v.caption or v.file_name or f"视频 #{v.message_id}").replace("\n", " ").strip()
                hit_tag = f"命中率 {int(v.keyword_hit_rate)}%" if v.total_keyword_count else f"{int(v.fuzzy_score)}分"
                desc = f"{hit_tag} · {_format_duration(v.duration_sec)} · {v.resolution_label} · @{v.channel_username}"
                articles.append(
                    {
                        "type": "article",
                        "id": f"{v.channel_username}_{v.message_id}",
                        "title": title_raw[:64],
                        "description": desc,
                        "input_message_content": {
                            "message_text": f"🎬 <b>{html.escape(title_raw[:120])}</b>\n🎯 {html.escape(desc)}\n🔗 {v.web_url}",
                            "parse_mode": "HTML",
                        },
                        "reply_markup": {
                            "inline_keyboard": [[{"text": "▶ 打开原视频观看", "url": v.web_url}]]
                        },
                    }
                )
            await self._api_call(
                client,
                token,
                "answerInlineQuery",
                {"inline_query_id": iq_id, "results": articles, "cache_time": 10, "is_personal": True},
            )
            return

        # --- 2. Direct Chat Message ---
        if "message" in upd:
            msg = upd["message"]
            sender = (msg.get("from") or {}).get("id")
            chat_id = (msg.get("chat") or {}).get("id")
            if not _is_allowed(sender) or not chat_id:
                return
            text = (msg.get("text") or "").strip()
            if not text:
                return

            if text.startswith("/myid"):
                await self._api_call(
                    client,
                    token,
                    "sendMessage",
                    {"chat_id": chat_id, "parse_mode": "HTML", "text": f"您的 Telegram 数字 ID：<code>{sender}</code>"},
                )
                return

            public_url, magic_url = self._current_web_urls()
            miniapp_url = public_url if (public_url and public_url.startswith("https://")) else None

            if text.startswith("/start") or text.startswith("/help"):
                kb = []
                if miniapp_url:
                    kb.append([{"text": "📱 打开极简大图搜视频面板 (免密)", "web_app": {"url": miniapp_url}}])
                    if magic_url:
                        kb.append([{"text": "🌐 在手机浏览器中打开 / 安装桌面图标", "url": magic_url}])
                await self._api_call(
                    client,
                    token,
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "parse_mode": "HTML",
                        "text": (
                            "🎬 <b>TG Video Finder 专属搜视频机器人</b>\n\n"
                            "Android / iPhone / iPad 全端同步！直接发送任意模糊关键词（简繁、错别字、拼音、乱序），结果自动<b>按关键词命中率从高到低排序</b>，支持<b>页内直接播放原视频</b>、<b>原频道观看</b>或<b>一键存收藏夹</b>！\n\n"
                            "<b>常用命令：</b>\n"
                            "• 直接发词：<code>猫咪 搞笑 4k</code> 或 <code>gaoxiao</code>\n"
                            "• 点左下角 <b>「🎬 搜视频」</b> 或发 <code>/web</code> 打开极简大图界面\n"
                            "• <code>/addchannel @频道名</code> — 添加种子公开频道\n"
                            "• <code>/scan</code> — 扫描所有种子频道沉淀视频\n"
                            "• <code>/stats</code> — 查看本地索引库统计"
                        ),
                        **({"reply_markup": {"inline_keyboard": kb}} if kb else {}),
                    },
                )
                return

            if text.startswith("/web"):
                if miniapp_url:
                    passcode = self.config_manager.config.remote.access_passcode
                    kb = [[{"text": "📱 在 Telegram 内免密直接打开", "web_app": {"url": miniapp_url}}]]
                    if magic_url:
                        kb.append([{"text": "🌐 在手机浏览器打开（可添加到桌面）", "url": magic_url}])
                    await self._api_call(
                        client,
                        token,
                        "sendMessage",
                        {
                            "chat_id": chat_id,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                            "text": (
                                "🌍 <b>极简搜视频网页入口</b>\n"
                                f"🔗 固定网址：<code>{html.escape(miniapp_url)}</code>\n"
                                f"🔑 浏览器口令：<code>{html.escape(passcode)}</code>（Telegram 内点第一个按钮免密直进）"
                            ),
                            "reply_markup": {"inline_keyboard": kb},
                        },
                    )
                else:
                    await self._api_call(
                        client,
                        token,
                        "sendMessage",
                        {"chat_id": chat_id, "text": "当前未配置公网 HTTPS 地址，但您可直接在这里发关键词搜索视频！"},
                    )
                return

            if text.startswith("/stats"):
                st = await self.db.get_stats()
                await self._api_call(
                    client,
                    token,
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "parse_mode": "HTML",
                        "text": (
                            f"📊 <b>索引库统计</b>\n"
                            f"• 已收录公开视频：<b>{st['total_videos']}</b> 条\n"
                            f"• 已知公开频道：<b>{st['total_channels']}</b> 个\n"
                            f"• 种子频道源：<b>{st['seed_channels']}</b> 个"
                        ),
                    },
                )
                return

            if text.startswith("/addchannel"):
                parts = text.split(maxsplit=1)
                if len(parts) < 2:
                    await self._api_call(
                        client,
                        token,
                        "sendMessage",
                        {"chat_id": chat_id, "text": "用法：/addchannel @频道用户名 或 t.me/频道链接"},
                    )
                    return
                try:
                    info = await self.db.upsert_channel(parts[1], is_seed=True)
                    reply = f"✅ 已添加种子公开频道：@{info.username}"
                except Exception as exc:
                    reply = f"❌ 添加失败：{exc}"
                await self._api_call(client, token, "sendMessage", {"chat_id": chat_id, "text": reply})
                return

            if text.startswith("/scan"):
                status = await self.engine.start_channel_scan(ScanRequest(pages_per_channel=3))
                await self._api_call(
                    client,
                    token,
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"🔄 已启动后台频道扫描，共 {status.total_channels} 个频道。稍后可用 /stats 查看新增视频数。",
                    },
                )
                return

            # Normal fuzzy video search
            self._last_query[chat_id] = text
            searching = await self._api_call(
                client,
                token,
                "sendMessage",
                {"chat_id": chat_id, "text": f"🔎 正在全网模糊搜索「{text}」…"},
            )
            msg_id = (searching.get("result") or {}).get("message_id")
            try:
                res = await self.engine.search(SearchRequest(query=text, mode="hybrid", limit=40))
                body, markup = _format_results_message(
                    text, res.items, page=0, hd_only=False, mode="hybrid", web_app_url=miniapp_url, can_forward=can_forward
                )
            except Exception as exc:
                body = f"❌ 搜索暂时遇到异常：{html.escape(str(exc))}\n请稍后重试。"
                markup = None

            payload = {
                "chat_id": chat_id,
                "text": body,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if markup:
                payload["reply_markup"] = markup
            if msg_id:
                await self._api_call(client, token, "editMessageText", {**payload, "message_id": msg_id})
            else:
                await self._api_call(client, token, "sendMessage", payload)

        # --- 3. Inline Button Callbacks (Pagination / Filter / Forward to Saved Messages) ---
        elif "callback_query" in upd:
            cb = upd["callback_query"]
            sender = (cb.get("from") or {}).get("id")
            if not _is_allowed(sender):
                return
            cb_id = cb["id"]
            data_str = cb.get("data", "")
            msg = cb.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            msg_id = msg.get("message_id")

            # Forward original video straight to user's Telegram Saved Messages
            if data_str.startswith("fwd:"):
                parts = data_str.split(":", 2)
                if len(parts) == 3 and self.tg_manager:
                    ok = await self.tg_manager.forward_video_to_saved(parts[1], int(parts[2]))
                    toast_txt = "✅ 原视频已秒发到您的 Telegram「收藏夹 (Saved Messages)」，直接去点开播放吧！" if ok else "⚠️ 转发失败，请直接点击「原频道看」播放。"
                    await self._api_call(
                        client,
                        token,
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": toast_txt, "show_alert": True},
                    )
                    return

            await self._api_call(client, token, "answerCallbackQuery", {"callback_query_id": cb_id})
            if not chat_id or not msg_id or not data_str.startswith("p:"):
                return
            parts = data_str.split(":")
            if len(parts) != 4:
                return
            page = int(parts[1])
            hd_only = bool(int(parts[2]))
            mode = parts[3] if parts[3] in ("hybrid", "local_only") else "hybrid"
            query = self._last_query.get(chat_id, "")
            if not query:
                return
            public_url, _ = self._current_web_urls()
            miniapp_url = public_url if (public_url and public_url.startswith("https://")) else None
            flt = SearchFilter(min_resolution=1080 if hd_only else None, include_unknown_meta=not hd_only)
            res = await self.engine.search(SearchRequest(query=query, mode=mode, limit=40, filters=flt))
            body, markup = _format_results_message(
                query, res.items, page=page, hd_only=hd_only, mode=mode, web_app_url=miniapp_url, can_forward=can_forward
            )
            await self._api_call(
                client,
                token,
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "text": body,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "reply_markup": markup,
                },
            )
