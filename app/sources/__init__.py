"""Pluggable book source adapters and registry.

Adding a new store source means implementing BookSource in app/sources/<name>.py
and registering an instance below. Routes, AI tools, MCP tools, and the download
worker all dispatch through `registry`.
"""
from __future__ import annotations

import asyncio
import re
from abc import ABC, abstractmethod


class SourceError(Exception):
    """Base error for all book source adapters."""


class SourceConfigError(SourceError):
    """Permanent configuration problem — retries will not help."""


class SourceUnavailable(SourceError):
    """Transient mirror/network/bot-check/quota error — retryable."""


class SourceQuotaExhausted(SourceUnavailable):
    """Quota exhausted error carrying an optional UTC reset timestamp."""

    def __init__(self, message: str = "quota exhausted", reset_at: str | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at or None


def parse_size(s: str | None) -> int | None:
    """'1.8 MB' -> bytes (approximate; display strings round). None if unparseable."""
    try:
        m = re.match(r"([\d.]+)\s*(B|kB|MB|GB|TB)", (s or "").strip(), re.I)
        if not m:
            return None
        mult = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12}[m.group(2).lower()]
        return int(float(m.group(1)) * mult)
    except ValueError:  # e.g. "1.2.3 MB" — malformed input must not crash the worker
        return None


_LANG_ALIASES: dict[str, tuple[str, ...]] = {
    "en": ("en", "eng", "english"),
    "vi": ("vi", "vie", "vietnamese", "tiếng việt"),
    "fr": ("fr", "fra", "fre", "french", "français"),
    "de": ("de", "deu", "ger", "german", "deutsch"),
    "es": ("es", "spa", "spanish", "español"),
    "ru": ("ru", "rus", "russian", "русский"),
    "zh": ("zh", "zho", "chi", "chinese", "中文"),
    "ja": ("ja", "jpn", "japanese", "日本語"),
    "ko": ("ko", "kor", "korean", "한국어"),
    "it": ("it", "ita", "italian", "italiano"),
    "pt": ("pt", "por", "portuguese", "português"),
    "nl": ("nl", "nld", "dut", "dutch", "nederlands"),
    "pl": ("pl", "pol", "polish", "polski"),
    "ar": ("ar", "ara", "arabic", "العربية"),
}

_LANG_CANON: dict[str, str] = {}
for _code, _names in _LANG_ALIASES.items():
    for _n in _names:
        _LANG_CANON[_n] = _code


def normalize_language(lang: str) -> str:
    """Fold 'English', 'eng', 'en [en]', 'en-US' -> canonical ISO code when known,
    else lowercase cleaned text."""
    s = (lang or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if s in _LANG_CANON:
        return _LANG_CANON[s]
    base = re.split(r"[-_/;, ]+", s, maxsplit=1)[0]
    if base in _LANG_CANON:
        return _LANG_CANON[base]
    return s


def matches_language(row_lang: str, want_lang: str) -> bool:
    """True when no filter is requested or row_lang matches want_lang across
    ISO codes and English names (e.g. 'en' <-> 'English') without matching
    2-letter codes as substrings inside unrelated names (e.g. 'en' in 'french')."""
    want = normalize_language(want_lang)
    if not want:
        return True
    have_raw = (row_lang or "").strip().lower()
    if not have_raw:
        return False
    parts = [p.strip() for p in re.split(r"[,;/]+", have_raw) if p.strip()]
    for part in parts:
        if normalize_language(part) == want:
            return True
    tokens = [t.strip() for t in re.split(r"[\s,;/()\[\]-]+", have_raw) if t.strip()]
    for tok in tokens:
        if normalize_language(tok) == want:
            return True
    if len(want) >= 4 and want not in _LANG_ALIASES:
        return want in have_raw
    return False


def _norm_dedup(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _row_richness(r: dict) -> int:
    score = 0
    for k in ("cover", "isbn", "publisher", "description", "year", "language", "size", "rating"):
        if str(r.get(k) or "").strip():
            score += 1
    return score


def _dedup_keys(r: dict) -> list[str]:
    keys: list[str] = []
    rid = str(r.get("id") or "").strip().lower()
    if re.fullmatch(r"[a-f0-9]{32}", rid):
        keys.append(f"md5:{rid}")
    title = _norm_dedup(str(r.get("name") or ""))
    first_author = _norm_dedup(str(r.get("authors") or "").split(",", 1)[0])
    ext = str(r.get("extension") or "").strip().lower()
    if title:
        keys.append(f"meta:{title}|{first_author}|{ext}")
    if not keys:
        keys.append(f"id:{r.get('source', '')}:{rid}")
    return keys


class BookSource(ABC):
    id: str = ""
    label: str = ""
    badge: str = ""
    book_source_tag: str = ""
    has_quota: bool = False

    @property
    @abstractmethod
    def enabled(self) -> bool:
        ...

    def status_summary(self) -> str:
        return "Enabled" if self.enabled else "Disabled"

    @abstractmethod
    def validate_id(self, book_id: str) -> str:
        ...

    @abstractmethod
    async def search_page(
        self,
        q: str,
        count: int = 20,
        page: int = 1,
        ext: str = "",
        lang: str = "",
    ) -> dict:
        ...

    async def search(
        self,
        q: str,
        count: int = 20,
        page: int = 1,
        ext: str = "",
        lang: str = "",
    ) -> list[dict]:
        return (await self.search_page(q, count=count, page=page, ext=ext, lang=lang))["results"]

    @abstractmethod
    async def download(
        self,
        book_id: str,
        on_progress=None,
        expected_size: int | None = None,
    ) -> tuple[bytes, dict]:
        ...

    async def fetch_cover(self, url: str, prefer_full: bool = False) -> tuple[bytes, str] | None:
        """Fetch a cover image URL for this source; override for mirror rotation or custom headers."""
        from .. import ingestion

        return await ingestion.default_cover_fetcher(url)


_ALIASES: dict[str, str] = {"zlib": "zlibrary"}


class SourceRegistry:
    def __init__(self) -> None:
        self._sources: dict[str, BookSource] = {}

    def register(self, source: BookSource) -> None:
        self._sources[source.id] = source

    def unregister(self, source_id: str) -> None:
        self._sources.pop(source_id, None)

    def get(self, source_id: str) -> BookSource | None:
        sid = (source_id or "").strip().lower()
        sid = _ALIASES.get(sid, sid)
        return self._sources.get(sid)

    def all(self) -> list[BookSource]:
        return list(self._sources.values())

    def enabled(self) -> list[BookSource]:
        return [s for s in self._sources.values() if s.enabled]

    def ids(self) -> list[str]:
        return list(self._sources.keys())

    def enabled_ids(self) -> list[str]:
        return [s.id for s in self._sources.values() if s.enabled]

    def default_id(self) -> str:
        if "zlibrary" in self._sources and self._sources["zlibrary"].enabled:
            return "zlibrary"
        en = self.enabled_ids()
        if en:
            return en[0]
        return "libgen" if "libgen" in self._sources else (next(iter(self._sources), ""))

    def describe(self) -> list[dict]:
        return [
            {
                "id": s.id,
                "label": s.label,
                "badge": s.badge,
                "enabled": s.enabled,
                "has_quota": s.has_quota,
                "status": s.status_summary(),
            }
            for s in self._sources.values()
        ]

    async def search_all(
        self,
        q: str,
        count: int = 20,
        page: int = 1,
        ext: str = "",
        lang: str = "",
    ) -> dict:
        sources = self.enabled()
        if not sources:
            raise SourceConfigError("No book sources are currently enabled")
        per_source = max(1, count)
        tasks = [
            s.search_page(q, count=per_source, page=page, ext=ext, lang=lang)
            for s in sources
        ]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        buckets: list[list[dict]] = []
        errors: dict[str, str] = {}
        searched_ids: list[str] = []
        any_has_more = False
        known_totals: list[int] = []
        unknown_more = False

        for src, out in zip(sources, outcomes):
            if isinstance(out, Exception):
                errors[src.id] = str(out)[:300]
                continue
            searched_ids.append(src.id)
            rows = list(out.get("results") or [])
            for r in rows:
                r.setdefault("source", src.id)
            buckets.append(rows)
            if out.get("has_more"):
                any_has_more = True
            tp = out.get("total_pages")
            if isinstance(tp, int) and tp >= 1:
                known_totals.append(tp)
            elif out.get("has_more"):
                unknown_more = True

        if not searched_ids:
            detail = "; ".join(f"{k}: {v}" for k, v in errors.items())
            raise SourceUnavailable(detail or "All book sources failed")

        # Interleave round-robin across sources so neither buries the other,
        # and deduplicate keeping the richer metadata row while preserving
        # cross-source alternatives (e.g. zero-quota LibGen copies).
        def _alt_entry(r: dict) -> dict:
            src_obj = self._sources.get(str(r.get("source") or ""))
            return {
                "source": r.get("source") or "",
                "label": src_obj.label if src_obj else str(r.get("source") or ""),
                "badge": src_obj.badge if src_obj else str(r.get("source") or ""),
                "has_quota": bool(src_obj.has_quota) if src_obj else False,
                "id": r.get("id") or "",
                "name": r.get("name") or "",
                "authors": r.get("authors") or "",
                "cover": r.get("cover") or "",
                "extension": r.get("extension") or "",
                "size": r.get("size") or "",
                "isbn": r.get("isbn") or "",
                "year": r.get("year") or "",
                "language": r.get("language") or "",
                "publisher": r.get("publisher") or "",
                "description": r.get("description") or "",
                "url": r.get("url") or "",
            }

        merged: list[dict] = []
        seen: dict[str, int] = {}
        max_len = max((len(b) for b in buckets), default=0)
        for i in range(max_len):
            for bucket in buckets:
                if i >= len(bucket):
                    continue
                row = bucket[i]
                keys = _dedup_keys(row)
                hit = next((seen[k] for k in keys if k in seen), None)
                if hit is not None:
                    prev = merged[hit]
                    prev_alts = list(prev.get("alternatives") or [])
                    if _row_richness(row) > _row_richness(prev):
                        loser = prev
                        winner = dict(row)
                    else:
                        loser = row
                        winner = prev
                    if loser.get("source") and loser.get("source") != winner.get("source"):
                        if not any(a.get("source") == loser.get("source") for a in prev_alts):
                            prev_alts.append(_alt_entry(loser))
                    if prev_alts:
                        winner["alternatives"] = prev_alts
                    merged[hit] = winner
                    for k in keys:
                        seen[k] = hit
                    continue
                new_idx = len(merged)
                merged.append(row)
                for k in keys:
                    seen[k] = new_idx

        agg_total_pages = None if unknown_more else (max(known_totals) if known_totals else None)
        return {
            "results": merged,
            "page": max(1, page),
            "total_pages": agg_total_pages,
            "has_more": any_has_more,
            "errors": errors,
            "sources_searched": searched_ids,
        }


from .libgen import LibGenSource, libgen_source  # noqa: E402
from .zlibrary import ZLibrarySource, zlib_source  # noqa: E402

registry = SourceRegistry()
registry.register(zlib_source)
registry.register(libgen_source)

__all__ = [
    "BookSource",
    "LibGenSource",
    "SourceConfigError",
    "SourceError",
    "SourceQuotaExhausted",
    "SourceRegistry",
    "SourceUnavailable",
    "ZLibrarySource",
    "libgen_source",
    "matches_language",
    "normalize_language",
    "parse_size",
    "registry",
    "zlib_source",
]
