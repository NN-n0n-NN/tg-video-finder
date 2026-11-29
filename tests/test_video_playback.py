from fastapi.testclient import TestClient

from app.api import create_app
from app.bot_service import _format_results_message
from app.config import ConfigManager, DEFAULT_SYNONYMS
from app.db import Database
from app.fuzzy.expander import QueryExpander
from app.fuzzy.scorer import rank_and_filter_videos
from app.models import SearchFilter, VideoItem
from setup_cloud import build_deploy_bundle


def test_strict_keyword_hit_rate_ordering():
    """Verify results are strictly ordered by keyword hit rate (3/3 > 2/3 > 1/3 even with filename hit)."""
    exp = QueryExpander(DEFAULT_SYNONYMS).expand("猫咪 搞笑 4k")
    assert len(exp.atomic_keywords) == 3

    v_full_3_of_3 = VideoItem(
        channel_username="ch_a",
        message_id=1,
        caption="超可爱的猫咪日常搞笑片段 4K高清原画",
        duration_sec=120,
    )
    v_partial_2_of_3 = VideoItem(
        channel_username="ch_b",
        message_id=2,
        caption="两只猫咪一起打闹特别搞笑",
        duration_sec=90,
    )
    v_single_1_of_3_filename = VideoItem(
        channel_username="ch_c",
        message_id=3,
        caption="公路跑车实拍",
        file_name="SuperCar_4K_60fps.mp4",
        duration_sec=60,
    )

    ranked = rank_and_filter_videos(
        [v_single_1_of_3_filename, v_partial_2_of_3, v_full_3_of_3],
        exp,
        SearchFilter(sort_by="score"),
    )

    assert [v.message_id for v in ranked] == [1, 2, 3]
    assert ranked[0].keyword_hit_rate == 100.0
    assert ranked[0].matched_keyword_count == 3
    assert ranked[0].total_keyword_count == 3
    assert ranked[1].keyword_hit_rate > ranked[2].keyword_hit_rate
    assert ranked[1].matched_keyword_count == 2
    assert ranked[2].matched_keyword_count == 1


def test_http_206_range_video_streaming_thumb_forward_and_png_icons(tmp_path):
    cfg_mgr = ConfigManager(tmp_path / "config.json", apply_env=False)
    db = Database(tmp_path / "index.db")
    app = create_app(config_manager=cfg_mgr, db=db, auto_start_tunnel=False, enable_scheduler=False)

    fake_mp4 = b"0123456789ABCDEFGHIJ"  # 20 bytes
    fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 120

    async def fake_stream_info(username: str, message_id: int):
        if username == "demo_ch" and message_id == 42:
            return ("fake_doc_obj", len(fake_mp4), "video/mp4")
        return None

    async def fake_iter_chunks(document, offset: int, length: int, chunk_size: int = 262144):
        yield fake_mp4[offset : offset + length]

    async def fake_thumb(username: str, message_id: int):
        return fake_jpg if (username == "demo_ch" and message_id == 42) else None

    async def fake_forward(username: str, message_id: int):
        return username == "demo_ch" and message_id == 42

    app.state.tg_manager.get_video_stream_info = fake_stream_info
    app.state.tg_manager.iter_video_chunks = fake_iter_chunks
    app.state.tg_manager.download_video_thumbnail = fake_thumb
    app.state.tg_manager.forward_video_to_saved = fake_forward

    with TestClient(app) as client:
        # 1. Full 200 stream
        r_full = client.get("/api/video/stream/demo_ch/42")
        assert r_full.status_code == 200
        assert r_full.headers["accept-ranges"] == "bytes"
        assert r_full.content == fake_mp4

        # 2. HTTP 206 Partial Content Range stream (critical for iPhone/iPad Safari & Android Chrome seeking)
        r_part = client.get("/api/video/stream/demo_ch/42", headers={"Range": "bytes=4-13"})
        assert r_part.status_code == 206
        assert r_part.headers["content-range"] == "bytes 4-13/20"
        assert r_part.headers["content-length"] == "10"
        assert r_part.content == b"456789ABCD"

        # 3. Invalid range -> 416
        r_oob = client.get("/api/video/stream/demo_ch/42", headers={"Range": "bytes=100-200"})
        assert r_oob.status_code == 416

        # 4. Thumbnail endpoint
        r_thumb = client.get("/api/video/thumb/demo_ch/42")
        assert r_thumb.status_code == 200
        assert r_thumb.headers["content-type"] == "image/jpeg"
        assert r_thumb.content == fake_jpg

        # 5. Forward to Telegram Saved Messages
        r_fwd = client.post("/api/video/forward/demo_ch/42")
        assert r_fwd.status_code == 200
        assert r_fwd.json()["ok"] is True

        # 6. Crisp PNG PWA Icons (required for Android Chrome install & iOS apple-touch-icon)
        for icon_path in ("/static/icon-192.png", "/static/icon-512.png", "/static/apple-touch-icon.png"):
            ri = client.get(icon_path)
            assert ri.status_code == 200
            assert ri.headers["content-type"] == "image/png"
            assert ri.content.startswith(b"\x89PNG")


def test_bot_result_formatting_shows_hit_rate_and_direct_play_buttons():
    v = VideoItem(
        channel_username="cat_hub",
        channel_title="萌猫频道",
        message_id=9,
        caption="搞笑猫咪4K精选",
        duration_sec=95,
        width=3840,
        height=2160,
        keyword_hit_rate=100.0,
        matched_keyword_count=3,
        total_keyword_count=3,
        fuzzy_score=98.0,
    )
    body, markup = _format_results_message(
        "猫咪 搞笑 4k",
        [v],
        page=0,
        hd_only=False,
        mode="hybrid",
        web_app_url="https://demo-tg.hf.space",
        can_forward=True,
    )
    assert "按关键词命中率排序" in body
    assert "命中率 100% (3/3词)" in body
    first_row = markup["inline_keyboard"][0]
    labels = [b["text"] for b in first_row]
    assert any("原频道看" in l for l in labels)
    assert any("直接播放" in l for l in labels)
    assert any("存收藏夹" in l for l in labels)
    assert first_row[1]["web_app"]["url"] == "https://demo-tg.hf.space/?play=cat_hub/9"
    assert first_row[2]["callback_data"] == "fwd:cat_hub:9"


def test_deploy_bundle_builder(tmp_path):
    out = build_deploy_bundle(tmp_path / "bundle")
    assert (out / "Dockerfile").exists()
    assert (out / "requirements.txt").exists()
    assert (out / "README.md").exists()
    assert "sdk: docker" in (out / "README.md").read_text(encoding="utf-8")
    assert (out / "app" / "api.py").exists()
    assert not (out / "data").exists()
