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
import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from . import (
    ai,
    auth,
    collections,
    db,
    download_queue,
    errors,
    hardcover,
    ingestion,
    kindle,
    kobo as kobo_domain,
    library,
    notebook,
    oidc,
    reading_activity,
    services,
    sharing,
    webfetch,
)

# Injectable SMTP sender hook for MCP tests (passed to kindle.send_book_to_device).
_KINDLE_SENDER_VAR: ContextVar = ContextVar("bookplate_mcp_kindle_sender", default=None)


@contextmanager
def kindle_sender_override(sender):
    """Temporarily override the SMTP sender used by send_to_kindle (for tests)."""
    token = _KINDLE_SENDER_VAR.set(sender)
    try:
        yield
    finally:
        _KINDLE_SENDER_VAR.reset(token)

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
        hdr = Headers(scope=scope).get("Authorization", "")
        if not hdr.startswith("Bearer "):
            return None
        return auth.resolve_api_token(hdr[7:], active_only=True)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            user = self._user(scope)
            if not user:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _tool_user(ctx: Context) -> dict:
    """Resolve the token user from the request the tool call arrived on."""
    req = ctx.request_context.request
    hdr = req.headers.get("Authorization", "")
    if hdr.startswith("Bearer "):
        row = auth.resolve_api_token(hdr[7:], active_only=True)
        if row:
            return dict(row)
    raise PermissionError("no authenticated user for this MCP request")


def _mcp_max_upload_bytes() -> int:
    raw = (os.getenv("BOOKPLATE_MCP_MAX_UPLOAD_MB") or "50").strip()
    try:
        mb = int(raw)
    except ValueError as exc:
        raise ValueError("BOOKPLATE_MCP_MAX_UPLOAD_MB must be a positive integer") from exc
    if mb <= 0:
        raise ValueError("BOOKPLATE_MCP_MAX_UPLOAD_MB must be a positive integer")
    return min(mb * 1024 * 1024, ingestion.max_upload_bytes())


def _decode_base64_payload(b64_text: str, max_bytes: int, label: str = "file") -> bytes:
    max_b64_chars = ((max_bytes + 2) // 3) * 4
    if len(b64_text) > max_b64_chars * 2 + 1024:
        raise ValueError(f"{label} exceeds maximum size ({library.format_byte_limit(max_bytes)})")
    cleaned = "".join(b64_text.split())
    if not cleaned:
        raise ValueError(f"{label} content is empty")
    if len(cleaned) > max_b64_chars:
        raise ValueError(f"{label} exceeds maximum size ({library.format_byte_limit(max_bytes)})")
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"invalid base64 {label} content") from exc
    if not raw:
        raise ValueError(f"{label} content is empty")
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds maximum size ({library.format_byte_limit(max_bytes)})")
    return raw


async def _fetch_url_payload(url: str, max_bytes: int, label: str = "file") -> bytes:
    raw = await webfetch.fetch_bytes(url.strip(), max_bytes=max_bytes)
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
async def search_library(
    query: str = "",
    limit: int = 200,
    offset: int = 0,
    status: str = "",
    format: str = "",
    sort: str = "recent",
    group_editions: bool = False,
    ctx: Context = None,
) -> list[dict]:
    """Search the user's visible books (title/authors/categories/ISBN/tags/review full-text).
    Optional filters: status ('want'|'reading'|'read'|'dnf'|'none'), format (e.g. 'epub'),
    sort ('recent'|'title'|'author'|'rating'|'year'|'progress'), group_editions.
    Empty query lists the most recent books (limit clamped to 1..200)."""
    eff_limit = max(1, min(limit, 200))
    eff_offset = max(0, offset)
    user = _tool_user(ctx)
    rows, _ = library.list_books(
        user["id"],
        q=query,
        limit=eff_limit,
        offset=eff_offset,
        status=status,
        ext=format,
        sort=sort,
        group_editions=group_editions,
    )
    return rows


@mcp.tool()
async def get_me(ctx: Context = None) -> dict:
    """Your account profile, Kindle devices, OIDC status, and configured book/AI sources."""
    from .sources import libgen_source, registry, zlib_source
    user = _tool_user(ctx)
    devices = kindle.list_devices(user["id"])
    with db.conn() as con:
        oidc_linked = bool(
            con.execute(
                "SELECT 1 FROM oidc_identities WHERE user_id=? LIMIT 1",
                (user["id"],),
            ).fetchone()
        )
    smtp_ok = kindle.smtp_ready()
    enabled = zlib_source.enabled_accounts()
    return {
        "id": user["id"],
        "username": user["username"],
        "email": user.get("email") or "",
        "timezone": user.get("timezone") or "UTC",
        "role": user["role"],
        "status": user["status"],
        "has_password": auth.has_password(user),
        "oidc_linked": oidc_linked,
        "oidc_enabled": oidc.configured(),
        "oidc_name": oidc.display_name(),
        "smtp_ready": smtp_ok,
        "kindle_from": kindle.sender_address(),
        "kindle": bool(smtp_ok and devices),
        "devices": devices,
        "sources": {
            "zlib": zlib_source.enabled,
            "libgen": libgen_source.enabled,
            "zlib_domain": str(enabled[0]["domain"] or "") if enabled else "",
            "libgen_mirrors": libgen_source.mirrors(),
            "ai": ai.ai_enabled(),
            "items": registry.describe(),
        },
    }


@mcp.tool()
async def list_sources(ctx: Context = None) -> dict:
    """List registered Book Store sources and their enabled/configured status."""
    from .sources import registry
    _tool_user(ctx)
    return {"sources": registry.describe(), "default": registry.default_id()}


@mcp.tool()
async def get_zlib_limits(ctx: Context = None) -> dict:
    """Aggregate daily quota summary across enabled Z-Library pool accounts (no credentials)."""
    from .sources import zlib_source
    _tool_user(ctx)
    return zlib_source.quota_summary()


@mcp.tool()
async def get_book(book_id: int, ctx: Context = None) -> dict:
    """Full metadata for one visible book."""
    user = _tool_user(ctx)
    return library.get_book(user["id"], book_id)


@mcp.tool()
async def list_collections(ctx: Context = None) -> list[dict]:
    """The user's collections with book counts."""
    return collections.list_collections(_tool_user(ctx)["id"])


@mcp.tool()
async def create_collection(name: str, book_ids: list[int] | None = None,
                            ctx: Context = None) -> dict:
    """Create a named collection and optionally file book ids into it."""
    return collections.create_collection(_tool_user(ctx)["id"], name, book_ids)


@mcp.tool()
async def add_to_collection(collection_id: int, book_ids: list[int],
                            ctx: Context = None) -> dict:
    """Add book ids to an existing collection."""
    return collections.add_books_to_collection(_tool_user(ctx)["id"], collection_id, book_ids)


@mcp.tool()
async def search_store(
    query: str,
    source: str = "",
    ext: str = "",
    lang: str = "",
    page: int = 1,
    ctx: Context = None,
) -> list[dict]:
    """Search a configured download store (e.g. Z-Library or LibGen) for books to queue.
    source: a registered source id ('zlibrary', 'libgen'), 'all', or '' for whichever is default.
    ext: optional format filter (pdf, epub, mobi, azw, azw3, prc, fb2, cbz).
    lang: optional language filter (e.g. 'en' or 'English').
    page: 1-indexed result page. Rows already on your shelf include in_library=True and book_id."""
    from .sources import registry
    if source not in ("", "all"):
        adapter = registry.get(source)
        if adapter is None:
            valid = ", ".join(repr(s) for s in (*registry.ids(), "all", ""))
            raise ValueError(f"source must be one of {valid}")
    else:
        adapter = None
    eff_ext = download_queue.check_queue_ext(ext)
    eff_page = max(1, int(page or 1))
    if source == "all":
        res = await registry.search_all(query, count=8, page=eff_page, ext=eff_ext, lang=lang)
        rows = res["results"]
    else:
        if adapter is None:
            src_id = registry.default_id()
            adapter = registry.get(src_id)
            if adapter is None:
                raise ValueError(f"unknown source {src_id!r}")
        page_res = await adapter.search_page(query, count=8, page=eff_page, ext=eff_ext, lang=lang)
        rows = page_res["results"]
    if ctx is not None:
        user = _tool_user(ctx)
        rows = library.mark_shelf_rows(user["id"], rows)
    return rows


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
    return download_queue.enqueue_for_source(
        _tool_user(ctx)["id"],
        adapter.id,
        book_id=id,
        name=name,
        authors=authors,
        cover=cover,
        extension=extension,
        size=size,
        isbn=isbn,
        year=year,
        language=language,
        publisher=publisher,
        description=description,
    )


@mcp.tool()
async def list_queue(ctx: Context = None) -> list[dict]:
    """The user's download jobs with statuses."""
    return download_queue.list_queue(_tool_user(ctx)["id"])


@mcp.tool()
async def remetadata(book_id: int, query: str = "", force: bool = False,
                     ctx: Context = None) -> dict:
    """Re-run metadata extraction/enrichment for a shelf book (fix junk titles).
    query: optional 'Author - Title' hint. force: override locked fields."""
    return await ingestion.remetadata_book(_tool_user(ctx), book_id, query=query, force=force)


@mcp.tool()
async def refetch_cover(book_id: int, force: bool = False,
                        ctx: Context = None) -> dict:
    """Re-fetch a book's thumbnail (embedded art / PDF page-1 / enrichment)."""
    return await ingestion.refetch_book_cover(_tool_user(ctx), book_id, force=force)


@mcp.tool()
async def update_book(book_id: int, title: str = "", authors: str = "",
                      categories: str = "", year: int | None = None,
                      description: str = "", language: str = "",
                      isbn: str = "", series: str = "",
                      series_index: float | None = None,
                      ctx: Context = None) -> dict:
    """Explicitly set metadata fields on a shelf book. Empty strings are ignored."""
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
    return ingestion.patch_book_metadata(_tool_user(ctx), book_id, kwargs)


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
    user = _tool_user(ctx)
    clean_name = Path((filename or "").replace("\\", "/")).name.strip()
    ext = ingestion.validate_extension(clean_name)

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
        services.normalize_book_fields(patch_kwargs)

    # Pre-validate target collection and replacement book before ingesting bytes
    col_row = None
    if collection_id is not None:
        with db.conn() as con:
            col_row = collections.editable_collection(con, collection_id, user["id"])
    if replace_book_id is not None:
        ingestion.ensure_owned_book(user["id"], replace_book_id)

    max_bytes = _mcp_max_upload_bytes()
    if has_b64:
        raw = _decode_base64_payload(content_base64, max_bytes, label="book")
    else:
        raw = await _fetch_url_payload(source_url, max_bytes, label="book")

    # Pre-check dedup collisions so post-ingest steps cannot fail partway
    sha_hex = hashlib.sha256(raw).hexdigest()
    with db.conn() as con:
        existing = con.execute("SELECT id FROM books WHERE sha256=?", (sha_hex,)).fetchone()
        if existing:
            if patch_kwargs and user["role"] != "admin":
                is_owner = con.execute(
                    "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                    (user["id"], existing["id"]),
                ).fetchone()
                if not is_owner:
                    raise PermissionError("only a shelf owner (or an admin) can modify existing book metadata")
            if col_row and col_row["user_id"] != user["id"] and not services.book_visible(con, col_row["user_id"], existing["id"]):
                raise PermissionError("only books accessible to the collection owner can be added")
        elif col_row and col_row["user_id"] != user["id"]:
            raise PermissionError("cannot upload directly into another user's shared collection")

    book, dup = await ingestion.ingest_bytes(raw, clean_name, "mcp", user["id"], ext=ext)
    del raw

    if patch_kwargs:
        book = ingestion.patch_book_metadata(user, book["id"], patch_kwargs)

    if collection_id is not None:
        collections.add_book_to_collection(user["id"], collection_id, book["id"])

    replaced_id: int | None = None
    if replace_book_id is not None:
        replaced_id = ingestion.replace_existing_book(user["id"], replace_book_id, book["id"])

    similar = [] if dup else ingestion.find_similar_books(user["id"], book["id"], book["title"])

    return {"book": book, "duplicate": dup, "similar": similar, "replaced_book_id": replaced_id}


@mcp.tool()
async def download_book(book_id: int, embed_meta: bool = False, ctx: Context = None) -> dict:
    """Download a visible book's bytes as base64 (capped by BOOKPLATE_MCP_MAX_UPLOAD_MB).
    embed_meta: when True for EPUBs, embeds updated Bookplate metadata and cover into the file."""
    user = _tool_user(ctx)
    max_bytes = _mcp_max_upload_bytes()
    prepared = await asyncio.to_thread(
        library.prepare_book_download,
        user["id"],
        book_id,
        embed_meta=embed_meta,
        max_bytes=max_bytes,
        use_title_filename=True,
    )
    if prepared.embedded_bytes is not None:
        data = prepared.embedded_bytes
    else:
        data = await asyncio.to_thread(prepared.path.read_bytes)
    return {
        "book_id": prepared.book_id,
        "filename": prepared.filename,
        "ext": prepared.ext,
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
        services.editable_book(con, book_id, user)

    if has_b64:
        raw = _decode_base64_payload(content_base64, webfetch.MAX_COVER_BYTES, label="cover")
    else:
        raw = await _fetch_url_payload(cover_url, webfetch.MAX_COVER_BYTES, label="cover")

    return await ingestion.upload_book_cover(user, book_id, raw, max_bytes=webfetch.MAX_COVER_BYTES)


@mcp.tool()
async def delete_book(book_id: int, trash: bool = True, ctx: Context = None) -> dict:
    """Remove a book from your shelf (soft-deletes to Trash by default; trash=False purges, including trashed books)."""
    user = _tool_user(ctx)
    return library.remove_book(user["id"], book_id, trash=trash, purge_trashed=not trash)


@mcp.tool()
async def list_trash(ctx: Context = None) -> list[dict]:
    """List books currently in your Trash."""
    return library.list_trash(_tool_user(ctx)["id"])


@mcp.tool()
async def restore_book(book_id: int, ctx: Context = None) -> dict:
    """Restore a soft-deleted book from your Trash back to your shelf."""
    return library.restore_from_trash(_tool_user(ctx)["id"], book_id)


@mcp.tool()
async def get_collection(collection_id: int, ctx: Context = None) -> dict:
    """Get a collection's details and visible books."""
    return collections.get_collection(_tool_user(ctx)["id"], collection_id)


@mcp.tool()
async def remove_from_collection(collection_id: int, book_ids: list[int],
                                 ctx: Context = None) -> dict:
    """Remove book ids from an editable collection."""
    return collections.remove_books_from_collection(_tool_user(ctx)["id"], collection_id, book_ids)


@mcp.tool()
async def rename_collection(collection_id: int, name: str, ctx: Context = None) -> dict:
    """Rename one of your collections."""
    return collections.rename_collection(_tool_user(ctx)["id"], collection_id, name)


@mcp.tool()
async def delete_collection(collection_id: int, ctx: Context = None) -> dict:
    """Delete one of your collections (does not delete owned books)."""
    return collections.delete_collection(_tool_user(ctx)["id"], collection_id)


@mcp.tool()
async def remove_queue_job(job_id: int, ctx: Context = None) -> dict:
    """Cancel or remove a queued/failed/done download job from your queue."""
    return download_queue.remove_queue_job(_tool_user(ctx)["id"], job_id)


@mcp.tool()
async def retry_queue_job(job_id: int, ctx: Context = None) -> dict:
    """Retry a failed download job."""
    return download_queue.retry_queue_job(_tool_user(ctx)["id"], job_id)


@mcp.tool()
async def search_metadata_candidates(book_id: int, query: str = "", isbn: str = "",
                                     ctx: Context = None) -> dict:
    """Search Hardcover / Google Books / OpenLibrary metadata candidates for a visible book."""
    return await ingestion.search_metadata_candidates(
        _tool_user(ctx), book_id, query=query, isbn=isbn
    )


@mcp.tool()
async def apply_metadata(book_id: int, fields: dict | None = None,
                         cover_url: str = "", lock_applied: bool = False,
                         ctx: Context = None) -> dict:
    """Selectively apply metadata fields and/or a cover URL to a shelf book, optionally locking applied fields."""
    return await ingestion.apply_metadata_changes(
        _tool_user(ctx),
        book_id,
        fields=dict(fields or {}),
        cover_url=cover_url or None,
        lock_applied=lock_applied,
    )


@mcp.tool()
async def set_book_locks(book_id: int, locked_fields: list[str],
                         ctx: Context = None) -> dict:
    """Set which metadata fields (plus 'cover') are locked against remetadata/refetch_cover."""
    return ingestion.update_book_locks(_tool_user(ctx), book_id, locked_fields)


@mcp.tool()
async def list_series(ctx: Context = None) -> list[dict]:
    """List visible books grouped by series."""
    return library.list_series(_tool_user(ctx)["id"])


@mcp.tool()
async def list_authors(ctx: Context = None) -> list[dict]:
    """List all authors across your visible library with book/series/read counts."""
    return library.list_authors(_tool_user(ctx)["id"])


@mcp.tool()
async def get_author(author_name: str, ctx: Context = None) -> dict:
    """Get an author's library hub (books, series, stats)."""
    return library.get_author_hub(_tool_user(ctx)["id"], author_name)


@mcp.tool()
async def group_books(book_id: int, other_book_id: int, ctx: Context = None) -> dict:
    """Group two editable books as different format editions of the same work."""
    return library.group_books(_tool_user(ctx), book_id, other_book_id)


@mcp.tool()
async def ungroup_book(book_id: int, ctx: Context = None) -> dict:
    """Detach an editable book from its multi-format work group."""
    return library.ungroup_book(_tool_user(ctx), book_id)


@mcp.tool()
async def bulk_books(
    book_ids: list[int],
    action: str,
    status: str | None = None,
    collection_id: int | None = None,
    tag: str | None = None,
    ctx: Context = None,
) -> dict:
    """Apply a bulk action across 1..200 books: 'status', 'delete' (Trash),
    'collection_add', 'collection_remove', 'tag_add', 'tag_remove', 'group', or 'remetadata'."""
    user = _tool_user(ctx)
    if action == "remetadata":
        if not book_ids or len(book_ids) > 200:
            raise errors.ValidationError("book_ids must contain 1..200 items")
        ids = list(dict.fromkeys(int(b) for b in book_ids))
        affected = 0
        for bid in ids:
            try:
                await ingestion.remetadata_book(user, bid)
                affected += 1
            except (errors.NotFoundError, errors.ForbiddenError):
                continue
        return {"ok": True, "affected": affected}
    affected, scrobbles = library.bulk_books(
        user,
        book_ids,
        action,
        status=status,
        collection_id=collection_id,
        tag=tag,
    )
    for sc in scrobbles:
        hardcover.schedule_scrobble_async(sc)
    return {"ok": True, "affected": affected}


@mcp.tool()
async def get_kobo_config(ctx: Context = None) -> dict:
    """Get your Kobo Sync configuration, shelf filter, and synced/archived book counts."""
    return kobo_domain.get_config(_tool_user(ctx)["id"])


@mcp.tool()
async def create_kobo_token(base_url: str = "", ctx: Context = None) -> dict:
    """Create or rotate your Kobo Sync token (raw token returned once)."""
    return kobo_domain.create_or_rotate_token(_tool_user(ctx), base_url=base_url)


@mcp.tool()
async def update_kobo_config(
    shelf_type: str = "all",
    shelf_id: int | None = None,
    kepub_enabled: bool = True,
    enabled: bool = True,
    ctx: Context = None,
) -> dict:
    """Update your Kobo Sync shelf scope ('all'|'collection'|'smart_shelf'), KEPUB conversion, or enabled flag."""
    return kobo_domain.update_config(
        _tool_user(ctx)["id"],
        shelf_type=shelf_type,
        shelf_id=shelf_id,
        kepub_enabled=kepub_enabled,
        enabled=enabled,
    )


@mcp.tool()
async def revoke_kobo_token(ctx: Context = None) -> dict:
    """Revoke your Kobo Sync token and clear synced book state."""
    return kobo_domain.revoke_token(_tool_user(ctx))


@mcp.tool()
async def list_kobo_archived(ctx: Context = None) -> list[dict]:
    """List books archived on your Kobo device."""
    return kobo_domain.list_archived(_tool_user(ctx)["id"])


@mcp.tool()
async def restore_kobo_archived(book_id: int, ctx: Context = None) -> dict:
    """Restore an archived book so it re-syncs to your Kobo device."""
    return kobo_domain.restore_archived(_tool_user(ctx)["id"], book_id)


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
        raise errors.ValidationError("nothing to update")
    res = reading_activity.update_book_meta(_tool_user(ctx)["id"], book_id, **kwargs)
    hardcover.schedule_scrobble_async(res.scrobble)
    if set(kwargs) <= {"status", "rating"}:
        return {"status": res.meta["status"], "rating": res.meta["rating"]}
    return res.meta


@mcp.tool()
async def list_tags(ctx: Context = None) -> list[dict]:
    """List your personal tags with book counts across visible books."""
    return library.list_tags(_tool_user(ctx)["id"])


@mcp.tool()
async def get_reading_stats(ctx: Context = None) -> dict:
    """Get your reading statistics (minutes, streak, yearly finished count, top books)."""
    return reading_activity.get_reading_stats(_tool_user(ctx)["id"])


@mcp.tool()
async def list_annotations(book_id: int, include_shared: bool = False,
                           ctx: Context = None) -> list[dict]:
    """List highlights, underlines, and bookmarks on a visible book."""
    return notebook.list_annotations(
        _tool_user(ctx)["id"],
        book_id,
        include_shared=1 if include_shared else 0,
    )


@mcp.tool()
async def create_annotation(book_id: int, cfi: str, text: str = "", note: str = "",
                            color: str = "yellow", kind: str = "highlight",
                            shared: bool = False, tags: str = "",
                            ctx: Context = None) -> dict:
    """Create a highlight, underline, or bookmark annotation on a visible book."""
    return notebook.create_annotation(
        _tool_user(ctx)["id"],
        book_id,
        cfi=cfi,
        text=text,
        note=note,
        color=color,
        kind=kind,
        shared=shared,
        tags=tags,
    )


@mcp.tool()
async def delete_annotation(annotation_id: int, ctx: Context = None) -> dict:
    """Delete one of your own annotations."""
    return notebook.delete_annotation(_tool_user(ctx)["id"], annotation_id)


@mcp.tool()
async def export_annotations(book_id: int | None = None, format: str = "markdown",
                             ctx: Context = None) -> dict:
    """Export your annotations as Markdown, Obsidian callouts, or Readwise-compatible JSON ('markdown'|'obsidian'|'json')."""
    if format not in ("markdown", "obsidian", "json"):
        raise ValueError("format must be 'markdown', 'obsidian', or 'json'")
    res = notebook.export_annotations(_tool_user(ctx)["id"], book_id=book_id, format=format)
    if format == "json":
        return {"format": "json", "book_id": book_id, "items": res.items}
    return {"format": format, "book_id": book_id, "content": res.body}


@mcp.tool()
async def update_annotation(annotation_id: int, note: str | None = None,
                            color: str | None = None, kind: str | None = None,
                            shared: bool | None = None, tags: str | None = None,
                            favorited: bool | None = None,
                            review_state: str | None = None,
                            ctx: Context = None) -> dict:
    """Update an existing annotation's note, color, kind, sharing flag, tags, favorited, or review_state."""
    kwargs = {
        k: v
        for k, v in (
            ("note", note),
            ("color", color),
            ("kind", kind),
            ("shared", shared),
            ("tags", tags),
            ("favorited", favorited),
            ("review_state", review_state),
        )
        if v is not None
    }
    if not kwargs:
        raise ValueError("nothing to update")
    return notebook.update_annotation(_tool_user(ctx)["id"], annotation_id, **kwargs)


@mcp.tool()
async def list_wishlist(ctx: Context = None) -> list[dict]:
    """List items on your reading wishlist."""
    return library.list_wishlist(_tool_user(ctx)["id"])


@mcp.tool()
async def add_to_wishlist(title: str, authors: str = "", isbn: str = "",
                          series: str = "", series_index: float | None = None,
                          cover_url: str = "", notes: str = "",
                          ctx: Context = None) -> dict:
    """Add a book entry to your reading wishlist."""
    return library.create_wishlist_item(
        _tool_user(ctx)["id"],
        title=title,
        authors=authors,
        isbn=isbn,
        series=series,
        series_index=series_index,
        cover_url=cover_url,
        notes=notes,
    )


@mcp.tool()
async def remove_from_wishlist(item_id: int, ctx: Context = None) -> dict:
    """Remove an item from your reading wishlist."""
    return library.delete_wishlist_item(_tool_user(ctx)["id"], item_id)


@mcp.tool()
async def list_smart_shelves(ctx: Context = None) -> list[dict]:
    """List your dynamic rule-based smart shelves with matching counts."""
    return collections.list_smart_shelves(_tool_user(ctx)["id"])


@mcp.tool()
async def get_smart_shelf_books(shelf_id: int, ctx: Context = None) -> dict:
    """Evaluate and return all visible books matching one of your smart shelves."""
    return collections.get_smart_shelf_books(_tool_user(ctx)["id"], shelf_id)


@mcp.tool()
async def list_kindle_devices(ctx: Context = None) -> list[dict]:
    """List your configured Send-to-Kindle devices."""
    return kindle.list_devices(_tool_user(ctx)["id"])


@mcp.tool()
async def send_to_kindle(book_id: int, device_id: int, ctx: Context = None) -> dict:
    """Email a visible book to one of your configured Kindle devices."""
    user = _tool_user(ctx)
    return await asyncio.to_thread(
        kindle.send_book_to_device,
        user["id"],
        book_id,
        device_id,
        sender=_KINDLE_SENDER_VAR.get(),
    )


@mcp.tool()
async def list_public_links(target_type: str = "", target_id: int | None = None,
                            ctx: Context = None) -> list[dict]:
    """List your public share links, optionally filtered by target_type ('book'|'collection') and target_id."""
    return sharing.list_public_links(
        _tool_user(ctx)["id"],
        target_type=target_type or None,
        target_id=target_id,
    )


@mcp.tool()
async def create_public_link(target_type: str, target_id: int, label: str = "",
                             password: str = "", max_downloads: int | None = None,
                             expires_hours: int | None = None,
                             ctx: Context = None) -> dict:
    """Create a public share link for an owned book or collection (raw token is returned once)."""
    user = _tool_user(ctx)
    return await asyncio.to_thread(
        sharing.create_public_link,
        user["id"],
        target_type=target_type,
        target_id=target_id,
        label=label,
        password=password,
        max_downloads=max_downloads,
        expires_hours=expires_hours,
    )


@mcp.tool()
async def revoke_public_link(link_id: int, ctx: Context = None) -> dict:
    """Revoke one of your public share links."""
    return sharing.revoke_public_link(_tool_user(ctx)["id"], link_id)


@mcp.tool()
async def update_reading_progress(book_id: int, pct: int, cfi: str = "",
                                  ctx: Context = None) -> dict:
    """Update reading progress (pct 0..100 and optional CFI) for a visible book."""
    res = reading_activity.record_progress(
        _tool_user(ctx)["id"],
        book_id,
        pct,
        cfi=cfi,
        locator_mode="replace",
    )
    hardcover.schedule_scrobble_async(res.scrobble)
    return {"ok": True, "updated_at": res.updated_at}


@mcp.tool()
async def get_reading_goals(ctx: Context = None) -> dict:
    """Get your yearly book target, daily minutes target, and current progress."""
    return reading_activity.get_reading_goals(_tool_user(ctx)["id"])


@mcp.tool()
async def set_reading_goals(yearly_books: int, daily_minutes: int,
                            ctx: Context = None) -> dict:
    """Set your yearly book goal (0..1000) and daily reading minutes goal (0..1440)."""
    return reading_activity.set_reading_goals(_tool_user(ctx)["id"], yearly_books, daily_minutes)


@mcp.tool()
async def list_read_logs(book_id: int, ctx: Context = None) -> list[dict]:
    """List your reading/re-read log entries for a visible book."""
    return reading_activity.list_read_logs(_tool_user(ctx)["id"], book_id)


@mcp.tool()
async def add_read_log(book_id: int, started_at: str | None = None,
                       finished_at: str | None = None, rating: float | None = None,
                       notes: str = "", ctx: Context = None) -> dict:
    """Add a reading/re-read log entry for a visible book."""
    return reading_activity.create_read_log(
        _tool_user(ctx)["id"],
        book_id,
        started_at=started_at,
        finished_at=finished_at,
        rating=rating,
        notes=notes,
    )


@mcp.tool()
async def delete_read_log(book_id: int, log_id: int, ctx: Context = None) -> dict:
    """Delete one of your reading log entries for a book."""
    reading_activity.delete_read_log(_tool_user(ctx)["id"], book_id, log_id)
    return {"ok": True}


@mcp.tool()
async def preview_smart_shelf(match: str = "all", rules: list[dict] | None = None,
                              sort_by: str = "recent", ctx: Context = None) -> dict:
    """Preview matching books for a smart shelf rule set without saving it."""
    return collections.preview_smart_shelf(
        _tool_user(ctx)["id"],
        match=match,
        rules=rules or [],
        sort_by=sort_by,
    )


@mcp.tool()
async def create_smart_shelf(name: str, rules: dict, sort_by: str = "recent",
                             ctx: Context = None) -> dict:
    """Create a dynamic rule-based smart shelf."""
    return collections.create_smart_shelf(
        _tool_user(ctx)["id"],
        name=name,
        rules=rules,
        sort_by=sort_by,
    )


@mcp.tool()
async def update_smart_shelf(shelf_id: int, name: str | None = None,
                             rules: dict | None = None, sort_by: str | None = None,
                             ctx: Context = None) -> dict:
    """Update a smart shelf's name, rules, or sort order."""
    if name is None and rules is None and sort_by is None:
        raise ValueError("nothing to update")
    return collections.update_smart_shelf(
        _tool_user(ctx)["id"],
        shelf_id,
        name=name,
        rules=rules,
        sort_by=sort_by,
    )


@mcp.tool()
async def delete_smart_shelf(shelf_id: int, ctx: Context = None) -> dict:
    """Delete one of your smart shelves."""
    return collections.delete_smart_shelf(_tool_user(ctx)["id"], shelf_id)


@mcp.tool()
async def share_book(book_id: int, username: str, ctx: Context = None) -> dict:
    """Share an owned book with another Bookplate user by username."""
    return sharing.share_book(_tool_user(ctx)["id"], book_id, username)


@mcp.tool()
async def list_book_shares(book_id: int, ctx: Context = None) -> list[dict]:
    """List users an owned book is currently shared with."""
    return sharing.list_book_shares(_tool_user(ctx), book_id)


@mcp.tool()
async def revoke_book_share(book_id: int, target_user_id: int,
                            ctx: Context = None) -> dict:
    """Revoke direct book sharing with a target user."""
    return sharing.revoke_book_share(_tool_user(ctx), book_id, target_user_id)


@mcp.tool()
async def list_collection_shares(collection_id: int, ctx: Context = None) -> list[dict]:
    """List household users a collection you own is shared with."""
    return sharing.list_collection_shares(_tool_user(ctx)["id"], collection_id)


@mcp.tool()
async def share_collection(collection_id: int, username: str, can_edit: bool = False,
                           ctx: Context = None) -> dict:
    """Share an owned collection with another user (read-only or collaborative)."""
    return sharing.share_collection(
        _tool_user(ctx)["id"],
        collection_id,
        username,
        can_edit=can_edit,
    )


@mcp.tool()
async def revoke_collection_share(collection_id: int, target_user_id: int,
                                  ctx: Context = None) -> dict:
    """Revoke a collection share with a target user."""
    return sharing.revoke_collection_share(_tool_user(ctx)["id"], collection_id, target_user_id)


@mcp.tool()
async def empty_trash(ctx: Context = None) -> dict:
    """Permanently purge all books currently in your Trash."""
    return library.empty_trash(_tool_user(ctx)["id"])


@mcp.tool()
async def add_kindle_device(email: str, label: str = "", ctx: Context = None) -> list[dict]:
    """Add a Send-to-Kindle email address (@kindle.com) to your devices."""
    return kindle.add_device(_tool_user(ctx)["id"], email, label=label)


@mcp.tool()
async def delete_kindle_device(device_id: int, ctx: Context = None) -> dict:
    """Delete one of your configured Send-to-Kindle devices."""
    return kindle.delete_device(_tool_user(ctx)["id"], device_id)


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
    return notebook.list_notebook_highlights(
        _tool_user(ctx)["id"],
        q=query,
        book_id=book_id,
        tag=tag,
        source=source,
        limit=limit,
    )


@mcp.tool()
async def list_notebook_tags(ctx: Context = None) -> list[dict]:
    """List tag counts across your Notebook highlights and vocabulary deck."""
    return notebook.list_notebook_tags(_tool_user(ctx)["id"])


@mcp.tool()
async def link_external_highlights(
    source_title: str,
    book_id: int,
    source_authors: str = "",
    ctx: Context = None,
) -> dict:
    """Link unlinked external Kindle/Kobo highlights and vocab to a shelf book."""
    return notebook.link_external_highlights(
        _tool_user(ctx)["id"],
        book_id,
        source_title=source_title,
        source_authors=source_authors,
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
    return notebook.list_vocab(
        _tool_user(ctx)["id"],
        q=query,
        tag=tag,
        state=state,
        limit=limit,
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
    return notebook.save_vocab(
        _tool_user(ctx)["id"],
        word=word,
        definition=definition,
        translation=translation,
        target_lang=target_lang,
        context_sentence=context_sentence,
        notes=notes,
        tags=tags,
        book_id=book_id,
        cfi=cfi,
    )


@mcp.tool()
async def update_vocab(
    vocab_id: int,
    word: str | None = None,
    definition: str | None = None,
    translation: str | None = None,
    target_lang: str | None = None,
    context_sentence: str | None = None,
    notes: str | None = None,
    tags: str | None = None,
    state: str | None = None,
    ctx: Context = None,
) -> dict:
    """Update an owned vocabulary card's fields or SM-2 state ('new'|'learning'|'review'|'suspended')."""
    return notebook.update_vocab(
        _tool_user(ctx)["id"],
        vocab_id,
        word=word,
        definition=definition,
        translation=translation,
        target_lang=target_lang,
        context_sentence=context_sentence,
        notes=notes,
        tags=tags,
        state=state,
    )


@mcp.tool()
async def export_vocab(
    format: str = "anki",
    query: str = "",
    tag: str = "",
    state: str = "",
    book_id: int | None = None,
    ctx: Context = None,
) -> dict:
    """Export filtered vocabulary flashcards as 'anki' (TSV), 'csv', or 'json'."""
    res = notebook.export_vocab(
        _tool_user(ctx)["id"],
        format=format,
        q=query,
        tag=tag,
        state=state,
        book_id=book_id,
    )
    if format == "json":
        return {"format": "json", "items": res.items}
    body = res.body.decode("utf-8-sig") if isinstance(res.body, bytes) else res.body
    return {"format": format, "filename": res.filename, "content": body}


@mcp.tool()
async def get_review_settings(ctx: Context = None) -> dict:
    """Get your Daily Review settings (daily highlights cap, vocab cap, include_external)."""
    return notebook.get_review_settings(_tool_user(ctx)["id"])


@mcp.tool()
async def update_review_settings(
    daily_highlights: int = 5,
    daily_vocab: int = 10,
    include_external: bool = True,
    ctx: Context = None,
) -> dict:
    """Update your Daily Review settings (highlights 0..50, vocab 0..100, include_external)."""
    return notebook.update_review_settings(
        _tool_user(ctx)["id"],
        daily_highlights=daily_highlights,
        daily_vocab=daily_vocab,
        include_external=include_external,
    )


@mcp.tool()
async def delete_vocab(vocab_id: int, ctx: Context = None) -> dict:
    """Delete a vocabulary card by id."""
    return notebook.delete_vocab(_tool_user(ctx)["id"], vocab_id)


@mcp.tool()
async def get_daily_review(ctx: Context = None) -> dict:
    """Get today's due Daily Review highlights and SM-2 vocabulary flashcards."""
    return notebook.get_daily_review(_tool_user(ctx)["id"])


@mcp.tool()
async def submit_review(
    item_type: str,
    item_id: int,
    action: str,
    ctx: Context = None,
) -> dict:
    """Submit a Daily Review action for a highlight (keep/favorite/snooze/archive) or vocab card (again/hard/good/easy)."""
    return notebook.submit_review(
        _tool_user(ctx)["id"],
        item_type=item_type,
        item_id=item_id,
        action=action,
    )


mcp_app = TokenMiddleware(mcp.streamable_http_app())
