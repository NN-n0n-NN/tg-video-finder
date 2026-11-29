from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))
DATA_DIR = Path("/tmp/tg-video-finder") if IS_VERCEL else (BASE_DIR / "data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"

MASK_PREFIX = "••••"


def generate_passcode() -> str:
    """Generate a human-friendly strong passcode like TG-4829-K7M3."""
    digits = "".join(secrets.choice("0123456789") for _ in range(4))
    chars = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
    return f"TG-{digits}-{chars}"


def _env_bool(name: str, default: Optional[bool] = None) -> Optional[bool]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _strip_scheme(host_or_url: str) -> str:
    s = (host_or_url or "").strip()
    if s.startswith("https://"):
        s = s[8:]
    elif s.startswith("http://"):
        s = s[7:]
    return s.rstrip("/")


def _detect_cloud_public_url() -> str:
    explicit = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    # Auto-detect Vercel permanent production HTTPS URL
    vercel_prod = (os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or os.environ.get("VERCEL_URL") or "").strip()
    if vercel_prod:
        return f"https://{_strip_scheme(vercel_prod)}"
    # Auto-detect Hugging Face Spaces permanent HTTPS URL
    space_host = (os.environ.get("SPACE_HOST") or "").strip()
    if space_host:
        return f"https://{_strip_scheme(space_host)}"
    # Auto-detect Render permanent HTTPS URL
    render_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if render_url:
        return render_url
    # Auto-detect Koyeb permanent HTTPS URL
    koyeb_domain = (os.environ.get("KOYEB_PUBLIC_DOMAIN") or "").strip()
    if koyeb_domain:
        return f"https://{_strip_scheme(koyeb_domain)}"
    return ""


DEFAULT_SYNONYMS: dict[str, list[str]] = {
    "4k": ["2160p", "uhd", "超清", "蓝光"],
    "1080p": ["高清", "fhd", "fullhd", "蓝光"],
    "电影": ["movie", "film", "大片", "影院"],
    "搞笑": ["沙雕", "爆笑", "funny", "幽默", "喜剧"],
    "教程": ["教学", "tutorial", "course", "课程", "指南"],
    "动漫": ["动画", "anime", "番剧", "二次元"],
    "音乐": ["music", "mv", "演唱会", "歌曲"],
    "纪录片": ["documentary", "科普", "探索"],
    "游戏": ["game", "gaming", "实况", "电竞"],
    "美食": ["food", "吃播", "做饭", "料理"],
    "旅行": ["travel", "vlog", "风景", "航拍"],
    "ai": ["人工智能", "大模型", "sora", "runway"],
    "猫咪": ["猫", "cat", "喵星人", "萌宠"],
    "科技": ["tech", "数码", "评测", "科技新闻"],
}


class ProxyConfig(BaseModel):
    enabled: bool = False
    scheme: Literal["http", "socks5"] = "http"
    host: str = "127.0.0.1"
    port: int = 7890
    username: str = ""
    password: str = ""

    def to_httpx_url(self) -> Optional[str]:
        if not self.enabled or not self.host or not self.port:
            return None
        auth = ""
        if self.username:
            auth = f"{self.username}:{self.password}@" if self.password else f"{self.username}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    def to_telethon_proxy(self) -> Optional[dict[str, Any]]:
        if not self.enabled or not self.host or not self.port:
            return None
        proxy: dict[str, Any] = {
            "proxy_type": self.scheme,
            "addr": self.host,
            "port": int(self.port),
            "rdns": True,
        }
        if self.username:
            proxy["username"] = self.username
        if self.password:
            proxy["password"] = self.password
        return proxy


class TelegramConfig(BaseModel):
    api_id: Optional[int] = None
    api_hash: str = ""
    string_session: str = ""
    session_name: str = "user"
    enable_global_query_search: bool = False
    max_channels_per_search: int = 8
    max_messages_per_channel: int = 30

    @property
    def is_configured(self) -> bool:
        return bool(self.api_id and self.api_hash.strip())

    def session_file(self, data_dir: Path = DATA_DIR) -> str:
        return str(data_dir / self.session_name)


class BotConfig(BaseModel):
    enabled: bool = False
    bot_token: str = ""
    owner_user_id: Optional[int] = None

    @property
    def is_ready(self) -> bool:
        return bool(self.enabled and self.bot_token.strip())


class DiscoveryConfig(BaseModel):
    enable_web_discovery: bool = True
    brave_api_key: str = ""
    max_discovered_channels: int = 16
    web_channel_concurrency: int = 12
    request_timeout_sec: float = 8.0


class RemoteConfig(BaseModel):
    auto_start_tunnel: bool = True
    tunnel_mode: Literal["quick", "named"] = "quick"
    named_tunnel_token: str = ""
    named_tunnel_url: str = ""
    protocol: Literal["http2", "auto"] = "http2"
    require_auth_remote: bool = True
    access_passcode: str = Field(default_factory=generate_passcode)
    notify_bot_on_tunnel: bool = True


class CloudConfig(BaseModel):
    cloud_mode: bool = False
    public_base_url: str = ""
    seed_channels: list[str] = Field(default_factory=list)
    hf_backup_token: str = ""
    hf_backup_repo: str = ""


class AppConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8765
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    bot: BotConfig = Field(default_factory=BotConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    remote: RemoteConfig = Field(default_factory=RemoteConfig)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    synonyms: dict[str, list[str]] = Field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_SYNONYMS.items()})


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return MASK_PREFIX
    return f"{MASK_PREFIX}{value[-4:]}"


def is_masked(value: Optional[str]) -> bool:
    return bool(value and value.startswith(MASK_PREFIX))


class ConfigManager:
    def __init__(self, path: Path = CONFIG_PATH, apply_env: bool = True) -> None:
        self.path = path
        self.apply_env = apply_env
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._config = self._load()
        if self.apply_env:
            self._apply_env_overrides()

    def _load(self) -> AppConfig:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                cfg = AppConfig.model_validate(raw)
                if "remote" not in raw or not raw.get("remote", {}).get("access_passcode"):
                    self._save(cfg)
                return cfg
            except Exception:
                return AppConfig()
        cfg = AppConfig()
        self._save(cfg)
        return cfg

    def _apply_env_overrides(self) -> None:
        """Apply cloud/container environment variables (non-destructively overlaying file config)."""
        cfg = self._config

        port = _env_int("PORT")
        if port:
            cfg.port = port

        cloud_flag = _env_bool("CLOUD_MODE")
        pub_url = _detect_cloud_public_url()
        if cloud_flag is True or (
            cloud_flag is None
            and bool(
                IS_VERCEL
                or os.environ.get("SPACE_HOST")
                or os.environ.get("RENDER")
                or os.environ.get("KOYEB_APP_NAME")
            )
        ):
            cfg.cloud.cloud_mode = True
            cfg.remote.auto_start_tunnel = False
            # On public zero-login cloud deployments, allow direct open access unless auth/passcode/session is explicitly configured
            req_auth_env = _env_bool("REQUIRE_AUTH_REMOTE")
            if req_auth_env is not None:
                cfg.remote.require_auth_remote = req_auth_env
            elif IS_VERCEL and not (os.environ.get("ACCESS_PASSCODE") or os.environ.get("TG_STRING_SESSION")):
                cfg.remote.require_auth_remote = False
            else:
                cfg.remote.require_auth_remote = True
        elif cloud_flag is False:
            cfg.cloud.cloud_mode = False

        if pub_url:
            cfg.cloud.public_base_url = pub_url

        # Telegram official MTProto credentials + permanent StringSession
        api_id = _env_int("TG_API_ID")
        if api_id:
            cfg.telegram.api_id = api_id
        api_hash = (os.environ.get("TG_API_HASH") or "").strip()
        if api_hash:
            cfg.telegram.api_hash = api_hash
        str_sess = (os.environ.get("TG_STRING_SESSION") or "").strip()
        if str_sess:
            cfg.telegram.string_session = str_sess
        global_q = _env_bool("TG_ENABLE_GLOBAL_QUERY")
        if global_q is not None:
            cfg.telegram.enable_global_query_search = global_q

        # Private Telegram Bot (works with BOT_TOKEN alone; OWNER_USER_ID adds private whitelist lock)
        bot_token = (os.environ.get("BOT_TOKEN") or "").strip()
        owner_id = _env_int("OWNER_USER_ID")
        if bot_token:
            cfg.bot.bot_token = bot_token
            cfg.bot.enabled = True
        if owner_id:
            cfg.bot.owner_user_id = owner_id

        # Remote passcode
        passcode = (os.environ.get("ACCESS_PASSCODE") or "").strip()
        if passcode:
            cfg.remote.access_passcode = passcode

        # Optional Brave key
        brave_key = (os.environ.get("BRAVE_API_KEY") or "").strip()
        if brave_key:
            cfg.discovery.brave_api_key = brave_key

        # Default seed channels from env
        seeds_raw = (os.environ.get("SEED_CHANNELS") or "").strip()
        if seeds_raw:
            seeds = [s.strip() for s in re.split(r"[,;\s\n]+", seeds_raw) if s.strip()]
            cfg.cloud.seed_channels = list(dict.fromkeys([*cfg.cloud.seed_channels, *seeds]))

        # Optional HF Dataset backup
        hf_token = (os.environ.get("HF_BACKUP_TOKEN") or "").strip()
        hf_repo = (os.environ.get("HF_BACKUP_REPO") or "").strip()
        if hf_token:
            cfg.cloud.hf_backup_token = hf_token
        if hf_repo:
            cfg.cloud.hf_backup_repo = hf_repo

    def _save(self, cfg: AppConfig) -> None:
        self.path.write_text(
            json.dumps(cfg.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @property
    def config(self) -> AppConfig:
        return self._config

    def update(self, payload: dict[str, Any]) -> AppConfig:
        current = self._config.model_dump()

        def merge_dict(base: dict[str, Any], incoming: dict[str, Any], secret_keys: set[str]) -> dict[str, Any]:
            result = dict(base)
            for k, v in incoming.items():
                if k in secret_keys:
                    if v is None or is_masked(str(v)):
                        continue
                    result[k] = v
                elif isinstance(v, dict) and isinstance(result.get(k), dict) and k != "synonyms":
                    result[k] = merge_dict(result[k], v, secret_keys)
                else:
                    result[k] = v
            return result

        merged = merge_dict(
            current,
            payload,
            secret_keys={
                "password",
                "api_hash",
                "string_session",
                "bot_token",
                "brave_api_key",
                "named_tunnel_token",
                "hf_backup_token",
            },
        )
        if not merged.get("remote", {}).get("access_passcode", "").strip():
            merged.setdefault("remote", {})["access_passcode"] = current["remote"]["access_passcode"]

        self._config = AppConfig.model_validate(merged)
        self._save(self._config)
        return self._config

    def masked_dict(self) -> dict[str, Any]:
        data = self._config.model_dump()
        data["proxy"]["password"] = mask_secret(data["proxy"]["password"])
        data["telegram"]["api_hash"] = mask_secret(data["telegram"]["api_hash"])
        data["telegram"]["string_session"] = mask_secret(data["telegram"]["string_session"])
        data["bot"]["bot_token"] = mask_secret(data["bot"]["bot_token"])
        data["discovery"]["brave_api_key"] = mask_secret(data["discovery"]["brave_api_key"])
        data["remote"]["named_tunnel_token"] = mask_secret(data["remote"]["named_tunnel_token"])
        data["cloud"]["hf_backup_token"] = mask_secret(data["cloud"]["hf_backup_token"])
        return data
