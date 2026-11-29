from fastapi.testclient import TestClient

from app.api import create_app
from app.config import ConfigManager
from app.db import Database
from app.wizard import _parse_proxy_string, discover_system_proxies, translate_tg_error


def test_windows_proxy_string_parsing():
    assert _parse_proxy_string("127.0.0.1:16101") == ("http", "127.0.0.1", 16101)
    assert _parse_proxy_string("http=127.0.0.1:7890;https=127.0.0.1:7890") == ("http", "127.0.0.1", 7890)
    assert _parse_proxy_string("socks=127.0.0.1:10808") == ("socks5", "127.0.0.1", 10808)
    assert _parse_proxy_string("socks5://127.0.0.1:1080") == ("socks5", "127.0.0.1", 1080)
    assert _parse_proxy_string("invalid") is None


def test_discover_system_proxies_and_error_translation():
    proxies = discover_system_proxies()
    assert len(proxies) >= 1

    class PhoneNumberInvalidError(Exception):
        pass

    assert "+86" in translate_tg_error(PhoneNumberInvalidError("PHONE_NUMBER_INVALID"))


def test_visual_setup_wizard_routes(tmp_path):
    cfg_mgr = ConfigManager(tmp_path / "config.json", apply_env=False)
    db = Database(tmp_path / "index.db")
    app = create_app(config_manager=cfg_mgr, db=db, auto_start_tunnel=False, enable_scheduler=False)

    with TestClient(app) as client:
        assert client.get("/setup").status_code == 200
        assert client.get("/static/setup.css").status_code == 200
        assert client.get("/static/setup.js").status_code == 200

        st = client.get("/api/wizard/state")
        assert st.status_code == 200
        body = st.json()
        assert "access_passcode" in body
        assert "deploy" in body

        # Invalid token format gives friendly Chinese validation error
        bad_bot = client.post("/api/wizard/bot/verify", json={"bot_token": "not-a-valid-token"})
        assert bad_bot.status_code == 400
        assert "冒号" in bad_bot.json()["detail"]

        bad_hf = client.post("/api/wizard/deploy/hf", json={"hf_token": "wrong_prefix"})
        assert bad_hf.status_code == 400
        assert "hf_" in bad_hf.json()["detail"]
