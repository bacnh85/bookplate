"""Library Genesis (libgen.li mirror family) adapter — pure httpx, no login/quota.

Supports:
- Configurable comma/newline-separated mirror list (`libgen.mirrors`) with automatic
  failover and in-memory caching of the last healthy mirror.
- Searching books + fiction + comics collections (`topics[]=l&topics[]=f&topics[]=c`).
- Direct download resolution via `ads.php?md5=...` -> `get.php?md5=...&key=...`,
  SSRF-pinned file fetch (`app/webfetch.py`), MD5 verification, and progress updates.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

import httpx

from .. import metadata, settings
from ..webfetch import MAX_COVER_BYTES, fetch_bytes_with_meta, resolve_public_ip
from . import BookSource, SourceConfigError, SourceUnavailable, matches_language

DEFAULT_MIRRORS: tuple[str, ...] = (
    "https://libgen.li",
    "https://libgen.vg",
    "https://libgen.la",
    "https://libgen.bz",
    "https://libgen.gl",
)

BOOK_MAX_BYTES = 512 * 1024 * 1024
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_MIRRORS = 12
MIRROR_CACHE_TTL_S = 1800  # 30 minutes
COVER_CACHE_TTL_S = 3600   # 1 hour
COVER_CACHE_MAX = 256
COVER_CACHE_MAX_BYTES = 32 * 1024 * 1024
COVER_NEG_TTL_S = 60
COVER_NEG_MAX = 512
MAX_HOPS = 5

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:134.0) "
        "Gecko/20100101 Firefox/134.0"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_MD5_RE = re.compile(r"[a-f0-9]{32}")
_MD5_HREF_RE = re.compile(r"(?:[?&]md5=|/md5/)([a-fA-F0-9]{32})")
_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")
_SIZE_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:B|KB|kB|MB|GB|TB|KiB|MiB|GiB)\b", re.I)
_ISBN_RE = re.compile(r"\b(?:97[89][-\s]?)?(?:\d[-\s]?){9}[\dXx]\b")
_PAGE_PARAM_RE = re.compile(r"[?&]page=(\d+)")
_LANG_PARAM_RE = re.compile(r"[?&]lang=", re.I)
_PAGINATOR_RE = re.compile(
    r"""new\s+Paginator\s*\(\s*["'][^"']+["']\s*,\s*(\d+)\s*,\s*\d+\s*,\s*(\d+)""",
    re.I,
)
_EXT_RE = re.compile(r"^[a-z][a-z0-9]{0,5}$")
_GET_PHP_RE = re.compile(r'href=["\']([^"\']*get\.php\?[^"\']+)["\']', re.I)
_CD_FILENAME_STAR_RE = re.compile(
    r"filename\*\s*=\s*[A-Za-z0-9_-]+'[A-Za-z0-9_-]*'([^;\r\n]+)", re.I
)
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]+)"|([^;\r\n]+))')
_COVER_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif)$", re.I)


def _clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "")).strip()


def _extract_isbn(text: str) -> str:
    for m in _ISBN_RE.finditer(text or ""):
        digits = re.sub(r"[^0-9Xx]", "", m.group(0)).upper()
        if len(digits) in (10, 13):
            return digits
    return ""


def _validate_single_mirror(item: str) -> str:
    try:
        u = httpx.URL(item)
    except (httpx.InvalidURL, ValueError) as e:
        raise ValueError(f"invalid mirror URL: {item}") from e
    if u.scheme not in ("http", "https") or not u.host:
        raise ValueError(f"invalid mirror URL: {item}")
    if u.username or u.password:
        raise ValueError(f"mirror URL must not contain credentials: {item}")
    try:
        addr = ipaddress.ip_address(u.host.strip("[]"))
    except ValueError:
        addr = None
    if addr is not None and not (addr.is_global and not addr.is_multicast and not addr.is_reserved):
        raise ValueError(f"mirror URL must not target a non-public IP: {item}")
    try:
        netloc = u.netloc.decode("ascii")
    except UnicodeDecodeError as e:
        raise ValueError(f"invalid mirror host: {item}") from e
    return f"{u.scheme}://{netloc}"


def _parse_mirror_list(raw: str) -> list[str]:
    items = [p.strip().rstrip("/") for p in re.split(r"[\s,;]+", raw or "") if p.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        try:
            norm = _validate_single_mirror(item)
        except ValueError:
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
            if len(out) >= MAX_MIRRORS:
                break
    return out


def validate_mirror_urls(raw: str) -> list[str]:
    """Validate admin-entered mirror list. Raises ValueError on bad entry."""
    items = [p.strip().rstrip("/") for p in re.split(r"[\s,;]+", raw or "") if p.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = _validate_single_mirror(item)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    if len(out) > MAX_MIRRORS:
        raise ValueError(f"too many mirrors (max {MAX_MIRRORS})")
    return out


def _looks_like_cover(src: str) -> bool:
    s = (src or "").strip().lower()
    if not s or s.startswith("data:") or s.endswith(".svg"):
        return False
    if any(tok in s for tok in ("/img/", "favicon", "logo", "icon", "blank", "pixel")):
        return False
    return True


def _sanitize_filename(name: str) -> str:
    return Path((name or "").replace("\\", "/")).name.strip()


def _extract_filename_from_cd(cd: str) -> str:
    if not cd:
        return ""
    m = _CD_FILENAME_STAR_RE.search(cd)
    if m:
        return _sanitize_filename(unquote(m.group(1).strip().strip('"')))
    m = _CD_FILENAME_RE.search(cd)
    if m:
        raw = (m.group(1) or m.group(2) or "").strip()
        return _sanitize_filename(unquote(raw))
    return ""


class _TableParser(HTMLParser):
    """Stdlib HTML parser that captures all tables with cell text, links, and imgs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[tuple[bool, list[dict]]]] = []
        self._table_stack: list[list[tuple[bool, list[dict]]]] = []
        self._state_stack: list[tuple[tuple[bool, list[dict]] | None, dict | None, str | None, list[str]]] = []
        self._in_thead = 0
        self._current_row: tuple[bool, list[dict]] | None = None
        self._current_cell: dict | None = None
        self._current_a_href: str | None = None
        self._current_a_text: list[str] = []
        self.page_numbers: list[int] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "a" and ad.get("href"):
            m = _PAGE_PARAM_RE.search(ad["href"])
            if m and _LANG_PARAM_RE.search(ad["href"]) is None:
                try:
                    self.page_numbers.append(int(m.group(1)))
                except ValueError:
                    pass
        if t == "table":
            if self._table_stack:
                self._state_stack.append((
                    self._current_row,
                    self._current_cell,
                    self._current_a_href,
                    self._current_a_text,
                ))
                self._current_row = None
                self._current_cell = None
                self._current_a_href = None
                self._current_a_text = []
            tbl: list[tuple[bool, list[dict]]] = []
            self._table_stack.append(tbl)
            self.tables.append(tbl)
            return
        if not self._table_stack:
            return
        if t == "thead":
            self._in_thead += 1
        elif t == "tr":
            self._current_row = (False, [])
        elif t in ("td", "th") and self._current_row is not None:
            is_hdr = (t == "th") or (self._in_thead > 0)
            if is_hdr and not self._current_row[0]:
                self._current_row = (True, self._current_row[1])
            self._current_cell = {
                "tag": t,
                "text": [],
                "links": [],
                "imgs": [],
                "title_parts": [],
            }
        elif self._current_cell is not None:
            if t == "a" and ad.get("href"):
                self._current_a_href = ad["href"]
                self._current_a_text = []
            elif t == "img" and ad.get("src"):
                self._current_cell["imgs"].append(ad["src"])
            elif t == "br":
                self._current_cell["text"].append(" ")
                if self._current_a_href is not None:
                    self._current_a_text.append(" ")
            elif t in ("i", "font", "span", "small", "div"):
                self._current_cell["text"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self._table_stack:
            return
        if t == "thead" and self._in_thead > 0:
            self._in_thead -= 1
        elif t == "a" and self._current_cell is not None and self._current_a_href is not None:
            atext = _clean_text("".join(self._current_a_text))
            self._current_cell["links"].append((self._current_a_href, atext))
            self._current_a_href = None
            self._current_a_text = []
        elif t in ("td", "th") and self._current_cell is not None and self._current_row is not None:
            self._current_cell["text_str"] = _clean_text("".join(self._current_cell["text"]))
            self._current_row[1].append(self._current_cell)
            self._current_cell = None
        elif t == "tr" and self._current_row is not None:
            if self._current_row[1]:
                self._table_stack[-1].append(self._current_row)
            self._current_row = None
        elif t == "table":
            self._table_stack.pop()
            if self._state_stack:
                (
                    self._current_row,
                    self._current_cell,
                    self._current_a_href,
                    self._current_a_text,
                ) = self._state_stack.pop()
            else:
                self._current_row = None
                self._current_cell = None
                self._current_a_href = None
                self._current_a_text = []

    def handle_data(self, data: str) -> None:
        if self._current_cell is not None:
            self._current_cell["text"].append(data)
            if self._current_a_href is not None:
                self._current_a_text.append(data)


def _header_col_map(header_cells: list[dict]) -> dict[str, int]:
    """Map semantic column names from thead/header row labels."""
    cmap: dict[str, int] = {}
    for idx, cell in enumerate(header_cells):
        label = (cell.get("text_str") or "").lower()
        if not label:
            continue
        if "author" in label and "authors" not in cmap:
            cmap["authors"] = idx
        elif "title" in label and "title" not in cmap:
            cmap["title"] = idx
        elif "publisher" in label and "publisher" not in cmap:
            cmap["publisher"] = idx
        elif "year" in label and "year" not in cmap:
            cmap["year"] = idx
        elif "lang" in label and "language" not in cmap:
            cmap["language"] = idx
        elif "page" in label and "pages" not in cmap:
            cmap["pages"] = idx
        elif "size" in label and "size" not in cmap:
            cmap["size"] = idx
        elif ("ext" in label or "format" in label) and "ext" not in cmap:
            cmap["ext"] = idx
        elif "mirror" in label and "mirrors" not in cmap:
            cmap["mirrors"] = idx
    return cmap


def _extract_row_md5(cells: list[dict]) -> str | None:
    for cell in cells:
        for href, _ in cell["links"]:
            if "ads.php" in href or "md5=" in href:
                m = _MD5_HREF_RE.search(href)
                if m:
                    return m.group(1).lower()
    return None


def _parse_table_row(cells: list[dict], cmap: dict[str, int], base: str) -> dict | None:
    md5 = _extract_row_md5(cells)
    if not md5:
        return None

    def _cell_text(key: str) -> str:
        idx = cmap.get(key)
        if idx is None or idx >= len(cells):
            return ""
        return cells[idx].get("text_str") or ""

    # Title cell: prefer mapped column, else first cell with substantial text / edition link
    title_idx = cmap.get("title")
    if title_idx is None or title_idx >= len(cells):
        title_idx = next(
            (i for i, c in enumerate(cells)
             if any("edition.php" in h or "ads.php" in h for h, _ in c["links"])
             and (c.get("text_str") or "").strip()),
            0,
        )
    title_cell = cells[title_idx] if title_idx < len(cells) else {"text_str": "", "links": []}
    title_raw = title_cell.get("text_str") or ""
    isbn = _extract_isbn(" ".join(c.get("text_str") or "" for c in cells))

    # Pick the best title link text (edition/title link, excluding cover links / short labels)
    title = ""
    for href, atext in title_cell["links"]:
        if not atext:
            continue
        if any(skip in href for skip in ("ads.php", "get.php")) and len(atext) <= 4:
            continue
        if "edition.php" in href or "file.php" in href or len(atext) > len(title):
            if "edition.php" in href:
                title = atext
                break
            if not re.fullmatch(r"[\d\s\-Xx]+", atext):
                title = atext
    if not title:
        # Fallback: strip trailing ISBN / bracketed badges from cell text
        title = re.sub(r"\s*\bISBN[:\s]*[\dXx\-,\s]+", "", title_raw, flags=re.I).strip()
        title = re.sub(r"\s*\[[^\]]*\]\s*$", "", title).strip()
    if not title:
        return None

    cover = ""
    for cell in cells:
        for src in cell["imgs"]:
            if _looks_like_cover(src):
                src_clean = html.unescape(src).strip()
                cover = src_clean if src_clean.startswith(("http://", "https://")) else urljoin(base + "/", src_clean)
                break
        if cover:
            break

    authors = _cell_text("authors")
    publisher = _cell_text("publisher")
    year_raw = _cell_text("year")
    ym = _YEAR_RE.search(year_raw)
    year = ym.group(1) if ym else ""
    language = _cell_text("language")
    pages = _cell_text("pages")
    size_raw = _cell_text("size")
    sm = _SIZE_RE.search(size_raw)
    size = sm.group(0) if sm else size_raw.strip()
    ext = _cell_text("ext").strip().lower().lstrip(".")

    # If column map missed extension or size (no-header layout), scan cells defensively
    if not ext or not _EXT_RE.fullmatch(ext):
        ext = ""
        for cell in reversed(cells):
            tok = (cell.get("text_str") or "").strip().lower().lstrip(".")
            if tok in metadata.EXTS or tok in ("djvu", "rar", "zip", "chm", "txt", "rtf", "doc", "docx"):
                ext = tok
                break
    if not size:
        for cell in cells:
            m = _SIZE_RE.search(cell.get("text_str") or "")
            if m:
                size = m.group(0)
                break
    if not year:
        for cell in cells:
            txt = (cell.get("text_str") or "").strip()
            if re.fullmatch(r"(1[5-9]\d{2}|20\d{2})", txt):
                year = txt
                break

    description = f"{pages.strip()} pages" if pages.strip().isdigit() else ""

    return {
        "id": md5,
        "name": title,
        "authors": authors,
        "year": year,
        "extension": ext,
        "size": size,
        "cover": cover,
        "language": language,
        "rating": "",
        "publisher": publisher,
        "isbn": isbn,
        "quality": "",
        "url": f"{base}/ads.php?md5={md5}",
        "description": description,
        "source": "libgen",
    }


def _fallback_col_map(rows: list[list[dict]]) -> dict[str, int]:
    """Guess column positions for libgen.li tables lacking thead labels."""
    if not rows:
        return {}
    width = max(len(r) for r in rows)
    has_cover_col = any(bool(r[0]["imgs"]) for r in rows if r)
    offset = 1 if has_cover_col else 0
    if width >= offset + 8:
        return {
            "title": offset,
            "authors": offset + 1,
            "publisher": offset + 2,
            "year": offset + 3,
            "language": offset + 4,
            "pages": offset + 5,
            "size": offset + 6,
            "ext": offset + 7,
        }
    return {}


def parse_search_results(
    page: str,
    base: str,
    cur_page: int = 1,
    page_size: int = 25,
) -> tuple[list[dict], int | None, bool]:
    """Parse a libgen.li-family search HTML page.
    Returns (rows, total_pages, has_more)."""
    parser = _TableParser()
    parser.feed(page or "")
    parser.close()

    base = base.rstrip("/")
    best_table: list[tuple[bool, list[dict]]] = []
    best_hits = 0
    for tbl in parser.tables:
        hits = sum(1 for is_hdr, cells in tbl if not is_hdr and _extract_row_md5(cells))
        if hits > best_hits:
            best_hits = hits
            best_table = tbl

    if not best_table:
        return [], None, False

    cmap: dict[str, int] = {}
    data_rows: list[list[dict]] = []
    for is_hdr, cells in best_table:
        if is_hdr and not cmap:
            cand = _header_col_map(cells)
            if cand:
                cmap = cand
                continue
        if not cmap and not _extract_row_md5(cells):
            cand = _header_col_map(cells)
            if len(cand) >= 3:
                cmap = cand
                continue
        data_rows.append(cells)

    if not cmap:
        cmap = _fallback_col_map(data_rows)

    results: list[dict] = []
    seen_md5: set[str] = set()
    for cells in data_rows:
        try:
            row = _parse_table_row(cells, cmap, base)
        except Exception:
            continue
        if row and row["id"] not in seen_md5:
            seen_md5.add(row["id"])
            results.append(row)

    paginator_totals = [
        int(m.group(1))
        for m in _PAGINATOR_RE.finditer(page or "")
        if int(m.group(1)) >= 1
    ]
    total_pages: int | None = None
    if paginator_totals:
        total_pages = max(paginator_totals)
        has_more = cur_page < total_pages
    elif parser.page_numbers and (max(parser.page_numbers) > cur_page or len(set(parser.page_numbers)) > 1):
        total_pages = max(cur_page, max(parser.page_numbers))
        has_more = cur_page < total_pages
    elif len(results) >= min(page_size, 25):
        total_pages = None
        has_more = True
    elif results:
        total_pages = cur_page
        has_more = False
    else:
        has_more = False
    return results, total_pages, has_more


def parse_download_url(page: str, base: str) -> str | None:
    """Extract the direct `get.php?md5=...&key=...` link from a libgen.li `ads.php` page."""
    m = _GET_PHP_RE.search(page or "")
    if m:
        href = html.unescape(m.group(1)).strip()
        return urljoin(base.rstrip("/") + "/", href)
    return None


def _is_blocked(r: httpx.Response) -> bool:
    if r.status_code in (403, 429, 500, 502, 503, 504):
        return True
    body_low = (r.text or "")[:4000].lower()
    if "welcome to nginx" in body_low:
        return True
    if any(tok in body_low for tok in (
        "cf-browser-verification",
        "<title>just a moment",
        "cdn-cgi/challenge-platform",
        "cf_chl_opt",
        "ddos-guard",
        "max_user_connections",
        "could not connect to the database",
    )):
        return True
    return False


def _looks_like_libgen_page(text: str) -> bool:
    low = (text or "").lower()
    return any(tok in low for tok in (
        "tablelibgen",
        "formlibgen",
        "filesuns",
        "curtab=",
        "edition.php",
        "ads.php",
        "paginator3000",
        "libgen",
    ))


class LibGenSource(BookSource):
    id = "libgen"
    label = "LibGen"
    badge = "LibGen"
    book_source_tag = "libgen"
    has_quota = False

    def __init__(self) -> None:
        self._healthy_mirror: str = ""
        self._healthy_at: float = 0.0
        self._cover_cache: dict[str, tuple[float, bytes, str]] = {}
        self._cover_cache_bytes: int = 0
        self._cover_neg_cache: dict[str, float] = {}

    def clear_cache(self) -> None:
        self._healthy_mirror = ""
        self._healthy_at = 0.0
        self._cover_cache.clear()
        self._cover_cache_bytes = 0
        self._cover_neg_cache.clear()

    def _invalidate_healthy(self, mirror: str) -> None:
        if mirror and self._healthy_mirror == mirror:
            self._healthy_mirror = ""
            self._healthy_at = 0.0

    def _allowed_cover_origins(self) -> set[tuple[str, str, int | None]]:
        origins: set[tuple[str, str, int | None]] = set()
        for m in self.mirrors():
            try:
                u = httpx.URL(m)
            except (httpx.InvalidURL, ValueError):
                continue
            if u.scheme in ("http", "https") and u.host:
                origins.add((u.scheme, u.host.lower(), u.port))
        return origins

    def is_mirror_url(self, url: str) -> bool:
        """True only for http(s) image URLs targeting a configured LibGen mirror origin."""
        try:
            u = httpx.URL((url or "").strip())
        except (httpx.InvalidURL, ValueError):
            return False
        if u.scheme not in ("http", "https") or not u.host:
            return False
        if u.username or u.password:
            return False
        if (u.scheme, u.host.lower(), u.port) not in self._allowed_cover_origins():
            return False
        return bool(_COVER_EXT_RE.search(u.path or ""))

    def _cover_cache_pop(self, key: str) -> None:
        ent = self._cover_cache.pop(key, None)
        if ent is not None:
            self._cover_cache_bytes = max(0, self._cover_cache_bytes - len(ent[1]))

    def _cover_cache_get(self, key: str) -> tuple[bytes, str] | None:
        ent = self._cover_cache.get(key)
        if not ent:
            return None
        ts, data, ext = ent
        if (time.monotonic() - ts) >= COVER_CACHE_TTL_S:
            self._cover_cache_pop(key)
            return None
        return data, ext

    def _cover_cache_set(self, key: str, data: bytes, ext: str) -> None:
        now = time.monotonic()
        if len(data) > COVER_CACHE_MAX_BYTES:
            return
        if key in self._cover_cache:
            self._cover_cache_pop(key)
        expired = [k for k, (ts, _, _) in self._cover_cache.items() if now - ts >= COVER_CACHE_TTL_S]
        for k in expired:
            self._cover_cache_pop(k)
        while self._cover_cache and (
            len(self._cover_cache) >= COVER_CACHE_MAX
            or (self._cover_cache_bytes + len(data)) > COVER_CACHE_MAX_BYTES
        ):
            oldest = min(self._cover_cache, key=lambda k: self._cover_cache[k][0])
            self._cover_cache_pop(oldest)
        self._cover_cache[key] = (now, data, ext)
        self._cover_cache_bytes += len(data)

    def _cover_neg_is_cached(self, key: str) -> bool:
        ts = self._cover_neg_cache.get(key)
        if ts is None:
            return False
        if (time.monotonic() - ts) >= COVER_NEG_TTL_S:
            self._cover_neg_cache.pop(key, None)
            return False
        return True

    def _cover_neg_set(self, key: str) -> None:
        now = time.monotonic()
        if len(self._cover_neg_cache) >= COVER_NEG_MAX:
            expired = [k for k, ts in self._cover_neg_cache.items() if now - ts >= COVER_NEG_TTL_S]
            for k in expired:
                self._cover_neg_cache.pop(k, None)
            if len(self._cover_neg_cache) >= COVER_NEG_MAX:
                oldest = min(self._cover_neg_cache, key=lambda k: self._cover_neg_cache[k])
                self._cover_neg_cache.pop(oldest, None)
        self._cover_neg_cache[key] = now

    async def fetch_cover(self, url: str, prefer_full: bool = False) -> tuple[bytes, str] | None:
        """Fetch a LibGen cover image with the required Referer header (LibGen's
        nginx returns HTTP 200 Content-Length: 0 without Referer). Only allows
        configured LibGen mirror origins to prevent open-proxy abuse."""
        if not self.enabled:
            return None
        raw_url = (url or "").strip()
        if not self.is_mirror_url(raw_url):
            return None
        u = httpx.URL(raw_url)
        netloc = u.netloc.decode("ascii")
        cache_key = f"{'full' if prefer_full else 'thumb'}:{u.scheme}://{netloc}{u.path}"
        cached = self._cover_cache_get(cache_key)
        if cached is not None:
            return cached
        if self._cover_neg_is_cached(cache_key):
            return None

        query_suffix = f"?{u.query.decode('ascii', errors='ignore')}" if u.query else ""
        candidate_paths = [f"{u.path}{query_suffix}"]
        if prefer_full:
            full_path = re.sub(r"_small(\.(?:jpe?g|png|webp))$", r"\1", u.path, flags=re.I)
            if full_path != u.path:
                candidate_paths.insert(0, f"{full_path}{query_suffix}")

        orig_origin = f"{u.scheme}://{netloc}"
        allowed_hosts = {h for _, h, _ in self._allowed_cover_origins()}
        mirrors = [orig_origin, *[m for m in self._ordered_mirrors() if m != orig_origin]]
        for p in candidate_paths:
            for mirror in mirrors:
                target_url = f"{mirror}{p}"
                res = await fetch_bytes_with_meta(
                    target_url,
                    max_bytes=MAX_COVER_BYTES,
                    headers={
                        "User-Agent": HEADERS["User-Agent"],
                        "Accept-Language": HEADERS["Accept-Language"],
                        "Referer": f"{mirror}/",
                    },
                    allowed_hosts=allowed_hosts,
                )
                if not res:
                    continue
                data, _ = res
                ext = metadata.image_kind(data)
                if ext:
                    self._cover_cache_set(cache_key, data, ext)
                    return data, ext
        self._cover_neg_set(cache_key)
        return None

    @property
    def enabled(self) -> bool:
        val = settings.get("libgen.enabled", "1").strip()
        return val != "0"

    def mirrors(self) -> list[str]:
        raw = settings.get("libgen.mirrors", "").strip()
        parsed = _parse_mirror_list(raw) if raw else []
        return parsed or list(DEFAULT_MIRRORS)

    def _ordered_mirrors(self) -> list[str]:
        configured = self.mirrors()
        if (
            self._healthy_mirror
            and self._healthy_mirror in configured
            and (time.monotonic() - self._healthy_at) < MIRROR_CACHE_TTL_S
        ):
            return [self._healthy_mirror, *[m for m in configured if m != self._healthy_mirror]]
        return configured

    def _mark_healthy(self, mirror: str) -> None:
        self._healthy_mirror = mirror
        self._healthy_at = time.monotonic()

    def status_summary(self) -> str:
        if not self.enabled:
            return "Disabled by admin"
        ms = self.mirrors()
        primary = self._healthy_mirror if self._healthy_mirror in ms else ms[0]
        try:
            host = httpx.URL(primary).netloc.decode("ascii") or primary
        except (httpx.InvalidURL, ValueError, UnicodeDecodeError):
            host = primary
        extra = f" (+{len(ms) - 1} fallback)" if len(ms) > 1 else ""
        return f"Ready · {host}{extra} · no account needed"

    def validate_id(self, book_id: str) -> str:
        md5 = str(book_id or "").strip().lower()
        if not _MD5_RE.fullmatch(md5):
            raise ValueError(f"LibGen md5 required (32 hex chars), got {book_id!r}")
        return md5

    async def _get_mirror_page(self, mirror: str, path_and_query: str, timeout: float = 20.0) -> httpx.Response:
        cur = f"{mirror.rstrip('/')}/{path_and_query.lstrip('/')}"
        try:
            base_u = httpx.URL(mirror)
        except (httpx.InvalidURL, ValueError) as e:
            raise SourceUnavailable(f"invalid mirror URL: {mirror}") from e
        if base_u.scheme not in ("http", "https") or not base_u.host:
            raise SourceUnavailable(f"invalid mirror URL: {mirror}")
        base_host = base_u.host.lower()
        base_port = base_u.port
        for _ in range(MAX_HOPS + 1):
            try:
                u = httpx.URL(cur)
            except (httpx.InvalidURL, ValueError) as e:
                raise SourceUnavailable(f"invalid mirror URL: {cur}") from e
            if u.scheme not in ("http", "https") or not u.host:
                raise SourceUnavailable(f"invalid mirror URL: {cur}")
            if base_u.scheme == "https" and u.scheme != "https":
                raise SourceUnavailable(f"mirror redirected to insecure scheme ({u.scheme})")
            if u.host.lower() != base_host or u.port != base_port:
                raise SourceUnavailable(f"mirror redirected off-host ({u.host})")
            ip = await resolve_public_ip(u.host)
            if ip is None:
                raise SourceUnavailable(f"mirror host did not resolve to a public IP ({u.host})")
            pinned = u.copy_with(host=ip, username=None, password=None)
            ext = {"sni_hostname": u.host} if u.scheme == "https" else {}
            req_headers = {**HEADERS, "Host": u.netloc.decode("ascii")}
            try:
                async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as cx:
                    async with cx.stream("GET", str(pinned), headers=req_headers, extensions=ext) as r:
                        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                            try:
                                cur = str(u.join(r.headers["location"]))
                            except (httpx.InvalidURL, ValueError) as e:
                                raise SourceUnavailable(f"{mirror} sent invalid redirect URL") from e
                            continue
                        try:
                            total_len = int(r.headers.get("content-length") or 0)
                        except ValueError:
                            total_len = 0
                        if total_len > MAX_PAGE_BYTES:
                            raise SourceUnavailable(f"{mirror} response exceeded {MAX_PAGE_BYTES} bytes")
                        buf = bytearray()
                        async for chunk in r.aiter_bytes(1 << 16):
                            buf += chunk
                            if len(buf) > MAX_PAGE_BYTES:
                                raise SourceUnavailable(f"{mirror} response exceeded {MAX_PAGE_BYTES} bytes")
                        # aiter_bytes() yields decoded bytes, so drop content-encoding
                        # (and stale content-length / transfer-encoding) on the rebuilt Response.
                        clean_headers = {
                            k: v for k, v in r.headers.items()
                            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
                        }
                        return httpx.Response(r.status_code, content=bytes(buf), headers=clean_headers)
            except httpx.HTTPError as e:
                raise SourceUnavailable(f"{mirror} unreachable: {e}") from e
        raise SourceUnavailable(f"{mirror}: too many redirects")

    async def search_page(
        self,
        q: str,
        count: int = 50,
        page: int = 1,
        ext: str = "",
        lang: str = "",
    ) -> dict:
        if not self.enabled:
            raise SourceConfigError("LibGen is disabled in Admin → Settings")
        cur_page = max(1, page)
        res_size = 25 if count <= 25 else 50
        params = [
            ("req", q),
            ("columns[]", "t"),
            ("columns[]", "a"),
            ("columns[]", "s"),
            ("columns[]", "y"),
            ("columns[]", "p"),
            ("columns[]", "i"),
            ("objects[]", "f"),
            ("objects[]", "e"),
            ("objects[]", "s"),
            ("objects[]", "a"),
            ("objects[]", "p"),
            ("objects[]", "w"),
            ("topics[]", "l"),
            ("topics[]", "f"),
            ("topics[]", "c"),
            ("res", str(res_size)),
            ("curtab", "f"),
            ("covers", "on"),
            ("filesuns", "all"),
            ("page", str(cur_page)),
        ]
        path = f"index.php?{urlencode(params)}"
        last_err = "no LibGen mirrors configured"
        for mirror in self._ordered_mirrors():
            try:
                r = await self._get_mirror_page(mirror, path, timeout=20.0)
            except SourceUnavailable as e:
                self._invalidate_healthy(mirror)
                last_err = str(e)
                continue
            if _is_blocked(r):
                self._invalidate_healthy(mirror)
                last_err = f"{mirror} blocked/challenged (HTTP {r.status_code})"
                continue
            if r.status_code != 200:
                self._invalidate_healthy(mirror)
                last_err = f"{mirror} returned HTTP {r.status_code}"
                continue
            rows, total_pages, has_more = parse_search_results(
                r.text, mirror, cur_page=cur_page, page_size=res_size
            )
            if not rows and not _looks_like_libgen_page(r.text):
                self._invalidate_healthy(mirror)
                last_err = f"{mirror} returned unexpected non-LibGen page"
                continue
            self._mark_healthy(mirror)
            # Only formats Bookplate's reader can open
            filtered = [
                row for row in rows
                if not row["extension"] or row["extension"] in metadata.EXTS
            ]
            if ext:
                want_ext = ext.lower().strip()
                filtered = [row for row in filtered if row["extension"] == want_ext]
            if lang:
                filtered = [row for row in filtered if matches_language(row.get("language", ""), lang)]
            return {
                "results": filtered[:count],
                "page": cur_page,
                "total_pages": total_pages,
                "has_more": has_more,
            }
        raise SourceUnavailable(f"LibGen search failed across all mirrors ({last_err})")

    async def download(
        self,
        book_id: str,
        on_progress=None,
        expected_size: int | None = None,
    ) -> tuple[bytes, dict]:
        try:
            md5 = self.validate_id(book_id)
        except ValueError as e:
            raise SourceConfigError(str(e)) from e
        if not self.enabled:
            raise SourceConfigError("LibGen is disabled in Admin → Settings")

        def _prog(done: int, total: int | None) -> None:
            if on_progress:
                on_progress(done, total if total else expected_size)

        last_err = "no LibGen mirrors configured"
        for mirror in self._ordered_mirrors():
            ads_path = f"ads.php?md5={md5}"
            ads_url = f"{mirror}/{ads_path}"
            try:
                r = await self._get_mirror_page(mirror, ads_path, timeout=20.0)
            except SourceUnavailable as e:
                self._invalidate_healthy(mirror)
                last_err = str(e)
                continue
            if _is_blocked(r) or r.status_code != 200:
                self._invalidate_healthy(mirror)
                last_err = f"{mirror}/ads.php HTTP {r.status_code}"
                continue
            dl_url = parse_download_url(r.text, mirror)
            if not dl_url:
                self._invalidate_healthy(mirror)
                last_err = f"{mirror} offered no download link for {md5}"
                continue
            res = await fetch_bytes_with_meta(
                dl_url,
                max_bytes=BOOK_MAX_BYTES,
                on_progress=_prog,
                headers={
                    "User-Agent": HEADERS["User-Agent"],
                    "Accept-Language": HEADERS["Accept-Language"],
                    "Referer": ads_url,
                },
            )
            if not res:
                self._invalidate_healthy(mirror)
                last_err = f"{mirror} file download failed"
                continue
            data_bytes, meta = res
            if hashlib.md5(data_bytes).hexdigest() != md5:
                self._invalidate_healthy(mirror)
                last_err = f"{mirror} file failed md5 verification"
                continue
            self._mark_healthy(mirror)
            cd_name = _extract_filename_from_cd(meta.get("content_disposition", ""))
            if cd_name:
                # Preserve real Content-Disposition filename including unsupported
                # extensions (e.g. .djvu) so _run_job rejects it instead of falling
                # back to job["ext"].
                fname = cd_name
            else:
                url_name = _sanitize_filename(unquote(urlsplit(meta.get("url") or dl_url).path.rsplit("/", 1)[-1]))
                if url_name and url_name.lower() != "get.php" and "." in url_name:
                    fname = url_name
                else:
                    qs_ext = (parse_qs(urlsplit(dl_url).query).get("ext") or [""])[0].lower()
                    fname = f"{md5}.{qs_ext}" if qs_ext in metadata.EXTS else md5
            return data_bytes, {"_filename": fname}

        raise SourceUnavailable(f"LibGen download failed across all mirrors ({last_err})")

    async def test_mirrors(self, mirrors_override: list[str] | None = None) -> list[dict]:
        targets = mirrors_override if mirrors_override else self.mirrors()

        async def _probe(mirror: str) -> dict:
            t0 = time.monotonic()
            try:
                r = await self._get_mirror_page(
                    mirror,
                    "index.php?req=test&res=25&topics[]=l&curtab=f",
                    timeout=8.0,
                )
                ms = int((time.monotonic() - t0) * 1000)
                if _is_blocked(r):
                    body_low = (r.text or "")[:4000].lower()
                    if "welcome to nginx" in body_low:
                        reason = "nginx placeholder page (UA blocked)"
                    elif "max_user_connections" in body_low or "could not connect to the database" in body_low:
                        reason = "LibGen DB overloaded (max_user_connections)"
                    else:
                        reason = f"blocked/error (HTTP {r.status_code})"
                    return {"mirror": mirror, "ok": False, "status": r.status_code,
                            "latency_ms": ms, "error": reason}
                if r.status_code != 200:
                    return {"mirror": mirror, "ok": False, "status": r.status_code,
                            "latency_ms": ms, "error": f"HTTP {r.status_code}"}
                if not _looks_like_libgen_page(r.text):
                    return {"mirror": mirror, "ok": False, "status": 200,
                            "latency_ms": ms, "error": "unexpected response (not a LibGen search page)"}
                return {"mirror": mirror, "ok": True, "status": 200, "latency_ms": ms, "error": ""}
            except Exception as e:
                ms = int((time.monotonic() - t0) * 1000)
                return {"mirror": mirror, "ok": False, "status": None,
                        "latency_ms": ms, "error": str(e)[:180]}

        results = list(await asyncio.gather(*[_probe(m) for m in targets]))
        configured = set(self.mirrors())
        healthy = [r for r in results if r.get("ok") and r.get("mirror") in configured]
        if healthy:
            fastest = min(healthy, key=lambda r: r.get("latency_ms", 0))
            self._mark_healthy(fastest["mirror"])
        return results


libgen_source = LibGenSource()
