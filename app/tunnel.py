from __future__ import annotations

import asyncio
import ipaddress
import os
from pathlib import Path
import platform
import re
import shutil
import socket
from typing import Awaitable, Callable, Optional

import httpx
from pydantic import BaseModel

from app.config import ConfigManager, DATA_DIR

BIN_DIR = DATA_DIR / "bin"
CLOUDFLARED_EXE = BIN_DIR / ("cloudflared.exe" if platform.system().lower() == "windows" else "cloudflared")
TRYCLOUDFLARE_RE = re.compile(r"(https://[a-z0-9-]+\.trycloudflare\.com)", re.IGNORECASE)

CLOUDFLARED_DOWNLOAD_URLS = {
    "windows": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe",
    "linux": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
    "darwin": "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-amd64.tgz",
}


class TunnelStatus(BaseModel):
    state: str = "stopped"  # stopped | downloading | starting | running | error
    mode: str = "quick"
    public_url: Optional[str] = None
    tailscale_url: Optional[str] = None
    binary_ready: bool = False
    binary_path: Optional[str] = None
    error: str = ""


def detect_tailscale_ip() -> Optional[str]:
    """Detect Tailscale CGNAT IPv4 (100.64.0.0/10) if Tailscale is active on this machine."""
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    try:
        hostname = socket.gethostname()
        _, _, ips = socket.gethostbyname_ex(hostname)
        for ip_str in ips:
            try:
                ip = ipaddress.ip_address(ip_str)
                if isinstance(ip, ipaddress.IPv4Address) and ip in cgnat:
                    return ip_str
            except ValueError:
                continue
    except Exception:
        pass
    return None


def find_cloudflared_binary() -> Optional[Path]:
    if CLOUDFLARED_EXE.exists() and CLOUDFLARED_EXE.stat().st_size > 1_000_000:
        return CLOUDFLARED_EXE
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    return None


class CloudflareTunnelManager:
    """Manages official Cloudflare Tunnel (Quick HTTPS Tunnel or Named Tunnel) for cross-network Phone/iPad access."""

    def __init__(
        self,
        config_manager: ConfigManager,
        on_url_ready: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> None:
        self.config_manager = config_manager
        self.on_url_ready = on_url_ready
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._state: str = "stopped"
        self._public_url: Optional[str] = None
        self._error: str = ""
        self._lock = asyncio.Lock()

    @property
    def public_url(self) -> Optional[str]:
        return self._public_url

    def status(self) -> TunnelStatus:
        bin_path = find_cloudflared_binary()
        ts_ip = detect_tailscale_ip()
        port = self.config_manager.config.port
        return TunnelStatus(
            state=self._state,
            mode=self.config_manager.config.remote.tunnel_mode,
            public_url=self._public_url,
            tailscale_url=f"http://{ts_ip}:{port}" if ts_ip else None,
            binary_ready=bin_path is not None,
            binary_path=str(bin_path) if bin_path else None,
            error=self._error,
        )

    async def download_binary(self) -> Path:
        existing = find_cloudflared_binary()
        if existing:
            return existing

        sys_name = platform.system().lower()
        dl_url = CLOUDFLARED_DOWNLOAD_URLS.get(sys_name)
        if not dl_url or sys_name == "darwin":
            raise RuntimeError("请先手动安装 cloudflared（官方工具），再启动公网隧道。")

        BIN_DIR.mkdir(parents=True, exist_ok=True)
        self._state = "downloading"
        self._error = ""
        tmp_path = CLOUDFLARED_EXE.with_suffix(".tmp")
        proxy_url = self.config_manager.config.proxy.to_httpx_url()

        try:
            async with httpx.AsyncClient(proxy=proxy_url, follow_redirects=True, timeout=120.0) as client:
                async with client.stream("GET", dl_url) as resp:
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=131072):
                            fh.write(chunk)
            if tmp_path.stat().st_size < 1_000_000:
                raise RuntimeError("下载的 cloudflared 文件不完整")
            tmp_path.replace(CLOUDFLARED_EXE)
            if sys_name != "windows":
                CLOUDFLARED_EXE.chmod(0o755)
            return CLOUDFLARED_EXE
        except Exception as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            self._state = "error"
            self._error = f"下载 cloudflared 失败：{exc}"
            raise

    async def start(self, wait_timeout: float = 20.0) -> TunnelStatus:
        async with self._lock:
            if self._proc is not None and self._proc.returncode is None and self._public_url:
                return self.status()

            await self._stop_unlocked()

            try:
                bin_path = await self.download_binary()
            except Exception:
                return self.status()

            cfg = self.config_manager.config
            remote = cfg.remote
            self._state = "starting"
            self._error = ""
            self._public_url = None

            if remote.tunnel_mode == "named" and remote.named_tunnel_token.strip():
                cmd = [
                    str(bin_path),
                    "tunnel",
                    "--no-autoupdate",
                    "--protocol",
                    remote.protocol,
                    "run",
                    "--token",
                    remote.named_tunnel_token.strip(),
                ]
            else:
                cmd = [
                    str(bin_path),
                    "tunnel",
                    "--no-autoupdate",
                    "--protocol",
                    remote.protocol,
                    "--url",
                    f"http://127.0.0.1:{cfg.port}",
                ]

            env = os.environ.copy()
            # Pass HTTP proxy if enabled (cloudflared supports HTTPS_PROXY in http2 mode)
            if cfg.proxy.enabled and cfg.proxy.scheme == "http":
                p_url = cfg.proxy.to_httpx_url()
                if p_url:
                    env["HTTPS_PROXY"] = p_url
                    env["HTTP_PROXY"] = p_url

            creationflags = 0
            if platform.system().lower() == "windows":
                creationflags = getattr(asyncio.subprocess, "CREATE_NO_WINDOW", 0x08000000)

            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                    creationflags=creationflags,
                )
            except Exception as exc:
                self._state = "error"
                self._error = f"启动隧道进程失败：{exc}"
                return self.status()

            url_event = asyncio.Event()
            recent_logs: list[str] = []

            async def _read_output() -> None:
                assert self._proc is not None and self._proc.stdout is not None
                try:
                    while True:
                        raw = await self._proc.stdout.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="ignore").strip()
                        if not line:
                            continue
                        recent_logs.append(line)
                        if len(recent_logs) > 25:
                            recent_logs.pop(0)

                        if remote.tunnel_mode == "named":
                            if "registered tunnel connection" in line.lower():
                                self._public_url = remote.named_tunnel_url.strip() or "已连接自定义域名隧道"
                                self._state = "running"
                                url_event.set()
                                if self.on_url_ready and self._public_url.startswith("http"):
                                    asyncio.create_task(self.on_url_ready(self._public_url))
                        else:
                            m = TRYCLOUDFLARE_RE.search(line)
                            if m and not self._public_url:
                                self._public_url = m.group(1)
                                self._state = "running"
                                url_event.set()
                                if self.on_url_ready:
                                    asyncio.create_task(self.on_url_ready(self._public_url))
                except asyncio.CancelledError:
                    return
                finally:
                    if self._state in ("starting", "running") and (self._proc is None or self._proc.returncode is not None):
                        if not self._public_url:
                            self._state = "error"
                            self._error = recent_logs[-1] if recent_logs else "隧道进程意外退出"
                            url_event.set()

            self._reader_task = asyncio.create_task(_read_output())

            try:
                await asyncio.wait_for(url_event.wait(), timeout=wait_timeout)
            except asyncio.TimeoutError:
                if not self._public_url:
                    self._state = "error"
                    tail = recent_logs[-1] if recent_logs else "连接 Cloudflare 边缘节点超时，请检查网络或 HTTP 代理设置"
                    self._error = f"公网隧道启动超时：{tail}"

            return self.status()

    async def _stop_unlocked(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            self._reader_task = None

        if self._proc is not None:
            if self._proc.returncode is None:
                try:
                    self._proc.terminate()
                    await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None

        self._public_url = None
        self._state = "stopped"
        self._error = ""

    async def stop(self) -> TunnelStatus:
        async with self._lock:
            await self._stop_unlocked()
            return self.status()
