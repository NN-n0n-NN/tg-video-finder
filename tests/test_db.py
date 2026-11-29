import pytest

from app.db import Database
from app.models import VideoItem


@pytest.mark.asyncio
async def test_db_upsert_merge_preserves_rich_metadata_and_fts_search(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.init()

    # 1. Insert rich MTProto video
    rich = VideoItem(
        channel_username="@DemoChannel",
        channel_title="演示频道",
        message_id=50,
        caption="超清航拍风景视频 #旅行 #航拍",
        file_name="Drone_Alps_4K.mp4",
        hashtags=["旅行", "航拍"],
        duration_sec=245,
        width=3840,
        height=2160,
        file_size=450 * 1024 * 1024,
        source="mtproto_channel",
    )
    added = await db.upsert_videos([rich])
    assert added == 1

    # 2. Upsert sparser web scrape for same (channel, message_id) -> must preserve width/height/size/file_name!
    sparse_web = VideoItem(
        channel_username="demochannel",
        message_id=50,
        caption="超清航拍风景视频",
        thumb_url="https://cdn.example.com/thumb.jpg",
        source="web_channel",
    )
    added2 = await db.upsert_videos([sparse_web])
    assert added2 == 0  # updated, not inserted

    candidates = await db.search_local_candidates(terms=["航拍"], pinyin_full="hangpai", pinyin_abbr="hp")
    assert len(candidates) == 1
    vid = candidates[0]
    assert vid.width == 3840
    assert vid.height == 2160
    assert vid.file_size == 450 * 1024 * 1024
    assert vid.file_name == "Drone_Alps_4K.mp4"
    assert vid.thumb_url == "https://cdn.example.com/thumb.jpg"
    assert vid.tg_deep_link == "tg://resolve?domain=demochannel&post=50"

    # 3. Search by Pinyin only
    py_hits = await db.search_local_candidates(terms=[], pinyin_full="hangpai", pinyin_abbr="hp")
    assert len(py_hits) == 1

    # 4. Channel management & stats
    ch = await db.upsert_channel("https://t.me/s/DemoChannel", title="演示频道", is_seed=True)
    assert ch.username == "demochannel"
    assert ch.is_seed is True
    stats = await db.get_stats()
    assert stats["total_videos"] == 1
    assert stats["seed_channels"] == 1

    await db.close()
