from __future__ import annotations

import asyncio
import re
from typing import Optional
from urllib.parse import quote_plus

from bs4 import BeautifulSoup
import httpx

from app.models import VideoItem, normalize_channel_username

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def parse_duration_to_sec(raw: str) -> Optional[int]:
    text = (raw or "").strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def parse_views_count(raw: str) -> Optional[int]:
    text = (raw or "").strip().upper()
    if not text:
        return None
    m = re.match(r"^([\d.]+)\s*([KMB]?)$", text)
    if not m:
        return None
    val = float(m.group(1))
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[m.group(2)]
    return int(val * mult)


def _extract_bg_url(style: str) -> Optional[str]:
    if not style:
        return None
    m = re.search(r"url\(['\"]?(https?://[^'\"\)]+)['\"]?\)", style)
    return m.group(1) if m else None


def parse_tme_channel_html(html: str, channel_username: str) -> tuple[list[VideoItem], str, Optional[int]]:
    """Parse https://t.me/s/<channel> HTML and extract strictly video messages."""
    norm_ch = normalize_channel_username(channel_username)
    soup = BeautifulSoup(html, "html.parser")

    title_el = soup.select_one(".tgme_channel_info_header_title")
    channel_title = title_el.get_text(" ", strip=True) if title_el else ""

    items: list[VideoItem] = []
    oldest_msg_id: Optional[int] = None

    for msg_el in soup.select(".tgme_widget_message"):
        data_post = msg_el.get("data-post", "")
        if "/" not in data_post:
            continue
        post_ch, post_id_str = data_post.rsplit("/", 1)
        try:
            msg_id = int(post_id_str)
        except ValueError:
            continue

        if oldest_msg_id is None or msg_id < oldest_msg_id:
            oldest_msg_id = msg_id

        # Strict video check: capture normal videos, round videos, AND large (>20MB) video files
        video_player = (
            msg_el.select_one(".tgme_widget_message_video_player")
            or msg_el.select_one(".tgme_widget_message_video_wrap")
            or msg_el.select_one(".tgme_widget_message_roundvideo_player")
            or msg_el.select_one("video")
        )
        duration_el = msg_el.select_one(".message_video_duration")
        doc_title_el = msg_el.select_one(".tgme_widget_message_document_title")
        doc_file_name = doc_title_el.get_text(" ", strip=True) if doc_title_el else ""
        is_video_doc = bool(
            re.search(r"\.(mp4|mkv|mov|avi|webm|m4v|ts|flv|wmv)$", doc_file_name, re.I)
        )
        media_unsupported = msg_el.select_one(".message_media_not_supported_label")
        is_large_video_notice = bool(
            media_unsupported
            and any(
                k in media_unsupported.get_text(" ", strip=True).lower()
                for k in ("video", "media is too big", "视频")
            )
        )
        if video_player is None and duration_el is None and not is_video_doc and not is_large_video_notice:
            continue

        # Caption
        text_el = msg_el.select_one(".tgme_widget_message_text")
        caption = ""
        if text_el:
            for br in text_el.find_all("br"):
                br.replace_with("\n")
            caption = text_el.get_text("", strip=False).strip()

        hashtags = re.findall(r"#([\w\u4e00-\u9fff]+)", caption)

        # Duration
        duration_sec = parse_duration_to_sec(duration_el.get_text(strip=True)) if duration_el else None

        # Thumbnail & Direct Video Source URL (when exposed in public preview)
        thumb_url: Optional[str] = None
        direct_video_url: Optional[str] = None
        thumb_el = msg_el.select_one(".tgme_widget_message_video_thumb")
        if thumb_el and thumb_el.get("style"):
            thumb_url = _extract_bg_url(thumb_el["style"])
        vid_tag = msg_el.select_one("video")
        if vid_tag:
            if not thumb_url and vid_tag.get("poster"):
                thumb_url = vid_tag["poster"]
            if vid_tag.get("src"):
                direct_video_url = vid_tag["src"]
            else:
                src_tag = vid_tag.select_one("source[src]")
                if src_tag and src_tag.get("src"):
                    direct_video_url = src_tag["src"]

        # Timestamp & views
        time_el = msg_el.select_one("time[datetime]")
        published_at = time_el["datetime"] if time_el and time_el.get("datetime") else None

        views_el = msg_el.select_one(".tgme_widget_message_views")
        views = parse_views_count(views_el.get_text(strip=True)) if views_el else None

        actual_ch = normalize_channel_username(post_ch) or norm_ch
        items.append(
            VideoItem(
                channel_username=actual_ch,
                channel_title=channel_title,
                message_id=msg_id,
                caption=caption,
                file_name=doc_file_name,
                hashtags=list(dict.fromkeys(hashtags)),
                duration_sec=duration_sec,
                published_at=published_at,
                views=views,
                thumb_url=thumb_url,
                direct_video_url=direct_video_url,
                source="web_channel",
            )
        )

    return items, channel_title, oldest_msg_id


class WebChannelSource:
    """Fetches public Telegram channels via https://t.me/s/<channel> without login."""

    async def _fetch_with_client(
        self,
        client: httpx.AsyncClient,
        username: str,
        query: str = "",
        pages: int = 1,
    ) -> tuple[list[VideoItem], str]:
        norm = normalize_channel_username(username)
        if not norm:
            return [], ""

        all_items: list[VideoItem] = []
        seen_ids: set[int] = set()
        channel_title = ""
        before_id: Optional[int] = None

        for page_idx in range(max(1, pages)):
            url = f"https://t.me/s/{norm}"
            params = []
            if query:
                params.append(f"q={quote_plus(query)}")
            if before_id is not None:
                params.append(f"before={before_id}")
            if params:
                url += "?" + "&".join(params)

            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    break
                # If Telegram redirected away from /s/ (e.g. group, private, or nonexistent), stop immediately
                if "/s/" not in str(resp.url):
                    break
                html = resp.text
            except Exception:
                break

            page_items, parsed_title, oldest_id = parse_tme_channel_html(html, norm)
            if parsed_title and not channel_title:
                channel_title = parsed_title

            for item in page_items:
                if item.message_id not in seen_ids:
                    seen_ids.add(item.message_id)
                    all_items.append(item)

            if oldest_id is None or oldest_id == before_id:
                break
            before_id = oldest_id

            if page_idx + 1 < pages:
                await asyncio.sleep(0.35)

        return all_items, channel_title

    async def fetch_channel_videos(
        self,
        username: str,
        query: str = "",
        pages: int = 1,
        proxy_url: Optional[str] = None,
        timeout: float = 12.0,
    ) -> tuple[list[VideoItem], str]:
        norm = normalize_channel_username(username)
        if not norm:
            return [], ""

        async with httpx.AsyncClient(
            proxy=proxy_url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        ) as client:
            return await self._fetch_with_client(client, norm, query=query, pages=pages)

    async def search_channels_batch(
        self,
        usernames: list[str],
        queries: list[str],
        proxy_url: Optional[str] = None,
        concurrency: int = 12,
        timeout: float = 8.0,
    ) -> tuple[list[VideoItem], dict[str, str]]:
        sem = asyncio.Semaphore(max(1, concurrency))
        videos: list[VideoItem] = []
        titles: dict[str, str] = {}

        primary_q = queries[0] if queries else ""
        secondary_q = queries[1] if len(queries) > 1 else ""

        async with httpx.AsyncClient(
            proxy=proxy_url,
            timeout=min(timeout, 6.5),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=20),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        ) as client:
            async def _worker(ch: str) -> None:
                async with sem:
                    ch_videos: dict[int, VideoItem] = {}
                    items, title = await self._fetch_with_client(client, ch, query=primary_q, pages=1)
                    if title:
                        titles[ch] = title
                    for v in items:
                        ch_videos[v.message_id] = v

                    # If channel has no title at all, it redirected away from /s/ (group or dead channel) — bail fast!
                    if not title:
                        return

                    # Try secondary expanded keyword (e.g. Traditional Chinese variant or top synonym) when primary returned few
                    if len(ch_videos) < 3 and secondary_q and secondary_q != primary_q:
                        items2, title2 = await self._fetch_with_client(client, ch, query=secondary_q, pages=1)
                        if title2 and not titles.get(ch):
                            titles[ch] = title2
                        for v in items2:
                            ch_videos.setdefault(v.message_id, v)

                    # Fallback: fetch latest public videos of this topic-matched channel
                    # (handles channels whose title matched the query while video captions omit repeating it)
                    if len(ch_videos) < 2 and primary_q:
                        latest, title3 = await self._fetch_with_client(client, ch, query="", pages=1)
                        if title3 and not titles.get(ch):
                            titles[ch] = title3
                        for v in latest:
                            ch_videos.setdefault(v.message_id, v)

                    videos.extend(ch_videos.values())

            tasks = [_worker(ch) for ch in usernames]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        return videos, titles
