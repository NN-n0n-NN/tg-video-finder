from datetime import datetime, timedelta, timezone

from app.config import DEFAULT_SYNONYMS
from app.fuzzy.expander import QueryExpander
from app.fuzzy.scorer import rank_and_filter_videos, score_video
from app.models import SearchFilter, VideoItem


def test_query_expander_traditional_jieba_synonyms_and_pinyin():
    exp = QueryExpander(DEFAULT_SYNONYMS).expand("搞笑猫咪 4k")
    assert exp.normalized == "搞笑猫咪 4k"
    assert "貓咪" in exp.traditional
    assert "搞笑" in exp.tokens
    assert "猫咪" in exp.tokens
    assert "2160p" in exp.synonym_terms or "超清" in exp.synonym_terms
    assert exp.pinyin_compact.startswith("gaoxiaomaomi")
    assert len(exp.hashtags) >= 1


def test_fuzzy_scoring_traditional_pinyin_homophone_reorder_and_filename():
    expander = QueryExpander(DEFAULT_SYNONYMS)

    v_cat = VideoItem(
        channel_username="cute_clips",
        channel_title="萌宠精选",
        message_id=101,
        caption="超清4K 搞笑猫咪大合集 #搞笑 #猫咪",
        file_name="Funny_Cats_4K.mp4",
        duration_sec=180,
        width=3840,
        height=2160,
        file_size=120 * 1024 * 1024,
    )
    v_file_only = VideoItem(
        channel_username="movie_vault",
        channel_title="影视仓库",
        message_id=202,
        caption="",
        file_name="Interstellar_2014_1080p_BluRay.mp4",
        duration_sec=9600,
        width=1920,
        height=1080,
        file_size=2400 * 1024 * 1024,
    )
    v_unrelated = VideoItem(
        channel_username="finance_daily",
        channel_title="财经早报",
        message_id=303,
        caption="今日股票行情与宏观经济分析",
    )

    # 1. Traditional Chinese query matches Simplified caption
    s_trad, reasons_trad, _ = score_video(v_cat, expander.expand("搞笑貓咪"))
    assert s_trad >= 90.0
    assert any("简繁" in r or "精准" in r for r in reasons_trad)

    # 2. Pinyin full & initials match
    s_py, reasons_py, _ = score_video(v_cat, expander.expand("gaoxiao"))
    assert s_py >= 80.0
    assert any("拼音" in r for r in reasons_py)

    s_abbr, _, _ = score_video(v_cat, expander.expand("gxmm"))
    assert s_abbr >= 75.0

    # 3. Homophone typo ('高笑' -> '搞笑')
    s_homo, reasons_homo, _ = score_video(v_cat, expander.expand("高笑"))
    assert s_homo >= 75.0
    assert any("拼音" in r for r in reasons_homo)

    # 4. Reordered keywords
    s_reord, _, _ = score_video(v_cat, expander.expand("4k 猫咪 搞笑"))
    assert s_reord >= 85.0

    # 5. Synonym match ('cat' -> '猫咪')
    s_syn, _, _ = score_video(v_cat, expander.expand("cat"))
    assert s_syn >= 70.0

    # 6. Filename-only video match
    s_file, reasons_file, _ = score_video(v_file_only, expander.expand("Interstellar"))
    assert s_file >= 84.0
    assert any("文件名" in r for r in reasons_file)

    # 7. Unrelated video stays below threshold
    s_bad, _, _ = score_video(v_unrelated, expander.expand("搞笑猫咪"))
    assert s_bad < 38.0


def test_filters_resolution_portrait_duration_size_and_days():
    now = datetime.now(timezone.utc)
    v_portrait_1080 = VideoItem(
        channel_username="shorts_ch",
        message_id=1,
        caption="测试竖屏高清视频",
        duration_sec=45,
        width=1080,
        height=1920,
        file_size=25 * 1024 * 1024,
        published_at=(now - timedelta(days=2)).isoformat(),
    )
    v_old_720 = VideoItem(
        channel_username="old_ch",
        message_id=2,
        caption="测试老旧视频",
        duration_sec=600,
        width=1280,
        height=720,
        file_size=150 * 1024 * 1024,
        published_at=(now - timedelta(days=60)).isoformat(),
    )
    v_web_unknown = VideoItem(
        channel_username="web_ch",
        message_id=3,
        caption="测试网页镜像未知清晰度视频",
        duration_sec=120,
        published_at=(now - timedelta(days=1)).isoformat(),
    )

    exp = QueryExpander().expand("测试")
    assert v_portrait_1080.resolution_label == "1080p"

    # Strict 1080p+ excluding unknown metadata
    res_strict = rank_and_filter_videos(
        [v_portrait_1080, v_old_720, v_web_unknown],
        exp,
        SearchFilter(min_resolution=1080, include_unknown_meta=False),
    )
    assert [v.message_id for v in res_strict] == [1]

    # 1080p+ including unknown metadata
    res_loose = rank_and_filter_videos(
        [v_portrait_1080, v_old_720, v_web_unknown],
        exp,
        SearchFilter(min_resolution=1080, include_unknown_meta=True),
    )
    assert set(v.message_id for v in res_loose) == {1, 3}

    # Days ago filter
    res_recent = rank_and_filter_videos(
        [v_portrait_1080, v_old_720, v_web_unknown],
        exp,
        SearchFilter(days_ago=7),
    )
    assert set(v.message_id for v in res_recent) == {1, 3}

    # Duration filter & sort by duration
    res_dur = rank_and_filter_videos(
        [v_portrait_1080, v_old_720, v_web_unknown],
        exp,
        SearchFilter(min_duration=60, sort_by="duration"),
    )
    assert [v.message_id for v in res_dur] == [2, 3]
