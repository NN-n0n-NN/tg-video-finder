from __future__ import annotations

import asyncio
import base64
import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup
import httpx

from app.sources.web_channel import USER_AGENT

RESERVED_TME_PATHS = {
    "s", "addstickers", "addtheme", "joinchat", "proxy", "socks", "share",
    "iv", "setlanguage", "bg", "login", "contact", "telegram", "botfather",
    "addemoji", "addlist", "boost", "giftcode", "invoice", "m", "c", "a",
    "faq", "blog", "apps", "dl", "privacy", "tos", "press",
    "usearchrobot", "tgsaddbot", "tgramsbot", "lyzemcom",
}

TME_CHANNEL_RE = re.compile(r"t\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:[/?#\"'&<\s]|$)")
TG_DOMAIN_RE = re.compile(r"tg://resolve\?domain=([A-Za-z][A-Za-z0-9_]{3,31})")
BING_U_RE = re.compile(r"bing\.com/ck/a\?[^\"'\s>]+")


def _decode_bing_redirects(html_text: str) -> str:
    decoded_urls: list[str] = []
    for m in BING_U_RE.finditer(html_text or ""):
        raw_url = m.group(0).replace("&amp;", "&")
        try:
            qs = parse_qs(urlparse("https://www." + raw_url).query)
            u_vals = qs.get("u", [])
            if not u_vals:
                continue
            u = u_vals[0]
            if u.startswith("a1"):
                b64 = u[2:]
                pad = "=" * ((4 - len(b64) % 4) % 4)
                target = base64.urlsafe_b64decode(b64 + pad).decode("utf-8", errors="ignore")
                if "t.me/" in target:
                    decoded_urls.append(target)
        except Exception:
            continue
    return "\n".join(decoded_urls)


def extract_tme_channels_from_text(text: str) -> list[str]:
    decoded = unquote(text or "")
    extra = _decode_bing_redirects(decoded)
    combined = decoded + "\n" + extra
    found: list[str] = []
    seen: set[str] = set()
    for regex in (TME_CHANNEL_RE, TG_DOMAIN_RE):
        for m in regex.finditer(combined):
            ch = m.group(1).lower()
            if ch in RESERVED_TME_PATHS or ch.endswith("bot"):
                continue
            if ch not in seen:
                seen.add(ch)
                found.append(ch)
    return found


class WebDiscoverySource:
    """
    Zero-login, zero-API-key multi-engine public Telegram channel discovery.
    Uses TgramSearch public Telegram directory + optional Brave Search API + Bing/DuckDuckGo
    so searching public Telegram videos works out of the box WITHOUT my.telegram.org!
    """

    async def _query_tgramsearch(
        self, client: httpx.AsyncClient, query: str, host: str = "zh.tgramsearch.com", max_resolve: int = 10
    ) -> list[str]:
        """Search zh/en.tgramsearch.com public Telegram channel directory and resolve channel usernames."""
        found: list[str] = []
        try:
            resp = await client.get(
                f"https://{host}/search",
                params={"query": query},
                timeout=8.0,
                headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            )
            if resp.status_code != 200:
                return []

            soup = BeautifulSoup(resp.text, "html.parser")
            join_paths: list[str] = []
            seen_paths: set[str] = set()
            for a in soup.select("a[href^='/join/']"):
                href = a.get("href", "").strip()
                if href and href not in seen_paths:
                    seen_paths.add(href)
                    join_paths.append(href)
                if len(join_paths) >= max_resolve:
                    break

            if not join_paths:
                return extract_tme_channels_from_text(resp.text)

            sem = asyncio.Semaphore(6)

            async def _resolve_join(path: str) -> list[str]:
                async with sem:
                    try:
                        r = await client.get(
                            f"https://{host}{path}",
                            timeout=6.0,
                            headers={"User-Agent": USER_AGENT},
                        )
                        if r.status_code == 200:
                            return extract_tme_channels_from_text(r.text)
                    except Exception:
                        pass
                    return []

            resolved = await asyncio.gather(*(_resolve_join(p) for p in join_paths), return_exceptions=True)
            for res in resolved:
                if isinstance(res, list):
                    for ch in res:
                        if ch not in found:
                            found.append(ch)
        except Exception:
            pass
        return found

    async def _query_brave(
        self, client: httpx.AsyncClient, query: str, api_key: str
    ) -> list[str]:
        try:
            resp = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": f"site:t.me/s/ {query}", "count": 15},
                headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            parts: list[str] = []
            for item in data.get("web", {}).get("results", []):
                parts.append(item.get("url", ""))
                parts.append(item.get("description", ""))
            return extract_tme_channels_from_text("\n".join(parts))
        except Exception:
            return []

    async def _query_ddg(self, client: httpx.AsyncClient, query: str) -> list[str]:
        found: list[str] = []
        try:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": f"site:t.me/s/ {query}"},
                timeout=4.5,
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
            if resp.status_code == 200:
                found = extract_tme_channels_from_text(resp.text)
        except Exception:
            pass
        return found

    async def discover_channels(
        self,
        queries: list[str],
        proxy_url: Optional[str] = None,
        brave_api_key: str = "",
        max_channels: int = 12,
        timeout: float = 12.0,
    ) -> tuple[list[str], str]:
        if not queries:
            return [], "no_query"

        primary_q = queries[0]
        channels: list[str] = []
        engine_notes: list[str] = []

        async with httpx.AsyncClient(
            proxy=proxy_url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            tasks = [
                self._query_tgramsearch(client, primary_q, host="zh.tgramsearch.com", max_resolve=10),
                self._query_tgramsearch(client, primary_q, host="en.tgramsearch.com", max_resolve=6),
                self._query_ddg(client, primary_q),
            ]
            names = ["中文目录", "国际目录", "DuckDuckGo"]
            if brave_api_key.strip():
                tasks.insert(0, self._query_brave(client, primary_q, brave_api_key.strip()))
                names.insert(0, "Brave")

            if len(queries) > 1 and queries[1] != primary_q and len(queries[1]) >= 2:
                tasks.append(self._query_tgramsearch(client, queries[1], host="zh.tgramsearch.com", max_resolve=6))
                names.append("扩词发现")

            results = await asyncio.gather(*tasks, return_exceptions=True)
            for name, res in zip(names, results):
                if isinstance(res, list) and res:
                    engine_notes.append(f"{name}:{len(res)}")
                    for ch in res:
                        if ch not in channels:
                            channels.append(ch)

        note = (
            f"免登录全网发现 {len(channels)} 个公开频道（{', '.join(engine_notes)}）"
            if channels
            else "暂未发现新频道，已优先检索本地/种子频道"
        )
        return channels[:max_channels], note
