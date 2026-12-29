"""Metadata pipeline: embedded metadata -> filename parse -> Google Books/OpenLibrary -> AI fallback."""
import asyncio
import base64
import hashlib
import html
import json
import re
import textwrap
import zipfile
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import httpx
from pypdf import PdfReader

from . import settings
from .ai import ai_enabled, ai_extract
from .webfetch import fetch_bytes

EXTS = {"pdf", "epub", "mobi", "azw", "azw3", "prc", "fb2", "cbz"}
MAX_ZIP_ENTRY_BYTES = 20 * 1024 * 1024
MAX_XML_ENTRY_BYTES = 2 * 1024 * 1024


def _safe_zip_read(z: zipfile.ZipFile, name: str, max_bytes: int) -> bytes | None:
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > max_bytes:
        return None
    with z.open(info) as f:
        data = f.read(max_bytes + 1)
    return None if len(data) > max_bytes else data


def validate_file_magic(path: Path, ext: str) -> bool:
    ext = ext.lower().lstrip(".")
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return False
    if ext == "pdf":
        return head.startswith(b"%PDF-")
    if ext in ("epub", "cbz"):
        return head.startswith((b"PK\x03\x04", b"PK\x05\x06"))
    if ext in ("mobi", "azw", "azw3", "prc"):
        return (len(head) >= 68 and head[60:68] in (b"BOOKMOBI", b"TEXtREAd")) or head[:8] == b"BOOKMOBI"
    if ext == "fb2":
        stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
        return stripped.startswith(b"<") and b"fictionbook" in stripped.lower()
    return False


def blank() -> dict:
    return {
        "title": "", "authors": "", "isbn": "", "language": "",
        "categories": "", "description": "", "year": None,
        "cover": None, "cover_ext": None, "sample_text": "",
        "series": "", "series_index": None,
    }


def from_epub(path: Path, meta: dict) -> None:
    import ebooklib
    from ebooklib import epub

    book = epub.read_epub(str(path))
    dc = lambda k: (book.get_metadata("DC", k) or [("","")])[0][0] or ""
    meta["title"] = dc("title").strip()
    meta["authors"] = ", ".join(a[0] for a in book.get_metadata("DC", "creator"))
    meta["language"] = dc("language").strip()
    meta["description"] = re.sub(r"<[^>]+>", "", dc("description")).strip()
    meta["categories"] = ", ".join(s[0] for s in book.get_metadata("DC", "subject"))
    date_raw = dc("date").strip()
    if m_yr := re.search(r"\b(\d{4})\b", date_raw):
        yv = int(m_yr.group(1))
        if 0 < yv < 3000:
            meta["year"] = yv
    for val, attrs in book.get_metadata("DC", "identifier"):
        v = str(val).replace("urn:isbn:", "").replace("-", "").strip()
        scheme = attrs.get("scheme", "").lower() if isinstance(attrs, dict) else ""
        if "isbn" in scheme or (v.isdigit() and len(v) in (10, 13)):
            meta["isbn"] = v
            break
    # series: calibre's OPF meta or EPUB3 belongs-to-collection
    for _val, m in book.get_metadata("OPF", "meta"):
        if m.get("name") == "calibre:series" and m.get("content"):
            meta["series"] = m["content"].strip()
        if m.get("name") == "calibre:series_index":
            try:
                meta["series_index"] = float(m["content"])
            except (TypeError, ValueError):
                pass
        if m.get("property") == "belongs-to-collection" and _val:
            meta["series"] = str(_val).strip()
        if m.get("property") == "group-position":
            try:
                meta["series_index"] = float(_val)
            except (TypeError, ValueError):
                pass
    # cover: <meta name="cover" content="id"> or an image named *cover*
    item = None
    for _name, m in book.get_metadata("OPF", "meta"):
        if m.get("name") == "cover":
            item = book.get_item_with_id(m.get("content"))
            break
    if item is None:
        for img in book.get_items_of_type(ebooklib.ITEM_IMAGE):
            if "cover" in img.file_name.lower():
                item = img
                break
    if item is not None:
        raw = item.get_content()
        if raw and (ext := image_kind(raw)):
            meta["cover"] = raw
            meta["cover_ext"] = ext


def _render_pdf_page(path: Path) -> tuple[bytes, str] | None:
    """Rasterize page 1 to a JPEG — the guaranteed-correct thumbnail. None when
    the renderer fails (encrypted, corrupt, missing page)."""
    try:
        import pymupdf
        doc = pymupdf.open(path)
        try:
            if doc.needs_pass or not doc.page_count:
                return None
            page = doc[0]
            scale = min(480 / page.rect.width, 4) if page.rect.width else 1
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            return pix.tobytes("jpeg"), "jpg"
        finally:
            doc.close()
    except Exception:
        return None


def from_pdf(path: Path, meta: dict) -> None:
    reader = PdfReader(str(path))
    m = reader.metadata
    if m:
        meta["title"] = (m.title or "").strip()
        meta["authors"] = (m.author or "").strip()
    # 1. rendered page 1 — always correct (it IS the first page); 2. embedded
    # browser-displayable image as fallback when the renderer fails
    got = _render_pdf_page(path)
    if got:
        meta["cover"], meta["cover_ext"] = got
    else:
        try:
            for img in reader.pages[0].images:
                if img.data[:3] == b"\xff\xd8\xff":
                    meta["cover"], meta["cover_ext"] = img.data, "jpg"
                    break
                if img.data[:8] == b"\x89PNG\r\n\x1a\n":
                    meta["cover"], meta["cover_ext"] = img.data, "png"
                    break
        except Exception:
            pass  # JPX/CCITT etc. don't render in <img> — let enrichment try instead
    try:
        meta["sample_text"] = "".join(
            (p.extract_text() or "") for p in reader.pages[:3]
        )[:4000]
    except Exception:
        pass


def _u32(b: bytes, off: int) -> int:
    return int.from_bytes(b[off:off + 4], "big") if len(b) >= off + 4 else 0


def _mobi_exth(buf: bytes) -> dict:
    """EXTH + MOBI header subset, numbering ported from web/foliate-js/mobi.js.
    Returns {'version','resourceStart','encoding','items'} — items is
    {type: [bytes, ...]} (repeatable types keep every value)."""
    if buf[16:20] != b"MOBI":
        raise ValueError("not a MOBI header")
    mobi_len, version = _u32(buf, 20), _u32(buf, 36)
    resource_start, exth_flag = _u32(buf, 108), _u32(buf, 128)
    items: dict[int, list[bytes]] = {}
    if exth_flag & 0x40:  # EXTH follows the MOBI header + 16-byte padding
        p = mobi_len + 16
        if buf[p:p + 4] != b"EXTH":
            raise ValueError("missing EXTH header")
        count, p = _u32(buf, p + 8), p + 12
        for _ in range(count):
            if p + 8 > len(buf):
                break
            rtype, rlen = _u32(buf, p), _u32(buf, p + 4)
            if rlen < 8 or p + rlen > len(buf):
                break
            items.setdefault(rtype, []).append(buf[p + 8:p + rlen])
            p += rlen
    return {"version": version, "resourceStart": resource_start,
            "encoding": "utf-8" if _u32(buf, 28) == 65001 else "cp1252",
            "items": items}


def _mobi_text(items: dict, rtype: int, encoding: str) -> str:
    return (items.get(rtype) or [b""])[0].decode(encoding, "ignore").strip()


def _mobi_uint(items: dict, rtype: int) -> int | None:
    """EXTH uint value; None when the record is absent or carries the
    0xFFFFFFFF 'unset' sentinel. Zero is a real value (coverOffset 0 = the
    first resource record)."""
    vals = items.get(rtype)
    if not vals:
        return None
    val = _u32(vals[0], 0)
    return None if val == 0xFFFFFFFF else val


def image_kind(data: bytes) -> str | None:
    """Browser-displayable image extension from magic bytes, else None."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def from_mobi(path: Path, meta: dict) -> None:
    """MOBI/KF8 (mobi, azw, azw3, prc) metadata + cover from record 0's EXTH.
    Combo MOBI6/KF8 files (typical AZW3) store their real headers at the record
    named by EXTH 121 — read that half for metadata and for the coverOffset.
    The resource BASE, however, stays record 0's `resourceStart` (see below)."""
    raw = path.read_bytes()
    if len(raw) < 78:
        return
    num_records = int.from_bytes(raw[76:78], "big")
    offs = [int.from_bytes(raw[78 + i * 8:82 + i * 8], "big") for i in range(num_records)]

    def record(i: int) -> bytes:
        if not 0 <= i < len(offs):
            raise IndexError(f"record {i} out of range")
        end = offs[i + 1] if i + 1 < len(offs) else len(raw)
        return raw[offs[i]:end]

    hd0 = _mobi_exth(record(0))
    hd = hd0
    if hd0["version"] < 8:
        boundary = _mobi_uint(hd0["items"], 121)
        if boundary is not None and 0 < boundary < num_records:
            hd = _mobi_exth(record(boundary))  # KF8 half of a combo file
    items, enc = hd["items"], hd["encoding"]
    meta["title"] = _mobi_text(items, 503, enc)
    meta["authors"] = ", ".join(v.decode(enc, "ignore").strip()
                                for v in items.get(100, []) if v.strip())
    meta["description"] = re.sub(r"<[^>]+>", "", _mobi_text(items, 103, enc))
    meta["isbn"] = _mobi_text(items, 104, enc).replace("-", "")
    meta["categories"] = ", ".join(v.decode(enc, "ignore").strip()
                                   for v in items.get(105, []) if v.strip())
    date = _mobi_text(items, 106, enc)
    if m := re.search(r"(1[5-9]\d{2}|20\d{2})", date):
        meta["year"] = int(m.group(1))
    # cover: EXTH 201 offset, then 202 thumbnail; the record is a raw image
    # (image records are never PalmDOC-compressed) — magic-check before trusting.
    # The resource base stays record 0's `resourceStart` even when the KF8 half
    # supplied the offset — exactly what web/foliate-js/mobi.js does (combo files
    # lay all images out after both text halves, and rec0 knows the whole layout).
    # ponytail: HUFF/CDIC-compressed covers and DRM-scrambled ones are skipped —
    # enrichment/generated-cover fallback already covers that gap.
    off = next((o for o in (_mobi_uint(items, 201), _mobi_uint(items, 202))
                if o is not None), None)
    if off is not None:
        try:
            data = record(hd0["resourceStart"] + off)
        except IndexError:
            return
        if ext := image_kind(data):
            meta["cover"], meta["cover_ext"] = data, ext


def from_fb2(path: Path, meta: dict) -> None:
    """FB2 (FictionBook XML): <description> fields + base64 <binary> cover."""
    root = ElementTree.parse(path).getroot()
    for el in root.iter():  # some files declare an FB2 namespace; make tags plain
        if isinstance(el.tag, str) and el.tag.startswith("{"):
            el.tag = el.tag.split("}", 1)[1]
    ti = root.find("./description/title-info")
    if ti is None:
        return
    meta["title"] = (ti.findtext("book-title") or "").strip()
    authors = []
    for a in ti.findall("author"):
        name = " ".join(x for x in ((a.findtext("first-name") or "").strip(),
                                    (a.findtext("last-name") or "").strip()) if x)
        if name:
            authors.append(name)
    meta["authors"] = ", ".join(authors)
    meta["language"] = (ti.findtext("lang") or "").strip()
    meta["categories"] = ", ".join((g.text or "").strip() for g in ti.findall("genre"))
    date_el = ti.find("date")
    date_text = ((date_el.text or "") + " " + (date_el.get("value") or "")) if date_el is not None else ""
    if m := re.search(r"(1[5-9]\d{2}|20\d{2})", date_text):
        meta["year"] = int(m.group(1))
    # publish-info is a SIBLING of title-info, both under description
    meta["isbn"] = (root.findtext("./description/publish-info/isbn") or "").replace("-", "")
    # cover: the <binary> referenced by <coverpage>/<image l:href="#id">, else the
    # first image <binary>; ids are also addressable by the book id
    cover_id = ""
    img = ti.find("./coverpage/image")
    if img is not None:
        cover_id = (img.get("{http://www.w3.org/1999/xlink}href") or img.get("href") or "").lstrip("#")
    binaries = root.findall("binary")
    chosen = next((b for b in binaries if b.get("id") == cover_id), None) if cover_id else None
    if chosen is None:
        chosen = next((b for b in binaries
                       if (b.get("content-type") or "").startswith("image/")), None)
    if chosen is None:
        return
    try:
        data = base64.b64decode("".join((chosen.text or "").split()))
    except Exception:
        return
    if ext := image_kind(data):
        meta["cover"], meta["cover_ext"] = data, ext


_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".jxl", ".avif")


def from_cbz(path: Path, meta: dict) -> None:
    """CBZ: ComicInfo.xml metadata when present, first image as cover."""
    with zipfile.ZipFile(path) as z:
        info = None
        ci = next((n for n in z.namelist() if n.lower().endswith("comicinfo.xml")), None)
        if ci:
            try:
                xml_bytes = _safe_zip_read(z, ci, MAX_XML_ENTRY_BYTES)
                if xml_bytes:
                    info = ElementTree.fromstring(xml_bytes)
            except Exception:
                info = None
        names = [n for n in z.namelist()
                 if not n.startswith("__MACOSX/") and n.lower().endswith(_IMAGE_EXTS)]
        if not names:
            return
        names.sort(key=lambda n: [int(t) if t.isdigit() else t.lower()
                                  for t in re.split(r"(\d+)", n)])
        try:
            raw = _safe_zip_read(z, names[0], MAX_ZIP_ENTRY_BYTES)
            if raw and (ext := image_kind(raw)):
                meta["cover"], meta["cover_ext"] = raw, ext
        except (KeyError, OSError):
            pass
    if info is None:
        return
    title = (info.findtext("Title") or "").strip()
    if not title:
        series, number = (info.findtext("Series") or "").strip(), (info.findtext("Number") or "").strip()
        title = f"{series} #{number}" if series and number else series
    if title:
        meta["title"] = html.unescape(title)
    meta["authors"] = ", ".join(x.strip() for x in (info.findtext("Writer") or "").split(",") if x.strip())
    if summary := (info.findtext("Summary") or "").strip():
        meta["description"] = html.unescape(summary)
    if year := (info.findtext("Year") or "").strip():
        meta["year"] = int(year) if year.isdigit() else None
    if genres := (info.findtext("Genre") or "").strip():
        meta["categories"] = genres
    if series := (info.findtext("Series") or "").strip():
        meta["series"] = html.unescape(series)
    if number := (info.findtext("Number") or "").strip():
        try:
            meta["series_index"] = float(number)
        except ValueError:
            pass


def from_filename(name: str) -> tuple[str, str]:
    stem = Path(name).stem.replace("_", " ").strip()
    if " - " in stem:
        left, right = stem.split(" - ", 1)
        return right.strip(), left.strip()  # "Author - Title" convention
    if "." in stem and " " not in stem:
        stem = stem.replace(".", " ")
    return stem.strip(), ""


async def _google(title: str, author: str) -> dict | None:
    q = f'intitle:"{title}"'
    if author:
        q += f' inauthor:"{author}"'
    try:
        async with httpx.AsyncClient(timeout=8) as cx:
            r = await cx.get("https://www.googleapis.com/books/v1/volumes",
                             params={"q": q, "maxResults": 3})
            items = r.json().get("items")
            if not items:
                return None
            vi = items[0].get("volumeInfo", {})
            isbn = next((i["identifier"] for i in vi.get("industryIdentifiers", [])
                         if i["type"] == "ISBN_13"), "")
            return {
                "title": vi.get("title", ""), "authors": ", ".join(vi.get("authors", [])),
                "categories": ", ".join(vi.get("categories", [])),
                "description": vi.get("description", ""),
                "year": int(vi.get("publishedDate", "0")[:4] or 0) or None,
                "isbn": isbn,
                "cover_url": vi.get("imageLinks", {}).get("thumbnail"),
            }
    except Exception:
        return None


async def _openlibrary(title: str, author: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=True) as cx:
            r = await cx.get("https://openlibrary.org/search.json",
                             params={"q": f"{title} {author}".strip(), "limit": 1})
            docs = r.json().get("docs")
            if not docs:
                return None
            d = docs[0]
            return {
                "title": d.get("title", ""), "authors": ", ".join(d.get("author_name", [])[:3]),
                "categories": ", ".join((d.get("subject") or [])[:8]),
                "year": d.get("first_publish_year"),
                "isbn": (d.get("isbn") or [""])[0],
                "cover_url": (f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg"
                              if d.get("cover_i") else None),
            }
    except Exception:
        return None


def _norm_candidate(
    *,
    source: str,
    title: str = "",
    authors: str = "",
    isbn: str = "",
    language: str = "",
    categories: str = "",
    description: str = "",
    year: int | None = None,
    series: str = "",
    series_index: float | None = None,
    cover_url: str | None = None,
) -> dict:
    return {
        "source": source,
        "title": str(title or "").strip(),
        "authors": str(authors or "").strip(),
        "isbn": str(isbn or "").replace("-", "").strip(),
        "language": str(language or "").strip(),
        "categories": str(categories or "").strip(),
        "description": re.sub(r"<[^>]+>", "", str(description or "")).strip(),
        "year": year if isinstance(year, int) and 0 < year < 3000 else None,
        "series": str(series or "").strip(),
        "series_index": series_index,
        "cover_url": cover_url or None,
    }


def _pick_isbn(identifiers: list) -> str:
    isbn13 = ""
    isbn10 = ""
    for item in identifiers or []:
        if isinstance(item, dict):
            kind = str(item.get("type") or "").upper()
            val = str(item.get("identifier") or "").replace("-", "").strip()
            if kind == "ISBN_13" and val:
                isbn13 = isbn13 or val
            elif kind == "ISBN_10" and val:
                isbn10 = isbn10 or val
        elif isinstance(item, str):
            val = item.replace("-", "").strip()
            if len(val) == 13 and val.isdigit():
                isbn13 = isbn13 or val
            elif len(val) == 10:
                isbn10 = isbn10 or val
    return isbn13 or isbn10


async def _hardcover_search(query: str, isbn: str = "", limit: int = 5) -> list[dict]:
    raw_key = settings.get("hardcover.api_key").strip()
    if not raw_key:
        return []
    token = re.sub(r"^Bearer\s+", "", raw_key, flags=re.I).strip()
    q = (query or isbn).strip()
    if not q or not token:
        return []
    gql = (
        "query SearchBooks($q: String!, $limit: Int!) { "
        "search(query: $q, query_type: \"Book\", per_page: $limit) { results } }"
    )
    try:
        async with httpx.AsyncClient(timeout=8) as cx:
            r = await cx.post(
                "https://api.hardcover.app/v1/graphql",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"query": gql, "variables": {"q": q, "limit": max(1, min(15, limit))}},
            )
            if r.status_code != 200:
                return []
            payload = r.json()
    except Exception:
        return []

    raw_results = (((payload or {}).get("data") or {}).get("search") or {}).get("results")
    if isinstance(raw_results, str):
        try:
            raw_results = json.loads(raw_results)
        except Exception:
            return []
    if isinstance(raw_results, dict):
        hits = raw_results.get("hits") or []
        docs = [h.get("document") if isinstance(h, dict) and "document" in h else h for h in hits]
    elif isinstance(raw_results, list):
        docs = raw_results
    else:
        return []

    out: list[dict] = []
    for d in docs[:limit]:
        if not isinstance(d, dict):
            continue
        title = d.get("title") or ""
        if not title:
            continue
        author_names = d.get("author_names")
        if isinstance(author_names, list):
            authors = ", ".join(str(a).strip() for a in author_names if str(a).strip())
        elif isinstance(d.get("authors"), list):
            authors = ", ".join(
                (a.get("name", "") if isinstance(a, dict) else str(a)).strip()
                for a in d["authors"] if a
            )
        else:
            authors = str(d.get("authors") or "")

        year_val = d.get("release_year")
        year = None
        if isinstance(year_val, int):
            year = year_val
        elif year_val and str(year_val)[:4].isdigit():
            year = int(str(year_val)[:4])

        isbn_val = (
            d.get("isbn_13")
            or d.get("isbn_10")
            or _pick_isbn(d.get("isbns") or [])
            or ""
        )
        cats_raw = []
        for field in ("genres", "tags"):
            vals = d.get(field) or []
            if isinstance(vals, list):
                for item in vals:
                    name = item.get("name", "") if isinstance(item, dict) else str(item)
                    name = name.strip()
                    if name and name not in cats_raw:
                        cats_raw.append(name)

        series = ""
        series_index = None
        fs = d.get("featured_series")
        if isinstance(fs, dict):
            s_obj = fs.get("series")
            if isinstance(s_obj, dict):
                series = str(s_obj.get("name") or "").strip()
            elif isinstance(s_obj, str):
                series = s_obj.strip()
            else:
                series = str(fs.get("series_name") or "").strip()
            if fs.get("position") is not None:
                try:
                    series_index = float(fs["position"])
                except (TypeError, ValueError):
                    pass
        elif isinstance(d.get("series_names"), list) and d["series_names"]:
            series = str(d["series_names"][0] or "").strip()
        elif isinstance(d.get("series"), str):
            series = d["series"].strip()
        if series_index is None and d.get("series_index") is not None:
            try:
                series_index = float(d["series_index"])
            except (TypeError, ValueError):
                pass

        img = d.get("image")
        cover_url = img.get("url") if isinstance(img, dict) else (img if isinstance(img, str) else d.get("cover_url"))

        out.append(_norm_candidate(
            source="hardcover",
            title=title,
            authors=authors,
            isbn=str(isbn_val),
            language=str(d.get("language") or ""),
            categories=", ".join(cats_raw[:8]),
            description=str(d.get("description") or ""),
            year=year,
            series=series,
            series_index=series_index,
            cover_url=cover_url,
        ))
    return out


async def _google_candidates(query: str, isbn: str = "", limit: int = 5) -> list[dict]:
    q = query.strip()
    if isbn and not q:
        q = f"isbn:{isbn.strip()}"
    elif isbn and isbn.strip() not in q:
        q = f"{q} isbn:{isbn.strip()}"
    if not q:
        return []
    try:
        async with httpx.AsyncClient(timeout=8) as cx:
            r = await cx.get(
                "https://www.googleapis.com/books/v1/volumes",
                params={"q": q, "maxResults": max(1, min(10, limit))},
            )
            if r.status_code != 200:
                return []
            items = r.json().get("items") or []
    except Exception:
        return []

    out: list[dict] = []
    for item in items[:limit]:
        vi = item.get("volumeInfo") or {}
        title = vi.get("title") or ""
        if not title:
            continue
        pub_date = str(vi.get("publishedDate") or "")
        year = int(pub_date[:4]) if len(pub_date) >= 4 and pub_date[:4].isdigit() else None
        imgs = vi.get("imageLinks") or {}
        cover_url = imgs.get("thumbnail") or imgs.get("smallThumbnail")
        out.append(_norm_candidate(
            source="google",
            title=title,
            authors=", ".join(vi.get("authors") or []),
            isbn=_pick_isbn(vi.get("industryIdentifiers") or []),
            language=vi.get("language") or "",
            categories=", ".join(vi.get("categories") or []),
            description=vi.get("description") or "",
            year=year,
            cover_url=cover_url,
        ))
    return out


async def _openlibrary_candidates(query: str, isbn: str = "", limit: int = 5) -> list[dict]:
    q = query.strip()
    if not q and not isbn.strip():
        return []
    params: dict[str, str | int] = {"limit": max(1, min(10, limit))}
    if isbn.strip() and not q:
        params["isbn"] = isbn.strip()
    else:
        params["q"] = q
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=True) as cx:
            r = await cx.get("https://openlibrary.org/search.json", params=params)
            if r.status_code != 200:
                return []
            docs = r.json().get("docs") or []
    except Exception:
        return []

    out: list[dict] = []
    for d in docs[:limit]:
        title = d.get("title") or ""
        if not title:
            continue
        langs = d.get("language") or []
        lang = str(langs[0]) if isinstance(langs, list) and langs else ""
        fs = d.get("first_sentence")
        desc = fs[0] if isinstance(fs, list) and fs else (fs if isinstance(fs, str) else "")
        out.append(_norm_candidate(
            source="openlibrary",
            title=title,
            authors=", ".join((d.get("author_name") or [])[:3]),
            isbn=_pick_isbn(d.get("isbn") or []),
            language=lang,
            categories=", ".join((d.get("subject") or [])[:8]),
            description=desc,
            year=d.get("first_publish_year"),
            cover_url=(f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg"
                       if d.get("cover_i") else None),
        ))
    return out


async def search_candidates(query: str, isbn: str = "", author: str = "", limit: int = 8) -> list[dict]:
    """Query enabled metadata providers concurrently and return normalized candidates."""
    q = (query or "").strip()
    a = (author or "").strip()
    if a and a.lower() not in q.lower():
        q = f"{q} {a}".strip()
    per_provider = max(3, min(limit, 5))
    results = await asyncio.gather(
        _hardcover_search(q, isbn=isbn, limit=per_provider),
        _google_candidates(q, isbn=isbn, limit=per_provider),
        _openlibrary_candidates(q, isbn=isbn, limit=per_provider),
        return_exceptions=True,
    )
    buckets = [r for r in results if isinstance(r, list) and r]
    merged: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    idx = 0
    while len(merged) < limit and buckets:
        added_any = False
        for bucket in buckets:
            if idx < len(bucket):
                c = bucket[idx]
                key = (c["source"], c["title"].lower(), c["authors"].lower(), c["isbn"])
                if key not in seen:
                    seen.add(key)
                    merged.append(c)
                    if len(merged) >= limit:
                        break
                added_any = True
        if not added_any:
            break
        idx += 1
    return merged


def _fill(meta: dict, got: dict) -> None:
    for k in ("title", "authors", "isbn", "language", "categories", "description", "series"):
        if not meta.get(k) and got.get(k):
            meta[k] = str(got[k]).strip()
    if meta.get("year") is None and got.get("year"):
        meta["year"] = got["year"]
    if meta.get("series_index") is None and got.get("series_index") is not None:
        meta["series_index"] = got["series_index"]


def _incomplete(meta: dict) -> bool:
    return any(not meta.get(k) for k in ("authors", "categories", "description", "year"))


async def enrich(meta: dict) -> None:
    """Fill missing fields from Hardcover (when configured), Google Books, then OpenLibrary; fetch a cover if needed."""
    cover_url: str | None = None
    if settings.get("hardcover.api_key").strip():
        q = f"{meta.get('title') or ''} {meta.get('authors') or ''}".strip()
        hc_hits = await _hardcover_search(q, isbn=meta.get("isbn") or "", limit=1) or []
        if hc_hits:
            _fill(meta, hc_hits[0])
            cover_url = hc_hits[0].get("cover_url") or cover_url
    if _incomplete(meta) or meta.get("cover") is None:
        got = await _google(meta["title"], meta["authors"]) or {}
        _fill(meta, got)
        cover_url = cover_url or got.get("cover_url")
    if _incomplete(meta) or meta.get("cover") is None:
        got2 = await _openlibrary(meta["title"], meta["authors"]) or {}
        _fill(meta, got2)
        cover_url = cover_url or got2.get("cover_url")
    if meta.get("cover") is None and cover_url:
        img = await fetch_bytes(cover_url)
        if img and (ext := image_kind(img)):
            meta["cover"] = img
            meta["cover_ext"] = ext


def cover_color(data: bytes, ext: str | None) -> str | None:
    """Apple-style 3D case colour: the artwork's EDGE colour, so letterbox bars
    and the backing melt invisibly into the art (full-bleed look). None → CSS ink."""
    doc = None
    try:
        ext = (ext or "").lower()  # EPUB item names keep original case ('cover.PNG')
        if ext == "svg":  # generated covers: palette colour is in the markup
            import re as _re
            m = _re.search(r'rect[^>]*fill="(#[0-9a-fA-F]{6})"', data[:512].decode("utf-8", "ignore"))
            if m:
                return m.group(1).lower()
        import pymupdf
        doc = pymupdf.open(stream=data, filetype=ext or "jpg")
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(0.15, 0.15))
        s, n, w, h = pix.samples, pix.n, pix.width, pix.height
        bw = max(1, round(min(w, h) * 0.06))  # outer 6% band = the art's edge
        tot = [0, 0, 0]
        cnt = 0
        for y in range(h):
            edge_row = y < bw or y >= h - bw
            for x in range(w):
                if not edge_row and bw <= x < w - bw:
                    continue
                o = (y * w + x) * n
                tot[0] += s[o]; tot[1] += s[o + 1]; tot[2] += s[o + 2]; cnt += 1
        rgb = [c / cnt for c in tot]
        lum = 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
        if lum < 48:  # too-dark case swallows the spine shade — lift it
            f = 60 / max(lum, 1)
            rgb = [min(255, c * f) for c in rgb]
        return "#%02x%02x%02x" % tuple(int(c) for c in rgb)
    except Exception:
        return None
    finally:
        if doc is not None:
            doc.close()


def generated_cover(title: str, authors: str, seed: str) -> bytes:
    """Deterministic SVG placeholder cover (DESIGN.md palette) — last resort so
    every book has a thumbnail. Stored with cover_ext='svg'."""
    h = int(hashlib.sha256((seed or title or "?").encode()).hexdigest(), 16)
    bg = ("#7C2D2D", "#35513D", "#26221C", "#8A6A2F", "#9C4A2F", "#5A5A44")[h % 6]
    ink = "#F6F3EC"
    lines = textwrap.wrap(title or "Untitled", width=18, max_lines=5, placeholder="…")
    parts = []
    y = 300 - (len(lines) - 1) * 28
    for ln in lines:
        parts.append(f'<text x="48" y="{y}" font-size="46" font-weight="600" '
                     f'fill="{ink}">{escape(ln)}</text>')
        y += 56
    for i, ln in enumerate(textwrap.wrap(authors or "", width=32, max_lines=2, placeholder="…")):
        parts.append(f'<text x="48" y="{624 + i * 28}" font-size="22" fill="{ink}" '
                     f'fill-opacity="0.85">{escape(ln)}</text>')
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="480" height="720" viewBox="0 0 480 720">'
           f'<rect width="480" height="720" fill="{bg}"/>'
           f'<rect x="28" y="28" width="424" height="664" fill="none" stroke="{ink}" stroke-opacity="0.4"/>'
           f'<g font-family="Georgia, serif">{"".join(parts)}</g></svg>')
    return svg.encode()


def _extract_embedded(path: Path, ext: str, meta: dict) -> None:
    if ext == ".epub":
        from_epub(path, meta)
    elif ext == ".pdf":
        from_pdf(path, meta)
    elif ext in (".mobi", ".azw", ".azw3", ".prc"):
        from_mobi(path, meta)
    elif ext == ".fb2":
        from_fb2(path, meta)
    elif ext == ".cbz":
        from_cbz(path, meta)


async def build_metadata(path: Path, orig_name: str) -> dict:
    meta = blank()
    ext = path.suffix.lower()
    try:
        await asyncio.to_thread(_extract_embedded, path, ext, meta)
    except Exception:
        pass  # corrupt metadata -> fall through to filename/API/AI
    fn_title, fn_author = from_filename(orig_name)
    if not meta["title"]:
        meta["title"] = fn_title
    if not meta["authors"]:
        meta["authors"] = fn_author
    if meta["title"] and meta["title"] != "Unknown title":
        await enrich(meta)
    if (not meta["title"] or not meta["authors"]) and ai_enabled():
        got = await ai_extract(orig_name, meta["sample_text"]) or {}
        _fill(meta, got)
    if not meta["title"]:
        meta["title"] = "Unknown title"
    meta.pop("sample_text", None)
    return meta
