"""Transport-agnostic Download Queue operations below HTTP routes and MCP tools.

Zero FastAPI imports — raises plain app.errors.* exceptions mapped once at the HTTP edge.
"""
import json
from datetime import datetime, timedelta, timezone

from . import db, errors, metadata
from .sources import registry

# Per-source last-claimed user_id for fair household round-robin claiming on
# quota-limited Book Sources (ADR 0003).
_rr_last_user: dict[str, int] = {}


def reset_round_robin() -> None:
    """Clear per-source round-robin cursor state."""
    _rr_last_user.clear()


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


def _is_book_on_active_shelf(con, user_id: int, book_id: str) -> bool:
    row = con.execute(
        """SELECT 1 FROM books b
           WHERE (
               b.zlib_id = ?
               OR (b.md5 IS NOT NULL AND b.md5 != '' AND b.md5 = LOWER(?))
           )
           AND EXISTS (
               SELECT 1 FROM user_books ub
               WHERE ub.user_id = ? AND ub.book_id = b.id AND ub.deleted_at IS NULL
           )
           LIMIT 1""",
        (book_id, book_id, user_id),
    ).fetchone()
    return row is not None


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
        row = con.execute(
            "SELECT * FROM download_jobs WHERE user_id=? AND source=? AND zlib_id=?",
            (user_id, adapter.id, bid),
        ).fetchone()
        if row is None:
            # Repair an existing non-active row from a retired source (e.g. 'annas')
            # instead of leaving an orphaned duplicate row behind.
            retired = con.execute(
                "SELECT * FROM download_jobs WHERE user_id=? AND zlib_id=? "
                "AND status NOT IN ('downloading','processing') ORDER BY id DESC",
                (user_id, bid),
            ).fetchall()
            row = next((r for r in retired if registry.get(r["source"]) is None), None)
        if row is None:
            con.execute(
                """INSERT OR IGNORE INTO download_jobs
                   (user_id, zlib_id, title, authors, cover_url, ext, size_text, source, meta_json)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (user_id, bid, name, authors, cover, ext, size, adapter.id, meta_json),
            )
            row = con.execute(
                "SELECT * FROM download_jobs WHERE user_id=? AND source=? AND zlib_id=?",
                (user_id, adapter.id, bid),
            ).fetchone()
        elif row["status"] not in ("downloading", "processing"):
            should_reset = (
                row["source"] != adapter.id
                or registry.get(row["source"]) is None
                or row["status"] == "canceled"
                or (row["status"] == "done" and not _is_book_on_active_shelf(con, user_id, bid))
            )
            if should_reset:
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


def claim_next_job(source_id: str | None = None, *, round_robin: bool = False) -> dict | None:
    """Atomically claim the next due job (optionally scoped to ``source_id``).

    When ``round_robin=True``, rotates across distinct users with eligible jobs
    after the last-served user for that source so one user's bulk queue cannot
    starve the household on quota-limited sources (ADR 0003).
    Also reclaims stale ``downloading``/``processing`` jobs older than 15 min.
    """
    now = now_str()
    stale_before = now_str(-15)
    with db.conn() as con:
        if source_id is not None:
            rows = con.execute(
                """SELECT * FROM download_jobs
                   WHERE source = ?
                     AND ((status IN ('queued','waiting_quota')
                           AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                          OR (status IN ('downloading','processing') AND updated_at < ?))
                   ORDER BY id""",
                (source_id, now, stale_before),
            ).fetchall()
        else:
            rows = con.execute(
                """SELECT * FROM download_jobs
                   WHERE (status IN ('queued','waiting_quota')
                          AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                      OR (status IN ('downloading','processing') AND updated_at < ?)
                   ORDER BY id""",
                (now, stale_before),
            ).fetchall()
        if not rows:
            return None
        remaining = list(rows)
        while remaining:
            chosen = remaining[0]
            pick_uid = None
            if round_robin and source_id is not None:
                first_by_user: dict[int, object] = {}
                for r in remaining:
                    uid = int(r["user_id"])
                    if uid not in first_by_user:
                        first_by_user[uid] = r
                user_ids = sorted(first_by_user)
                last_uid = _rr_last_user.get(source_id)
                if last_uid is not None and len(user_ids) > 1:
                    next_uids = [u for u in user_ids if u > last_uid]
                    pick_uid = next_uids[0] if next_uids else user_ids[0]
                else:
                    pick_uid = user_ids[0]
                chosen = first_by_user[pick_uid]
            cur = con.execute(
                """UPDATE download_jobs SET status='downloading', updated_at=?
                   WHERE id=?
                     AND ((status IN ('queued','waiting_quota')
                           AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                          OR (status IN ('downloading','processing') AND updated_at < ?))""",
                (now, chosen["id"], now, stale_before),
            )
            if cur.rowcount == 1:
                if pick_uid is not None and source_id is not None:
                    _rr_last_user[source_id] = pick_uid
                return dict(chosen)
            remaining = [r for r in remaining if r["id"] != chosen["id"]]
        return None


def is_job_canceled(job_id: int) -> bool:
    """Return True if ``job_id`` has been marked canceled."""
    with db.conn() as con:
        row = con.execute("SELECT status FROM download_jobs WHERE id=?", (job_id,)).fetchone()
    return bool(row and row["status"] == "canceled")


def cancel_queue_job(user_id: int, job_id: int) -> dict:
    """Cancel a queued, waiting, downloading, or processing job."""
    with db.conn() as con:
        row = con.execute(
            "SELECT status FROM download_jobs WHERE id=? AND user_id=?",
            (job_id, user_id),
        ).fetchone()
        if not row:
            raise errors.NotFoundError("not found")
        if row["status"] in ("done", "failed", "canceled"):
            raise errors.ValidationError("job is already finished")
        con.execute(
            "UPDATE download_jobs SET status='canceled', error='', bytes_done=NULL, "
            "bytes_total=NULL, next_attempt_at=NULL, updated_at=? WHERE id=?",
            (now_str(), job_id),
        )
    return {"ok": True, "status": "canceled"}


def clear_queue_jobs(user_id: int, status: str) -> dict:
    """Bulk-delete finished jobs for ``user_id`` matching ``status``."""
    norm = (status or "").strip().lower()
    if norm == "completed":
        norm = "done"
    if norm not in ("done", "failed", "canceled"):
        raise errors.ValidationError("status must be one of: done, completed, failed, canceled")
    with db.conn() as con:
        cur = con.execute(
            "DELETE FROM download_jobs WHERE user_id=? AND status=?",
            (user_id, norm),
        )
    return {"ok": True, "deleted": cur.rowcount}


def retry_all_failed(user_id: int) -> dict:
    """Re-queue all failed jobs for ``user_id`` whose source is still registered."""
    live_sources = registry.ids()
    if not live_sources:
        return {"ok": True, "retried": 0}
    ph = ", ".join("?" for _ in live_sources)
    with db.conn() as con:
        cur = con.execute(
            f"""UPDATE download_jobs
                SET status='queued', error='', attempts=0,
                    bytes_done=NULL, bytes_total=NULL, next_attempt_at=NULL, updated_at=?
                WHERE user_id=? AND status='failed' AND source IN ({ph})""",
            (now_str(), user_id, *live_sources),
        )
    return {"ok": True, "retried": cur.rowcount}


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
        if row["status"] not in ("failed", "canceled"):
            raise errors.ValidationError("only failed or canceled jobs can be retried")
        con.execute(
            "UPDATE download_jobs SET status='queued', error='', attempts=0, "
            "bytes_done=NULL, bytes_total=NULL, next_attempt_at=NULL, updated_at=? "
            "WHERE id=?",
            (now_str(), job_id),
        )
    return {"ok": True}
