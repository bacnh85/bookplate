"""Transport-agnostic book ingestion, replacement, and metadata/cover mutation domain."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, NamedTuple

from . import db, errors, library, metadata, services, webfetch
from .storage import book_path, cover_path, file_hashes, store_file, write_bytes_atomic

MetadataBuilder = Callable[[Path, str], Awaitable[dict]]
CoverFetcher = Callable[[str], Awaitable[tuple[bytes, str] | None]]
CandidateSearcher = Callable[..., Awaitable[list[dict]]]

_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")


def tmp_dir() -> Path:
    """Return the staging temp directory under DATA_DIR, creating it if needed."""
    p = db.DATA_DIR / "tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def max_upload_bytes() -> int:
    """Return the configured maximum upload size in bytes."""
    return int(os.getenv("BOOKPLATE_MAX_UPLOAD_MB", "250")) * 1024 * 1024


class InvalidFileContentError(errors.ValidationError):
    """Raised when a file's magic bytes do not match its declared extension."""


class PersistedCover(NamedTuple):
    """Metadata returned after persisting cover bytes to disk."""

    cover_ext: str
    cover_color: str | None
    cover_mtime: int
    created_path: Path | None
    stale_path: Path | None = None


def _check_ext(ext: str) -> str:
    clean = ext.lower().lstrip(".")
    if clean not in metadata.EXTS:
        allowed = ", ".join(sorted(metadata.EXTS))
        raise errors.ValidationError(f"unsupported format, allowed: {allowed}")
    return clean


def validate_extension(filename: str) -> str:
    """Validate and return lowercase file extension without leading dot."""
    return _check_ext(Path(filename or "").suffix)


def validate_file_magic(path: Path, ext: str) -> None:
    """Verify file magic bytes match the declared book extension."""
    clean = ext.lower().lstrip(".")
    if not metadata.validate_file_magic(path, clean):
        raise InvalidFileContentError(f"file contents do not match .{clean} format")


async def default_cover_fetcher(url: str) -> tuple[bytes, str] | None:
    """Fetch a remote cover image via SSRF-pinned HTTP GET and sniff its format."""
    raw_url = (url or "").strip()
    if not raw_url:
        return None
    img = await webfetch.fetch_bytes(raw_url, max_bytes=webfetch.MAX_COVER_BYTES)
    if not img:
        return None
    ext = metadata.image_kind(img)
    return (img, ext) if ext else None


def persist_cover_bytes(
    sha: str,
    data: bytes,
    ext: str,
    old_ext: str | None = None,
    old_mtime: int | None = None,
) -> PersistedCover:
    """Atomically write cover bytes and compute edge color + monotonic mtime.

    Returns a ``PersistedCover(cover_ext, cover_color, cover_mtime, created_path, stale_path)``
    where ``created_path`` is set only when the destination file did not previously
    exist (so callers can roll back newly created files on DB failure), and
    ``stale_path`` points at the superseded ``old_ext`` cover file so callers can
    unlink it **after** the DB transaction commits.
    """
    clean_ext = (ext or "jpg").lower().lstrip(".")
    cp = cover_path(sha, clean_ext)
    existed = cp.exists()
    write_bytes_atomic(cp, data)
    created_path = None if existed else cp
    color = metadata.cover_color(data, clean_ext)
    mtime = max(int(cp.stat().st_mtime), (old_mtime or 0) + 1)
    stale_path = (
        cover_path(sha, old_ext, mkdir=False)
        if (old_ext and old_ext != clean_ext)
        else None
    )
    return PersistedCover(clean_ext, color, mtime, created_path, stale_path)


def _update_cover_columns(
    con,
    book_id: int,
    cover_ext: str,
    cover_color: str | None,
    cover_mtime: int,
) -> None:
    con.execute(
        "UPDATE books SET cover_ext=?, cover_color=?, cover_mtime=? WHERE id=?",
        (cover_ext, cover_color, cover_mtime, book_id),
    )


async def _build_meta(
    metadata_builder: MetadataBuilder | None,
    path: Path,
    orig_name: str,
) -> dict:
    if metadata_builder is not None:
        return await metadata_builder(path, orig_name)
    return await _run_metadata_chain(path, orig_name)


async def _run_metadata_chain(path: Path, orig_name: str) -> dict:
    """Run metadata.build_metadata inside a worker thread with its own event loop
    so sync parsing and PDF rasterization never block the serving event loop."""
    def _run() -> dict:
        return asyncio.run(metadata.build_metadata(path, orig_name))

    return await asyncio.to_thread(_run)


def _merge_fallback_metadata(meta: dict, fallback: dict) -> None:
    if not meta["title"] or meta["title"] == "Unknown title":
        meta["title"] = fallback.get("name") or meta["title"]
    if not meta["authors"]:
        meta["authors"] = fallback.get("authors") or ""
    if not meta["categories"] and fallback.get("categories"):
        meta["categories"] = str(fallback["categories"]).split("-")[-1].strip()
    if not meta["description"] and fallback.get("description"):
        meta["description"] = str(fallback["description"])
    if not meta["isbn"] and fallback.get("isbn"):
        meta["isbn"] = str(fallback["isbn"]).strip()[:32]
    if not meta["language"] and fallback.get("language"):
        meta["language"] = str(fallback["language"]).strip()[:64]
    if not meta["year"] and fallback.get("year"):
        ym = _YEAR_RE.search(str(fallback["year"]))
        if ym:
            meta["year"] = int(ym.group(1))


def _backfill_existing_book(con, book: dict, md5_hex: str, store_id: str | None) -> dict:
    if not book.get("md5"):
        con.execute(
            "UPDATE books SET md5=? WHERE id=? AND (md5 IS NULL OR md5='')",
            (md5_hex, book["id"]),
        )
        book["md5"] = md5_hex
    if store_id and not book.get("zlib_id"):
        con.execute(
            "UPDATE books SET zlib_id=? WHERE id=? AND zlib_id IS NULL",
            (store_id, book["id"]),
        )
        book["zlib_id"] = store_id
    return book


def _link_user_book(con, user_id: int, book_id: int) -> None:
    con.execute(
        "INSERT INTO user_books(user_id, book_id, deleted_at) VALUES(?,?,NULL) "
        "ON CONFLICT(user_id, book_id) DO UPDATE SET deleted_at=NULL",
        (user_id, book_id),
    )


async def ingest_path(
    tmp: Path,
    orig_name: str,
    source: str,
    user_id: int,
    *,
    fallback: dict | None = None,
    store_id: str | None = None,
    validate: bool = True,
    metadata_builder: MetadataBuilder | None = None,
    cover_fetcher: CoverFetcher | None = None,
) -> tuple[dict, bool]:
    """Ingest a staged book file from disk.

    Performs format/magic validation (unless ``validate=False``), SHA-256
    deduplication with ``md5``/``zlib_id`` backfill and Trash restore, metadata
    extraction with optional fallback merging, cover resolution (injected/default
    ``cover_fetcher`` or deterministic SVG placeholder), and atomic DB insert
    with disk-file rollback on failure.
    """
    if validate:
        ext_low = validate_extension(orig_name or tmp.name)
        validate_file_magic(tmp, ext_low)
    else:
        ext_low = (tmp.suffix or Path(orig_name or "").suffix).lstrip(".").lower()

    sha, md5_hex = await asyncio.to_thread(file_hashes, tmp)
    with db.conn() as con:
        row = con.execute("SELECT * FROM books WHERE sha256=?", (sha,)).fetchone()
        if row:
            book = _backfill_existing_book(con, dict(row), md5_hex, store_id)
            _link_user_book(con, user_id, book["id"])
            library.fulfill_wishlist_for_book(
                con,
                user_id,
                isbn=book.get("isbn") or "",
                title=book.get("title") or "",
                authors=book.get("authors") or "",
            )
            return book, True

    meta = await _build_meta(metadata_builder, tmp, orig_name)

    if fallback:
        _merge_fallback_metadata(meta, fallback)
        if not meta.get("cover") and fallback.get("cover"):
            fetcher = cover_fetcher or default_cover_fetcher
            fetched = await fetcher(str(fallback["cover"]))
            if fetched:
                meta["cover"], meta["cover_ext"] = fetched

    if not meta.get("cover"):
        meta["cover"] = metadata.generated_cover(meta["title"], meta["authors"], sha)
        meta["cover_ext"] = "svg"

    size = tmp.stat().st_size
    dest_book, created_book = await asyncio.to_thread(store_file, tmp, sha, ext_low)
    created_cover: Path | None = None
    try:
        cover_ext: str | None = None
        cover_color: str | None = None
        cover_mtime: int | None = None
        if meta.get("cover"):
            persisted = await asyncio.to_thread(
                persist_cover_bytes,
                sha,
                meta["cover"],
                meta.get("cover_ext") or "jpg",
            )
            cover_ext = persisted.cover_ext
            cover_color = persisted.cover_color
            cover_mtime = persisted.cover_mtime
            created_cover = persisted.created_path

        with db.conn() as con:
            try:
                cur = con.execute(
                    """INSERT INTO books(sha256, md5, ext, size, title, norm_title, authors, isbn, language,
                       categories, description, year, series, series_index, zlib_id, cover_ext,
                       cover_color, cover_mtime, source, added_by)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        sha,
                        md5_hex,
                        ext_low,
                        size,
                        meta["title"],
                        services.norm_title(meta["title"]),
                        meta["authors"],
                        meta["isbn"],
                        meta["language"],
                        meta["categories"],
                        meta["description"],
                        meta["year"],
                        meta.get("series") or None,
                        meta.get("series_index"),
                        store_id,
                        cover_ext,
                        cover_color,
                        cover_mtime,
                        source,
                        user_id,
                    ),
                )
                book = dict(con.execute("SELECT * FROM books WHERE id=?", (cur.lastrowid,)).fetchone())
                dup = False
            except sqlite3.IntegrityError:
                row = con.execute("SELECT * FROM books WHERE sha256=?", (sha,)).fetchone()
                if not row:
                    raise
                book = _backfill_existing_book(con, dict(row), md5_hex, store_id)
                dup = True
            _link_user_book(con, user_id, book["id"])
            library.fulfill_wishlist_for_book(
                con,
                user_id,
                isbn=book.get("isbn") or "",
                title=book.get("title") or "",
                authors=book.get("authors") or "",
            )
            return book, dup
    except BaseException:
        if created_book:
            dest_book.unlink(missing_ok=True)
        if created_cover:
            created_cover.unlink(missing_ok=True)
        raise


async def ingest_bytes(
    raw: bytes,
    orig_name: str,
    source: str,
    user_id: int,
    *,
    fallback: dict | None = None,
    store_id: str | None = None,
    ext: str | None = None,
    metadata_builder: MetadataBuilder | None = None,
    cover_fetcher: CoverFetcher | None = None,
) -> tuple[dict, bool]:
    """Stage in-memory book bytes to a temp file, validate, and delegate to ``ingest_path``."""
    if ext is not None:
        ext_low = _check_ext(ext)
    else:
        ext_low = validate_extension(orig_name)

    fd, name = tempfile.mkstemp(dir=tmp_dir(), suffix=f".{ext_low}")
    os.close(fd)
    tmp = Path(name)
    try:
        await asyncio.to_thread(tmp.write_bytes, raw)
        validate_file_magic(tmp, ext_low)
        return await ingest_path(
            tmp,
            orig_name or tmp.name,
            source,
            user_id,
            fallback=fallback,
            store_id=store_id,
            validate=False,
            metadata_builder=metadata_builder,
            cover_fetcher=cover_fetcher,
        )
    finally:
        tmp.unlink(missing_ok=True)


def find_similar_books(user_id: int, book_id: int, title: str) -> list[dict]:
    """Return visible books sharing the same normalized title as ``title``, excluding ``book_id``."""
    nt = services.norm_title(title)
    if not nt:
        return []
    with db.conn() as con:
        return [
            dict(r)
            for r in con.execute(
                f"""SELECT id, title, ext FROM books
                    WHERE id != ? AND norm_title=? AND norm_title != ''
                      AND id IN ({services.visible_book_ids_sql('?')})""",
                (book_id, nt, user_id, user_id, user_id),
            )
        ]


def ensure_owned_book(user_id: int, book_id: int) -> None:
    """Raise NotFoundError unless ``user_id`` actively owns ``book_id`` (not in Trash)."""
    with db.conn() as con:
        own = con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (user_id, book_id),
        ).fetchone()
        if not own:
            raise errors.NotFoundError("not found")


def migrate_and_trash_replaced_book(con, user_id: int, old_book_id: int, new_book_id: int) -> list[Path]:
    """Migrate user-owned collection memberships, journal metadata, reading logs,
    annotations, and vocabulary from ``old_book_id`` to ``new_book_id``, then
    soft-delete ``old_book_id`` to Trash."""
    if old_book_id == new_book_id:
        return []
    con.execute(
        """INSERT OR IGNORE INTO collection_books(collection_id, book_id)
           SELECT cb.collection_id, ?
           FROM collection_books cb
           JOIN collections c ON c.id=cb.collection_id
           WHERE cb.book_id=? AND c.user_id=?""",
        (new_book_id, old_book_id, user_id),
    )
    con.execute(
        """INSERT INTO user_book_meta(
             user_id, book_id, status, rating, started_at, finished_at, review, tags, reread_count
           )
           SELECT user_id, ?, status, rating, started_at, finished_at, review, tags, reread_count
           FROM user_book_meta WHERE user_id=? AND book_id=?
           ON CONFLICT(user_id, book_id) DO UPDATE SET
             status=COALESCE(NULLIF(user_book_meta.status, ''), excluded.status),
             rating=COALESCE(user_book_meta.rating, excluded.rating),
             started_at=COALESCE(NULLIF(user_book_meta.started_at, ''), excluded.started_at),
             finished_at=COALESCE(NULLIF(user_book_meta.finished_at, ''), excluded.finished_at),
             review=CASE WHEN COALESCE(user_book_meta.review, '') != '' THEN user_book_meta.review ELSE excluded.review END,
             tags=CASE WHEN COALESCE(user_book_meta.tags, '') != '' THEN user_book_meta.tags ELSE excluded.tags END,
             reread_count=COALESCE(user_book_meta.reread_count, 0) + COALESCE(excluded.reread_count, 0),
             updated_at=datetime('now')""",
        (new_book_id, user_id, old_book_id),
    )
    con.execute(
        "UPDATE reading_log SET book_id=? WHERE user_id=? AND book_id=?",
        (new_book_id, user_id, old_book_id),
    )
    con.execute(
        "UPDATE annotations SET book_id=? WHERE user_id=? AND book_id=?",
        (new_book_id, user_id, old_book_id),
    )
    con.execute(
        "UPDATE vocab_items SET book_id=?, updated_at=datetime('now') WHERE user_id=? AND book_id=?",
        (new_book_id, user_id, old_book_id),
    )
    return services.soft_or_hard_remove_book(con, old_book_id, user_id, trash=True)


def replace_existing_book(user_id: int, old_book_id: int, new_book_id: int) -> int | None:
    """Atomically migrate state from ``old_book_id`` to ``new_book_id`` and trash the old copy.

    Returns ``old_book_id`` when replaced, or ``None`` if both IDs match.
    """
    if old_book_id == new_book_id:
        return None
    with db.conn() as con:
        unlink_targets = migrate_and_trash_replaced_book(con, user_id, old_book_id, new_book_id)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return old_book_id


async def replace_book_from_path(
    user_id: int,
    old_book_id: int,
    tmp: Path,
    orig_name: str,
    *,
    source: str = "upload",
    metadata_builder: MetadataBuilder | None = None,
    cover_fetcher: CoverFetcher | None = None,
) -> dict:
    """Verify ownership, ingest ``tmp``, migrate state from ``old_book_id``, and trash old copy."""
    ensure_owned_book(user_id, old_book_id)
    book, dup = await ingest_path(
        tmp,
        orig_name,
        source,
        user_id,
        metadata_builder=metadata_builder,
        cover_fetcher=cover_fetcher,
    )
    replaced_id = replace_existing_book(user_id, old_book_id, book["id"])
    book_out = services.with_cover_v([book])[0]
    book_out["own"] = 1
    return {"book": book_out, "duplicate": dup, "replaced_book_id": replaced_id}


def _remetadata_orig_name(book: dict, query: str) -> str:
    q = (query or "").strip()
    if q:
        return q
    authors = book.get("authors") or ""
    title = book.get("title") or ""
    return f"{authors} - {title}" if authors else title


def patch_book_metadata(user: dict, book_id: int, raw_fields: dict[str, Any]) -> dict:
    """Validate and apply direct metadata edits for an uploader or admin."""
    if not raw_fields:
        raise errors.ValidationError("nothing to update")
    fields = services.normalize_book_fields(raw_fields)
    if not fields:
        raise errors.ValidationError("nothing to update")
    with db.conn() as con:
        services.editable_book(con, book_id, user)
        sets = ", ".join(f"{k}=?" for k in fields)
        con.execute(f"UPDATE books SET {sets} WHERE id=?", (*fields.values(), book_id))
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        return services.with_cover_v([dict(row)])[0]


async def remetadata_book(
    user: dict,
    book_id: int,
    *,
    query: str = "",
    force: bool = False,
    metadata_builder: MetadataBuilder | None = None,
) -> dict:
    """Re-run the metadata enrichment chain on a stored book respecting field locks."""
    with db.conn() as con:
        b = dict(services.editable_book(con, book_id, user))
        before = {k: b[k] for k in services.META_FIELDS}
    locked = set(services.parse_locked_fields(b.get("locked_fields")))
    orig = _remetadata_orig_name(b, query)
    path = book_path(b["sha256"], b["ext"])
    meta = await _build_meta(metadata_builder, path, orig)

    with db.conn() as con:
        cur_row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not cur_row:
            raise errors.NotFoundError("not found")
        cur_b = dict(cur_row)
    if not force:
        locked = set(services.parse_locked_fields(cur_b.get("locked_fields")))

    sets: dict[str, Any] = {}
    for k in services.META_FIELDS:
        if not force and k in locked:
            continue
        fresh = meta.get(k)
        if fresh in (None, "", "Unknown title"):
            continue
        sets[k] = fresh
    if "title" in sets:
        sets["norm_title"] = services.norm_title(sets["title"])

    persisted: PersistedCover | None = None
    if (force or "cover" not in locked) and meta.get("cover"):
        persisted = await asyncio.to_thread(
            persist_cover_bytes,
            cur_b["sha256"],
            meta["cover"],
            meta.get("cover_ext") or "jpg",
            cur_b.get("cover_ext"),
            cur_b.get("cover_mtime"),
        )

    stale_cover: Path | None = None
    try:
        with db.conn() as con:
            cur_row = con.execute(
                "SELECT locked_fields, cover_ext, cover_mtime FROM books WHERE id=?",
                (book_id,),
            ).fetchone()
            if not cur_row:
                if persisted and persisted.created_path:
                    persisted.created_path.unlink(missing_ok=True)
                raise errors.NotFoundError("not found")
            if not force:
                latest_locked = set(services.parse_locked_fields(cur_row["locked_fields"]))
                sets = {k: v for k, v in sets.items() if k not in latest_locked}
                if "title" not in sets:
                    sets.pop("norm_title", None)
                if "cover" in latest_locked and persisted is not None:
                    if persisted.created_path:
                        persisted.created_path.unlink(missing_ok=True)
                    persisted = None
            if sets:
                assignments = ", ".join(f"{k}=?" for k in sets)
                con.execute(f"UPDATE books SET {assignments} WHERE id=?", (*sets.values(), book_id))
            if persisted is not None:
                final_mtime = max(persisted.cover_mtime, (cur_row["cover_mtime"] or 0) + 1)
                if cur_row["cover_ext"] and cur_row["cover_ext"] != persisted.cover_ext:
                    stale_cover = cover_path(cur_b["sha256"], cur_row["cover_ext"], mkdir=False)
                _update_cover_columns(
                    con,
                    book_id,
                    persisted.cover_ext,
                    persisted.cover_color,
                    final_mtime,
                )
            row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            if not row:
                raise errors.NotFoundError("not found")
            after = {k: row[k] for k in services.META_FIELDS}
            changed = [k for k in services.META_FIELDS if (before[k] or None) != (after[k] or None)]
    except BaseException:
        if persisted and persisted.created_path:
            persisted.created_path.unlink(missing_ok=True)
        raise
    if stale_cover is not None:
        stale_cover.unlink(missing_ok=True)
    return {"before": before, "after": after, "changed": changed}


async def refetch_book_cover(
    user: dict,
    book_id: int,
    *,
    force: bool = False,
    metadata_builder: MetadataBuilder | None = None,
) -> dict:
    """Re-fetch cover artwork for a book, respecting the ``cover`` field lock.

    Leaves an existing cover file untouched when no new cover is found; generates
    a deterministic SVG placeholder only when no cover exists on disk.
    """
    with db.conn() as con:
        b = dict(services.editable_book(con, book_id, user))
    locked = set(services.parse_locked_fields(b.get("locked_fields")))
    if "cover" in locked and not force:
        return {"updated": False, "locked": True}

    orig = _remetadata_orig_name(b, "")
    path = book_path(b["sha256"], b["ext"])
    meta = await _build_meta(metadata_builder, path, orig)

    with db.conn() as con:
        cur_row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not cur_row:
            raise errors.NotFoundError("not found")
        b = dict(cur_row)
    if not force and "cover" in services.parse_locked_fields(b.get("locked_fields")):
        return {"updated": False, "locked": True}

    cover_bytes = meta.get("cover")
    cover_ext = meta.get("cover_ext") or "jpg"
    if not cover_bytes:
        cur = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b.get("cover_ext") else None
        if cur and cur.exists():
            return {"updated": False}
        cover_bytes = metadata.generated_cover(b["title"], b["authors"], b["sha256"])
        cover_ext = "svg"

    persisted = await asyncio.to_thread(
        persist_cover_bytes,
        b["sha256"],
        cover_bytes,
        cover_ext,
        b.get("cover_ext"),
        b.get("cover_mtime"),
    )
    stale_cover: Path | None = None
    try:
        with db.conn() as con:
            cur_row = con.execute(
                "SELECT locked_fields, cover_ext, cover_mtime FROM books WHERE id=?",
                (book_id,),
            ).fetchone()
            if not cur_row:
                if persisted.created_path:
                    persisted.created_path.unlink(missing_ok=True)
                raise errors.NotFoundError("not found")
            if not force and "cover" in services.parse_locked_fields(cur_row["locked_fields"]):
                if persisted.created_path:
                    persisted.created_path.unlink(missing_ok=True)
                return {"updated": False, "locked": True}
            final_mtime = max(persisted.cover_mtime, (cur_row["cover_mtime"] or 0) + 1)
            if cur_row["cover_ext"] and cur_row["cover_ext"] != persisted.cover_ext:
                stale_cover = cover_path(b["sha256"], cur_row["cover_ext"], mkdir=False)
            _update_cover_columns(
                con,
                book_id,
                persisted.cover_ext,
                persisted.cover_color,
                final_mtime,
            )
    except BaseException:
        if persisted.created_path:
            persisted.created_path.unlink(missing_ok=True)
        raise
    if stale_cover is not None:
        stale_cover.unlink(missing_ok=True)
    return {"updated": True, "cover_ext": persisted.cover_ext}


async def upload_book_cover(
    user: dict,
    book_id: int,
    raw: bytes,
    *,
    max_bytes: int = webfetch.MAX_COVER_BYTES,
) -> dict:
    """Validate and persist a custom raster cover image for an editable book."""
    with db.conn() as con:
        b = dict(services.editable_book(con, book_id, user))
    if len(raw) > max_bytes:
        raise errors.ValidationError(
            f"cover exceeds maximum size ({max(1, max_bytes // (1024 * 1024))} MB)"
        )
    ext = metadata.image_kind(raw)
    if not ext:
        raise errors.ValidationError("unsupported image format (use JPEG, PNG, WebP, or GIF)")
    persisted = await asyncio.to_thread(
        persist_cover_bytes,
        b["sha256"],
        raw,
        ext,
        b.get("cover_ext"),
        b.get("cover_mtime"),
    )
    stale_cover: Path | None = None
    try:
        with db.conn() as con:
            cur_row = con.execute(
                "SELECT cover_ext, cover_mtime FROM books WHERE id=?",
                (book_id,),
            ).fetchone()
            if not cur_row:
                if persisted.created_path:
                    persisted.created_path.unlink(missing_ok=True)
                raise errors.NotFoundError("not found")
            final_mtime = max(persisted.cover_mtime, (cur_row["cover_mtime"] or 0) + 1)
            if cur_row["cover_ext"] and cur_row["cover_ext"] != persisted.cover_ext:
                stale_cover = cover_path(b["sha256"], cur_row["cover_ext"], mkdir=False)
            _update_cover_columns(
                con,
                book_id,
                persisted.cover_ext,
                persisted.cover_color,
                final_mtime,
            )
    except BaseException:
        if persisted.created_path:
            persisted.created_path.unlink(missing_ok=True)
        raise
    if stale_cover is not None:
        stale_cover.unlink(missing_ok=True)
    return {"ok": True, "cover_ext": persisted.cover_ext, "cover_v": final_mtime}


async def search_metadata_candidates(
    user: dict,
    book_id: int,
    *,
    query: str = "",
    isbn: str = "",
    candidate_searcher: CandidateSearcher | None = None,
) -> dict:
    """Search external metadata providers for a visible book."""
    with db.conn() as con:
        if not services.book_visible(con, user["id"], book_id):
            raise errors.NotFoundError("not found")
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not row:
            raise errors.NotFoundError("not found")
        b = dict(row)

    eff_query = (query or "").strip()
    if not eff_query:
        title = (b.get("title") or "").strip()
        authors = (b.get("authors") or "").strip()
        if title and title != "Unknown title":
            eff_query = f"{title} {authors}".strip()
    search_isbn = (isbn or "").strip() or ("" if (query or "").strip() else (b.get("isbn") or "").strip())
    searcher = candidate_searcher or metadata.search_candidates
    candidates = await searcher(eff_query, isbn=search_isbn)
    return {"candidates": candidates}


async def apply_metadata_changes(
    user: dict,
    book_id: int,
    *,
    fields: dict[str, Any] | None = None,
    cover_url: str | None = None,
    lock_applied: bool = False,
    cover_fetcher: CoverFetcher | None = None,
) -> dict:
    """Selectively apply metadata fields and/or a remote cover URL, optionally locking them."""
    norm_fields = services.normalize_book_fields(fields or {})
    url = (cover_url or "").strip()
    if not norm_fields and not url:
        raise errors.ValidationError("nothing to apply")

    with db.conn() as con:
        b = dict(services.editable_book(con, book_id, user))

    updates: dict[str, Any] = dict(norm_fields)
    cover_applied = False
    created_cover: Path | None = None
    if url:
        fetcher = cover_fetcher or default_cover_fetcher
        fetched = await fetcher(url)
        if not fetched:
            raise errors.ValidationError("could not fetch a valid cover image")
        img, img_ext = fetched
        with db.conn() as con:
            cur_row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            if not cur_row:
                raise errors.NotFoundError("not found")
            b = dict(cur_row)
        persisted = await asyncio.to_thread(
            persist_cover_bytes,
            b["sha256"],
            img,
            img_ext,
            b.get("cover_ext"),
            b.get("cover_mtime"),
        )
        created_cover = persisted.created_path
        updates["cover_ext"] = persisted.cover_ext
        updates["cover_color"] = persisted.cover_color
        updates["cover_mtime"] = persisted.cover_mtime
        cover_applied = True

    stale_cover: Path | None = None
    try:
        with db.conn() as con:
            cur_row = con.execute(
                "SELECT locked_fields, cover_ext, cover_mtime FROM books WHERE id=?",
                (book_id,),
            ).fetchone()
            if not cur_row:
                if created_cover:
                    created_cover.unlink(missing_ok=True)
                raise errors.NotFoundError("not found")
            if cover_applied:
                updates["cover_mtime"] = max(
                    updates["cover_mtime"], (cur_row["cover_mtime"] or 0) + 1
                )
                if cur_row["cover_ext"] and cur_row["cover_ext"] != updates["cover_ext"]:
                    stale_cover = cover_path(b["sha256"], cur_row["cover_ext"], mkdir=False)
            if lock_applied:
                locked = services.parse_locked_fields(cur_row["locked_fields"])
                for k in norm_fields:
                    if k in services.LOCKABLE_FIELDS and k not in locked:
                        locked.append(k)
                if cover_applied and "cover" not in locked:
                    locked.append("cover")
                updates["locked_fields"] = json.dumps(locked)
            if updates:
                sets = ", ".join(f"{k}=?" for k in updates)
                con.execute(f"UPDATE books SET {sets} WHERE id=?", (*updates.values(), book_id))
            row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            if not row:
                raise errors.NotFoundError("not found")
            out = services.with_cover_v([dict(row)])[0]
    except BaseException:
        if created_cover:
            created_cover.unlink(missing_ok=True)
        raise
    if stale_cover is not None:
        stale_cover.unlink(missing_ok=True)
    return out


def update_book_locks(user: dict, book_id: int, locked_fields: list[str]) -> dict:
    """Replace the book's locked field list (filtered to lockable fields and deduplicated)."""
    cleaned = [f for f in dict.fromkeys(locked_fields) if f in services.LOCKABLE_FIELDS]
    with db.conn() as con:
        services.editable_book(con, book_id, user)
        con.execute("UPDATE books SET locked_fields=? WHERE id=?", (json.dumps(cleaned), book_id))
    return {"locked_fields": cleaned}
