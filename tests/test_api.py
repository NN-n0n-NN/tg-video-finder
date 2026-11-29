from fastapi.testclient import TestClient

from app.api import create_app
from app.config import ConfigManager
from app.db import Database
from app.models import VideoItem


def test_api_end_to_end_config_channels_and_fuzzy_search(tmp_path):
    cfg_mgr = ConfigManager(tmp_path / "config.json", apply_env=False)
    db = Database(tmp_path / "index.db")
    app = create_app(config_manager=cfg_mgr, db=db, auto_start_tunnel=False, enable_scheduler=False)

    with TestClient(app) as client:
        # 1. PWA shell & QR SVG
        assert client.get("/").status_code == 200
        assert client.get("/manifest.json").status_code == 200
        qr_resp = client.get("/api/qr")
        assert qr_resp.status_code == 200
        assert "<svg" in qr_resp.text

        # 2. Config secret masking & preservation
        put1 = client.put(
            "/api/config",
            json={
                "proxy": {"enabled": True, "scheme": "socks5", "host": "127.0.0.1", "port": 10808},
                "telegram": {"api_id": 123456, "api_hash": "supersecret_hash_9876"},
            },
        )
        assert put1.status_code == 200
        masked = put1.json()
        assert masked["telegram"]["api_hash"].startswith("••••")
        assert masked["telegram"]["api_hash"].endswith("9876")

        # Updating proxy with masked api_hash must preserve real secret on disk
        put2 = client.put(
            "/api/config",
            json={
                "proxy": {"enabled": False},
                "telegram": {"api_hash": masked["telegram"]["api_hash"]},
            },
        )
        assert put2.status_code == 200
        assert cfg_mgr.config.telegram.api_hash == "supersecret_hash_9876"

        # 3. Channel CRUD
        ch_add = client.post("/api/channels", json={"username": "https://t.me/s/FunnyCatsTV", "is_seed": True})
        assert ch_add.status_code == 200
        assert ch_add.json()["username"] == "funnycatstv"
        assert len(client.get("/api/channels").json()) == 1

        # 4. Seed local index & run fuzzy search API (pinyin + homophone + traditional + filters)
        client.portal.call(
            db.upsert_videos,
            [
                VideoItem(
                    channel_username="funnycatstv",
                    channel_title="搞笑猫咪TV",
                    message_id=77,
                    caption="2026最火搞笑猫咪4K合集 #搞笑",
                    file_name="Cats_Comedy_4K.mp4",
                    duration_sec=320,
                    width=3840,
                    height=2160,
                    file_size=180 * 1024 * 1024,
                    source="mtproto_channel",
                ),
                VideoItem(
                    channel_username="funnycatstv",
                    channel_title="搞笑猫咪TV",
                    message_id=78,
                    caption="低清短视频片段",
                    duration_sec=15,
                    width=480,
                    height=360,
                    file_size=3 * 1024 * 1024,
                    source="mtproto_channel",
                ),
                VideoItem(
                    channel_username="weather_hub",
                    channel_title="天气频道",
                    message_id=79,
                    caption="明日全国天气预报播报",
                    duration_sec=60,
                    width=1920,
                    height=1080,
                    file_size=20 * 1024 * 1024,
                    source="mtproto_channel",
                ),
            ],
        )

        # Pinyin search: matches funnycatstv videos (msg 77 ranked #1) and excludes weather_hub
        r_py = client.post("/api/search", json={"query": "gaoxiao", "mode": "local_only"})
        assert r_py.status_code == 200
        data_py = r_py.json()
        assert data_py["items"][0]["message_id"] == 77
        assert all(i["message_id"] != 79 for i in data_py["items"])
        assert data_py["items"][0]["tg_deep_link"] == "tg://resolve?domain=funnycatstv&post=77"

        # Homophone typo search ('高笑')
        r_typo = client.post("/api/search", json={"query": "高笑", "mode": "local_only"})
        assert r_typo.status_code == 200
        assert r_typo.json()["items"][0]["message_id"] == 77

        # Traditional Chinese + 1080p filter
        r_flt = client.post(
            "/api/search",
            json={
                "query": "貓咪",
                "mode": "local_only",
                "filters": {"min_resolution": 1080, "include_unknown_meta": False},
            },
        )
        assert r_flt.status_code == 200
        assert [i["message_id"] for i in r_flt.json()["items"]] == [77]

        # History populated
        hist = client.get("/api/history").json()
        assert len(hist) >= 2

        # Delete channel
        assert client.delete("/api/channels/funnycatstv").status_code == 200
