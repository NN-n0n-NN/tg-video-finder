from app.sources.web_channel import parse_duration_to_sec, parse_tme_channel_html, parse_views_count
from app.sources.web_discovery import extract_tme_channels_from_text

SAMPLE_TME_HTML = """
<html>
<body>
  <div class="tgme_channel_info_header_title"><span>科技视频精选</span></div>

  <!-- Video message 1 -->
  <div class="tgme_widget_message_wrap">
    <div class="tgme_widget_message" data-post="tech_vid_hub/105">
      <a class="tgme_widget_message_video_player">
        <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn4.telesco.pe/file/thumb105.jpg')"></i>
        <time class="message_video_duration">03:45</time>
      </a>
      <div class="tgme_widget_message_text">AI 生成视频最新实测<br/>支持 #AI #Sora 超清输出</div>
      <span class="tgme_widget_message_views">12.5K</span>
      <time datetime="2026-11-20T10:00:00+00:00"></time>
    </div>
  </div>

  <!-- Text-only message (must be ignored) -->
  <div class="tgme_widget_message_wrap">
    <div class="tgme_widget_message" data-post="tech_vid_hub/104">
      <div class="tgme_widget_message_text">这是一条纯文字公告，不含视频</div>
    </div>
  </div>

  <!-- Photo-only message (must be ignored) -->
  <div class="tgme_widget_message_wrap">
    <div class="tgme_widget_message" data-post="tech_vid_hub/103">
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/photo.jpg')"></a>
      <div class="tgme_widget_message_text">这是一条纯图片推文</div>
    </div>
  </div>

  <!-- Video tag message 2 -->
  <div class="tgme_widget_message_wrap">
    <div class="tgme_widget_message" data-post="tech_vid_hub/102">
      <video class="tgme_widget_message_video" poster="https://cdn4.telesco.pe/file/poster102.jpg"></video>
      <time class="message_video_duration">1:02:10</time>
      <div class="tgme_widget_message_text">完整发布会录像</div>
      <span class="tgme_widget_message_views">1.2M</span>
      <time datetime="2026-11-18T08:30:00+00:00"></time>
    </div>
  </div>
</body>
</html>
"""


def test_parse_tme_channel_html_strictly_videos():
    items, title, oldest = parse_tme_channel_html(SAMPLE_TME_HTML, "tech_vid_hub")
    assert title == "科技视频精选"
    assert oldest == 102
    assert len(items) == 2

    v1, v2 = items
    assert v1.message_id == 105
    assert v1.duration_sec == 225
    assert v1.views == 12500
    assert v1.thumb_url == "https://cdn4.telesco.pe/file/thumb105.jpg"
    assert "AI" in v1.hashtags and "Sora" in v1.hashtags
    assert v1.web_url == "https://t.me/tech_vid_hub/105"
    assert v1.tg_deep_link == "tg://resolve?domain=tech_vid_hub&post=105"

    assert v2.message_id == 102
    assert v2.duration_sec == 3730
    assert v2.views == 1_200_000
    assert v2.thumb_url == "https://cdn4.telesco.pe/file/poster102.jpg"


def test_helpers_and_channel_discovery_regex():
    assert parse_duration_to_sec("04:09") == 249
    assert parse_duration_to_sec("1:10:05") == 4205
    assert parse_views_count("850") == 850
    assert parse_views_count("2.3K") == 2300

    blob = """
    https://t.me/s/cool_videos_cn/123
    https://t.me/joinchat/AAAAABBBBB
    https://t.me/addstickers/my_pack
    https://t.me/helper_bot
    https://t.me/nature_4k_hub/99
    """
    chs = extract_tme_channels_from_text(blob)
    assert chs == ["cool_videos_cn", "nature_4k_hub"]
