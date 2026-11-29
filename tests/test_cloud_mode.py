import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from app.api import create_app
from app.auth import AuthManager
from app.config import ConfigManager
from app.db import Database


def _build_signed_init_data(bot_token: str, user_id: int, auth_date: int | None = None) -> str:
    params = {
        "auth_date": str(auth_date or int(time.time())),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Noah", "username": "noah_demo"}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    params["hash"] = sig
    return urlencode(params)


def test_cloud_env_overrides_and_permanent_session_across_restarts(tmp_path, monkeypatch):
    bot_token = "999999:TEST_BOT_TOKEN_ABCDEF"
    monkeypatch.setenv("CLOUD_MODE", "true")
    monkeypatch.setenv("PORT", "7860")
    monkeypatch.setenv("SPACE_HOST", "noah-tg-finder.hf.space")
    monkeypatch.setenv("TG_API_ID", "246810")
    monkeypatch.setenv("TG_API_HASH", "cloud_secret_api_hash_1234")
    monkeypatch.setenv("TG_STRING_SESSION", "1BVtsOHoB_fake_string_session_xyz9")
    monkeypatch.setenv("BOT_TOKEN", bot_token)
    monkeypatch.setenv("OWNER_USER_ID", "777888999")
    monkeypatch.setenv("ACCESS_PASSCODE", "MY-CLOUD-PASS-2026")
    monkeypatch.setenv("SEED_CHANNELS", "@tech_clips, https://t.me/s/movie_4k_hub")

    cfg_mgr = ConfigManager(tmp_path / "config.json")
    cfg = cfg_mgr.config
    assert cfg.cloud.cloud_mode is True
    assert cfg.port == 7860
    assert cfg.cloud.public_base_url == "https://noah-tg-finder.hf.space"
    assert cfg.remote.auto_start_tunnel is False
    assert cfg.telegram.string_session == "1BVtsOHoB_fake_string_session_xyz9"
    assert cfg.bot.is_ready is True
    assert len(cfg.cloud.seed_channels) == 2

    # Masked config hides string_session
    masked = cfg_mgr.masked_dict()
    assert masked["telegram"]["string_session"].startswith("••••")
    assert masked["telegram"]["string_session"].endswith("xyz9")

    # Session cookie signed before container restart remains valid on a fresh AuthManager instance (new ephemeral disk!)
    auth_before = AuthManager(cfg_mgr, secret_path=tmp_path / "ephemeral_1.key")
    cookie_token = auth_before.create_session_token()

    auth_after_restart = AuthManager(cfg_mgr, secret_path=tmp_path / "ephemeral_2.key")
    assert auth_after_restart.verify_session_token(cookie_token) is True


def test_cloud_miniapp_initdata_webhook_health_and_seed_channels(tmp_path, monkeypatch):
    bot_token = "888888:MINIAPP_TEST_TOKEN"
    owner_id = 555666777
    monkeypatch.setenv("CLOUD_MODE", "true")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://tg-finder.example.com")
    monkeypatch.setenv("BOT_TOKEN", bot_token)
    monkeypatch.setenv("OWNER_USER_ID", str(owner_id))
    monkeypatch.setenv("ACCESS_PASSCODE", "CLOUD-LOCK-999")
    monkeypatch.setenv("SEED_CHANNELS", "demo_seed_one,demo_seed_two")

    cfg_mgr = ConfigManager(tmp_path / "config.json")
    db = Database(tmp_path / "index.db")
    app = create_app(config_manager=cfg_mgr, db=db, auto_start_tunnel=False, enable_scheduler=False)

    with TestClient(app, base_url="https://tg-finder.example.com") as client:
        # 1. /health is always accessible without auth
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"
        assert h.json()["cloud_mode"] is True

        # 2. Cloud mode blocks unauthenticated API requests
        assert client.get("/api/channels").status_code == 401

        # 3. Foreign Telegram user initData is rejected (401)
        stranger_init = _build_signed_init_data(bot_token, user_id=111222333)
        assert client.post("/api/auth/telegram", json={"init_data": stranger_init}).status_code == 401

        # 4. Tampered hash initData is rejected (401)
        valid_init = _build_signed_init_data(bot_token, user_id=owner_id)
        tampered = valid_init[:-4] + "dead"
        assert client.post("/api/auth/telegram", json={"init_data": tampered}).status_code == 401

        # 5. Valid owner Telegram Mini App initData unlocks silently!
        ok = client.post("/api/auth/telegram", json={"init_data": valid_init})
        assert ok.status_code == 200
        assert ok.json()["user_id"] == owner_id

        # 6. Auto-seeded channels from SEED_CHANNELS env are present immediately
        chs = client.get("/api/channels").json()
        usernames = {c["username"] for c in chs}
        assert "demo_seed_one" in usernames
        assert "demo_seed_two" in usernames

        # 7. Header-only X-TG-Init-Data auth also works (cookie-less WebView resilience)
        with TestClient(app, base_url="https://tg-finder.example.com") as cookieless:
            assert cookieless.get("/api/stats").status_code == 401
            r = cookieless.get("/api/stats", headers={"X-TG-Init-Data": valid_init})
            assert r.status_code == 200
            assert r.json()["cloud_mode"] is True
            assert r.json()["public_url"] == "https://tg-finder.example.com"

        # 8. Bot Webhook endpoint verifies X-Telegram-Bot-Api-Secret-Token
        bad_hook = client.post("/api/bot/webhook", json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
        assert bad_hook.status_code == 403

        good_secret = app.state.auth_manager.webhook_secret_token()
        good_hook = client.post(
            "/api/bot/webhook",
            json={"update_id": 2},
            headers={"X-Telegram-Bot-Api-Secret-Token": good_secret},
        )
        assert good_hook.status_code == 200
        assert good_hook.json()["ok"] is True
