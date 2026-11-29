from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import io
import os
from pathlib import Path
import socket
import time
from typing import Any, Optional
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel
import re
import segno

from app.auth import AuthManager, COOKIE_NAME, SESSION_MAX_AGE
from app.bot_service import PrivateTelegramBotService
from app.cloud_sync import CloudSyncManager
from app.config import ConfigManager, IS_VERCEL, ProxyConfig, generate_passcode
from app.db import Database
from app.models import (
    ChannelAddRequest,
    ChannelInfo,
    ProxyTestResult,
    ScanRequest,
    ScanStatus,
    SearchRequest,
    SearchResponse,
    TgSendCodeRequest,
    TgStatusResponse,
    TgVerifyRequest,
)
from app.scheduler import AutoMaintenanceScheduler
from app.search_engine import HybridSearchEngine
from app.sources.telegram_mtproto import TelegramMTProtoManager
from app.sources.web_channel import USER_AGENT
from app.tunnel import CloudflareTunnelManager, TunnelStatus
from app.wizard import DeployProgress, NetworkDetectResult, SetupWizardService, translate_tg_error

STATIC_DIR = Path(__file__).resolve().parent / "static"

AUTH_EXEMPT_API_PATHS = {
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/telegram",
    "/api/auth/logout",
    "/api/bot/webhook",
}


class LoginRequest(BaseModel):
    passcode: str


class TelegramAuthRequest(BaseModel):
    init_data: str


class WizardTgSendRequest(BaseModel):
    api_id: int
    api_hash: str
    phone: str


class WizardBotVerifyRequest(BaseModel):
    bot_token: str
    owner_user_id: Optional[int] = None


class WizardDeployRequest(BaseModel):
    hf_token: str
    space_name: str = "tg-video-finder"
    passcode: str = ""
    seed_channels: str = ""


def detect_lan_ip() -> str:
    """Detect primary LAN IPv4 address for local Wi-Fi access."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def create_app(
    config_manager: Optional[ConfigManager] = None,
    db: Optional[Database] = None,
    auto_start_tunnel: Optional[bool] = None,
    enable_scheduler: bool = True,
) -> FastAPI:
    cfg_mgr = config_manager or ConfigManager()
    database = db or Database()
    auth_mgr = AuthManager(cfg_mgr)
    cloud_sync = CloudSyncManager(cfg_mgr)
    tg_mgr = TelegramMTProtoManager(cfg_mgr)
    engine = HybridSearchEngine(cfg_mgr, database, tg_mgr)
    scheduler = AutoMaintenanceScheduler(database, engine, cloud_sync)
    wizard_svc = SetupWizardService(cfg_mgr, tg_mgr)

    tunnel_mgr: CloudflareTunnelManager
    bot_svc: PrivateTelegramBotService

    def _effective_public_url() -> Optional[str]:
        if cfg_mgr.config.cloud.public_base_url:
            return cfg_mgr.config.cloud.public_base_url.rstrip("/")
        return tunnel_mgr.public_url

    def _build_magic_url(base_url: Optional[str]) -> Optional[str]:
        if not base_url or not base_url.startswith("http"):
            return None
        token = quote(auth_mgr.create_magic_token(), safe="")
        return f"{base_url.rstrip('/')}/auth/magic?token={token}"

    def _get_web_urls() -> tuple[Optional[str], Optional[str]]:
        pub = _effective_public_url()
        return pub, _build_magic_url(pub)

    bot_svc = PrivateTelegramBotService(
        cfg_mgr,
        database,
        engine,
        tg_manager=tg_mgr,
        get_web_urls=_get_web_urls,
        get_webhook_secret=auth_mgr.webhook_secret_token,
    )

    async def _on_tunnel_ready(public_url: str) -> None:
        magic = _build_magic_url(public_url) or public_url
        await bot_svc.notify_tunnel_ready(public_url, magic, cfg_mgr.config.remote.access_passcode)

    tunnel_mgr = CloudflareTunnelManager(cfg_mgr, on_url_ready=_on_tunnel_ready)

    def _is_https_request(request: Request) -> bool:
        return (
            request.url.scheme == "https"
            or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
            or cfg_mgr.config.cloud.cloud_mode
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 1. Restore optional HF Dataset DB before opening SQLite
        await cloud_sync.restore_db_if_configured(database.path)
        await database.init()
        # 2. Always ensure env SEED_CHANNELS exist
        await cloud_sync.seed_channels_from_env(database)

        if cfg_mgr.config.bot.is_ready:
            await bot_svc.start()

        if enable_scheduler and not IS_VERCEL:
            await scheduler.start()

        should_tunnel = (
            auto_start_tunnel
            if auto_start_tunnel is not None
            else (
                cfg_mgr.config.remote.auto_start_tunnel
                and not cfg_mgr.config.cloud.cloud_mode
                and os.environ.get("TGVF_SKIP_LOCAL_TUNNEL") != "1"
            )
        )
        bg_tunnel_task: Optional[asyncio.Task] = None
        if should_tunnel:
            bg_tunnel_task = asyncio.create_task(tunnel_mgr.start())
        yield
        if bg_tunnel_task and not bg_tunnel_task.done():
            bg_tunnel_task.cancel()
        await scheduler.stop()
        await tunnel_mgr.stop()
        await bot_svc.stop()
        await tg_mgr.disconnect()
        await database.close()

    app = FastAPI(
        title="TG Video Finder",
        description="Telegram 公开视频一键模糊搜索引擎（Android / iPhone / iPad 终身云端版）",
        version="2.0.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def remote_auth_middleware(request: Request, call_next):
        if database._conn is None:
            await database.init()
            await cloud_sync.seed_channels_from_env(database)
        path = request.url.path
        if path.startswith("/api/") and path not in AUTH_EXEMPT_API_PATHS:
            if not auth_mgr.is_request_authorized(request):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "REMOTE_AUTH_REQUIRED", "message": "远程访问需先输入访问口令或从 Telegram 机器人打开"},
                )
        return await call_next(request)

    app.state.config_manager = cfg_mgr
    app.state.db = database
    app.state.auth_manager = auth_mgr
    app.state.cloud_sync = cloud_sync
    app.state.tg_manager = tg_mgr
    app.state.engine = engine
    app.state.bot_service = bot_svc
    app.state.tunnel_manager = tunnel_mgr
    app.state.wizard_service = wizard_svc

    # --- Visual 4-Step Cloud Setup Wizard Endpoints (Local PC Only) ---
    @app.get("/api/wizard/state")
    async def api_wizard_state() -> dict:
        cfg = cfg_mgr.config
        tg_st = await tg_mgr.status(bot_running=bot_svc.is_running)
        return {
            "proxy_enabled": cfg.proxy.enabled,
            "proxy_url": cfg.proxy.to_httpx_url(),
            "api_id": cfg.telegram.api_id,
            "has_api_hash": bool(cfg.telegram.api_hash),
            "tg_authorized": tg_st.authorized,
            "tg_user_display": tg_st.user_display,
            "tg_user_id": tg_st.user_id or cfg.bot.owner_user_id,
            "has_string_session": bool(cfg.telegram.string_session),
            "has_bot_token": bool(cfg.bot.bot_token),
            "bot_username": wizard_svc._bot_username_cache,
            "owner_user_id": cfg.bot.owner_user_id or tg_st.user_id,
            "access_passcode": cfg.remote.access_passcode,
            "seed_channels": ",".join(cfg.cloud.seed_channels),
            "deploy": wizard_svc.deploy_progress.model_dump(),
        }

    @app.post("/api/wizard/auto-network", response_model=NetworkDetectResult)
    async def api_wizard_auto_network() -> NetworkDetectResult:
        return await wizard_svc.auto_detect_network()

    @app.post("/api/wizard/tg/send-code")
    async def api_wizard_tg_send_code(req: WizardTgSendRequest) -> dict:
        cfg_mgr.update({"telegram": {"api_id": req.api_id, "api_hash": req.api_hash.strip()}})
        await tg_mgr.reconnect()
        try:
            msg = await tg_mgr.send_code(req.phone)
            return {"ok": True, "message": f"{msg}（请打开手机/电脑 Telegram 查看「Telegram」官方对话里的 5 位数字）"}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=translate_tg_error(exc))

    @app.post("/api/wizard/tg/verify")
    async def api_wizard_tg_verify(req: TgVerifyRequest) -> dict:
        try:
            st = await tg_mgr.verify_code(req.phone, req.code, req.password)
            sess_str = await tg_mgr.export_string_session()
            upd: dict[str, Any] = {"telegram": {"string_session": sess_str}}
            if st.user_id:
                upd["bot"] = {"owner_user_id": st.user_id}
            cfg_mgr.update(upd)
            return {
                "ok": True,
                "user_display": st.user_display,
                "user_id": st.user_id,
                "has_string_session": True,
                "message": f"登录成功！账号：{st.user_display}，永久云端会话串已自动保存！",
            }
        except ValueError as exc:
            if str(exc) == "NEED_2FA_PASSWORD":
                raise HTTPException(status_code=401, detail="NEED_2FA_PASSWORD")
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=translate_tg_error(exc))

    @app.post("/api/wizard/bot/verify")
    async def api_wizard_bot_verify(req: WizardBotVerifyRequest) -> dict:
        try:
            return await wizard_svc.verify_bot(req.bot_token, req.owner_user_id)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/wizard/bot/ping")
    async def api_wizard_bot_ping() -> dict:
        try:
            return await wizard_svc.ping_bot()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/wizard/deploy/hf", response_model=DeployProgress)
    async def api_wizard_deploy_hf(req: WizardDeployRequest) -> DeployProgress:
        try:
            return await wizard_svc.start_hf_deploy(
                hf_token=req.hf_token,
                space_name=req.space_name,
                passcode=req.passcode,
                seed_channels=req.seed_channels,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/wizard/deploy/status", response_model=DeployProgress)
    async def api_wizard_deploy_status() -> DeployProgress:
        return wizard_svc.deploy_progress

    # --- Health Check (Unauthenticated for Cloud Probes & Keep-Alive) ---
    @app.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "cloud_mode": cfg_mgr.config.cloud.cloud_mode,
            "bot_running": bot_svc.is_running,
        }

    # --- Telegram Bot Webhook Endpoint (Cloud Mode) ---
    @app.post("/api/bot/webhook")
    async def api_bot_webhook(request: Request) -> dict:
        expected = auth_mgr.webhook_secret_token()
        provided = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not provided or not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
        upd = await request.json()
        if IS_VERCEL:
            await bot_svc.process_webhook_update(upd)
        else:
            asyncio.create_task(bot_svc.process_webhook_update(upd))
        return {"ok": True}

    # --- Remote & Telegram Mini App Auth Endpoints ---
    @app.get("/api/auth/status")
    async def api_auth_status(request: Request) -> dict:
        return {
            "authorized": auth_mgr.is_request_authorized(request),
            "is_remote": auth_mgr.is_remote_request(request),
            "require_auth_remote": cfg_mgr.config.remote.require_auth_remote,
            "cloud_mode": cfg_mgr.config.cloud.cloud_mode,
            "public_base_url": _effective_public_url(),
            "bot_configured": cfg_mgr.config.bot.is_ready,
        }

    @app.post("/api/auth/telegram")
    async def api_auth_telegram(req: TelegramAuthRequest, request: Request) -> JSONResponse:
        uid = auth_mgr.verify_telegram_init_data(req.init_data)
        if uid is None:
            raise HTTPException(status_code=401, detail="Telegram 身份校验未通过（仅限机器人主人访问）")
        token = auth_mgr.create_session_token()
        resp = JSONResponse({"ok": True, "user_id": uid, "message": "Telegram 本人身份静默解锁成功"})
        resp.set_cookie(
            key=COOKIE_NAME,
            value=token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/api/auth/login")
    async def api_auth_login(req: LoginRequest, request: Request) -> JSONResponse:
        if not auth_mgr.verify_passcode(req.passcode):
            raise HTTPException(status_code=401, detail="访问口令错误，请核对您的访问口令")
        token = auth_mgr.create_session_token()
        resp = JSONResponse({"ok": True, "message": "解锁成功"})
        resp.set_cookie(
            key=COOKIE_NAME,
            value=token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/api/auth/logout")
    async def api_auth_logout() -> JSONResponse:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(key=COOKIE_NAME, path="/")
        return resp

    @app.get("/auth/magic")
    async def auth_magic_login(request: Request, token: str = Query(default="")) -> RedirectResponse:
        if not auth_mgr.verify_magic_token(token):
            return RedirectResponse(url="/?auth_error=1", status_code=302)
        session_token = auth_mgr.create_session_token()
        resp = RedirectResponse(url="/", status_code=302)
        resp.set_cookie(
            key=COOKIE_NAME,
            value=session_token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            secure=_is_https_request(request),
            samesite="lax",
            path="/",
        )
        return resp

    @app.post("/api/remote/regenerate-passcode")
    async def api_regenerate_passcode() -> dict:
        new_code = generate_passcode()
        cfg_mgr.update({"remote": {"access_passcode": new_code}})
        return {"ok": True, "access_passcode": new_code}

    # --- Public HTTPS Tunnel Endpoints (Local Mode) ---
    @app.get("/api/tunnel/status", response_model=TunnelStatus)
    async def api_tunnel_status() -> TunnelStatus:
        return tunnel_mgr.status()

    @app.post("/api/tunnel/start", response_model=TunnelStatus)
    async def api_tunnel_start() -> TunnelStatus:
        return await tunnel_mgr.start()

    @app.post("/api/tunnel/stop", response_model=TunnelStatus)
    async def api_tunnel_stop() -> TunnelStatus:
        return await tunnel_mgr.stop()

    # --- Direct Original Video Playback (HTTP 206 Range Streaming), Thumbnails & Forward ---
    @app.get("/api/video/stream/{username}/{message_id}")
    async def api_video_stream(username: str, message_id: int, request: Request):
        range_hdr = request.headers.get("range", "")

        # 1. Prefer direct MTProto Range streaming (works for ANY public channel video, full seeking on iOS/Android!)
        info = await tg_mgr.get_video_stream_info(username, message_id)
        if info is not None:
            doc, total_size, mime_type = info
            if total_size > 0:
                start = 0
                end = total_size - 1
                status_code = 200
                m = re.match(r"bytes=(\d*)-(\d*)", range_hdr.strip())
                if m:
                    s_str, e_str = m.group(1), m.group(2)
                    if s_str:
                        start = int(s_str)
                        end = int(e_str) if e_str else min(total_size - 1, start + 2 * 1024 * 1024 - 1)
                    elif e_str:
                        suffix = int(e_str)
                        start = max(0, total_size - suffix)
                        end = total_size - 1
                    if start >= total_size or start > end:
                        raise HTTPException(
                            status_code=416,
                            detail="Requested Range Not Satisfiable",
                            headers={"Content-Range": f"bytes */{total_size}"},
                        )
                    end = min(end, total_size - 1)
                    status_code = 206

                content_length = end - start + 1
                headers = {
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(content_length),
                    "Cache-Control": "private, max-age=3600",
                }
                if status_code == 206:
                    headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"

                return StreamingResponse(
                    tg_mgr.iter_video_chunks(doc, offset=start, length=content_length),
                    status_code=status_code,
                    media_type=mime_type,
                    headers=headers,
                )

        # 2. Fallback: stream via cached direct_video_url from t.me/s/ public preview (when MTProto not logged in)
        cached = await database.get_video(username, message_id)
        if cached and cached.direct_video_url:
            proxy_url = cfg_mgr.config.proxy.to_httpx_url()
            req_headers = {"User-Agent": USER_AGENT}
            if range_hdr:
                req_headers["Range"] = range_hdr
            client = httpx.AsyncClient(proxy=proxy_url, follow_redirects=True, timeout=30.0)
            try:
                upstream = await client.send(
                    client.build_request("GET", cached.direct_video_url, headers=req_headers),
                    stream=True,
                )
                if upstream.status_code in (200, 206):
                    resp_headers = {"Accept-Ranges": "bytes"}
                    for h in ("content-length", "content-range"):
                        if h in upstream.headers:
                            resp_headers[h.title()] = upstream.headers[h]
                    media_type = upstream.headers.get("content-type", "video/mp4")

                    async def _proxy_stream():
                        try:
                            async for chunk in upstream.aiter_bytes(chunk_size=131072):
                                yield chunk
                        finally:
                            await upstream.aclose()
                            await client.aclose()

                    return StreamingResponse(
                        _proxy_stream(),
                        status_code=upstream.status_code,
                        media_type=media_type,
                        headers=resp_headers,
                    )
                await upstream.aclose()
            except Exception:
                pass
            await client.aclose()

        raise HTTPException(
            status_code=404,
            detail="无法直接流式拉取该视频，请点击「在 Telegram 打开」直接观看原视频",
        )

    @app.get("/api/video/thumb/{username}/{message_id}")
    async def api_video_thumb(username: str, message_id: int):
        data = await tg_mgr.download_video_thumbnail(username, message_id)
        if not data:
            raise HTTPException(status_code=404, detail="Thumbnail unavailable")
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.post("/api/video/forward/{username}/{message_id}")
    async def api_video_forward(username: str, message_id: int) -> dict:
        ok = await tg_mgr.forward_video_to_saved(username, message_id)
        if not ok:
            raise HTTPException(status_code=400, detail="转发失败（需要登录 Telegram 官方接口），请直接点击在 Telegram 打开")
        return {"ok": True, "message": "原视频已转发至您的 Telegram 收藏夹 (Saved Messages)"}

    # --- Core Search ---
    @app.post("/api/search", response_model=SearchResponse)
    async def api_search(req: SearchRequest) -> SearchResponse:
        return await engine.search(req)

    @app.get("/api/history")
    async def api_get_history(limit: int = Query(default=20, ge=1, le=50)) -> list[dict]:
        return await database.get_history(limit=limit)

    @app.delete("/api/history")
    async def api_clear_history() -> dict:
        await database.clear_history()
        return {"ok": True}

    # --- Channel Sources & Deep Scanner ---
    @app.get("/api/channels", response_model=list[ChannelInfo])
    async def api_list_channels(seed_only: bool = False) -> list[ChannelInfo]:
        return await database.list_channels(seed_only=seed_only)

    @app.post("/api/channels", response_model=ChannelInfo)
    async def api_add_channel(req: ChannelAddRequest) -> ChannelInfo:
        try:
            info = await database.upsert_channel(req.username, title=req.title, is_seed=req.is_seed)
            asyncio.create_task(cloud_sync.backup_db_if_configured(database.path))
            return info
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/channels/{username}")
    async def api_delete_channel(username: str) -> dict:
        deleted = await database.delete_channel(username)
        if not deleted:
            raise HTTPException(status_code=404, detail="频道不存在")
        asyncio.create_task(cloud_sync.backup_db_if_configured(database.path))
        return {"ok": True}

    @app.post("/api/channels/scan", response_model=ScanStatus)
    async def api_start_scan(req: ScanRequest) -> ScanStatus:
        st = await engine.start_channel_scan(req)
        if cloud_sync.is_backup_configured:
            async def _backup_when_done() -> None:
                while engine.scan_status.running:
                    await asyncio.sleep(2.0)
                await cloud_sync.backup_db_if_configured(database.path)
            asyncio.create_task(_backup_when_done())
        return st

    @app.get("/api/channels/scan/status", response_model=ScanStatus)
    async def api_scan_status() -> ScanStatus:
        return engine.scan_status

    # --- Configuration & Proxy ---
    @app.get("/api/config")
    async def api_get_config() -> dict[str, Any]:
        return cfg_mgr.masked_dict()

    @app.put("/api/config")
    async def api_update_config(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            cfg_mgr.update(payload)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"配置格式错误：{exc}")
        await tg_mgr.reconnect()
        await bot_svc.start() if cfg_mgr.config.bot.is_ready else await bot_svc.stop()
        return cfg_mgr.masked_dict()

    @app.post("/api/proxy/test", response_model=ProxyTestResult)
    async def api_test_proxy(proxy_override: Optional[ProxyConfig] = None) -> ProxyTestResult:
        pcfg = proxy_override if proxy_override is not None else cfg_mgr.config.proxy
        proxy_url = pcfg.to_httpx_url()
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=10.0,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                resp = await client.get("https://t.me/s/telegram")
                ms = int((time.perf_counter() - t0) * 1000)
                ok = resp.status_code == 200
                return ProxyTestResult(
                    ok=ok,
                    proxy_url=f"{pcfg.scheme}://{pcfg.host}:{pcfg.port}" if pcfg.enabled else None,
                    tme_reachable=ok,
                    latency_ms=ms,
                    message=f"连接 t.me 成功（耗时 {ms}ms）" if ok else f"HTTP 状态码 {resp.status_code}",
                )
        except Exception as exc:
            return ProxyTestResult(
                ok=False,
                proxy_url=f"{pcfg.scheme}://{pcfg.host}:{pcfg.port}" if pcfg.enabled else None,
                tme_reachable=False,
                latency_ms=None,
                message=f"无法访问 t.me：{type(exc).__name__}: {exc}",
            )

    # --- Telegram Official Auth ---
    @app.get("/api/tg/status", response_model=TgStatusResponse)
    async def api_tg_status() -> TgStatusResponse:
        return await tg_mgr.status(bot_running=bot_svc.is_running)

    @app.post("/api/tg/auth/send-code")
    async def api_tg_send_code(req: TgSendCodeRequest) -> dict:
        try:
            msg = await tg_mgr.send_code(req.phone)
            return {"ok": True, "message": msg}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/tg/auth/verify", response_model=TgStatusResponse)
    async def api_tg_verify(req: TgVerifyRequest) -> TgStatusResponse:
        try:
            return await tg_mgr.verify_code(req.phone, req.code, req.password)
        except ValueError as exc:
            if str(exc) == "NEED_2FA_PASSWORD":
                raise HTTPException(status_code=401, detail="NEED_2FA_PASSWORD")
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/tg/logout")
    async def api_tg_logout() -> dict:
        await tg_mgr.logout()
        return {"ok": True}

    # --- Stats & Mobile QR ---
    @app.get("/api/stats")
    async def api_stats() -> dict:
        stats = await database.get_stats()
        lan_ip = detect_lan_ip()
        port = cfg_mgr.config.port
        t_stat = tunnel_mgr.status()
        eff_pub = _effective_public_url()
        magic_public = _build_magic_url(eff_pub)
        return {
            **stats,
            "cloud_mode": cfg_mgr.config.cloud.cloud_mode,
            "cloud_backup_enabled": cloud_sync.is_backup_configured,
            "lan_url": f"http://{lan_ip}:{port}",
            "local_url": f"http://127.0.0.1:{port}",
            "public_url": eff_pub,
            "magic_public_url": magic_public,
            "tailscale_url": t_stat.tailscale_url,
            "tunnel_state": "running" if (cfg_mgr.config.cloud.cloud_mode and eff_pub) else t_stat.state,
            "tunnel_error": t_stat.error,
            "access_passcode": cfg_mgr.config.remote.access_passcode,
            "bot_running": bot_svc.is_running,
            "bot_webhook_mode": bot_svc.is_webhook_mode,
            "proxy_enabled": cfg_mgr.config.proxy.enabled,
        }

    @app.get("/api/qr")
    async def api_qr(
        target: str = Query(default="auto"),
        url: Optional[str] = None,
    ) -> Response:
        t_stat = tunnel_mgr.status()
        eff_pub = _effective_public_url()
        lan_url = f"http://{detect_lan_ip()}:{cfg_mgr.config.port}"

        if url:
            qr_text = url
        elif target == "public" and eff_pub:
            qr_text = eff_pub
        elif target == "public_magic" and eff_pub:
            qr_text = _build_magic_url(eff_pub) or eff_pub
        elif target == "tailscale" and t_stat.tailscale_url:
            qr_text = t_stat.tailscale_url
        elif target == "lan":
            qr_text = lan_url
        else:
            qr_text = _build_magic_url(eff_pub) or t_stat.tailscale_url or lan_url

        qr = segno.make(qr_text, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=6, border=2, dark="#0f172a", light="#ffffff")
        return Response(content=buf.getvalue(), media_type="image/svg+xml")

    # --- Static PWA Frontend ---
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/manifest.json")
    async def manifest() -> FileResponse:
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js")
    async def service_worker() -> FileResponse:
        return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")

    @app.get("/setup")
    async def setup_wizard_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "setup.html")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app


app = create_app()
