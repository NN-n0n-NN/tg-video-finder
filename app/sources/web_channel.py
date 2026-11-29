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

        # Strict video check: ignore text-only or photo-only posts
        video_player = (
            msg_el.select_one(".tgme_widget_message_video_player")
            or msg_el.select_one(".tgme_widget_message_video_wrap")
            or msg_el.select_one(".tgme_widget_message_roundvideo_player")
            or msg_el.select_one("video")
        )
        duration_el = msg_el.select_one(".message_video_duration")
        if video_player is None and duration_el is None:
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

        all_items: list[VideoItem] = []
        seen_ids: set[int] = set()
        channel_title = ""
        before_id: Optional[int] = None

        async with httpx.AsyncClient(
            proxy=proxy_url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        ) as client:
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

                # If querying with ?q=, Telegram web preview usually returns one filtered view;
                # paginate only if we still have room and another page requested.
                if page_idx + 1 < pages:
                    await asyncio.sleep(0.35)

        return all_items, channel_title

    async def search_channels_batch(
        self,
        usernames: list[str],
        queries: list[str],
        proxy_url: Optional[str] = None,
        concurrency: int = 5,
        timeout: float = 12.0,
    ) -> tuple[list[VideoItem], dict[str, str]]:
        sem = asyncio.Semaphore(max(1, concurrency))
        videos: list[VideoItem] = []
        titles: dict[str, str] = {}

        # Limit query variants per channel to avoid redundant network traffic
        q_list = queries[:2] if queries else [""]

        async def _worker(ch: str, q: str) -> None:
            async with sem:
                items, title = await self.fetch_channel_videos(
                    username=ch,
                    query=q,
                    pages=1,
                    proxy_url=proxy_url,
                    timeout=timeout,
                )
                if title:
                    titles[ch] = title
                videos.extend(items)

        tasks = [_worker(ch, q) for ch in usernames for q in q_list]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        return videos, titles
