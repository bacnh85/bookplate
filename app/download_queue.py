"""Transport-agnostic Download Queue operations below HTTP routes and MCP tools.

Zero FastAPI imports — raises plain app.errors.* exceptions mapped once at the HTTP edge.
"""
import json
from datetime import datetime, timedelta, timezone

from . import db, errors, metadata
from .sources import registry


def now_str(offset_min: int = 0) -> str:
    """UTC timestamp matching sqlite datetime('now') format, for string compares."""
    dt = datetime.now(timezone.utc) + timedelta(minutes=offset_min)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def check_queue_ext(ext: str) -> str:
    """Queue only formats the reader can open. An empty extension is allowed —
    the real format is only known once the file lands (validated in _run_job)."""
    eff = (ext or "").lower().strip()
    if eff and eff not in metadata.EXTS:
        raise errors.ValidationError(
            f"unsupported format '{eff}', allowed: {', '.join(sorted(metadata.EXTS))}"
        )
    return eff


def pack_job_meta(
    *,
    isbn: str = "",
    year: str = "",
    language: str = "",
    publisher: str = "",
    description: str = "",
) -> str:
    extra = {}
    for k, raw in (
        ("isbn", isbn),
        ("year", year),
        ("language", language),
        ("publisher", publisher),
        ("description", description),
    ):
        val = (raw or "").strip()
        if val:
            extra[k] = val[: 1000 if k == "description" else 200]
    return json.dumps(extra) if extra else ""


def enqueue_for_source(
    user_id: int,
    source_id: str,
    *,
    book_id: str,
    name: str = "",
    authors: str = "",
    cover: str = "",
    extension: str = "",
    size: str = "",
    isbn: str = "",
    year: str = "",
    language: str = "",
    publisher: str = "",
    description: str = "",
) -> dict:
    adapter = registry.get(source_id)
    if adapter is None:
        raise errors.NotFoundError(f"unknown source '{source_id}'")
    try:
        bid = adapter.validate_id(book_id)
    except ValueError as exc:
        raise errors.ValidationError(str(exc)) from exc
    ext = check_queue_ext(extension)
    meta_json = pack_job_meta(
        isbn=isbn,
        year=year,
        language=language,
        publisher=publisher,
        description=description,
    )
    with db.conn() as con:
        con.execute(
            """INSERT OR IGNORE INTO download_jobs
               (user_id, zlib_id, title, authors, cover_url, ext, size_text, source, meta_json)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (user_id, bid, name, authors, cover, ext, size, adapter.id, meta_json),
        )
        row = con.execute(
            "SELECT * FROM download_jobs WHERE user_id=? AND zlib_id=?",
            (user_id, bid),
        ).fetchone()
        if (
            row
            and row["status"] not in ("downloading", "processing")
            and (row["source"] != adapter.id or registry.get(row["source"]) is None)
        ):
            con.execute(
                """UPDATE download_jobs
                   SET source=?, title=?, authors=?, cover_url=?, ext=?, size_text=?, meta_json=?,
                       status='queued', error='', attempts=0, bytes_done=NULL, bytes_total=NULL,
                       next_attempt_at=NULL, updated_at=?
                   WHERE id=?""",
                (adapter.id, name, authors, cover, ext, size, meta_json, now_str(), row["id"]),
            )
            row = con.execute("SELECT * FROM download_jobs WHERE id=?", (row["id"],)).fetchone()
    return dict(row)


def list_queue(user_id: int) -> list[dict]:
    # Limits are NOT included: the frontend fetches /api/zlib/limits once per
    # dialog open — calling the zlib CLI on every 3s poll would spawn a process
    # per poll.
    # in_library/book_id: did this store item already land on the user's shelf?
    # Cross-check both books.zlib_id and books.md5.
    with db.conn() as con:
        jobs = [
            dict(r)
            for r in con.execute(
                """SELECT j.*,
                          (SELECT b.id FROM books b
                           WHERE (
                               b.zlib_id = j.zlib_id
                               OR (b.md5 IS NOT NULL AND b.md5 != '' AND b.md5 = LOWER(j.zlib_id))
                           )
                           AND EXISTS (SELECT 1 FROM user_books ub
                                       WHERE ub.user_id = j.user_id AND ub.book_id = b.id AND ub.deleted_at IS NULL)
                           LIMIT 1) AS book_id
                   FROM download_jobs j
                   WHERE j.user_id=? ORDER BY j.id DESC LIMIT 200""",
                (user_id,),
            )
        ]
    for j in jobs:
        j["in_library"] = 1 if j.get("book_id") is not None else 0
    return jobs


def remove_queue_job(user_id: int, job_id: int) -> dict:
    with db.conn() as con:
        # Atomic: a job claimed by the worker between check and delete must not
        # be removed mid-download (else quota is spent for a book nobody sees).
        cur = con.execute(
            "DELETE FROM download_jobs WHERE id=? AND user_id=? "
            "AND status NOT IN ('downloading','processing')",
            (job_id, user_id),
        )
        if cur.rowcount == 0:
            row = con.execute(
                "SELECT 1 FROM download_jobs WHERE id=? AND user_id=?",
                (job_id, user_id),
            ).fetchone()
            if not row:
                raise errors.NotFoundError("not found")
            raise errors.ConflictError("download in progress")
    return {"ok": True}


def retry_queue_job(user_id: int, job_id: int) -> dict:
    with db.conn() as con:
        row = con.execute(
            "SELECT status FROM download_jobs WHERE id=? AND user_id=?",
            (job_id, user_id),
        ).fetchone()
        if not row:
            raise errors.NotFoundError("not found")
        if row["status"] != "failed":
            raise errors.ValidationError("only failed jobs can be retried")
        con.execute(
            "UPDATE download_jobs SET status='queued', error='', attempts=0, "
            "bytes_done=NULL, bytes_total=NULL, next_attempt_at=NULL, updated_at=? "
            "WHERE id=?",
            (now_str(), job_id),
        )
    return {"ok": True}
