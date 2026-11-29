from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import secrets
import time
from typing import Optional
from urllib.parse import parse_qsl

from fastapi import Request

from app.config import ConfigManager

COOKIE_NAME = "tgvf_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 365  # 365 days — set once, use all year on Android/iPhone/iPad


class AuthManager:
    """Protects remote/cloud access via Telegram Mini App initData HMAC or 365-day passcode cookie."""

    def __init__(self, config_manager: ConfigManager, secret_path: Optional[Path] = None) -> None:
        self.config_manager = config_manager
        self.secret_path = secret_path or (config_manager.path.parent / "auth_secret.key")
        self._local_secret = self._load_or_create_local_secret()

    def _load_or_create_local_secret(self) -> bytes:
        self.secret_path.parent.mkdir(parents=True, exist_ok=True)
        if self.secret_path.exists():
            raw = self.secret_path.read_text(encoding="utf-8").strip()
            if len(raw) >= 32:
                return raw.encode("utf-8")
        new_secret = secrets.token_hex(32)
        self.secret_path.write_text(new_secret, encoding="utf-8")
        return new_secret.encode("utf-8")

    @property
    def _signing_key(self) -> bytes:
        """In cloud mode, derive deterministically from env secrets so container restarts never log out phones."""
        cfg = self.config_manager.config
        if cfg.cloud.cloud_mode:
            material = f"tgvf-cloud-v1|{cfg.remote.access_passcode}|{cfg.bot.bot_token}|{cfg.telegram.api_hash}"
            return hashlib.sha256(material.encode("utf-8")).digest()
        return self._local_secret

    def webhook_secret_token(self) -> str:
        """Stable secret token for Telegram Bot setWebhook X-Telegram-Bot-Api-Secret-Token verification."""
        bot_token = self.config_manager.config.bot.bot_token.strip()
        material = f"tgvf-webhook-v1|{bot_token}|{self.config_manager.config.remote.access_passcode}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:48]

    def _passcode_fingerprint(self) -> str:
        passcode = self.config_manager.config.remote.access_passcode.strip()
        return hashlib.sha256(passcode.encode("utf-8")).hexdigest()[:16]

    def create_session_token(self) -> str:
        exp = int(time.time()) + SESSION_MAX_AGE
        fp = self._passcode_fingerprint()
        payload = f"{exp}.{fp}"
        sig = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_session_token(self, token: Optional[str]) -> bool:
        if not token or token.count(".") != 2:
            return False
        exp_str, fp, sig = token.split(".", 2)
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        if not hmac.compare_digest(fp, self._passcode_fingerprint()):
            return False
        payload = f"{exp_str}.{fp}"
        expected = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def create_magic_token(self) -> str:
        """Signed token for one-scan QR auto-login (invalidates immediately if passcode changes)."""
        fp = self._passcode_fingerprint()
        payload = f"magic.{fp}"
        sig = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        return f"{fp}.{sig}"

    def verify_magic_token(self, token: Optional[str]) -> bool:
        if not token or "." not in token:
            return False
        fp, sig = token.split(".", 1)
        if not hmac.compare_digest(fp, self._passcode_fingerprint()):
            return False
        payload = f"magic.{fp}"
        expected = hmac.new(self._signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        return hmac.compare_digest(sig, expected)

    def verify_passcode(self, candidate: str) -> bool:
        actual = self.config_manager.config.remote.access_passcode.strip()
        if not actual:
            return True
        return hmac.compare_digest((candidate or "").strip(), actual)

    def verify_telegram_init_data(self, init_data: str, max_age_sec: int = 86400) -> Optional[int]:
        """Verify Telegram Mini App WebApp.initData per official HMAC-SHA256 spec and owner whitelist."""
        cfg = self.config_manager.config
        bot_token = cfg.bot.bot_token.strip()
        owner_id = cfg.bot.owner_user_id
        if not init_data or not bot_token or not owner_id:
            return None

        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        # Check auth_date freshness
        try:
            auth_date = int(pairs.get("auth_date", "0"))
        except ValueError:
            return None
        if abs(int(time.time()) - auth_date) > max_age_sec:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(computed_hash, received_hash):
            return None

        # Verify Telegram user matches owner_user_id whitelist
        try:
            user_obj = json.loads(pairs.get("user", "{}"))
            uid = int(user_obj.get("id", 0))
        except Exception:
            return None

        if uid != int(owner_id):
            return None
        return uid

    def is_remote_request(self, request: Request) -> bool:
        """Strictly classify whether a request came via cloud/tunnel/non-loopback."""
        if self.config_manager.config.cloud.cloud_mode:
            return True

        headers = request.headers
        if (
            headers.get("cf-connecting-ip")
            or headers.get("cf-ray")
            or headers.get("x-forwarded-for")
            or headers.get("x-real-ip")
        ):
            return True

        host_hdr = (headers.get("host") or "").split(":")[0].lower()
        if host_hdr and host_hdr not in ("127.0.0.1", "localhost", "::1", "testserver"):
            return True

        client_host = request.client.host if request.client else ""
        if client_host and client_host not in ("127.0.0.1", "::1", "testclient"):
            return True

        return False

    def is_request_authorized(self, request: Request) -> bool:
        if not self.config_manager.config.remote.require_auth_remote:
            return True
        if not self.is_remote_request(request):
            return True

        # 1. Signed 365-day HttpOnly cookie
        cookie = request.cookies.get(COOKIE_NAME)
        if self.verify_session_token(cookie):
            return True

        # 2. Telegram Mini App initData header (works even if WebView blocks cookies)
        tg_init = request.headers.get("x-tg-init-data", "")
        if tg_init and self.verify_telegram_init_data(tg_init) is not None:
            return True

        # 3. Bearer passcode or session token
        auth_hdr = request.headers.get("authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            bearer = auth_hdr[7:].strip()
            if self.verify_passcode(bearer) or self.verify_session_token(bearer):
                return True

        return False
