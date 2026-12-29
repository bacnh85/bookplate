"""Pure-Python EPUB fixer, metadata write-back, and lightweight FB2/TXT/MD -> EPUB 3 converter."""
from __future__ import annotations

import base64
import html
import io
import posixpath
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

MAX_XML_ENTRY_BYTES = 20 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 250 * 1024 * 1024

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_DECL_RE = re.compile(r"^\s*<\?xml\b[^?]*\?>\s*", re.I)
_XML_ENCODING_RE = re.compile(rb'^\s*<\?xml\b[^?>]*\bencoding=["\']([A-Za-z0-9._-]+)["\']', re.I)
_TEXT_XML_EXTS = (".opf", ".ncx", ".xhtml", ".html", ".htm", ".xml")
_DECL_REQUIRED_EXTS = (".opf", ".ncx", ".xhtml")

_OPF_NS = "http://www.idpf.org/2007/opf"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_DCTERMS_NS = "http://purl.org/dc/terms/"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
_NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
_XHTML_NS = "http://www.w3.org/1999/xhtml"
_EPUB_NS = "http://www.idpf.org/2007/ops"

ET.register_namespace("", _OPF_NS)
ET.register_namespace("dc", _DC_NS)
ET.register_namespace("dcterms", _DCTERMS_NS)
ET.register_namespace("epub", _EPUB_NS)

_RASTER_MIMES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}


def _detect_image_ext(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _clean_xml_text(raw: bytes, ensure_decl: bool) -> bytes:
    """Decode XML/HTML bytes cleanly as UTF-8 (honoring declared XML encoding),
    strip illegal control chars, and normalize/ensure UTF-8 XML declaration."""
    encoding = "utf-8"
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    elif m := _XML_ENCODING_RE.match(raw[:512]):
        encoding = m.group(1).decode("ascii", "ignore") or "utf-8"
    try:
        text = raw.decode(encoding, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    text = _ILLEGAL_XML_RE.sub("", text)
    if _XML_DECL_RE.match(text):
        text = _XML_DECL_RE.sub('<?xml version="1.0" encoding="utf-8"?>\n', text, count=1)
    elif ensure_decl:
        text = '<?xml version="1.0" encoding="utf-8"?>\n' + text.lstrip()
    return text.encode("utf-8")


def _read_zip_entries(src: Path | bytes) -> tuple[list[str], dict[str, bytes]]:
    """Safely read all entries from an EPUB zip within zip-bomb limits."""
    buf = io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src
    entries: dict[str, bytes] = {}
    order: list[str] = []
    total_uncompressed = 0

    with zipfile.ZipFile(buf, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            lower = name.lower()
            is_xml = lower.endswith(_TEXT_XML_EXTS)
            entry_limit = MAX_XML_ENTRY_BYTES if is_xml else MAX_TOTAL_UNCOMPRESSED
            if info.file_size > entry_limit:
                raise ValueError(f"EPUB entry too large: {name}")
            with zf.open(info, "r") as f:
                data = f.read(min(entry_limit, MAX_TOTAL_UNCOMPRESSED - total_uncompressed) + 1)
            if len(data) > entry_limit:
                raise ValueError(f"EPUB entry exceeds size limit: {name}")
            total_uncompressed += len(data)
            if total_uncompressed > MAX_TOTAL_UNCOMPRESSED:
                raise ValueError("EPUB total uncompressed size exceeds 250 MB limit")
            if name not in entries:
                order.append(name)
            entries[name] = data
    return order, entries


def _build_container_xml(opf_path: str) -> bytes:
    escaped = html.escape(opf_path, quote=True)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        f'    <rootfile full-path="{escaped}" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    ).encode("utf-8")


def _find_opf_path(entries: dict[str, bytes]) -> tuple[str, bool]:
    """Locate the OPF path via META-INF/container.xml or fallback scan.
    Returns (opf_path, container_valid)."""
    container_raw = entries.get("META-INF/container.xml")
    if container_raw:
        try:
            root = ET.fromstring(container_raw)
            for el in root.iter():
                tag = el.tag.split("}", 1)[-1] if isinstance(el.tag, str) else ""
                if tag == "rootfile":
                    fp = (el.get("full-path") or "").strip().lstrip("/")
                    if fp and fp in entries:
                        return fp, True
        except ET.ParseError:
            pass

    for candidate in ("OEBPS/content.opf", "OPS/content.opf", "content.opf"):
        if candidate in entries:
            return candidate, False
    for name in entries:
        if name.lower().endswith(".opf"):
            return name, False
    raise ValueError("EPUB contains no OPF package file")


def _local_tag(el: ET.Element) -> str:
    return el.tag.split("}", 1)[-1] if isinstance(el.tag, str) else ""


def _parse_opf(raw: bytes) -> ET.Element:
    cleaned = _clean_xml_text(raw, ensure_decl=True)
    return ET.fromstring(cleaned)


def _serialize_opf(root: ET.Element) -> bytes:
    # Preserve opf prefix on attributes by replacing {OPF_NS} attr keys?
    # Note: ElementTree writes attributes in _OPF_NS with ns0: if _OPF_NS is default "".
    # Using a temp namespace prefix for attributes or ensuring clean XML serialization:
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return _clean_xml_text(xml_bytes, ensure_decl=True)


def _ensure_opf_language(root: ET.Element, default_lang: str = "en") -> None:
    meta_el = None
    for child in root:
        if _local_tag(child) == "metadata":
            meta_el = child
            break
    if meta_el is None:
        meta_el = ET.Element(f"{{{_OPF_NS}}}metadata")
        root.insert(0, meta_el)
    for el in meta_el:
        if el.tag == f"{{{_DC_NS}}}language" or _local_tag(el) == "language":
            if (el.text or "").strip():
                return
            el.text = default_lang
            return
    lang_el = ET.SubElement(meta_el, f"{{{_DC_NS}}}language")
    lang_el.text = default_lang


def _pack_epub(order: list[str], entries: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
        seen = {"mimetype"}
        for name in order:
            if name in seen or name not in entries:
                continue
            seen.add(name)
            zf.writestr(name, entries[name], compress_type=zipfile.ZIP_DEFLATED)
        for name, data in entries.items():
            if name in seen:
                continue
            seen.add(name)
            zf.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


def _normalize_entries(order: list[str], entries: dict[str, bytes]) -> tuple[list[str], dict[str, bytes], str]:
    """Normalize XML entries, repair container.xml, and ensure OPF dc:language."""
    for name in list(entries):
        lower = name.lower()
        if lower.endswith(_TEXT_XML_EXTS):
            entries[name] = _clean_xml_text(entries[name], ensure_decl=lower.endswith(_DECL_REQUIRED_EXTS))

    opf_path, container_ok = _find_opf_path(entries)
    if not container_ok:
        entries["META-INF/container.xml"] = _build_container_xml(opf_path)
        if "META-INF/container.xml" not in order:
            order.append("META-INF/container.xml")

    opf_root = _parse_opf(entries[opf_path])
    _ensure_opf_language(opf_root, "en")
    entries[opf_path] = _serialize_opf(opf_root)
    return order, entries, opf_path


def fix_epub_bytes(src: Path | bytes) -> bytes:
    """Repair an EPUB zip: mimetype first+uncompressed, strip illegal XML control
    chars, repair META-INF/container.xml, and ensure <dc:language>."""
    order, entries = _read_zip_entries(src)
    order, entries, _ = _normalize_entries(order, entries)
    return _pack_epub(order, entries)


def _find_child(parent: ET.Element, name: str) -> ET.Element | None:
    for child in parent:
        if _local_tag(child) == name:
            return child
    return None


def _remove_dc(meta_el: ET.Element, local_name: str) -> None:
    for child in list(meta_el):
        if _local_tag(child) == local_name and (
            child.tag.startswith(f"{{{_DC_NS}}}") or child.tag == local_name
        ):
            meta_el.remove(child)


def _set_dc_single(meta_el: ET.Element, local_name: str, value: str) -> None:
    _remove_dc(meta_el, local_name)
    el = ET.SubElement(meta_el, f"{{{_DC_NS}}}{local_name}")
    el.text = value


def _set_dc_list(meta_el: ET.Element, local_name: str, values: list[str]) -> None:
    _remove_dc(meta_el, local_name)
    for v in values:
        el = ET.SubElement(meta_el, f"{{{_DC_NS}}}{local_name}")
        el.text = v


def _set_opf_meta_nv(meta_el: ET.Element, name: str, content: str) -> None:
    """Set or replace a <meta name="..." content="..."/> element."""
    target = None
    for child in list(meta_el):
        if _local_tag(child) == "meta" and child.get("name") == name:
            if target is None:
                target = child
            else:
                meta_el.remove(child)
    if target is None:
        target = ET.SubElement(meta_el, f"{{{_OPF_NS}}}meta")
        target.set("name", name)
    target.set("content", content)


def _remove_opf_meta_nv(meta_el: ET.Element, name: str) -> None:
    for child in list(meta_el):
        if _local_tag(child) == "meta" and child.get("name") == name:
            meta_el.remove(child)


def _format_series_index(val) -> str:
    try:
        num = float(val)
        return str(int(num)) if num.is_integer() else str(num)
    except (TypeError, ValueError):
        return str(val).strip()


def embed_metadata_in_epub(
    src: Path | bytes,
    book: dict,
    cover_file: Path | None = None,
) -> bytes:
    """Return repaired EPUB bytes with updated OPF metadata and optional raster cover."""
    order, entries = _read_zip_entries(src)
    order, entries, opf_path = _normalize_entries(order, entries)

    opf_root = _parse_opf(entries[opf_path])
    meta_el = _find_child(opf_root, "metadata")
    if meta_el is None:
        meta_el = ET.Element(f"{{{_OPF_NS}}}metadata")
        opf_root.insert(0, meta_el)

    title = str(book.get("title") or "").strip()
    if title:
        _set_dc_single(meta_el, "title", title)

    if "authors" in book:
        authors_raw = str(book.get("authors") or "").strip()
        authors = [a.strip() for a in authors_raw.split(",") if a.strip()]
        if authors:
            _set_dc_list(meta_el, "creator", authors)
        else:
            _remove_dc(meta_el, "creator")

    if "description" in book:
        desc = str(book.get("description") or "").strip()
        if desc:
            _set_dc_single(meta_el, "description", desc)
        else:
            _remove_dc(meta_el, "description")

    lang = str(book.get("language") or "").strip()
    if lang:
        _set_dc_single(meta_el, "language", lang)
    else:
        _ensure_opf_language(opf_root, "en")

    if "categories" in book:
        cats_raw = str(book.get("categories") or "").strip()
        cats = [c.strip() for c in cats_raw.split(",") if c.strip()]
        if cats:
            _set_dc_list(meta_el, "subject", cats)
        else:
            _remove_dc(meta_el, "subject")

    if "year" in book:
        year_val = book.get("year")
        year_str = str(year_val).strip() if year_val not in (None, "") else ""
        if year_str:
            _set_dc_single(meta_el, "date", year_str)
        else:
            _remove_dc(meta_el, "date")

    if "isbn" in book:
        isbn = str(book.get("isbn") or "").replace("-", "").strip()
        unique_id = opf_root.get("unique-identifier") or ""
        if isbn:
            updated_isbn = False
            for child in meta_el:
                if _local_tag(child) == "identifier":
                    scheme = (
                        child.get(f"{{{_OPF_NS}}}scheme")
                        or child.get("scheme")
                        or ""
                    ).lower()
                    val = (child.text or "").replace("urn:isbn:", "").replace("-", "").strip()
                    if "isbn" in scheme or (val.isdigit() and len(val) in (10, 13)):
                        if child.get("id") != unique_id or "isbn" in scheme:
                            child.text = f"urn:isbn:{isbn}" if (child.text or "").startswith("urn:isbn:") else isbn
                            updated_isbn = True
                            break
            if not updated_isbn:
                id_el = ET.SubElement(meta_el, f"{{{_DC_NS}}}identifier")
                id_el.set(f"{{{_OPF_NS}}}scheme", "ISBN")
                id_el.text = isbn
        else:
            for child in list(meta_el):
                if _local_tag(child) != "identifier":
                    continue
                if child.get("id") and child.get("id") == unique_id:
                    continue
                scheme = (
                    child.get(f"{{{_OPF_NS}}}scheme")
                    or child.get("scheme")
                    or ""
                ).lower()
                val = (child.text or "").replace("urn:isbn:", "").replace("-", "").strip()
                if "isbn" in scheme or (val.isdigit() and len(val) in (10, 13)):
                    meta_el.remove(child)

    if "series" in book or "series_index" in book:
        series = str(book.get("series") or "").strip()
        # Remove stale EPUB3 collection metadata so Calibre & EPUB3 readers agree
        if "series" in book:
            for child in list(meta_el):
                if _local_tag(child) == "meta" and child.get("property") in (
                    "belongs-to-collection",
                    "group-position",
                    "collection-type",
                ):
                    meta_el.remove(child)
        if series:
            _set_opf_meta_nv(meta_el, "calibre:series", series)
            if book.get("series_index") is not None and str(book.get("series_index")).strip() != "":
                _set_opf_meta_nv(meta_el, "calibre:series_index", _format_series_index(book["series_index"]))
            elif "series_index" in book:
                _remove_opf_meta_nv(meta_el, "calibre:series_index")
        elif "series" in book:
            _remove_opf_meta_nv(meta_el, "calibre:series")
            _remove_opf_meta_nv(meta_el, "calibre:series_index")

    # Optional raster cover replacement (skip SVG / missing / unreadable)
    if cover_file is not None and cover_file.exists():
        ext = cover_file.suffix.lstrip(".").lower()
        if ext in _RASTER_MIMES:
            cover_bytes = cover_file.read_bytes()
            detected = _detect_image_ext(cover_bytes)
            if detected and detected in _RASTER_MIMES:
                mime = _RASTER_MIMES[detected]
                manifest_el = _find_child(opf_root, "manifest")
                if manifest_el is None:
                    manifest_el = ET.SubElement(opf_root, f"{{{_OPF_NS}}}manifest")

                opf_dir = posixpath.dirname(opf_path)
                cover_href = f"cover-image.{detected}"
                zip_cover_path = posixpath.normpath(posixpath.join(opf_dir, cover_href)) if opf_dir else cover_href

                is_epub3 = (opf_root.get("version") or "").strip().startswith("3")
                existing_item = None
                for item in manifest_el:
                    if _local_tag(item) != "item":
                        continue
                    props = (item.get("properties") or "").split()
                    if "cover-image" in props:
                        if item.get("id") == "cover-image":
                            existing_item = item
                        else:
                            new_props = [p for p in props if p != "cover-image"]
                            if new_props:
                                item.set("properties", " ".join(new_props))
                            else:
                                item.attrib.pop("properties", None)
                    elif item.get("id") == "cover-image":
                        existing_item = item

                if existing_item is None:
                    existing_item = ET.SubElement(manifest_el, f"{{{_OPF_NS}}}item")
                    existing_item.set("id", "cover-image")

                existing_item.set("href", cover_href)
                existing_item.set("media-type", mime)
                if is_epub3:
                    existing_item.set("properties", "cover-image")

                _set_opf_meta_nv(meta_el, "cover", "cover-image")
                entries[zip_cover_path] = cover_bytes
                if zip_cover_path not in order:
                    order.append(zip_cover_path)

    entries[opf_path] = _serialize_opf(opf_root)
    return _pack_epub(order, entries)


def _xhtml_page(title: str, lang: str, body_html: str) -> bytes:
    safe_title = html.escape(title or "Untitled")
    safe_lang = html.escape(lang or "en", quote=True)
    doc = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{safe_lang}" lang="{safe_lang}">\n'
        "<head>\n"
        f"  <title>{safe_title}</title>\n"
        '  <meta charset="utf-8"/>\n'
        "  <style>body{font-family:serif;line-height:1.5;margin:1em;}h1,h2,h3{font-family:sans-serif;}"
        "p{margin:0.6em 0;text-indent:0;}blockquote{margin:1em 1.5em;font-style:italic;}"
        "pre{white-space:pre-wrap;font-family:monospace;}</style>\n"
        "</head>\n"
        "<body>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )
    return doc.encode("utf-8")


def _fb2_inline(el: ET.Element) -> str:
    """Render an FB2 paragraph/inline element to escaped XHTML."""
    parts: list[str] = []
    if el.text:
        parts.append(html.escape(el.text))
    for child in el:
        tag = _local_tag(child)
        inner = _fb2_inline(child)
        if tag in ("emphasis", "em", "i"):
            parts.append(f"<em>{inner}</em>")
        elif tag in ("strong", "b"):
            parts.append(f"<strong>{inner}</strong>")
        elif tag in ("sup", "sub", "code"):
            parts.append(f"<{tag}>{inner}</{tag}>")
        elif tag == "strikethrough":
            parts.append(f"<s>{inner}</s>")
        else:
            parts.append(inner)
        if child.tail:
            parts.append(html.escape(child.tail))
    return "".join(parts)


def _fb2_section_html(section: ET.Element, depth: int = 1) -> tuple[str, str]:
    """Convert an FB2 <section> (and nested sections) into (title, xhtml_body)."""
    heading = ""
    out: list[str] = []
    lvl = min(6, max(1, depth))
    for child in section:
        tag = _local_tag(child)
        if tag == "title":
            t_parts = [" ".join((p.itertext())) for p in child] or ["".join(child.itertext())]
            t_text = " ".join(x.strip() for x in t_parts if x.strip()).strip()
            if t_text:
                if not heading:
                    heading = t_text
                out.append(f"<h{lvl}>{html.escape(t_text)}</h{lvl}>")
        elif tag == "subtitle":
            s_text = "".join(child.itertext()).strip()
            if s_text:
                out.append(f"<h{min(6, lvl + 1)}>{html.escape(s_text)}</h{min(6, lvl + 1)}>")
        elif tag == "p":
            inner = _fb2_inline(child).strip()
            if inner:
                out.append(f"<p>{inner}</p>")
        elif tag == "empty-line":
            out.append("<p><br/></p>")
        elif tag in ("epigraph", "cite"):
            inner_parts = []
            for sub in child:
                if _local_tag(sub) == "p":
                    inner_parts.append(f"<p>{_fb2_inline(sub)}</p>")
                elif _local_tag(sub) == "text-author":
                    inner_parts.append(f"<p><em>{html.escape(''.join(sub.itertext()).strip())}</em></p>")
            if inner_parts:
                out.append(f"<blockquote>{''.join(inner_parts)}</blockquote>")
        elif tag == "poem":
            stanzas = []
            for sub in child:
                if _local_tag(sub) == "stanza":
                    lines = [f"<p>{_fb2_inline(v)}</p>" for v in sub if _local_tag(v) == "v"]
                    if lines:
                        stanzas.append("".join(lines))
            if stanzas:
                out.append(f"<blockquote>{''.join(stanzas)}</blockquote>")
        elif tag == "section":
            _, sub_html = _fb2_section_html(child, depth + 1)
            if sub_html:
                out.append(sub_html)
    return heading, "\n".join(out)


def _parse_fb2(src: Path, book: dict) -> tuple[dict, list[tuple[str, str]], tuple[bytes, str] | None]:
    raw = _clean_xml_text(src.read_bytes(), ensure_decl=False)
    root = ET.fromstring(raw)
    meta = dict(book)

    desc_el = None
    for el in root:
        if _local_tag(el) == "description":
            desc_el = el
            break
    ti = _find_child(desc_el, "title-info") if desc_el is not None else None

    cover_id = ""
    if ti is not None:
        if not meta.get("title"):
            bt = _find_child(ti, "book-title")
            if bt is not None and (bt.text or "").strip():
                meta["title"] = bt.text.strip()
        if not meta.get("authors"):
            auths = []
            for a in ti:
                if _local_tag(a) == "author":
                    fn = (_find_child(a, "first-name").text or "").strip() if _find_child(a, "first-name") is not None else ""
                    ln = (_find_child(a, "last-name").text or "").strip() if _find_child(a, "last-name") is not None else ""
                    full = " ".join(x for x in (fn, ln) if x)
                    if full:
                        auths.append(full)
            if auths:
                meta["authors"] = ", ".join(auths)
        if not meta.get("language"):
            lg = _find_child(ti, "lang")
            if lg is not None and (lg.text or "").strip():
                meta["language"] = lg.text.strip()
        if not meta.get("categories"):
            genres = [g.text.strip() for g in ti if _local_tag(g) == "genre" and (g.text or "").strip()]
            if genres:
                meta["categories"] = ", ".join(genres)
        if not meta.get("description"):
            ann = _find_child(ti, "annotation")
            if ann is not None:
                ann_txt = " ".join("".join(ann.itertext()).split())
                if ann_txt:
                    meta["description"] = ann_txt
        cp = _find_child(ti, "coverpage")
        if cp is not None:
            img = _find_child(cp, "image")
            if img is not None:
                href = img.get("{http://www.w3.org/1999/xlink}href") or img.get("href") or ""
                cover_id = href.lstrip("#")

    cover_pair: tuple[bytes, str] | None = None
    binaries = [el for el in root if _local_tag(el) == "binary"]
    chosen = next((b for b in binaries if b.get("id") == cover_id), None) if cover_id else None
    if chosen is None:
        chosen = next((b for b in binaries if (b.get("content-type") or "").startswith("image/")), None)
    if chosen is not None:
        try:
            data = base64.b64decode("".join((chosen.text or "").split()))
            ext = _detect_image_ext(data)
            if ext:
                cover_pair = (data, ext)
        except Exception:
            cover_pair = None

    chapters: list[tuple[str, str]] = []
    for body in root:
        if _local_tag(body) != "body":
            continue
        top_sections = [c for c in body if _local_tag(c) == "section"]
        if top_sections:
            for idx, sec in enumerate(top_sections, 1):
                heading, body_html = _fb2_section_html(sec, 1)
                if body_html.strip():
                    chapters.append((heading or f"Chapter {idx}", body_html))
        else:
            heading, body_html = _fb2_section_html(body, 1)
            if body_html.strip():
                chapters.append((heading or meta.get("title") or "Chapter 1", body_html))

    return meta, chapters, cover_pair


def _md_inline(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
    return escaped


def _parse_md_or_txt(src: Path, ext: str, book: dict) -> list[tuple[str, str]]:
    text = src.read_bytes().decode("utf-8-sig", errors="replace")
    text = _ILLEGAL_XML_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    title = str(book.get("title") or src.stem or "Book").strip()

    if ext == "txt":
        paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        if not paras:
            return [(title, f"<h1>{html.escape(title)}</h1>")]
        chapters: list[tuple[str, str]] = []
        chunk_size = 60
        for idx in range(0, len(paras), chunk_size):
            chunk = paras[idx:idx + chunk_size]
            chap_num = idx // chunk_size + 1
            chap_title = title if len(paras) <= chunk_size else f"{title} — Part {chap_num}"
            body = "".join(
                f"<p>{html.escape(p).replace(chr(10), '<br/>')}</p>\n" for p in chunk
            )
            if chap_num == 1:
                body = f"<h1>{html.escape(title)}</h1>\n" + body
            chapters.append((chap_title, body))
        return chapters

    # Markdown: split chapters on top-level # or ## headings
    lines = text.split("\n")
    sections: list[tuple[str, list[str]]] = []
    cur_title = title
    cur_lines: list[str] = []
    for ln in lines:
        m = re.match(r"^(#{1,2})\s+(.+)$", ln)
        if m and cur_lines:
            sections.append((cur_title, cur_lines))
            cur_title = m.group(2).strip()
            cur_lines = [ln]
        else:
            if m and not cur_lines and cur_title == title:
                cur_title = m.group(2).strip()
            cur_lines.append(ln)
    if cur_lines:
        sections.append((cur_title, cur_lines))

    chapters = []
    for chap_title, sec_lines in sections:
        out: list[str] = []
        in_code = False
        code_buf: list[str] = []
        in_list = False
        para_buf: list[str] = []

        def flush_para():
            if para_buf:
                out.append(f"<p>{_md_inline(' '.join(para_buf))}</p>")
                para_buf.clear()

        def flush_list():
            nonlocal in_list
            if in_list:
                out.append("</ul>")
                in_list = False

        for ln in sec_lines:
            if ln.strip().startswith("```"):
                flush_para()
                flush_list()
                if in_code:
                    out.append(f"<pre><code>{html.escape(chr(10).join(code_buf))}</code></pre>")
                    code_buf.clear()
                    in_code = False
                else:
                    in_code = True
                continue
            if in_code:
                code_buf.append(ln)
                continue
            if not ln.strip():
                flush_para()
                flush_list()
                continue
            hm = re.match(r"^(#{1,6})\s+(.+)$", ln)
            if hm:
                flush_para()
                flush_list()
                lvl = len(hm.group(1))
                out.append(f"<h{lvl}>{_md_inline(hm.group(2).strip())}</h{lvl}>")
                continue
            bm = re.match(r"^>\s?(.*)$", ln)
            if bm:
                flush_para()
                flush_list()
                out.append(f"<blockquote><p>{_md_inline(bm.group(1))}</p></blockquote>")
                continue
            lm = re.match(r"^[-*]\s+(.+)$", ln)
            if lm:
                flush_para()
                if not in_list:
                    out.append("<ul>")
                    in_list = True
                out.append(f"<li>{_md_inline(lm.group(1))}</li>")
                continue
            flush_list()
            para_buf.append(ln.strip())

        flush_para()
        flush_list()
        if in_code and code_buf:
            out.append(f"<pre><code>{html.escape(chr(10).join(code_buf))}</code></pre>")
        body_html = "\n".join(out) or f"<h1>{html.escape(chap_title)}</h1>"
        chapters.append((chap_title, body_html))
    return chapters


def convert_to_epub_bytes(
    src: Path,
    ext: str,
    book: dict,
    cover_file: Path | None = None,
) -> bytes:
    """Pure-Python converter from fb2 / txt / md into a valid EPUB 3 archive."""
    norm_ext = ext.lower().lstrip(".")
    if norm_ext not in ("fb2", "txt", "md"):
        raise ValueError(f"unsupported source format for EPUB conversion: {ext}")

    meta = dict(book)
    cover_pair: tuple[bytes, str] | None = None

    if norm_ext == "fb2":
        meta, chapters, cover_pair = _parse_fb2(src, meta)
    else:
        chapters = _parse_md_or_txt(src, norm_ext, meta)

    if cover_file is not None and cover_file.exists():
        cext = cover_file.suffix.lstrip(".").lower()
        if cext in _RASTER_MIMES:
            raw_c = cover_file.read_bytes()
            det = _detect_image_ext(raw_c)
            if det:
                cover_pair = (raw_c, det)

    title = str(meta.get("title") or src.stem or "Untitled").strip()
    authors_raw = str(meta.get("authors") or "").strip()
    authors = [a.strip() for a in authors_raw.split(",") if a.strip()]
    lang = str(meta.get("language") or "en").strip() or "en"
    desc = str(meta.get("description") or "").strip()
    cats = [c.strip() for c in str(meta.get("categories") or "").split(",") if c.strip()]
    isbn = str(meta.get("isbn") or "").replace("-", "").strip()

    if not chapters:
        chapters = [(title, f"<h1>{html.escape(title)}</h1>")]

    book_uid = f"urn:uuid:{uuid.uuid4()}"
    esc = html.escape

    manifest_items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
    ]
    spine_items = []
    nav_links = []
    ncx_points = []
    chapter_files: dict[str, bytes] = {}

    for idx, (chap_title, body_html) in enumerate(chapters, 1):
        fname = f"chapter_{idx:03d}.xhtml"
        cid = f"chap_{idx:03d}"
        chapter_files[f"OEBPS/{fname}"] = _xhtml_page(chap_title, lang, body_html)
        manifest_items.append(f'<item id="{cid}" href="{fname}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'<itemref idref="{cid}"/>')
        nav_links.append(f'      <li><a href="{fname}">{esc(chap_title)}</a></li>')
        ncx_points.append(
            f'    <navPoint id="np-{idx}" playOrder="{idx}">\n'
            f'      <navLabel><text>{esc(chap_title)}</text></navLabel>\n'
            f'      <content src="{fname}"/>\n'
            f'    </navPoint>'
        )

    cover_meta = ""
    if cover_pair:
        cbytes, cext = cover_pair
        cmime = _RASTER_MIMES[cext]
        cname = f"cover-image.{cext}"
        chapter_files[f"OEBPS/{cname}"] = cbytes
        manifest_items.append(
            f'<item id="cover-image" href="{cname}" media-type="{cmime}" properties="cover-image"/>'
        )
        cover_meta = '    <meta name="cover" content="cover-image"/>\n'

    meta_lines = [
        f'    <dc:identifier id="bookid">{esc(book_uid)}</dc:identifier>',
        f'    <dc:title>{esc(title)}</dc:title>',
        f'    <dc:language>{esc(lang)}</dc:language>',
        '    <meta property="dcterms:modified">2026-01-01T00:00:00Z</meta>',
    ]
    for a in authors:
        meta_lines.append(f"    <dc:creator>{esc(a)}</dc:creator>")
    if desc:
        meta_lines.append(f"    <dc:description>{esc(desc)}</dc:description>")
    for c in cats:
        meta_lines.append(f"    <dc:subject>{esc(c)}</dc:subject>")
    if isbn:
        meta_lines.append(f'    <dc:identifier opf:scheme="ISBN">{esc(isbn)}</dc:identifier>')
    if meta.get("series"):
        meta_lines.append(f'    <meta name="calibre:series" content="{esc(str(meta["series"]).strip(), quote=True)}"/>')
        if meta.get("series_index") is not None and str(meta.get("series_index")).strip() != "":
            meta_lines.append(
                f'    <meta name="calibre:series_index" content="{esc(_format_series_index(meta["series_index"]), quote=True)}"/>'
            )

    opf_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:opf="http://www.idpf.org/2007/opf" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'version="3.0" unique-identifier="bookid">\n'
        "  <metadata>\n"
        + "\n".join(meta_lines) + "\n"
        + cover_meta
        + "  </metadata>\n"
        + "  <manifest>\n    "
        + "\n    ".join(manifest_items) + "\n"
        + "  </manifest>\n"
        + '  <spine toc="ncx">\n    '
        + "\n    ".join(spine_items) + "\n"
        + "  </spine>\n"
        + "</package>\n"
    ).encode("utf-8")

    nav_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{esc(lang, quote=True)}" lang="{esc(lang, quote=True)}">\n'
        f"<head><title>{esc(title)}</title><meta charset=\"utf-8\"/></head>\n"
        "<body>\n"
        '  <nav epub:type="toc" id="toc">\n'
        "    <h1>Table of Contents</h1>\n"
        "    <ol>\n"
        + "\n".join(nav_links) + "\n"
        "    </ol>\n"
        "  </nav>\n"
        "</body>\n"
        "</html>\n"
    ).encode("utf-8")

    ncx_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{esc(book_uid, quote=True)}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{esc(title)}</text></docTitle>\n"
        "  <navMap>\n"
        + "\n".join(ncx_points) + "\n"
        "  </navMap>\n"
        "</ncx>\n"
    ).encode("utf-8")

    entries: dict[str, bytes] = {
        "META-INF/container.xml": _build_container_xml("OEBPS/content.opf"),
        "OEBPS/content.opf": opf_xml,
        "OEBPS/nav.xhtml": nav_xml,
        "OEBPS/toc.ncx": ncx_xml,
        **chapter_files,
    }
    order = list(entries.keys())
    return _pack_epub(order, entries)


_KEPUB_CONTENT_EXTS = (".xhtml", ".html", ".htm")
_KEPUB_BLOCK_TAGS = frozenset({"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"})
_KEPUB_SKIP_TAGS = frozenset({
    "script", "style", "pre", "code", "svg", "math",
    "img", "br", "hr", "video", "audio", "object", "iframe",
    "input", "textarea", "select",
})
_KEPUB_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(\s+)")


def _split_kobo_segments(text: str) -> list[str]:
    if not text or not text.strip():
        return []
    parts = _KEPUB_SENTENCE_SPLIT_RE.split(text)
    segments: list[str] = []
    i = 0
    while i < len(parts):
        chunk = parts[i]
        if i + 1 < len(parts):
            chunk += parts[i + 1]
            i += 2
        else:
            i += 1
        if chunk:
            segments.append(chunk)
    return segments


def _has_class(el: ET.Element, cls_name: str) -> bool:
    return cls_name in (el.get("class") or "").split()


def _wrap_kobo_inline(container: ET.Element, block_ctx: dict, ns_prefix: str) -> None:
    ctag = _local_tag(container).lower()
    if ctag in _KEPUB_SKIP_TAGS or _has_class(container, "koboSpan"):
        return

    def emit_spans(raw_text: str | None) -> tuple[str | None, list[ET.Element]]:
        segs = _split_kobo_segments(raw_text or "")
        if not segs:
            return raw_text, []
        if block_ctx["para_idx"] is None:
            block_ctx["global"]["next_para"] += 1
            block_ctx["para_idx"] = block_ctx["global"]["next_para"]
        p_idx = block_ctx["para_idx"]
        spans: list[ET.Element] = []
        for seg in segs:
            block_ctx["seg_idx"] += 1
            sp = ET.Element(f"{ns_prefix}span")
            sp.set("class", "koboSpan")
            sp.set("id", f"kobo.{p_idx}.{block_ctx['seg_idx']}")
            sp.text = seg
            spans.append(sp)
        return None, spans

    new_children: list[ET.Element] = []
    rem_text, head_spans = emit_spans(container.text)
    container.text = rem_text
    new_children.extend(head_spans)

    for child in list(container):
        tail = child.tail
        child.tail = None
        child_tag = _local_tag(child).lower()
        if child_tag in _KEPUB_BLOCK_TAGS:
            _transform_kobo_element(child, block_ctx["global"], ns_prefix)
        elif child_tag not in _KEPUB_SKIP_TAGS and not _has_class(child, "koboSpan"):
            _wrap_kobo_inline(child, block_ctx, ns_prefix)
        new_children.append(child)

        rem_tail, tail_spans = emit_spans(tail)
        if tail_spans:
            new_children.extend(tail_spans)
        else:
            child.tail = rem_tail

    container[:] = new_children


def _transform_kobo_element(el: ET.Element, state: dict, ns_prefix: str) -> None:
    tag = _local_tag(el).lower()
    if tag in _KEPUB_SKIP_TAGS or _has_class(el, "koboSpan"):
        return
    if tag in _KEPUB_BLOCK_TAGS:
        block_ctx = {"global": state, "para_idx": None, "seg_idx": 0}
        _wrap_kobo_inline(el, block_ctx, ns_prefix)
        return
    for child in list(el):
        _transform_kobo_element(child, state, ns_prefix)


def _nav_paths_from_opf(entries: dict[str, bytes]) -> set[str]:
    nav_paths: set[str] = set()
    try:
        opf_path, _ = _find_opf_path(entries)
        opf_root = _parse_opf(entries[opf_path])
        opf_dir = posixpath.dirname(opf_path)
        manifest = _find_child(opf_root, "manifest")
        if manifest is not None:
            for item in manifest:
                if _local_tag(item) != "item":
                    continue
                props = (item.get("properties") or "").split()
                href = (item.get("href") or "").split("#", 1)[0].strip()
                if "nav" in props and href:
                    full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
                    nav_paths.add(full)
    except Exception:
        pass
    return nav_paths


_XML_NS = "http://www.w3.org/XML/1998/namespace"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_VOID_XHTML_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})


def _split_qname(qname: str) -> tuple[str, str]:
    if qname.startswith("{"):
        ns, local = qname[1:].split("}", 1)
        return ns, local
    return "", qname


def _serialize_xhtml(root: ET.Element, ensure_decl: bool) -> bytes:
    """Serialize an XHTML ElementTree cleanly with default xmlns (thread-safe)."""
    default_ns = _XHTML_NS if isinstance(root.tag, str) and root.tag.startswith(f"{{{_XHTML_NS}}}") else ""
    known_ns: dict[str, str] = {
        _XML_NS: "xml",
        _EPUB_NS: "epub",
        _XLINK_NS: "xlink",
    }
    used_ns: dict[str, str] = {}

    def prefix_for(ns: str) -> str:
        if not ns or ns == default_ns:
            return ""
        if ns in known_ns:
            p = known_ns[ns]
        elif ns in used_ns:
            p = used_ns[ns]
        else:
            p = f"ns{len(used_ns)}"
            known_ns[ns] = p
        if ns != _XML_NS:
            used_ns[ns] = p
        return p

    # Pre-scan to collect all non-default namespaces so declarations go on root
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        ns, _ = _split_qname(el.tag)
        prefix_for(ns)
        for k in el.attrib:
            ans, _ = _split_qname(k)
            prefix_for(ans)

    out: list[str] = []
    if ensure_decl:
        out.append('<?xml version="1.0" encoding="utf-8"?>\n')

    def write_el(el: ET.Element, is_root: bool = False) -> None:
        if not isinstance(el.tag, str):
            return
        ns, local = _split_qname(el.tag)
        pfx = prefix_for(ns)
        tag_str = f"{pfx}:{local}" if pfx else local
        out.append(f"<{tag_str}")
        if is_root:
            if default_ns:
                out.append(f' xmlns="{html.escape(default_ns, quote=True)}"')
            for u_ns, u_pfx in used_ns.items():
                out.append(f' xmlns:{u_pfx}="{html.escape(u_ns, quote=True)}"')
        for k, v in el.attrib.items():
            ans, alocal = _split_qname(k)
            apfx = prefix_for(ans)
            aname = f"{apfx}:{alocal}" if apfx else alocal
            out.append(f' {aname}="{html.escape(str(v), quote=True)}"')

        has_children = len(el) > 0
        has_text = bool(el.text)
        if not has_children and not has_text and (local in _VOID_XHTML_TAGS or not default_ns):
            out.append("/>")
        elif not has_children and not has_text:
            out.append(f"></{tag_str}>")
        else:
            out.append(">")
            if el.text:
                out.append(html.escape(el.text, quote=False))
            for child in el:
                write_el(child, is_root=False)
                if child.tail:
                    out.append(html.escape(child.tail, quote=False))
            out.append(f"</{tag_str}>")

    write_el(root, is_root=True)
    return "".join(out).encode("utf-8")


def _transform_xhtml_to_kepub(raw: bytes, ensure_decl: bool) -> bytes:
    cleaned = _clean_xml_text(raw, ensure_decl=ensure_decl)
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return raw

    has_xhtml_ns = isinstance(root.tag, str) and root.tag.startswith(f"{{{_XHTML_NS}}}")
    ns_prefix = f"{{{_XHTML_NS}}}" if has_xhtml_ns else ""

    head = _find_child(root, "head")
    if head is not None:
        has_style = any(el.get("id") == "kobo-bookplate-style" for el in head.iter())
        if not has_style:
            style_el = ET.SubElement(head, f"{ns_prefix}style")
            style_el.set("id", "kobo-bookplate-style")
            style_el.set("type", "text/css")
            style_el.text = ".koboSpan{}"

    body = _find_child(root, "body")
    target_root = body if body is not None else root
    _transform_kobo_element(target_root, {"next_para": 0}, ns_prefix)

    return _serialize_xhtml(root, ensure_decl=ensure_decl)


def epub_to_kepub_bytes(epub_bytes: bytes) -> bytes:
    """Convert EPUB bytes to KEPUB bytes (using kepubify if installed, else pure Python)."""
    order, entries = _read_zip_entries(epub_bytes)

    kepubify_bin = shutil.which("kepubify")
    if kepubify_bin:
        with tempfile.TemporaryDirectory(prefix="bookplate-kepub-") as tmpdir:
            in_path = str(Path(tmpdir) / "in.epub")
            out_path = str(Path(tmpdir) / "out.kepub.epub")
            Path(in_path).write_bytes(epub_bytes)
            subprocess.run([kepubify_bin, "-o", out_path, in_path], check=True, timeout=30)
            out_file = Path(out_path)
            if out_file.is_file():
                k_order, k_entries = _read_zip_entries(out_file.read_bytes())
                return _pack_epub(k_order, k_entries)

    nav_paths = _nav_paths_from_opf(entries)
    for name in list(entries):
        lower = name.lower()
        if not lower.endswith(_KEPUB_CONTENT_EXTS):
            continue
        base = posixpath.basename(lower)
        if name in nav_paths or base in ("nav.xhtml", "toc.xhtml", "toc.html"):
            continue
        entries[name] = _transform_xhtml_to_kepub(entries[name], ensure_decl=lower.endswith(".xhtml"))

    return _pack_epub(order, entries)
