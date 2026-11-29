from fastapi.testclient import TestClient

from app.api import create_app
from app.config import ConfigManager
from app.db import Database
from app.tunnel import find_cloudflared_binary


def test_remote_auth_lock_login_magic_qr_and_passcode_rotation(tmp_path):
    cfg_mgr = ConfigManager(tmp_path / "config.json", apply_env=False)
    db = Database(tmp_path / "index.db")
    app = create_app(config_manager=cfg_mgr, db=db, auto_start_tunnel=False, enable_scheduler=False)
    passcode = cfg_mgr.config.remote.access_passcode
    assert passcode.startswith("TG-")

    remote_headers = {
        "CF-Connecting-IP": "203.0.113.42",
        "X-Forwarded-Proto": "https",
    }

    with TestClient(app, base_url="http://127.0.0.1") as local_client:
        # 1. Localhost access works without passcode
        local_st = local_client.get("/api/auth/status")
        assert local_st.status_code == 200
        assert local_st.json()["authorized"] is True
        assert local_st.json()["is_remote"] is False
        assert local_client.get("/api/stats").status_code == 200

        with TestClient(app, base_url="https://demo-app.trycloudflare.com") as remote_client:
            # 2. Remote unauthenticated HTTPS request is blocked with 401
            rem_st = remote_client.get("/api/auth/status", headers=remote_headers)
            assert rem_st.status_code == 200
            assert rem_st.json()["authorized"] is False
            assert rem_st.json()["is_remote"] is True

            blocked = remote_client.get("/api/stats", headers=remote_headers)
            assert blocked.status_code == 401
            assert blocked.json()["detail"] == "REMOTE_AUTH_REQUIRED"

            # 3. Wrong passcode fails
            bad_login = remote_client.post("/api/auth/login", json={"passcode": "WRONG-CODE"}, headers=remote_headers)
            assert bad_login.status_code == 401

            # 4. Correct passcode unlocks remote HTTPS access via Secure HttpOnly cookie
            ok_login = remote_client.post("/api/auth/login", json={"passcode": passcode}, headers=remote_headers)
            assert ok_login.status_code == 200
            assert remote_client.get("/api/stats", headers=remote_headers).status_code == 200

            # 5. Regenerating passcode on PC immediately invalidates old remote cookie
            regen = local_client.post("/api/remote/regenerate-passcode")
            assert regen.status_code == 200
            new_code = regen.json()["access_passcode"]
            assert new_code != passcode

            assert remote_client.get("/api/stats", headers=remote_headers).status_code == 401

            # 6. Magic QR one-scan link unlocks and redirects cleanly to '/'
            magic_token = app.state.auth_manager.create_magic_token()
            magic_resp = remote_client.get(
                f"/auth/magic?token={magic_token}",
                headers=remote_headers,
                follow_redirects=False,
            )
            assert magic_resp.status_code == 302
            assert magic_resp.headers["location"] == "/"
            assert remote_client.get("/api/stats", headers=remote_headers).status_code == 200


def test_cloudflared_binary_preinstalled():
    bin_path = find_cloudflared_binary()
    assert bin_path is not None
    assert bin_path.exists()
