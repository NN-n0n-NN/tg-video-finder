from __future__ import annotations

import asyncio
import os
import platform
import re
import time
import urllib.request
from typing import Any, Optional

import httpx
from pydantic import BaseModel, Field

from app.config import ConfigManager, DATA_DIR, generate_passcode
from app.sources.telegram_mtproto import TelegramMTProtoManager
from app.sources.web_channel import USER_AGENT
from setup_cloud import build_deploy_bundle


class NetworkDetectResult(BaseModel):
    ok: bool
    detected_proxy: Optional[str] = None
    scheme: str = "http"
    host: str = ""
    port: int = 0
    tg_ok: bool = False
    tg_ms: Optional[int] = None
    hf_ok: bool = False
    hf_ms: Optional[int] = None
    message: str = ""


class DeployStep(BaseModel):
    key: str
    label: str
    status: str = "pending"  # pending | running | done | error
    detail: str = ""


class DeployProgress(BaseModel):
    running: bool = False
    finished: bool = False
    success: bool = False
    permanent_url: str = ""
    space_url: str = ""
    bot_username: str = ""
    passcode: str = ""
    error: str = ""
    steps: list[DeployStep] = Field(default_factory=list)


def _parse_proxy_string(raw: str) -> Optional[tuple[str, str, int]]:
    """Parse Windows ProxyServer string like '127.0.0.1:16101' or 'http=127.0.0.1:7890;https=127.0.0.1:7890'."""
    text = (raw or "").strip()
    if not text:
        return None

    # Handle semicolon-separated protocol mappings
    chosen = text
    scheme = "http"
    if "=" in text:
        parts = {}
        for seg in text.split(";"):
            if "=" in seg:
                k, v = seg.split("=", 1)
                parts[k.strip().lower()] = v.strip()
        if "https" in parts:
            chosen = parts["https"]
            scheme = "http"
        elif "http" in parts:
            chosen = parts["http"]
            scheme = "http"
        elif "socks" in parts:
            chosen = parts["socks"]
            scheme = "socks5"

    if chosen.startswith("socks5://"):
        scheme = "socks5"
        chosen = chosen[len("socks5://") :]
    elif chosen.startswith("socks://"):
        scheme = "socks5"
        chosen = chosen[len("socks://") :]
    elif chosen.startswith("https://"):
        scheme = "http"
        chosen = chosen[len("https://") :]
    elif chosen.startswith("http://"):
        scheme = "http"
        chosen = chosen[len("http://") :]

    chosen = chosen.split("/")[0].strip()
    if ":" not in chosen:
        return None
    host, port_s = chosen.rsplit(":", 1)
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not host or port <= 0 or port > 65535:
        return None
    return scheme, host, port


def discover_system_proxies() -> list[tuple[str, str, int]]:
    """Discover active Windows/OS system proxy plus common local proxy ports."""
    candidates: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str, int]] = set()

    def _add(item: Optional[tuple[str, str, int]]) -> None:
        if item and item not in seen:
            seen.add(item)
            candidates.append(item)

    # 1. Windows Registry (exact system proxy used by Clash, v2rayN, Mihomo, Shadowrocket, etc.)
    if platform.system().lower() == "windows":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                if int(enabled) == 1:
                    server, _ = winreg.QueryValueEx(key, "ProxyServer")
                    _add(_parse_proxy_string(str(server)))
        except Exception:
            pass

    # 2. Python urllib.request.getproxies() / environment variables
    try:
        proxies = urllib.request.getproxies()
        for k in ("https", "http", "all"):
            if proxies.get(k):
                _add(_parse_proxy_string(proxies[k]))
    except Exception:
        pass

    # 3. Common local proxy ports as fallback
    for scheme, port in (
        ("http", 7897),
        ("http", 7890),
        ("http", 10809),
        ("http", 10808),
        ("socks5", 10808),
        ("http", 7891),
        ("http", 2080),
        ("http", 1081),
    ):
        _add((scheme, "127.0.0.1", port))

    return candidates


async def _probe_endpoints(proxy_url: Optional[str], timeout: float = 6.0) -> tuple[bool, Optional[int], bool, Optional[int]]:
    """Probe both api.telegram.org and huggingface.co via given proxy_url (or direct)."""
    tg_ok, tg_ms = False, None
    hf_ok, hf_ms = False, None

    async def _check(url: str) -> tuple[bool, Optional[int]]:
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                timeout=timeout,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                r = await client.get(url)
                ms = int((time.perf_counter() - t0) * 1000)
                return r.status_code < 500, ms
        except Exception:
            return False, None

    (tg_ok, tg_ms), (hf_ok, hf_ms) = await asyncio.gather(
        _check("https://api.telegram.org"),
        _check("https://huggingface.co/api/whoami-v2"),
    )
    return tg_ok, tg_ms, hf_ok, hf_ms


def translate_tg_error(exc: Exception) -> str:
    name = type(exc).__name__
    raw = str(exc)
    if "ApiIdInvalid" in name or "API_ID_INVALID" in raw:
        return "API ID 或 API Hash 填写错误，请回到 my.telegram.org 核对复制（注意不要带多余空格）。"
    if "PhoneNumberInvalid" in name or "PHONE_NUMBER_INVALID" in raw:
        return "手机号格式不正确！必须带国际区号，中国大陆手机号请填 +8613800138000（不要加空格或横杠）。"
    if "PhoneCodeInvalid" in name or "PHONE_CODE_INVALID" in raw:
        return "验证码不正确，请查看 Telegram App 里「Telegram 官方服务通知」收到的最新 5 位数字。"
    if "PhoneCodeExpired" in name or "PHONE_CODE_EXPIRED" in raw:
        return "验证码已过期，请重新点击「发送验证码」。"
    if "PasswordHashInvalid" in name or "PASSWORD_HASH_INVALID" in raw:
        return "两步验证（2FA）云密码不正确，请检查后重试。"
    if "FloodWait" in name:
        m = re.search(r"(\d+)", raw)
        sec = m.group(1) if m else "几十"
        return f"操作太频繁，Telegram 临时限制了 {sec} 秒，请稍等片刻再试。"
    if "ConnectionError" in name or "Timeout" in name or "OSError" in name:
        return f"无法连接 Telegram 服务器（{name}）。请先回到第 1 步确认本机代理正常连通。"
    return f"操作失败（{name}）：{raw}"


class SetupWizardService:
    """Powers the browser-based 4-step babysitter setup & 1-click Hugging Face Spaces deployer."""

    def __init__(
        self,
        config_manager: ConfigManager,
        tg_manager: TelegramMTProtoManager,
    ) -> None:
        self.config_manager = config_manager
        self.tg_manager = tg_manager
        self._deploy_progress = DeployProgress()
        self._deploy_task: Optional[asyncio.Task] = None
        self._bot_username_cache: str = ""

    @property
    def deploy_progress(self) -> DeployProgress:
        return self._deploy_progress

    async def auto_detect_network(self) -> NetworkDetectResult:
        """Auto-detect working Windows system proxy (or direct), save into config, and reconnect Telethon."""
        cfg = self.config_manager.config
        test_list: list[Optional[tuple[str, str, int]]] = []

        # Try currently configured proxy first if enabled
        if cfg.proxy.enabled and cfg.proxy.host and cfg.proxy.port:
            test_list.append((cfg.proxy.scheme, cfg.proxy.host, int(cfg.proxy.port)))

        # System proxies (Windows registry first!)
        for item in discover_system_proxies():
            if item not in test_list:
                test_list.append(item)

        # Direct connection as last fallback
        test_list.append(None)

        for cand in test_list:
            if cand is None:
                p_url = None
            else:
                scheme, host, port = cand
                p_url = f"{scheme}://{host}:{port}"

            tg_ok, tg_ms, hf_ok, hf_ms = await _probe_endpoints(p_url, timeout=5.5)
            if tg_ok and hf_ok:
                if cand is None:
                    self.config_manager.update({"proxy": {"enabled": False}})
                else:
                    scheme, host, port = cand
                    self.config_manager.update(
                        {"proxy": {"enabled": True, "scheme": scheme, "host": host, "port": port}}
                    )
                await self.tg_manager.reconnect()
                desc = (
                    f"已自动识别您的系统代理 {p_url}（Telegram {tg_ms}ms · 云平台 {hf_ms}ms），无需手动填写！"
                    if p_url
                    else f"当前网络可直连（Telegram {tg_ms}ms · 云平台 {hf_ms}ms），无需代理！"
                )
                return NetworkDetectResult(
                    ok=True,
                    detected_proxy=p_url,
                    scheme=cand[0] if cand else "http",
                    host=cand[1] if cand else "",
                    port=cand[2] if cand else 0,
                    tg_ok=tg_ok,
                    tg_ms=tg_ms,
                    hf_ok=hf_ok,
                    hf_ms=hf_ms,
                    message=desc,
                )

        return NetworkDetectResult(
            ok=False,
            message="未检测到能访问 Telegram 和 Hugging Face 的网络通道。请先打开您的代理/VPN 软件（并开启系统代理），然后点击「重新自动检测」。",
        )

    async def verify_bot(self, bot_token: str, owner_user_id: Optional[int] = None) -> dict[str, Any]:
        token = (bot_token or "").strip()
        if not token or ":" not in token:
            raise ValueError("Bot Token 格式不对！正确格式包含冒号，例如 7123456789:AAHxxx...")

        proxy_url = self.config_manager.config.proxy.to_httpx_url()
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=15.0) as client:
                r = await client.get(f"https://api.telegram.org/bot{token}/getMe")
                data = r.json()
        except Exception as exc:
            raise ValueError(f"连接 Telegram Bot 接口失败（{type(exc).__name__}），请先在第 1 步确认网络正常。")

        if not data.get("ok"):
            raise ValueError(f"Bot Token 无效：{data.get('description', '请重新从 @BotFather 复制完整 Token')}")

        res = data["result"]
        bot_username = res.get("username", "")
        bot_name = res.get("first_name", "")
        self._bot_username_cache = bot_username

        final_owner = owner_user_id or self.config_manager.config.bot.owner_user_id
        update_payload: dict[str, Any] = {
            "bot": {
                "enabled": bool(final_owner),
                "bot_token": token,
            }
        }
        if final_owner:
            update_payload["bot"]["owner_user_id"] = int(final_owner)
        self.config_manager.update(update_payload)

        return {
            "ok": True,
            "bot_username": bot_username,
            "bot_name": bot_name,
            "owner_user_id": final_owner,
            "message": f"机器人验证成功：@{bot_username}（{bot_name}）",
        }

    async def ping_bot(self) -> dict[str, Any]:
        cfg = self.config_manager.config
        if not cfg.bot.bot_token or not cfg.bot.owner_user_id:
            raise ValueError("请先验证 Bot Token 并确认您的数字 User ID。")
        proxy_url = cfg.proxy.to_httpx_url()
        async with httpx.AsyncClient(proxy=proxy_url, timeout=15.0) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{cfg.bot.bot_token.strip()}/sendMessage",
                json={
                    "chat_id": int(cfg.bot.owner_user_id),
                    "text": "✅ 太棒了！你的专属 TG 搜视频机器人已成功连通你的手机！接下来去电脑完成最后一步一键上云即可永久使用。",
                },
            )
            data = r.json()
        if not data.get("ok"):
            desc = data.get("description", "")
            if "chat not found" in desc.lower() or "bot can't initiate" in desc.lower() or "blocked" in desc.lower():
                raise ValueError(
                    "机器人发不出消息：请先在手机 Telegram 里点开你的新机器人，点一下底部的「Start / 开始」按钮，然后再点一次测试！"
                )
            raise ValueError(f"发送测试消息失败：{desc}")
        return {"ok": True, "message": "已向您的手机 Telegram 发送了一条测试消息，去手机看看吧！"}

    async def start_hf_deploy(
        self,
        hf_token: str,
        space_name: str,
        passcode: str,
        seed_channels: str = "",
    ) -> DeployProgress:
        if self._deploy_progress.running:
            return self._deploy_progress

        clean_token = (hf_token or "").strip()
        if not clean_token.startswith("hf_"):
            raise ValueError("Hugging Face Token 格式不对！正确 Token 以 hf_ 开头，请到创建页面复制完整字符串。")

        clean_space = re.sub(r"[^a-zA-Z0-9_-]+", "-", (space_name or "tg-video-finder").strip()).strip("-")
        if len(clean_space) < 3:
            clean_space = "tg-video-finder"

        clean_pass = (passcode or "").strip() or self.config_manager.config.remote.access_passcode or generate_passcode()
        seeds_list = [s.strip() for s in re.split(r"[,;\s\n]+", seed_channels or "") if s.strip()]
        self.config_manager.update(
            {
                "remote": {"access_passcode": clean_pass},
                "cloud": {"seed_channels": seeds_list},
            }
        )

        steps = [
            DeployStep(key="auth", label="1. 校验 Hugging Face 账号与写入权限"),
            DeployStep(key="dataset", label="2. 创建免费私有云备份库（防重启丢数据）"),
            DeployStep(key="space", label="3. 创建免费 16GB Docker 云空间"),
            DeployStep(key="secrets", label="4. 注入加密登录凭据（永不掉登录）"),
            DeployStep(key="upload", label="5. 自动上传全部程序代码"),
            DeployStep(key="build", label="6. 等待云端构建启动并自动测通"),
        ]
        self._deploy_progress = DeployProgress(
            running=True,
            finished=False,
            success=False,
            passcode=clean_pass,
            bot_username=self._bot_username_cache,
            steps=steps,
        )

        async def _set_step(key: str, status: str, detail: str = "") -> None:
            for st in self._deploy_progress.steps:
                if st.key == key:
                    st.status = status
                    st.detail = detail
                    break

        async def _runner() -> None:
            cfg = self.config_manager.config
            proxy_url = cfg.proxy.to_httpx_url()
            # Ensure huggingface_hub uses the active HTTP proxy if present
            old_https = os.environ.get("HTTPS_PROXY")
            old_http = os.environ.get("HTTP_PROXY")
            if proxy_url:
                os.environ["HTTPS_PROXY"] = proxy_url
                os.environ["HTTP_PROXY"] = proxy_url

            try:
                from huggingface_hub import HfApi

                api = HfApi(token=clean_token)

                # Step 1: Verify token
                await _set_step("auth", "running", "正在连接 Hugging Face…")
                who = await asyncio.to_thread(api.whoami)
                hf_user = who["name"]
                role = ((who.get("auth") or {}).get("accessToken") or {}).get("role", "")
                if role and role.lower() == "read":
                    raise RuntimeError("您粘贴的是只读 (Read) Token！请重新创建一个勾选 Write（写入）权限的 Token。")
                await _set_step("auth", "done", f"已验证账号：{hf_user}")

                repo_id = f"{hf_user}/{clean_space}"
                backup_repo = f"{hf_user}/{clean_space}-data"
                perm_url = f"https://{hf_user.lower()}-{clean_space.lower()}.hf.space"
                space_url = f"https://huggingface.co/spaces/{repo_id}"
                self._deploy_progress.permanent_url = perm_url
                self._deploy_progress.space_url = space_url

                # Step 2: Private backup dataset
                await _set_step("dataset", "running", f"正在准备 {backup_repo}…")
                await asyncio.to_thread(
                    api.create_repo,
                    repo_id=backup_repo,
                    repo_type="dataset",
                    private=True,
                    exist_ok=True,
                )
                await _set_step("dataset", "done", f"私有备份库就绪：{backup_repo}")

                # Step 3: Free 16GB Docker Space
                await _set_step("space", "running", f"正在创建 {repo_id}…")
                await asyncio.to_thread(
                    api.create_repo,
                    repo_id=repo_id,
                    repo_type="space",
                    space_sdk="docker",
                    exist_ok=True,
                )
                await _set_step("space", "done", f"云空间就绪：{repo_id}")

                # Step 4: Secrets
                await _set_step("secrets", "running", "正在写入加密 Secrets…")
                secrets_map: dict[str, str] = {
                    "CLOUD_MODE": "true",
                    "PUBLIC_BASE_URL": perm_url,
                    "ACCESS_PASSCODE": clean_pass,
                    "HF_BACKUP_TOKEN": clean_token,
                    "HF_BACKUP_REPO": backup_repo,
                }
                if cfg.telegram.api_id and cfg.telegram.api_hash and cfg.telegram.string_session:
                    secrets_map["TG_API_ID"] = str(cfg.telegram.api_id)
                    secrets_map["TG_API_HASH"] = cfg.telegram.api_hash.strip()
                    secrets_map["TG_STRING_SESSION"] = cfg.telegram.string_session.strip()
                if cfg.bot.bot_token:
                    secrets_map["BOT_TOKEN"] = cfg.bot.bot_token.strip()
                if cfg.bot.owner_user_id:
                    secrets_map["OWNER_USER_ID"] = str(cfg.bot.owner_user_id)
                if seeds_list:
                    secrets_map["SEED_CHANNELS"] = ",".join(seeds_list)

                for k, v in secrets_map.items():
                    await asyncio.to_thread(api.add_space_secret, repo_id=repo_id, key=k, value=v)
                await _set_step("secrets", "done", f"已加密写入 {len(secrets_map)} 项云端凭据")

                # Step 5: Upload clean deploy bundle
                await _set_step("upload", "running", "正在打包并上传程序文件…")
                bundle_dir = await asyncio.to_thread(build_deploy_bundle)
                await asyncio.to_thread(
                    api.upload_folder,
                    folder_path=str(bundle_dir),
                    repo_id=repo_id,
                    repo_type="space",
                    commit_message="Deploy TG Video Finder Cloud Edition",
                )
                await _set_step("upload", "done", "全部程序文件上传完成")

                # Step 6: Wait & probe cloud health (up to ~3.5 minutes)
                await _set_step("build", "running", "云端正在自动构建 Docker 镜像（通常 1~2 分钟）…")
                live_ok = False
                for attempt in range(42):
                    await asyncio.sleep(5.0)
                    stage = ""
                    try:
                        rt = await asyncio.to_thread(api.get_space_runtime, repo_id=repo_id)
                        stage = getattr(rt, "stage", "") or ""
                    except Exception:
                        pass

                    if stage in ("BUILD_ERROR", "RUNTIME_ERROR", "CONFIG_ERROR"):
                        raise RuntimeError(f"云端构建状态为 {stage}，请打开 {space_url} 查看构建日志。")

                    try:
                        async with httpx.AsyncClient(proxy=proxy_url, timeout=6.0) as hc:
                            hr = await hc.get(f"{perm_url}/health")
                            if hr.status_code == 200 and hr.json().get("status") == "ok":
                                live_ok = True
                                break
                    except Exception:
                        pass

                    await _set_step(
                        "build",
                        "running",
                        f"云端构建部署中（状态：{stage or 'BUILDING'} · 已等待 {(attempt + 1) * 5} 秒）…",
                    )

                if live_ok:
                    await _set_step("build", "done", "🟢 云端服务已上线并测通！Webhook 与左下角按钮已自动配置！")
                    # Send celebratory ready notification to user's Telegram Bot
                    if cfg.bot.bot_token and cfg.bot.owner_user_id:
                        try:
                            async with httpx.AsyncClient(proxy=proxy_url, timeout=12.0) as hc:
                                await hc.post(
                                    f"https://api.telegram.org/bot{cfg.bot.bot_token.strip()}/sendMessage",
                                    json={
                                        "chat_id": int(cfg.bot.owner_user_id),
                                        "parse_mode": "HTML",
                                        "text": (
                                            "🎉 <b>恭喜！您的 TG 搜视频永久云端版已上线！</b>\n\n"
                                            "现在您可以彻底关掉电脑，在 <b>Android / iPhone / iPad</b> 随时直接用：\n"
                                            "1️⃣ 直接在这里给我发任意模糊词（如 <code>猫咪 4k</code>、<code>gaoxiao</code>）立刻搜视频！\n"
                                            "2️⃣ 点聊天框左下角 <b>「🎬 搜视频」</b> 免输密码打开极简大图筛选和播放器！\n"
                                            f"3️⃣ 永久固定网址：<code>{perm_url}</code>（口令：<code>{clean_pass}</code>）"
                                        ),
                                    },
                                )
                        except Exception:
                            pass
                else:
                    await _set_step(
                        "build",
                        "done",
                        f"代码与加密凭据已全部上传成功！云端仍在首次构建中，约 1 分钟后打开 {perm_url} 即可使用。",
                    )

                self._deploy_progress.success = True
            except Exception as exc:
                msg = str(exc)
                if "401" in msg or "Invalid user token" in msg:
                    msg = "Hugging Face Token 无效，请重新复制完整的 hf_... Token。"
                elif "403" in msg or "Forbidden" in msg:
                    msg = "Token 权限不足！创建 Token 时必须选择「Write（写入）」权限，不能选 Read。"
                self._deploy_progress.error = msg
                for st in self._deploy_progress.steps:
                    if st.status == "running":
                        st.status = "error"
                        st.detail = msg
            finally:
                if old_https is None:
                    os.environ.pop("HTTPS_PROXY", None)
                else:
                    os.environ["HTTPS_PROXY"] = old_https
                if old_http is None:
                    os.environ.pop("HTTP_PROXY", None)
                else:
                    os.environ["HTTP_PROXY"] = old_http
                self._deploy_progress.running = False
                self._deploy_progress.finished = True

        self._deploy_task = asyncio.create_task(_runner())
        return self._deploy_progress
