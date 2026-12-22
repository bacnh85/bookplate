"""MCP server (streamable HTTP) mounted at /mcp — token-authed agent access.

External agents authenticate with a per-user API token (`bp_…`, see auth.py).
The ASGI middleware gates unauthenticated requests with 401; each tool resolves
the user from its MCP Context request headers — the session manager runs tools
outside the original request's task context, so a ContextVar set in middleware
would NOT be visible here. Tools therefore run with exactly the ownership
checks of the REST endpoints they wrap.
"""
import asyncio
import base64
import binascii
import hashlib
import inspect
import math
import os
import re
import tempfile
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from . import db, epub_tools, metadata, services, webfetch
from .storage import book_path, cover_path

mcp = FastMCP("bookplate", streamable_http_path="/",
              # FastMCP auto-enables DNS-rebinding Host checks for localhost
              # servers, which 421s any client whose Host header isn't
              # 127.0.0.1/localhost (LAN IP, domain, docker, reverse proxy).
              # Pointless here: every request must carry a bp_ bearer token
              # (TokenMiddleware), which a rebinding page cannot obtain.
              transport_security=TransportSecuritySettings(
                  enable_dns_rebinding_protection=False))


class TokenMiddleware:
    """401 everything without a valid `Authorization: Bearer bp_…` token."""

    def __init__(self, app):
        self.app = app

    def _user(self, scope):
        auth = Headers(scope=scope).get("Authorization", "")
        if not auth.startswith("Bearer bp_"):
            return None
        h = hashlib.sha256(auth[7:].encode()).hexdigest()
        with db.conn() as con:
            return con.execute(
                "SELECT u.* FROM api_tokens t JOIN users u ON u.id=t.user_id "
                "WHERE t.token_hash=?", (h,)).fetchone()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            user = self._user(scope)
            if not user or user["status"] != "active":
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _tool_user(ctx: Context) -> dict:
    """Resolve the token user from the request the tool call arrived on."""
    req = ctx.request_context.request
    auth = req.headers.get("Authorization", "")
    if auth.startswith("Bearer bp_"):
        h = hashlib.sha256(auth[7:].encode()).hexdigest()
        with db.conn() as con:
            row = con.execute(
                "SELECT u.* FROM api_tokens t JOIN users u ON u.id=t.user_id "
                "WHERE t.token_hash=?", (h,)).fetchone()
        if row and row["status"] == "active":
            return dict(row)
    raise PermissionError("no authenticated user for this MCP request")


async def _call(fn, *a, **kw):
    """Route functions are a sync/async mix — await only when awaitable."""
    out = fn(*a, **kw)
    return await out if inspect.isawaitable(out) else out


def _lazy(name):
    """Import app.main at call time — main.py imports this module at startup."""
    import importlib
    return getattr(importlib.import_module("app.main"), name)


def _lazy_mod(mod: str, attr: str):
    """Import a submodule attribute lazily to keep startup order clean."""
    import importlib
    return getattr(importlib.import_module(mod), attr)


def _mcp_max_upload_bytes() -> int:
    raw = (os.getenv("BOOKPLATE_MCP_MAX_UPLOAD_MB") or "50").strip()
    try:
        mb = int(raw)
    except ValueError as exc:
        raise ValueError("BOOKPLATE_MCP_MAX_UPLOAD_MB must be a positive integer") from exc
    if mb <= 0:
        raise ValueError("BOOKPLATE_MCP_MAX_UPLOAD_MB must be a positive integer")
    return min(mb * 1024 * 1024, int(_lazy("MAX_UPLOAD_BYTES")))


def _fmt_limit(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"{max_bytes // (1024 * 1024)} MB"
    return f"{max_bytes} bytes"


def _decode_base64_payload(b64_text: str, max_bytes: int, label: str = "file") -> bytes:
    max_b64_chars = ((max_bytes + 2) // 3) * 4
    if len(b64_text) > max_b64_chars * 2 + 1024:
        raise ValueError(f"{label} exceeds maximum size ({_fmt_limit(max_bytes)})")
    cleaned = "".join(b64_text.split())
    if not cleaned:
        raise ValueError(f"{label} content is empty")
    if len(cleaned) > max_b64_chars:
        raise ValueError(f"{label} exceeds maximum size ({_fmt_limit(max_bytes)})")
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"invalid base64 {label} content") from exc
    if not raw:
        raise ValueError(f"{label} content is empty")
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds maximum size ({_fmt_limit(max_bytes)})")
    return raw


async def _fetch_url_payload(url: str, max_bytes: int, label: str = "file") -> bytes:
    raw = await webfetch._fetch_bytes(url.strip(), max_bytes=max_bytes)
    if not raw:
        raise ValueError(
            f"could not fetch {label} from URL (must be a reachable public http/https URL within size limit)"
        )
    return raw


def _build_book_patch_kwargs(
    title: str = "",
    authors: str = "",
    categories: str = "",
    year: int | None = None,
    description: str = "",
    language: str = "",
    isbn: str = "",
    series: str = "",
    series_index: float | None = None,
) -> dict:
    kwargs: dict = {}
    for k, val in (
        ("title", title),
        ("authors", authors),
        ("categories", categories),
        ("description", description),
        ("language", language),
        ("isbn", isbn),
        ("series", series),
    ):
        if val.strip():
            kwargs[k] = val
    if year is not None:
        kwargs["year"] = year
    if series_index is not None:
        if not math.isfinite(series_index):
            raise ValueError("invalid series_index")
        kwargs["series_index"] = series_index
    return kwargs


@mcp.tool()
async def search_library(query: str = "", limit: int = 200, offset: int = 0,
                         ctx: Context = None) -> list[dict]:
    """Search the user's visible books (title/authors/categories/ISBN full-text).
    Empty query lists the most recent books (limit clamped to 1..200)."""
    eff_limit = max(1, min(limit, 200))
    eff_offset = max(0, offset)
    return await _call(
        _lazy("list_books"),
        q=query,
        limit=eff_limit,
        offset=eff_offset,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def get_book(book_id: int, ctx: Context = None) -> dict:
    """Full metadata for one visible book."""
    return await _call(_lazy("get_book"), book_id=book_id, user=_tool_user(ctx))


@mcp.tool()
async def list_collections(ctx: Context = None) -> list[dict]:
    """The user's collections with book counts."""
    return await _call(_lazy("list_collections"), user=_tool_user(ctx))


@mcp.tool()
async def create_collection(name: str, book_ids: list[int] | None = None,
                            ctx: Context = None) -> dict:
    """Create a named collection and optionally file book ids into it."""
    from fastapi import HTTPException
    from .main import BookIdReq, CollectionReq
    user = _tool_user(ctx)
    ids = list(dict.fromkeys(book_ids or []))
    if ids:
        with db.conn() as con:
            for bid in ids:
                if not services.book_visible(con, user["id"], bid):
                    raise HTTPException(404, "not found")
    out = await _call(_lazy("create_collection"), CollectionReq(name=name), user=user)
    for bid in ids:
        await _call(_lazy("collection_add_book"), out["id"], BookIdReq(book_id=bid), user=user)
    out["book_count"] = len(ids)
    return out


@mcp.tool()
async def add_to_collection(collection_id: int, book_ids: list[int],
                            ctx: Context = None) -> dict:
    """Add book ids to an existing collection."""
    from fastapi import HTTPException
    from .main import BookIdReq
    user = _tool_user(ctx)
    ids = list(dict.fromkeys(book_ids))
    with db.conn() as con:
        col = _lazy("_editable_collection")(con, collection_id, user["id"])
        for bid in ids:
            if not services.book_visible(con, user["id"], bid):
                raise HTTPException(404, "not found")
            if col["user_id"] != user["id"] and not services.book_visible(con, col["user_id"], bid):
                raise HTTPException(403, "only books accessible to the collection owner can be added")
    for bid in ids:
        await _call(_lazy("collection_add_book"), collection_id, BookIdReq(book_id=bid), user=user)
    return {"ok": True, "added": len(ids)}


@mcp.tool()
async def search_store(query: str, source: str = "", ext: str = "", lang: str = "") -> list[dict]:
    """Search a configured download store (e.g. Z-Library or LibGen) for books to queue.
    source: a registered source id ('zlibrary', 'libgen'), 'all', or '' for whichever is default.
    ext: optional format filter (pdf, epub, mobi, azw, azw3, prc, fb2, cbz).
    lang: optional language filter (e.g. 'en' or 'English')."""
    from .sources import registry
    if source not in ("", "all"):
        adapter = registry.get(source)
        if adapter is None:
            valid = ", ".join(repr(s) for s in (*registry.ids(), "all", ""))
            raise ValueError(f"source must be one of {valid}")
    else:
        adapter = None
    eff_ext = _lazy("_check_queue_ext")(ext)
    if source == "all":
        res = await registry.search_all(query, count=8, page=1, ext=eff_ext, lang=lang)
        return res["results"]
    if adapter is None:
        src_id = registry.default_id()
        adapter = registry.get(src_id)
        if adapter is None:
            raise ValueError(f"unknown source {src_id!r}")
    return await adapter.search(query, count=8, ext=eff_ext, lang=lang)


@mcp.tool()
async def queue_book(source: str, id: str, name: str = "", authors: str = "",
                     cover: str = "", extension: str = "", size: str = "",
                     isbn: str = "", year: str = "", language: str = "",
                     publisher: str = "", description: str = "",
                     ctx: Context = None) -> dict:
    """Queue a store result for download (fields come from search_store rows)."""
    from .sources import registry
    adapter = registry.get(source)
    if adapter is None:
        valid = ", ".join(repr(s) for s in registry.ids())
        raise ValueError(f"source must be one of {valid}")
    from .main import ZlibQueueReq
    req = ZlibQueueReq(id=id, name=name, authors=authors, cover=cover,
                       extension=extension, size=size, isbn=isbn, year=year,
                       language=language, publisher=publisher, description=description)
    return await _call(_lazy("_enqueue_for_source"), adapter.id, req, user=_tool_user(ctx))


@mcp.tool()
async def list_queue(ctx: Context = None) -> list[dict]:
    """The user's download jobs with statuses."""
    return (await _call(_lazy("zlib_queue"), user=_tool_user(ctx)))["jobs"]


@mcp.tool()
async def remetadata(book_id: int, query: str = "", force: bool = False,
                     ctx: Context = None) -> dict:
    """Re-run metadata extraction/enrichment for a shelf book (fix junk titles).
    query: optional 'Author - Title' hint. force: override locked fields."""
    from .main import RemetaReq
    return await _call(
        _lazy("remetadata_book"),
        book_id,
        RemetaReq(query=query, force=force),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def refetch_cover(book_id: int, force: bool = False,
                        ctx: Context = None) -> dict:
    """Re-fetch a book's thumbnail (embedded art / PDF page-1 / enrichment)."""
    return await _call(_lazy("refetch_cover"), book_id, force=force, user=_tool_user(ctx))


@mcp.tool()
async def update_book(book_id: int, title: str = "", authors: str = "",
                      categories: str = "", year: int | None = None,
                      description: str = "", language: str = "",
                      isbn: str = "", series: str = "",
                      series_index: float | None = None,
                      ctx: Context = None) -> dict:
    """Explicitly set metadata fields on a shelf book. Empty strings are ignored."""
    from .main import BookPatch
    kwargs = _build_book_patch_kwargs(
        title=title,
        authors=authors,
        categories=categories,
        year=year,
        description=description,
        language=language,
        isbn=isbn,
        series=series,
        series_index=series_index,
    )
    if not kwargs:
        raise ValueError("nothing to update")
    return await _call(_lazy("update_book"), book_id, BookPatch(**kwargs), user=_tool_user(ctx))


@mcp.tool()
async def upload_book(
    filename: str,
    content_base64: str = "",
    source_url: str = "",
    title: str = "",
    authors: str = "",
    categories: str = "",
    year: int | None = None,
    description: str = "",
    language: str = "",
    isbn: str = "",
    series: str = "",
    series_index: float | None = None,
    collection_id: int | None = None,
    replace_book_id: int | None = None,
    ctx: Context = None,
) -> dict:
    """Upload a book file directly (base64 or public URL), optionally filing into a
    collection or replacing an existing owned shelf book (migrating collections/journal)."""
    from .main import BookIdReq, BookPatch

    user = _tool_user(ctx)
    clean_name = Path((filename or "").replace("\\", "/")).name.strip()
    ext = Path(clean_name).suffix.lower().lstrip(".")
    if not clean_name or ext not in metadata.EXTS:
        raise ValueError(f"unsupported format, allowed: {', '.join(sorted(metadata.EXTS))}")

    has_b64 = bool(content_base64.strip())
    has_url = bool(source_url.strip())
    if has_b64 == has_url:
        raise ValueError("provide exactly one of content_base64 or source_url")

    patch_kwargs = _build_book_patch_kwargs(
        title=title,
        authors=authors,
        categories=categories,
        year=year,
        description=description,
        language=language,
        isbn=isbn,
        series=series,
        series_index=series_index,
    )
    if patch_kwargs:
        BookPatch(**patch_kwargs)
        services.normalize_book_fields(patch_kwargs)

    # Pre-validate target collection and replacement book before ingesting bytes
    col_row = None
    with db.conn() as con:
        if collection_id is not None:
            col_row = _lazy("_editable_collection")(con, collection_id, user["id"])
        if replace_book_id is not None:
            own_row = con.execute(
                "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                (user["id"], replace_book_id),
            ).fetchone()
            if not own_row:
                raise ValueError("replace_book_id not found on your shelf")

    max_bytes = _mcp_max_upload_bytes()
    if has_b64:
        raw = _decode_base64_payload(content_base64, max_bytes, label="book")
    else:
        raw = await _fetch_url_payload(source_url, max_bytes, label="book")

    # Pre-check dedup collisions so post-ingest steps cannot fail partway
    sha_hex = hashlib.sha256(raw).hexdigest()
    with db.conn() as con:
        existing = con.execute("SELECT id, added_by FROM books WHERE sha256=?", (sha_hex,)).fetchone()
        if existing:
            if patch_kwargs and existing["added_by"] != user["id"] and user["role"] != "admin":
                raise PermissionError("only the uploader (or an admin) can modify existing book metadata")
            if col_row and col_row["user_id"] != user["id"] and not services.book_visible(con, col_row["user_id"], existing["id"]):
                raise PermissionError("only books accessible to the collection owner can be added")
        elif col_row and col_row["user_id"] != user["id"]:
            raise PermissionError("cannot upload directly into another user's shared collection")

    tmp_dir = _lazy("TMP_DIR")
    tmp_dir.mkdir(exist_ok=True)
    fd, name = tempfile.mkstemp(dir=tmp_dir, suffix=f".{ext}")
    os.close(fd)
    tmp = Path(name)
    try:
        await asyncio.to_thread(tmp.write_bytes, raw)
        del raw
        if not metadata.validate_file_magic(tmp, ext):
            raise ValueError(f"file contents do not match .{ext} format")
        book, dup = await _lazy("_ingest")(tmp, clean_name, "mcp", user["id"])
    finally:
        tmp.unlink(missing_ok=True)

    if patch_kwargs:
        book = await _call(_lazy("update_book"), book["id"], BookPatch(**patch_kwargs), user=user)

    if collection_id is not None:
        await _call(_lazy("collection_add_book"), collection_id, BookIdReq(book_id=book["id"]), user=user)

    replaced_id: int | None = None
    if replace_book_id is not None and book["id"] != replace_book_id:
        with db.conn() as con:
            unlink_targets = services.migrate_and_trash_replaced_book(
                con, user["id"], replace_book_id, book["id"]
            )
        for p in unlink_targets:
            p.unlink(missing_ok=True)
        replaced_id = replace_book_id

    similar: list[dict] = []
    if not dup:
        norm_t = services.norm_title(book["title"])
        with db.conn() as con:
            similar = [dict(r) for r in con.execute(
                f"""SELECT id, title, ext FROM books
                   WHERE id != ? AND norm_title=? AND norm_title != ''
                     AND id IN ({services.visible_book_ids_sql('?')})""",
                (book["id"], norm_t, user["id"], user["id"], user["id"]),
            ).fetchall()]

    return {"book": book, "duplicate": dup, "similar": similar, "replaced_book_id": replaced_id}


@mcp.tool()
async def download_book(book_id: int, embed_meta: bool = False, ctx: Context = None) -> dict:
    """Download a visible book's bytes as base64 (capped by BOOKPLATE_MCP_MAX_UPLOAD_MB).
    embed_meta: when True for EPUBs, embeds updated Bookplate metadata and cover into the file."""
    from fastapi import HTTPException
    user = _tool_user(ctx)
    with db.conn() as con:
        if not services.book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        b = dict(row)
    path = book_path(b["sha256"], b["ext"], mkdir=False)
    if not path.exists():
        raise HTTPException(404, "not found")
    max_bytes = _mcp_max_upload_bytes()
    if path.stat().st_size > max_bytes:
        raise ValueError(f"book exceeds maximum MCP transfer size ({_fmt_limit(max_bytes)})")

    data: bytes | None = None
    if embed_meta and b["ext"] == "epub":
        cover_file = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None
        try:
            data = await asyncio.to_thread(epub_tools.embed_metadata_in_epub, path, b, cover_file)
        except (zipfile.BadZipFile, ET.ParseError, zlib.error, EOFError, ValueError, KeyError):
            data = None
    if data is None:
        data = await asyncio.to_thread(path.read_bytes)
    if len(data) > max_bytes:
        raise ValueError(f"book exceeds maximum MCP transfer size ({_fmt_limit(max_bytes)})")

    raw_title = re.sub(r"[^A-Za-z0-9 _-]+", "_", (b["title"] or "book")).strip(" _")
    dl_name = f"{(raw_title or 'book')[:120]}.{b['ext']}"
    return {
        "book_id": b["id"],
        "filename": dl_name,
        "ext": b["ext"],
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_base64": base64.b64encode(data).decode("ascii"),
    }


@mcp.tool()
async def upload_cover(book_id: int, content_base64: str = "",
                       cover_url: str = "", ctx: Context = None) -> dict:
    """Upload a custom cover image (JPEG, PNG, WebP, GIF <= 5 MB) via base64 or URL."""
    user = _tool_user(ctx)
    has_b64 = bool(content_base64.strip())
    has_url = bool(cover_url.strip())
    if has_b64 == has_url:
        raise ValueError("provide exactly one of content_base64 or cover_url")

    with db.conn() as con:
        b = dict(services.editable_book(con, book_id, user))

    if has_b64:
        raw = _decode_base64_payload(content_base64, webfetch.MAX_COVER_BYTES, label="cover")
    else:
        raw = await _fetch_url_payload(cover_url, webfetch.MAX_COVER_BYTES, label="cover")

    ext = metadata._image_kind(raw)
    if not ext:
        raise ValueError("unsupported image format (use JPEG, PNG, WebP, or GIF)")
    cover_meta = {"cover": raw, "cover_ext": ext}
    written = await asyncio.to_thread(
        services.write_cover, b["sha256"], cover_meta, b["cover_ext"], b.get("cover_mtime")
    )
    if not written:
        raise RuntimeError("failed to store cover")
    with db.conn() as con:
        con.execute(
            "UPDATE books SET cover_ext=?, cover_color=?, cover_mtime=? WHERE id=?",
            (written, cover_meta.get("cover_color"), cover_meta.get("cover_mtime"), book_id),
        )
    return {"ok": True, "cover_ext": written, "cover_v": cover_meta.get("cover_mtime")}


@mcp.tool()
async def delete_book(book_id: int, trash: bool = True, ctx: Context = None) -> dict:
    """Remove a book from your shelf (soft-deletes to Trash by default; trash=False purges, including trashed books)."""
    from fastapi import HTTPException
    user = _tool_user(ctx)
    if trash:
        return await _call(_lazy("remove_book"), book_id=book_id, user=user, trash=1)
    try:
        return await _call(_lazy("remove_book"), book_id=book_id, user=user, trash=0)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return await _call(_lazy_mod("app.routers.ops", "purge_from_trash"), book_id=book_id, user=user)


@mcp.tool()
async def list_trash(ctx: Context = None) -> list[dict]:
    """List books currently in your Trash."""
    return await _call(_lazy_mod("app.routers.ops", "list_trash"), user=_tool_user(ctx))


@mcp.tool()
async def restore_book(book_id: int, ctx: Context = None) -> dict:
    """Restore a soft-deleted book from your Trash back to your shelf."""
    return await _call(_lazy_mod("app.routers.ops", "restore_from_trash"), book_id=book_id, user=_tool_user(ctx))


@mcp.tool()
async def get_collection(collection_id: int, ctx: Context = None) -> dict:
    """Get a collection's details and visible books."""
    return await _call(_lazy("get_collection"), collection_id=collection_id, user=_tool_user(ctx))


@mcp.tool()
async def remove_from_collection(collection_id: int, book_ids: list[int],
                                 ctx: Context = None) -> dict:
    """Remove book ids from an editable collection."""
    from fastapi import HTTPException
    user = _tool_user(ctx)
    ids = list(dict.fromkeys(book_ids))
    with db.conn() as con:
        _lazy("_editable_collection")(con, collection_id, user["id"])
        for bid in ids:
            if not con.execute(
                "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                (collection_id, bid),
            ).fetchone():
                raise HTTPException(404, "not found")
    for bid in ids:
        await _call(_lazy("collection_remove_book"), collection_id, bid, user=user)
    return {"ok": True, "removed": len(ids)}


@mcp.tool()
async def rename_collection(collection_id: int, name: str, ctx: Context = None) -> dict:
    """Rename one of your collections."""
    from .main import CollectionReq
    return await _call(_lazy("rename_collection"), collection_id, CollectionReq(name=name), user=_tool_user(ctx))


@mcp.tool()
async def delete_collection(collection_id: int, ctx: Context = None) -> dict:
    """Delete one of your collections (does not delete owned books)."""
    return await _call(_lazy("delete_collection"), collection_id, user=_tool_user(ctx))


@mcp.tool()
async def remove_queue_job(job_id: int, ctx: Context = None) -> dict:
    """Cancel or remove a queued/failed/done download job from your queue."""
    return await _call(_lazy("zlib_queue_remove"), job_id, user=_tool_user(ctx))


@mcp.tool()
async def retry_queue_job(job_id: int, ctx: Context = None) -> dict:
    """Retry a failed download job."""
    return await _call(_lazy("zlib_queue_retry"), job_id, user=_tool_user(ctx))


@mcp.tool()
async def search_metadata_candidates(book_id: int, query: str = "", isbn: str = "",
                                     ctx: Context = None) -> dict:
    """Search Hardcover / Google Books / OpenLibrary metadata candidates for a visible book."""
    return await _call(
        _lazy_mod("app.routers.metadata_tools", "get_metadata_candidates"),
        book_id=book_id,
        q=query,
        isbn=isbn,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def apply_metadata(book_id: int, fields: dict | None = None,
                         cover_url: str = "", lock_applied: bool = False,
                         ctx: Context = None) -> dict:
    """Selectively apply metadata fields and/or a cover URL to a shelf book, optionally locking applied fields."""
    from .routers.metadata_tools import ApplyMetadataReq
    clean_fields = dict(fields or {})
    if "series_index" in clean_fields and clean_fields["series_index"] not in (None, ""):
        try:
            si = float(clean_fields["series_index"])
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid series_index") from exc
        if not math.isfinite(si):
            raise ValueError("invalid series_index")
    req = ApplyMetadataReq(
        fields=clean_fields,
        cover_url=cover_url or None,
        lock_applied=lock_applied,
    )
    return await _call(
        _lazy_mod("app.routers.metadata_tools", "apply_metadata"),
        book_id=book_id,
        req=req,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def set_book_locks(book_id: int, locked_fields: list[str],
                         ctx: Context = None) -> dict:
    """Set which metadata fields (plus 'cover') are locked against remetadata/refetch_cover."""
    from .routers.metadata_tools import LocksReq
    return await _call(
        _lazy_mod("app.routers.metadata_tools", "update_book_locks"),
        book_id=book_id,
        req=LocksReq(locked_fields=locked_fields),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_series(ctx: Context = None) -> list[dict]:
    """List visible books grouped by series."""
    return await _call(_lazy("list_series"), user=_tool_user(ctx))


@mcp.tool()
async def list_authors(ctx: Context = None) -> list[dict]:
    """List all authors across your visible library with book/series/read counts."""
    return await _call(_lazy_mod("app.routers.smart_shelves", "list_authors"), user=_tool_user(ctx))


@mcp.tool()
async def get_author(author_name: str, ctx: Context = None) -> dict:
    """Get an author's library hub (books, series, stats)."""
    return await _call(
        _lazy_mod("app.routers.smart_shelves", "get_author_hub"),
        author_name=author_name,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def group_books(book_id: int, other_book_id: int, ctx: Context = None) -> dict:
    """Group two editable books as different format editions of the same work."""
    from .routers.journal import GroupBooksReq
    return await _call(
        _lazy_mod("app.routers.journal", "group_books"),
        book_id=book_id,
        req=GroupBooksReq(other_book_id=other_book_id),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def ungroup_book(book_id: int, ctx: Context = None) -> dict:
    """Detach an editable book from its multi-format work group."""
    return await _call(
        _lazy_mod("app.routers.journal", "ungroup_book"),
        book_id=book_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def update_book_journal(
    book_id: int,
    status: str | None = None,
    rating: float | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    review: str | None = None,
    tags: str | None = None,
    reread_count: int | None = None,
    ctx: Context = None,
) -> dict:
    """Update per-user reading status ('want'|'reading'|'read'|'dnf'), rating (0..5 in 0.5 steps; 0 clears),
    dates (YYYY-MM-DD; '' clears), review, tags ('' clears), or reread_count. Omitted parameters stay untouched."""
    from .main import BookMetaReq
    kwargs = {
        k: v
        for k, v in (
            ("status", status),
            ("rating", rating),
            ("started_at", started_at),
            ("finished_at", finished_at),
            ("review", review),
            ("tags", tags),
            ("reread_count", reread_count),
        )
        if v is not None
    }
    if not kwargs:
        raise ValueError("nothing to update")
    return await _call(
        _lazy("put_book_meta"),
        book_id,
        BookMetaReq(**kwargs),
        user=_tool_user(ctx),
        background_tasks=None,
    )


@mcp.tool()
async def list_tags(ctx: Context = None) -> list[dict]:
    """List your personal tags with book counts across visible books."""
    return await _call(_lazy_mod("app.routers.journal", "list_tags"), user=_tool_user(ctx))


@mcp.tool()
async def get_reading_stats(ctx: Context = None) -> dict:
    """Get your reading statistics (minutes, streak, yearly finished count, top books)."""
    return await _call(_lazy("get_stats"), user=_tool_user(ctx))


@mcp.tool()
async def list_annotations(book_id: int, include_shared: bool = False,
                           ctx: Context = None) -> list[dict]:
    """List highlights, underlines, and bookmarks on a visible book."""
    return await _call(
        _lazy("list_annotations"),
        book_id=book_id,
        user=_tool_user(ctx),
        include_shared=1 if include_shared else 0,
    )


@mcp.tool()
async def create_annotation(book_id: int, cfi: str, text: str = "", note: str = "",
                            color: str = "yellow", kind: str = "highlight",
                            shared: bool = False, ctx: Context = None) -> dict:
    """Create a highlight, underline, or bookmark annotation on a visible book."""
    from .main import AnnotationReq
    req = AnnotationReq(
        cfi=cfi,
        text=text,
        note=note,
        color=color,
        kind=kind,
        shared=shared,
    )
    return await _call(_lazy("create_annotation"), book_id, req, user=_tool_user(ctx))


@mcp.tool()
async def delete_annotation(annotation_id: int, ctx: Context = None) -> dict:
    """Delete one of your own annotations."""
    return await _call(_lazy("delete_annotation"), aid=annotation_id, user=_tool_user(ctx))


@mcp.tool()
async def export_annotations(book_id: int | None = None, format: str = "markdown",
                             ctx: Context = None) -> dict:
    """Export your annotations as Markdown, Obsidian callouts, or Readwise-compatible JSON ('markdown'|'obsidian'|'json')."""
    if format not in ("markdown", "obsidian", "json"):
        raise ValueError("format must be 'markdown', 'obsidian', or 'json'")
    user = _tool_user(ctx)
    if format == "json":
        items = await _call(
            _lazy_mod("app.routers.reader_tools", "export_annotations_json"),
            book_id=book_id,
            user=user,
        )
        return {"format": "json", "book_id": book_id, "items": items}
    resp = await _call(
        _lazy("export_annotations"),
        book_id=book_id,
        format=format,
        user=user,
    )
    return {"format": format, "book_id": book_id, "content": resp.body.decode("utf-8")}


@mcp.tool()
async def update_annotation(annotation_id: int, note: str | None = None,
                            color: str | None = None, kind: str | None = None,
                            shared: bool | None = None, ctx: Context = None) -> dict:
    """Update an existing annotation's note, color, kind, or Book Club sharing flag."""
    from .main import AnnotationPatch
    kwargs = {
        k: v
        for k, v in (("note", note), ("color", color), ("kind", kind), ("shared", shared))
        if v is not None
    }
    if not kwargs:
        raise ValueError("nothing to update")
    return await _call(
        _lazy("update_annotation"),
        aid=annotation_id,
        req=AnnotationPatch(**kwargs),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_wishlist(ctx: Context = None) -> list[dict]:
    """List items on your reading wishlist."""
    return await _call(_lazy_mod("app.routers.journal", "list_wishlist"), user=_tool_user(ctx))


@mcp.tool()
async def add_to_wishlist(title: str, authors: str = "", isbn: str = "",
                          series: str = "", series_index: float | None = None,
                          cover_url: str = "", notes: str = "",
                          ctx: Context = None) -> dict:
    """Add a book entry to your reading wishlist."""
    from .routers.journal import WishlistReq
    if series_index is not None and not math.isfinite(series_index):
        raise ValueError("invalid series_index")
    req = WishlistReq(
        title=title,
        authors=authors,
        isbn=isbn,
        series=series,
        series_index=series_index,
        cover_url=cover_url,
        notes=notes,
    )
    return await _call(
        _lazy_mod("app.routers.journal", "create_wishlist_item"),
        req=req,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def remove_from_wishlist(item_id: int, ctx: Context = None) -> dict:
    """Remove an item from your reading wishlist."""
    return await _call(
        _lazy_mod("app.routers.journal", "delete_wishlist_item"),
        item_id=item_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_smart_shelves(ctx: Context = None) -> list[dict]:
    """List your dynamic rule-based smart shelves with matching counts."""
    return await _call(_lazy_mod("app.routers.smart_shelves", "list_smart_shelves"), user=_tool_user(ctx))


@mcp.tool()
async def get_smart_shelf_books(shelf_id: int, ctx: Context = None) -> dict:
    """Evaluate and return all visible books matching one of your smart shelves."""
    return await _call(
        _lazy_mod("app.routers.smart_shelves", "get_smart_shelf_books"),
        shelf_id=shelf_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_kindle_devices(ctx: Context = None) -> list[dict]:
    """List your configured Send-to-Kindle devices."""
    return await _call(_lazy("kindle_devices"), user=_tool_user(ctx))


@mcp.tool()
async def send_to_kindle(book_id: int, device_id: int, ctx: Context = None) -> dict:
    """Email a visible book to one of your configured Kindle devices."""
    from .main import KindleSendReq
    user = _tool_user(ctx)
    return await asyncio.to_thread(
        _lazy("send_to_kindle"),
        book_id,
        KindleSendReq(device_id=device_id),
        user=user,
    )


@mcp.tool()
async def list_public_links(target_type: str = "", target_id: int | None = None,
                            ctx: Context = None) -> list[dict]:
    """List your public share links, optionally filtered by target_type ('book'|'collection') and target_id."""
    return await _call(
        _lazy_mod("app.routers.sharing", "list_public_links"),
        target_type=target_type or None,
        target_id=target_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def create_public_link(target_type: str, target_id: int, label: str = "",
                             password: str = "", max_downloads: int | None = None,
                             expires_hours: int | None = None,
                             ctx: Context = None) -> dict:
    """Create a public share link for an owned book or collection (raw token is returned once)."""
    from .routers.sharing import PublicLinkReq
    req = PublicLinkReq(
        target_type=target_type,
        target_id=target_id,
        label=label,
        password=password,
        max_downloads=max_downloads,
        expires_hours=expires_hours,
    )
    user = _tool_user(ctx)
    return await asyncio.to_thread(
        _lazy_mod("app.routers.sharing", "create_public_link"),
        req=req,
        user=user,
    )


@mcp.tool()
async def revoke_public_link(link_id: int, ctx: Context = None) -> dict:
    """Revoke one of your public share links."""
    return await _call(
        _lazy_mod("app.routers.sharing", "revoke_public_link"),
        link_id=link_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def update_reading_progress(book_id: int, pct: int, cfi: str = "",
                                  ctx: Context = None) -> dict:
    """Update reading progress (pct 0..100 and optional CFI) for a visible book."""
    from .main import ProgressReq
    return await _call(
        _lazy("put_progress"),
        book_id=book_id,
        req=ProgressReq(cfi=cfi, pct=pct),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def get_reading_goals(ctx: Context = None) -> dict:
    """Get your yearly book target, daily minutes target, and current progress."""
    return await _call(_lazy_mod("app.routers.goals", "get_goals"), user=_tool_user(ctx))


@mcp.tool()
async def set_reading_goals(yearly_books: int, daily_minutes: int,
                            ctx: Context = None) -> dict:
    """Set your yearly book goal (0..1000) and daily reading minutes goal (0..1440)."""
    from .routers.goals import GoalsReq
    return await _call(
        _lazy_mod("app.routers.goals", "put_goals"),
        req=GoalsReq(yearly_books=yearly_books, daily_minutes=daily_minutes),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_read_logs(book_id: int, ctx: Context = None) -> list[dict]:
    """List your reading/re-read log entries for a visible book."""
    return await _call(
        _lazy_mod("app.routers.journal", "list_read_logs"),
        book_id=book_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def add_read_log(book_id: int, started_at: str | None = None,
                       finished_at: str | None = None, rating: float | None = None,
                       notes: str = "", ctx: Context = None) -> dict:
    """Add a reading/re-read log entry for a visible book."""
    from .routers.journal import ReadLogReq
    req = ReadLogReq(
        started_at=started_at,
        finished_at=finished_at,
        rating=rating,
        notes=notes,
    )
    return await _call(
        _lazy_mod("app.routers.journal", "create_read_log"),
        book_id=book_id,
        req=req,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def delete_read_log(book_id: int, log_id: int, ctx: Context = None) -> dict:
    """Delete one of your reading log entries for a book."""
    return await _call(
        _lazy_mod("app.routers.journal", "delete_read_log"),
        book_id=book_id,
        log_id=log_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def preview_smart_shelf(match: str = "all", rules: list[dict] | None = None,
                              sort_by: str = "recent", ctx: Context = None) -> dict:
    """Preview matching books for a smart shelf rule set without saving it."""
    from .routers.smart_shelves import SmartShelfPreviewReq
    req = SmartShelfPreviewReq(match=match, rules=rules or [], sort_by=sort_by)
    return await _call(
        _lazy_mod("app.routers.smart_shelves", "preview_smart_shelf"),
        req=req,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def create_smart_shelf(name: str, rules: dict, sort_by: str = "recent",
                             ctx: Context = None) -> dict:
    """Create a dynamic rule-based smart shelf."""
    from .routers.smart_shelves import SmartShelfCreateReq
    req = SmartShelfCreateReq(name=name, rules=rules, sort_by=sort_by)
    return await _call(
        _lazy_mod("app.routers.smart_shelves", "create_smart_shelf"),
        req=req,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def update_smart_shelf(shelf_id: int, name: str | None = None,
                             rules: dict | None = None, sort_by: str | None = None,
                             ctx: Context = None) -> dict:
    """Update a smart shelf's name, rules, or sort order."""
    from .routers.smart_shelves import SmartShelfPatchReq
    if name is None and rules is None and sort_by is None:
        raise ValueError("nothing to update")
    req = SmartShelfPatchReq(name=name, rules=rules, sort_by=sort_by)
    return await _call(
        _lazy_mod("app.routers.smart_shelves", "update_smart_shelf"),
        shelf_id=shelf_id,
        req=req,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def delete_smart_shelf(shelf_id: int, ctx: Context = None) -> dict:
    """Delete one of your smart shelves."""
    return await _call(
        _lazy_mod("app.routers.smart_shelves", "delete_smart_shelf"),
        shelf_id=shelf_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def share_book(book_id: int, username: str, ctx: Context = None) -> dict:
    """Share an owned book with another Bookplate user by username."""
    from .main import ShareReq
    return await _call(
        _lazy("share_book"),
        book_id=book_id,
        req=ShareReq(username=username),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_book_shares(book_id: int, ctx: Context = None) -> list[dict]:
    """List users an owned book is currently shared with."""
    return await _call(_lazy("list_book_shares"), book_id=book_id, user=_tool_user(ctx))


@mcp.tool()
async def revoke_book_share(book_id: int, target_user_id: int,
                            ctx: Context = None) -> dict:
    """Revoke direct book sharing with a target user."""
    return await _call(
        _lazy("revoke_book_share"),
        book_id=book_id,
        target_user_id=target_user_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_collection_shares(collection_id: int, ctx: Context = None) -> list[dict]:
    """List household users a collection you own is shared with."""
    return await _call(
        _lazy_mod("app.routers.sharing", "list_collection_shares"),
        collection_id=collection_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def share_collection(collection_id: int, username: str, can_edit: bool = False,
                           ctx: Context = None) -> dict:
    """Share an owned collection with another user (read-only or collaborative)."""
    from .routers.sharing import CollectionShareReq
    return await _call(
        _lazy_mod("app.routers.sharing", "share_collection"),
        collection_id=collection_id,
        req=CollectionShareReq(username=username, can_edit=can_edit),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def revoke_collection_share(collection_id: int, target_user_id: int,
                                  ctx: Context = None) -> dict:
    """Revoke a collection share with a target user."""
    return await _call(
        _lazy_mod("app.routers.sharing", "revoke_collection_share"),
        collection_id=collection_id,
        target_user_id=target_user_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def empty_trash(ctx: Context = None) -> dict:
    """Permanently purge all books currently in your Trash."""
    return await _call(_lazy_mod("app.routers.ops", "empty_trash"), user=_tool_user(ctx))


@mcp.tool()
async def add_kindle_device(email: str, label: str = "", ctx: Context = None) -> list[dict]:
    """Add a Send-to-Kindle email address (@kindle.com) to your devices."""
    from .main import DeviceReq
    return await _call(
        _lazy("kindle_device_add"),
        req=DeviceReq(label=label, email=email),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def delete_kindle_device(device_id: int, ctx: Context = None) -> dict:
    """Delete one of your configured Send-to-Kindle devices."""
    return await _call(
        _lazy("kindle_device_delete"),
        device_id=device_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def search_notebook(
    query: str = "",
    book_id: int | None = None,
    tag: str = "",
    source: str = "all",
    limit: int = 30,
    ctx: Context = None,
) -> dict:
    """Search your Notebook highlights, notes, bookmarks, and external clippings."""
    return await _call(
        _lazy_mod("app.routers.notebook", "list_notebook_highlights"),
        q=query,
        book_id=book_id,
        tag=tag,
        source=source,
        limit=limit,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_notebook_tags(ctx: Context = None) -> list[dict]:
    """List tag counts across your Notebook highlights and vocabulary deck."""
    return await _call(
        _lazy_mod("app.routers.notebook", "list_notebook_tags"),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def link_external_highlights(
    source_title: str,
    book_id: int,
    source_authors: str = "",
    ctx: Context = None,
) -> dict:
    """Link unlinked external Kindle/Kobo highlights and vocab to a shelf book."""
    from .routers.notebook import LinkExternalReq
    return await _call(
        _lazy_mod("app.routers.notebook", "link_external_highlights"),
        req=LinkExternalReq(book_id=book_id, source_title=source_title, source_authors=source_authors),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def list_vocab(
    query: str = "",
    tag: str = "",
    state: str = "",
    limit: int = 50,
    ctx: Context = None,
) -> dict:
    """List or search saved vocabulary flashcards."""
    return await _call(
        _lazy_mod("app.routers.notebook", "list_vocab"),
        q=query,
        tag=tag,
        state=state,
        limit=limit,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def save_vocab(
    word: str,
    definition: str = "",
    translation: str = "",
    target_lang: str = "",
    context_sentence: str = "",
    notes: str = "",
    tags: str = "",
    book_id: int | None = None,
    cfi: str = "",
    ctx: Context = None,
) -> dict:
    """Save a word or phrase to your Vocabulary deck (merges cleanly if it already exists)."""
    from .routers.notebook import VocabCreateReq
    return await _call(
        _lazy_mod("app.routers.notebook", "save_vocab"),
        req=VocabCreateReq(
            word=word,
            definition=definition,
            translation=translation,
            target_lang=target_lang,
            context_sentence=context_sentence,
            notes=notes,
            tags=tags,
            book_id=book_id,
            cfi=cfi,
        ),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def delete_vocab(vocab_id: int, ctx: Context = None) -> dict:
    """Delete a vocabulary card by id."""
    return await _call(
        _lazy_mod("app.routers.notebook", "delete_vocab"),
        vocab_id=vocab_id,
        user=_tool_user(ctx),
    )


@mcp.tool()
async def get_daily_review(ctx: Context = None) -> dict:
    """Get today's due Daily Review highlights and SM-2 vocabulary flashcards."""
    return await _call(
        _lazy_mod("app.routers.notebook", "get_daily_review"),
        user=_tool_user(ctx),
    )


@mcp.tool()
async def submit_review(
    item_type: str,
    item_id: int,
    action: str,
    ctx: Context = None,
) -> dict:
    """Submit a Daily Review action for a highlight (keep/favorite/snooze/archive) or vocab card (again/hard/good/easy)."""
    from .routers.notebook import ReviewSubmitReq
    return await _call(
        _lazy_mod("app.routers.notebook", "submit_review"),
        req=ReviewSubmitReq(item_type=item_type, item_id=item_id, action=action),
        user=_tool_user(ctx),
    )


mcp_app = TokenMiddleware(mcp.streamable_http_app())
