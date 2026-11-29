from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import jieba
from pypinyin import Style, lazy_pinyin
import zhconv

jieba.setLogLevel(logging.WARNING)

STOPWORDS = {
    "的", "了", "呢", "啊", "吧", "吗", "呀", "和", "与", "或", "在", "是", "有",
    "找", "搜", "搜索", "一下", "一个", "请问", "有没有", "关于", "相关", "那个",
    "the", "a", "an", "of", "for", "to", "in", "on", "with", "and", "or",
}

GENERIC_MEDIA_WORDS = {"视频", "影片", "录像", "video", "videos", "mp4", "clip"}


@dataclass
class ExpandedQuery:
    raw: str
    normalized: str
    traditional: str
    tokens: list[str] = field(default_factory=list)
    atomic_keywords: list[str] = field(default_factory=list)
    keyword_synonyms: dict[str, list[str]] = field(default_factory=dict)
    search_queries: list[str] = field(default_factory=list)
    hashtags: list[str] = field(default_factory=list)
    synonym_terms: list[str] = field(default_factory=list)
    pinyin_full: str = ""
    pinyin_compact: str = ""
    pinyin_abbr: str = ""
    is_pure_ascii_alpha: bool = False


def _dedup_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = item.strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def _contains_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


class QueryExpander:
    def __init__(self, synonyms: dict[str, list[str]] | None = None) -> None:
        self.synonyms = synonyms or {}
        self._syn_groups: dict[str, list[str]] = {}
        for key, vals in self.synonyms.items():
            group = _dedup_preserve(
                [zhconv.convert(key, "zh-cn").lower()] + [zhconv.convert(v, "zh-cn").lower() for v in vals]
            )
            for term in group:
                existing = self._syn_groups.setdefault(term, [])
                for g in group:
                    if g != term and g not in existing:
                        existing.append(g)

    def expand(self, raw_query: str) -> ExpandedQuery:
        raw = (raw_query or "").strip()
        if not raw:
            return ExpandedQuery(raw="", normalized="", traditional="")

        cleaned = re.sub(r"[#@,，。！？!?:：;；/\\|()\[\]{}]+", " ", raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        normalized = zhconv.convert(cleaned, "zh-cn").lower()
        traditional = zhconv.convert(cleaned, "zh-tw").lower()

        # Tokenize using space split + jieba segmentation
        raw_tokens: list[str] = []
        atomic_raw: list[str] = []

        for part in normalized.split():
            if _contains_cjk(part) and len(part) > 2:
                raw_tokens.append(part)
                segs = [s.strip() for s in jieba.cut(part) if s.strip()]
                meaningful_segs = [s for s in segs if len(s) >= 2 or s.isalnum()]
                if meaningful_segs:
                    atomic_raw.extend(meaningful_segs)
                else:
                    atomic_raw.append(part)
                for seg in jieba.cut_for_search(part):
                    seg = seg.strip()
                    if len(seg) >= 2 or (seg.isalnum() and len(seg) >= 2):
                        raw_tokens.append(seg)
            else:
                raw_tokens.append(part)
                atomic_raw.append(part)

        tokens = [t for t in _dedup_preserve(raw_tokens) if t not in STOPWORDS]
        non_generic = [t for t in tokens if t not in GENERIC_MEDIA_WORDS]
        if non_generic:
            tokens = non_generic
        if not tokens and normalized:
            tokens = [normalized]

        atomic_keywords = [t for t in _dedup_preserve(atomic_raw) if t not in STOPWORDS]
        atomic_non_generic = [t for t in atomic_keywords if t not in GENERIC_MEDIA_WORDS]
        if atomic_non_generic:
            atomic_keywords = atomic_non_generic
        if not atomic_keywords:
            atomic_keywords = list(tokens[:4]) if tokens else ([normalized] if normalized else [])

        # Per-keyword synonym map (for accurate keyword hit-rate calculation)
        keyword_synonyms: dict[str, list[str]] = {}
        for kw in atomic_keywords:
            syns = [s for s in self._syn_groups.get(kw, []) if s != kw]
            if syns:
                keyword_synonyms[kw] = syns

        # Round-robin global synonym list across tokens
        per_token_syns: list[list[str]] = []
        for tok in [normalized, *atomic_keywords, *tokens]:
            syns = [s for s in self._syn_groups.get(tok, []) if s not in tokens and s != normalized]
            if syns:
                per_token_syns.append(syns)

        synonym_terms: list[str] = []
        max_len = max((len(s) for s in per_token_syns), default=0)
        for idx in range(max_len):
            for group in per_token_syns:
                if idx < len(group):
                    synonym_terms.append(group[idx])
        synonym_terms = _dedup_preserve(synonym_terms)[:12]

        # Build upstream search queries (high recall, bounded count)
        search_queries: list[str] = [normalized]
        if traditional and traditional != normalized:
            search_queries.append(traditional)

        if len(atomic_keywords) >= 2:
            search_queries.append(" ".join(atomic_keywords[:2]))
            search_queries.append(atomic_keywords[0])
            search_queries.append(atomic_keywords[1])
        elif atomic_keywords and atomic_keywords[0] != normalized:
            search_queries.append(atomic_keywords[0])

        for syn in synonym_terms[:2]:
            search_queries.append(syn)

        search_queries = _dedup_preserve(search_queries)[:6]

        # Hashtag candidates (no spaces, no '#')
        hashtags: list[str] = []
        compact_norm = re.sub(r"\s+", "", normalized)
        if 1 <= len(compact_norm) <= 24:
            hashtags.append(compact_norm)
        for tok in atomic_keywords[:3]:
            ctok = re.sub(r"\s+", "", tok)
            if 2 <= len(ctok) <= 20:
                hashtags.append(ctok)
        if traditional and traditional != normalized:
            ctrad = re.sub(r"\s+", "", traditional)
            if 1 <= len(ctrad) <= 24:
                hashtags.append(ctrad)
        hashtags = _dedup_preserve(hashtags)[:4]

        # Pinyin extraction for fuzzy/homophone matching
        py_full_list = lazy_pinyin(normalized, style=Style.NORMAL, errors="default")
        py_abbr_list = lazy_pinyin(normalized, style=Style.FIRST_LETTER, errors="default")
        pinyin_full = re.sub(r"[^a-z0-9]+", " ", " ".join(py_full_list)).strip()
        pinyin_compact = re.sub(r"[^a-z0-9]+", "", "".join(py_full_list)).strip()
        pinyin_abbr = re.sub(r"[^a-z0-9]+", "", "".join(py_abbr_list)).strip()
        is_pure_ascii_alpha = bool(re.fullmatch(r"[a-zA-Z\s]+", cleaned))

        return ExpandedQuery(
            raw=raw,
            normalized=normalized,
            traditional=traditional,
            tokens=tokens,
            atomic_keywords=atomic_keywords,
            keyword_synonyms=keyword_synonyms,
            search_queries=search_queries,
            hashtags=hashtags,
            synonym_terms=synonym_terms,
            pinyin_full=pinyin_full,
            pinyin_compact=pinyin_compact,
            pinyin_abbr=pinyin_abbr,
            is_pure_ascii_alpha=is_pure_ascii_alpha,
        )
