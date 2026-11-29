from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Optional

from rapidfuzz import fuzz
import zhconv

from app.db import normalize_for_index, text_to_pinyin
from app.fuzzy.expander import ExpandedQuery
from app.models import SearchFilter, VideoItem, normalize_channel_username


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _evaluate_atomic_keyword(
    kw: str,
    kw_syns: list[str],
    primary_norm: str,
    file_norm: str,
    channel_norm: str,
    combined_norm: str,
    prim_py_compact: str,
    prim_py_abbr: str,
    all_py_compact: str,
    all_py_abbr: str,
) -> tuple[float, Optional[str], Optional[str]]:
    """
    Evaluate how well a single atomic keyword hits this video.
    Returns (hit_weight in [0.0, 1.0], reason_label, matched_term).
    """
    # 1. Direct exact / simplified-traditional match in caption / file / tags
    if kw in primary_norm:
        if file_norm and kw in file_norm:
            return 1.0, "文件名命中", kw
        return 1.0, "关键词命中", kw

    # 2. Direct match in channel name
    if kw in channel_norm:
        return 0.85, "频道名命中", kw

    # 3. Synonym match
    for syn in kw_syns:
        if syn in primary_norm:
            return 0.85, "同义词扩展", syn
        if syn in channel_norm:
            return 0.72, "同义词扩展", syn

    # 4. Pinyin & Homophone match for this specific keyword
    kw_py_full, kw_py_abbr = text_to_pinyin(kw)
    kw_py_compact = kw_py_full.replace(" ", "")
    is_ascii_kw = bool(re.fullmatch(r"[a-z]+", kw))

    if kw_py_compact and len(kw_py_compact) >= 2:
        if kw_py_compact in prim_py_compact:
            return 0.88, "拼音/谐音命中", kw
        if is_ascii_kw and kw_py_compact in prim_py_abbr:
            return 0.82, "拼音首字母命中", kw
        if kw_py_compact in all_py_compact:
            return 0.72, "频道拼音命中", kw
        if is_ascii_kw and kw_py_compact in all_py_abbr:
            return 0.68, "频道首字母命中", kw

    # 5. RapidFuzz typo tolerance for multi-char keyword
    if len(kw) >= 2 and combined_norm:
        part_ratio = fuzz.partial_ratio(kw, primary_norm or combined_norm)
        if part_ratio >= 78.0:
            return round(min(0.82, (part_ratio / 100.0) * 0.85), 2), "拼写容错", kw
        if len(kw_py_compact) >= 4 and (prim_py_compact or all_py_compact):
            py_ratio = fuzz.partial_ratio(kw_py_compact, prim_py_compact or all_py_compact)
            if py_ratio >= 82.0:
                return round(min(0.76, (py_ratio / 100.0) * 0.80), 2), "拼音模糊容错", kw

    return 0.0, None, None


def score_video(video: VideoItem, expanded: ExpandedQuery) -> tuple[float, list[str], list[str]]:
    """
    Compute strict keyword hit-rate & multi-signal fuzzy match score (0-100).
    Also populates video.keyword_hit_rate, video.matched_keyword_count, video.total_keyword_count.
    """
    if not expanded.normalized:
        video.keyword_hit_rate = 100.0
        video.matched_keyword_count = 0
        video.total_keyword_count = 0
        return 100.0, ["全部浏览"], []

    caption_norm = normalize_for_index(video.caption)
    file_norm = normalize_for_index(video.file_name)
    channel_norm = normalize_for_index(f"{video.channel_title} {video.channel_username}")
    tags_norm = normalize_for_index(" ".join(video.hashtags))
    primary_norm = " ".join(p for p in (caption_norm, file_norm, tags_norm) if p).strip()
    combined = " ".join(p for p in (primary_norm, channel_norm) if p).strip()

    if not combined:
        video.keyword_hit_rate = 0.0
        video.matched_keyword_count = 0
        video.total_keyword_count = len(expanded.atomic_keywords)
        return 0.0, [], []

    prim_py_full, prim_py_abbr = text_to_pinyin(primary_norm[:400])
    prim_py_compact = prim_py_full.replace(" ", "")
    all_py_full, all_py_abbr = text_to_pinyin(combined[:400])
    all_py_compact = all_py_full.replace(" ", "")

    reasons: list[str] = []
    matched_terms: list[str] = []

    keywords = expanded.atomic_keywords or [expanded.normalized]
    total_kw = len(keywords)
    matched_kw = 0
    weighted_hit_sum = 0.0

    for kw in keywords:
        w, reason, term = _evaluate_atomic_keyword(
            kw=kw,
            kw_syns=expanded.keyword_synonyms.get(kw, []),
            primary_norm=primary_norm,
            file_norm=file_norm,
            channel_norm=channel_norm,
            combined_norm=combined,
            prim_py_compact=prim_py_compact,
            prim_py_abbr=prim_py_abbr,
            all_py_compact=all_py_compact,
            all_py_abbr=all_py_abbr,
        )
        if w > 0:
            matched_kw += 1
            weighted_hit_sum += w
            if reason:
                reasons.append(reason)
            if term:
                matched_terms.append(term)

    # Keyword hit rate strictly reflects proportion of query keywords matched (0-100%)
    raw_hit_rate = (matched_kw / total_kw) * 100.0 if total_kw > 0 else 0.0
    weighted_rate = (weighted_hit_sum / total_kw) * 100.0 if total_kw > 0 else 0.0

    # Whole-query bonus signals (exact phrase, simplified-traditional, whole pinyin, token reorder)
    q_norm = expanded.normalized
    q_compact = re.sub(r"\s+", "", q_norm)
    combined_compact = re.sub(r"\s+", "", combined)
    primary_compact = re.sub(r"\s+", "", primary_norm)

    phrase_bonus = 0.0
    if q_norm in primary_norm or (q_compact and q_compact in primary_compact):
        phrase_bonus = 12.0
        matched_terms.insert(0, expanded.raw)
        orig_lower = f"{video.caption} {video.file_name} {video.channel_title}".lower()
        if expanded.raw.lower() not in orig_lower and (
            zhconv.convert(expanded.raw, "zh-cn").lower() != expanded.raw.lower()
            or (expanded.traditional != expanded.normalized and expanded.traditional in orig_lower)
        ):
            reasons.insert(0, "简繁互通命中")
        else:
            reasons.insert(0, "精准命中")
    elif q_norm in combined or (q_compact and q_compact in combined_compact):
        phrase_bonus = 6.0
        reasons.insert(0, "频道精准命中")

    # Whole-query pinyin/initials fallback (e.g. searching 'gxmm' for '搞笑猫咪')
    if matched_kw == 0 and expanded.pinyin_compact and len(expanded.pinyin_compact) >= 2:
        if expanded.pinyin_compact in prim_py_compact:
            weighted_rate = max(weighted_rate, 88.0)
            raw_hit_rate = 100.0
            matched_kw = total_kw
            reasons.append("拼音/谐音命中")
        elif expanded.is_pure_ascii_alpha and expanded.pinyin_compact in prim_py_abbr:
            weighted_rate = max(weighted_rate, 84.0)
            raw_hit_rate = 100.0
            matched_kw = total_kw
            reasons.append("拼音首字母命中")
        elif expanded.pinyin_compact in all_py_compact:
            weighted_rate = max(weighted_rate, 76.0)
            raw_hit_rate = 100.0
            matched_kw = total_kw
            reasons.append("频道拼音命中")
        elif expanded.is_pure_ascii_alpha and expanded.pinyin_compact in all_py_abbr:
            weighted_rate = max(weighted_rate, 72.0)
            raw_hit_rate = 100.0
            matched_kw = total_kw
            reasons.append("频道首字母命中")

    # Whole-query RapidFuzz typo fallback when atomic matching missed
    if matched_kw == 0 and len(q_compact) >= 2:
        token_set = fuzz.token_set_ratio(q_norm, combined)
        partial = fuzz.partial_ratio(q_compact, combined_compact)
        fuzzy_best = max(token_set * 0.90, partial * 0.88)
        if fuzzy_best >= 64.0:
            weighted_rate = max(weighted_rate, fuzzy_best * 0.85)
            raw_hit_rate = max(raw_hit_rate, round(fuzzy_best * 0.7, 1))
            reasons.append("拼写/语序容错")

    if matched_kw == total_kw and total_kw > 1 and "精准命中" not in reasons and "简繁互通命中" not in reasons:
        reasons.insert(0, "多词全命中")

    # Final score anchored primarily to keyword hit coverage so higher hit-rate ALWAYS dominates
    # Base score up to 90 from weighted keyword rate + up to 10 from exact phrase / primary caption richness
    score = min(100.0, weighted_rate * 0.92 + phrase_bonus)
    if matched_kw > 0 and primary_norm and any(kw in primary_norm for kw in keywords):
        score = min(100.0, score + 3.0)

    video.keyword_hit_rate = round(min(100.0, max(0.0, raw_hit_rate)), 1)
    video.matched_keyword_count = matched_kw
    video.total_keyword_count = total_kw

    unique_reasons = list(dict.fromkeys(reasons))
    unique_terms = list(dict.fromkeys(t for t in matched_terms if t))
    return round(min(100.0, max(0.0, score)), 1), unique_reasons[:4], unique_terms[:6]


def passes_filters(video: VideoItem, flt: SearchFilter) -> bool:
    if flt.channel:
        target_ch = normalize_channel_username(flt.channel)
        if target_ch and target_ch not in video.channel_username:
            return False

    if flt.min_duration is not None:
        if video.duration_sec is None:
            if not flt.include_unknown_meta:
                return False
        elif video.duration_sec < flt.min_duration:
            return False

    if flt.max_duration is not None:
        if video.duration_sec is None:
            if not flt.include_unknown_meta:
                return False
        elif video.duration_sec > flt.max_duration:
            return False

    if flt.min_size_mb is not None:
        if video.file_size is None:
            if not flt.include_unknown_meta:
                return False
        elif video.file_size < flt.min_size_mb * 1024 * 1024:
            return False

    if flt.max_size_mb is not None:
        if video.file_size is None:
            if not flt.include_unknown_meta:
                return False
        elif video.file_size > flt.max_size_mb * 1024 * 1024:
            return False

    if flt.min_resolution is not None:
        edge = video.short_edge
        if edge is None:
            if not flt.include_unknown_meta:
                return False
        elif edge < flt.min_resolution - 40:
            return False

    if flt.days_ago is not None and flt.days_ago > 0:
        dt = _parse_iso_dt(video.published_at)
        if dt is None:
            if not flt.include_unknown_meta:
                return False
        else:
            cutoff = datetime.now(timezone.utc) - timedelta(days=flt.days_ago)
            if dt < cutoff:
                return False

    return True


def rank_and_filter_videos(
    candidates: list[VideoItem],
    expanded: ExpandedQuery,
    flt: SearchFilter,
    limit: int = 60,
    min_score: float = 25.0,
) -> list[VideoItem]:
    scored: list[VideoItem] = []
    has_query = bool(expanded.normalized)

    for item in candidates:
        if not passes_filters(item, flt):
            continue
        sc, reasons, terms = score_video(item, expanded)
        if has_query and sc < min_score and item.keyword_hit_rate <= 0:
            continue
        item.fuzzy_score = sc
        item.matched_reasons = reasons
        item.matched_terms = terms
        scored.append(item)

    if flt.sort_by == "date":
        scored.sort(key=lambda v: (v.published_at or "", v.keyword_hit_rate, v.fuzzy_score), reverse=True)
    elif flt.sort_by == "duration":
        scored.sort(key=lambda v: (v.duration_sec or -1, v.keyword_hit_rate, v.fuzzy_score), reverse=True)
    elif flt.sort_by == "resolution":
        scored.sort(key=lambda v: (v.short_edge or -1, v.keyword_hit_rate, v.fuzzy_score), reverse=True)
    elif flt.sort_by == "size":
        scored.sort(key=lambda v: (v.file_size or -1, v.keyword_hit_rate, v.fuzzy_score), reverse=True)
    else:
        # Strict keyword hit-rate primary ordering, then fuzzy score, then recency
        scored.sort(
            key=lambda v: (v.keyword_hit_rate, v.fuzzy_score, v.published_at or ""),
            reverse=True,
        )

    return scored[:limit]
