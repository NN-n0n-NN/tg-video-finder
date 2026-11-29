from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


def normalize_channel_username(raw: str) -> str:
    text = (raw or "").strip()
    for prefix in ("https://t.me/s/", "http://t.me/s/", "https://t.me/", "http://t.me/", "t.me/s/", "t.me/", "@"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
            break
    text = text.split("?")[0].split("/")[0].strip().lstrip("@")
    return text.lower()


class VideoItem(BaseModel):
    channel_username: str
    channel_title: str = ""
    message_id: int
    caption: str = ""
    file_name: str = ""
    hashtags: list[str] = Field(default_factory=list)
    duration_sec: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    file_size: Optional[int] = None
    published_at: Optional[str] = None
    views: Optional[int] = None
    thumb_url: Optional[str] = None
    direct_video_url: Optional[str] = None
    source: str = "local"
    web_url: str = ""
    tg_deep_link: str = ""
    stream_url: str = ""
    keyword_hit_rate: float = 0.0
    matched_keyword_count: int = 0
    total_keyword_count: int = 0
    fuzzy_score: float = 0.0
    matched_reasons: list[str] = Field(default_factory=list)
    matched_terms: list[str] = Field(default_factory=list)

    def model_post_init(self, __context) -> None:
        self.channel_username = normalize_channel_username(self.channel_username)
        if not self.web_url and self.channel_username and self.message_id:
            self.web_url = f"https://t.me/{self.channel_username}/{self.message_id}"
        if not self.tg_deep_link and self.channel_username and self.message_id:
            self.tg_deep_link = f"tg://resolve?domain={self.channel_username}&post={self.message_id}"
        if not self.stream_url and self.channel_username and self.message_id:
            self.stream_url = f"/api/video/stream/{self.channel_username}/{self.message_id}"
        if not self.thumb_url and self.channel_username and self.message_id and self.source.startswith("mtproto"):
            self.thumb_url = f"/api/video/thumb/{self.channel_username}/{self.message_id}"

    @property
    def short_edge(self) -> Optional[int]:
        if self.width and self.height:
            return min(self.width, self.height)
        return self.height or self.width

    @property
    def resolution_label(self) -> str:
        edge = self.short_edge
        if not edge:
            return "未知"
        if edge >= 2100:
            return "4K"
        if edge >= 1400:
            return "2K"
        if edge >= 1000:
            return "1080p"
        if edge >= 700:
            return "720p"
        if edge >= 460:
            return "480p"
        return f"{edge}p"

    @property
    def unique_key(self) -> tuple[str, int]:
        return (self.channel_username, self.message_id)


class SearchFilter(BaseModel):
    min_duration: Optional[int] = None
    max_duration: Optional[int] = None
    min_size_mb: Optional[float] = None
    max_size_mb: Optional[float] = None
    min_resolution: Optional[int] = None  # e.g. 480, 720, 1080, 2160
    include_unknown_meta: bool = True
    days_ago: Optional[int] = None
    channel: Optional[str] = None
    sort_by: Literal["score", "date", "duration", "resolution", "size"] = "score"


class SearchRequest(BaseModel):
    query: str = ""
    mode: Literal["hybrid", "local_only", "web_only", "mtproto_only"] = "hybrid"
    limit: int = Field(default=60, ge=1, le=200)
    filters: SearchFilter = Field(default_factory=SearchFilter)


class SourceStat(BaseModel):
    name: str
    count: int = 0
    elapsed_ms: int = 0
    note: str = ""


class SearchResponse(BaseModel):
    query: str
    mode: str
    expanded_terms: list[str] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    discovered_channels: list[str] = Field(default_factory=list)
    total_candidates: int = 0
    total_returned: int = 0
    elapsed_ms: int = 0
    sources: list[SourceStat] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    items: list[VideoItem] = Field(default_factory=list)


class ChannelInfo(BaseModel):
    username: str
    title: str = ""
    is_seed: bool = True
    last_scanned_at: Optional[str] = None
    video_count: int = 0
    status: str = "active"
    added_at: Optional[str] = None


class ChannelAddRequest(BaseModel):
    username: str
    title: str = ""
    is_seed: bool = True


class ScanRequest(BaseModel):
    usernames: list[str] = Field(default_factory=list)
    pages_per_channel: int = Field(default=3, ge=1, le=15)
    use_mtproto_if_available: bool = True


class ScanStatus(BaseModel):
    running: bool = False
    total_channels: int = 0
    completed_channels: int = 0
    current_channel: str = ""
    videos_added: int = 0
    errors: list[str] = Field(default_factory=list)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class ProxyTestResult(BaseModel):
    ok: bool
    proxy_url: Optional[str] = None
    tme_reachable: bool = False
    latency_ms: Optional[int] = None
    message: str = ""


class TgSendCodeRequest(BaseModel):
    phone: str


class TgVerifyRequest(BaseModel):
    phone: str
    code: str
    password: Optional[str] = None


class TgStatusResponse(BaseModel):
    configured: bool
    authorized: bool
    connected: bool
    user_display: str = ""
    user_id: Optional[int] = None
    bot_running: bool = False
    message: str = ""
