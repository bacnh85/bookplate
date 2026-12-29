"""Transport-agnostic Reading Activity domain module.

Owns Reading Progress, Reading Sessions, Reading Status metadata, read-log
reread counts, imported metadata merges, and unified reading stats/goals.
Has zero FastAPI or HTTP dependencies (imports only stdlib and ``app.db``).
"""
from __future__ import annotations

import math
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from . import db, errors

VALID_STATUSES = ("want", "reading", "read", "dnf")
VALID_LOCATOR_MODES = ("replace", "preserve_epub_cfi", "keep_existing")
VALID_STATUS_HINTS = ("ReadyToRead", "Reading", "Finished")
META_FIELDS = (
    "status",
    "rating",
    "started_at",
    "finished_at",
    "review",
    "tags",
    "reread_count",
)
IDLE_SESSION_CAP_MINUTES = 30.0


class ReadingActivityError(errors.DomainError):
    """Base domain error for Reading Activity operations."""


class BookNotVisibleError(ReadingActivityError, errors.NotFoundError):
    """Raised when the target book does not exist or is not visible to the user."""


class EmptyUpdateError(ReadingActivityError, errors.ValidationError):
    """Raised when a metadata update provides no fields to change."""


class ReadLogNotFoundError(ReadingActivityError, errors.NotFoundError):
    """Raised when a reading log entry does not exist for the user and book."""


@dataclass(frozen=True)
class ScrobblePayload:
    """Structured Hardcover scrobble event emitted when status/rating/dates change."""

    user_id: int
    book: dict[str, Any]
    meta: dict[str, Any]


@dataclass(frozen=True)
class ProgressResult:
    """Result returned by :func:`record_progress`."""

    pct: int
    cfi: str
    updated_at: str
    session_logged: bool
    status: str | None
    scrobble: ScrobblePayload | None


@dataclass(frozen=True)
class MetaUpdateResult:
    """Result returned by :func:`update_book_meta`."""

    meta: dict[str, Any]
    changed: bool
    scrobble: ScrobblePayload | None


class _UnsetType:
    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _UnsetType()


def normalize_tags(raw: str | None) -> str:
    """Split comma-separated tags, collapse spaces, deduplicate case-insensitively."""
    if not raw:
        return ""
    seen: set[str] = set()
    out: list[str] = []
    for part in str(raw).split(","):
        tag = " ".join(part.split())
        if not tag:
            continue
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            out.append(tag)
    return ", ".join(out)


def normalize_rating(val: float | int | None) -> float | int | None:
    """Normalize rating: None/0 -> None, whole numbers -> int, half-stars -> float."""
    if val is None:
        return None
    f = float(val)
    if f <= 0:
        return None
    return int(f) if f.is_integer() else round(f, 1)


def validate_half_star(v: float | None) -> float | None:
    """Validate optional 0..5 rating in 0.5 increments."""
    if v is None:
        return None
    if not math.isfinite(v) or v < 0 or v > 5 or round(v * 2) != v * 2:
        raise ValueError("rating must be between 0 and 5 in 0.5 increments")
    return v


def validate_iso_date(v: str | None) -> str | None:
    """Validate optional YYYY-MM-DD date string; empty string normalizes to None."""
    if v is None:
        return None
    s = v.strip()
    if not s:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise ValueError("date must be YYYY-MM-DD")
    datetime.strptime(s, "%Y-%m-%d")
    return s


@contextmanager
def _use_conn(con: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
    if con is not None:
        yield con
        return
    with db.conn() as managed:
        yield managed


def book_visible(con: sqlite3.Connection, user_id: int, book_id: int) -> sqlite3.Row | None:
    """Return a row if book_id is visible to user_id via shelf, direct share, or shared collection,
    excluding books the sharer or collection owner currently holds in Trash."""
    return con.execute(
        "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL "
        "UNION SELECT 1 FROM shares s WHERE s.to_user=? AND s.book_id=? "
        "AND NOT EXISTS (SELECT 1 FROM user_books ub_s "
        "WHERE ub_s.user_id=s.from_user AND ub_s.book_id=s.book_id AND ub_s.deleted_at IS NOT NULL) "
        "UNION SELECT 1 FROM collection_books cb "
        "JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
        "JOIN collections c_s ON c_s.id=cb.collection_id "
        "WHERE cs.to_user=? AND cb.book_id=? "
        "AND NOT EXISTS (SELECT 1 FROM user_books ub_c "
        "WHERE ub_c.user_id=c_s.user_id AND ub_c.book_id=cb.book_id AND ub_c.deleted_at IS NOT NULL)",
        (user_id, book_id, user_id, book_id, user_id, book_id),
    ).fetchone()


def _read_meta_row(
    con: sqlite3.Connection,
    user_id: int,
    book_id: int,
) -> tuple[sqlite3.Row | None, dict[str, Any]]:
    row = con.execute(
        """SELECT status, rating, started_at, finished_at, review, tags, reread_count
           FROM user_book_meta WHERE user_id=? AND book_id=?""",
        (user_id, book_id),
    ).fetchone()
    values: dict[str, Any] = {
        "status": row["status"] if row else None,
        "rating": normalize_rating(row["rating"]) if row else None,
        "started_at": row["started_at"] if row else None,
        "finished_at": row["finished_at"] if row else None,
        "review": (row["review"] or "") if row else "",
        "tags": (row["tags"] or "") if row else "",
        "reread_count": (row["reread_count"] or 0) if row else 0,
    }
    return row, values


def _upsert_meta_row(
    con: sqlite3.Connection,
    user_id: int,
    book_id: int,
    *,
    status: str | None,
    rating: float | int | None,
    started_at: str | None,
    finished_at: str | None,
    review: str,
    tags: str,
    reread_count: int,
) -> None:
    con.execute(
        """INSERT INTO user_book_meta(
             user_id, book_id, status, rating, started_at, finished_at,
             review, tags, reread_count, updated_at
           )
           VALUES(?,?,?,?,?,?,?,?,?,datetime('now'))
           ON CONFLICT(user_id, book_id) DO UPDATE SET
             status=excluded.status,
             rating=excluded.rating,
             started_at=excluded.started_at,
             finished_at=excluded.finished_at,
             review=excluded.review,
             tags=excluded.tags,
             reread_count=excluded.reread_count,
             updated_at=datetime('now')""",
        (
            user_id,
            book_id,
            status,
            rating,
            started_at,
            finished_at,
            review,
            tags,
            reread_count,
        ),
    )


def _validate_reread_count(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise errors.ValidationError("reread_count must be a non-negative integer")
    if val < 0 or val > 500:
        raise errors.ValidationError("reread_count must be between 0 and 500")
    return val


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


MAX_SESSION_MINUTES = 1440.0


def _parse_ts(ts: str | None) -> float:
    """Parse SQLite UTC ('YYYY-MM-DD HH:MM:SS') or ISO-8601 UTC timestamp -> epoch seconds."""
    if not ts:
        return time.time()
    s = str(ts).strip().replace(" ", "T")
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return time.time()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_client_ts(raw: str | None) -> tuple[float, str] | None:
    """Validate and parse an optional client_ts -> (epoch_sec, SQLite UTC string)."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 64:
        raise errors.ValidationError("client_ts must be a valid timestamp (max 64 characters)")
    s = raw.strip().replace(" ", "T")
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise errors.ValidationError("invalid client_ts") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M:%S")


def _merge_locator(existing_cfi: str | None, incoming_cfi: str | None, locator_mode: str) -> str:
    existing = existing_cfi or ""
    incoming = "" if incoming_cfi is None else incoming_cfi
    if locator_mode == "replace":
        return incoming
    if locator_mode == "preserve_epub_cfi":
        if incoming and (not existing or not existing.startswith("epubcfi(")):
            return incoming
        return existing
    # keep_existing
    return existing


def _resolve_pct(
    pct: int | float | None,
    existing_pct: int | None,
    status_hint: str | None,
) -> int:
    if pct is None:
        if status_hint == "Finished":
            return 100
        return existing_pct if existing_pct is not None else 0
    if isinstance(pct, bool):
        raise errors.ValidationError("invalid pct")
    try:
        pct_val = float(pct)
    except (TypeError, ValueError, OverflowError) as exc:
        raise errors.ValidationError("invalid pct") from exc
    if not math.isfinite(pct_val):
        raise errors.ValidationError("pct must be finite")
    return max(0, min(100, round(pct_val)))


def _resolve_session_minutes(prev_updated_at: str | None, session_minutes: float | None) -> float:
    if session_minutes is not None:
        return round(float(session_minutes), 2)
    elapsed = (time.time() - _parse_ts(prev_updated_at)) / 60.0
    return round(min(IDLE_SESSION_CAP_MINUTES, max(0.0, elapsed)), 2)


def _resolve_progress_status(
    cur_status: str | None,
    pct: int,
    status_hint: str | None,
) -> str | None:
    if status_hint == "Finished":
        return "read" if cur_status in (None, "reading", "want") else None
    if pct >= 100:
        return "read" if cur_status in (None, "reading") else None
    if status_hint == "Reading" or 0 < pct < 100:
        return "reading" if cur_status is None else None
    if status_hint == "ReadyToRead":
        return "want" if cur_status is None else None
    return None


def _build_scrobble(
    user_id: int,
    book_row: sqlite3.Row | None,
    *,
    status: str | None,
    rating: float | int | None,
    started_at: str | None,
    finished_at: str | None,
) -> ScrobblePayload | None:
    if book_row is None:
        return None
    return ScrobblePayload(
        user_id=user_id,
        book={
            "id": book_row["id"],
            "title": book_row["title"],
            "authors": book_row["authors"],
            "isbn": book_row["isbn"],
        },
        meta={
            "status": status,
            "rating": normalize_rating(rating),
            "started_at": started_at,
            "finished_at": finished_at,
        },
    )


def record_progress(
    user_id: int,
    book_id: int,
    pct: int | float | None,
    *,
    cfi: str | None = "",
    locator_mode: str = "replace",
    status_hint: str | None = None,
    session_minutes: float | None = None,
    client_ts: str | None = None,
    con: sqlite3.Connection | None = None,
) -> ProgressResult:
    """Record Reading Progress, optional Reading Session, and status transitions."""
    if cfi is not None and len(str(cfi)) > 512:
        raise errors.ValidationError("cfi must be at most 512 characters")
    if locator_mode not in VALID_LOCATOR_MODES:
        raise errors.ValidationError(f"invalid locator_mode: {locator_mode!r}")
    if status_hint is not None and status_hint not in VALID_STATUS_HINTS:
        raise errors.ValidationError(f"invalid status_hint: {status_hint!r}")
    sm: float | None = None
    if session_minutes is not None:
        if isinstance(session_minutes, bool):
            raise errors.ValidationError("invalid session_minutes")
        try:
            sm = float(session_minutes)
        except (TypeError, ValueError, OverflowError) as exc:
            raise errors.ValidationError("invalid session_minutes") from exc
        if not math.isfinite(sm) or sm < 0 or sm > MAX_SESSION_MINUTES:
            raise errors.ValidationError("session_minutes must be finite and between 0 and 1440")
    parsed_ts = _parse_client_ts(client_ts)
    with _use_conn(con) as active_con:
        if not book_visible(active_con, user_id, book_id):
            raise BookNotVisibleError(f"book {book_id} not visible to user {user_id}")
        prev = active_con.execute(
            "SELECT cfi, pct, updated_at FROM reading_progress WHERE user_id=? AND book_id=?",
            (user_id, book_id),
        ).fetchone()
        clamped_pct = _resolve_pct(pct, prev["pct"] if prev else None, status_hint)
        existing_cfi = prev["cfi"] if prev else ""
        incoming_cfi = "" if cfi is None else cfi
        new_cfi = _merge_locator(existing_cfi, incoming_cfi, locator_mode)

        is_stale = bool(
            parsed_ts is not None
            and prev is not None
            and parsed_ts[0] < _parse_ts(prev["updated_at"])
        )

        # Always preserve explicitly reported offline session minutes, even if
        # progress position is older than server state or pct did not advance.
        session_logged = False
        if sm is not None and sm > 0:
            active_con.execute(
                """INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes)
                   VALUES(?,?,?,?,?)""",
                (user_id, book_id, prev["pct"] if prev else clamped_pct, clamped_pct, round(sm, 2)),
            )
            session_logged = True
        elif not is_stale and prev is not None and clamped_pct > prev["pct"]:
            mins = _resolve_session_minutes(prev["updated_at"], sm)
            active_con.execute(
                """INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes)
                   VALUES(?,?,?,?,?)""",
                (user_id, book_id, prev["pct"], clamped_pct, mins),
            )
            session_logged = True

        if is_stale:
            _, old = _read_meta_row(active_con, user_id, book_id)
            return ProgressResult(
                pct=prev["pct"],
                cfi=prev["cfi"],
                updated_at=prev["updated_at"],
                session_logged=session_logged,
                status=old["status"],
                scrobble=None,
            )

        if parsed_ts is not None:
            active_con.execute(
                """INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(user_id, book_id)
                   DO UPDATE SET cfi=excluded.cfi, pct=excluded.pct,
                                 updated_at=excluded.updated_at""",
                (user_id, book_id, new_cfi, clamped_pct, parsed_ts[1]),
            )
        else:
            active_con.execute(
                """INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at)
                   VALUES(?,?,?,?,datetime('now'))
                   ON CONFLICT(user_id, book_id)
                   DO UPDATE SET cfi=excluded.cfi, pct=excluded.pct,
                                 updated_at=datetime('now')""",
                (user_id, book_id, new_cfi, clamped_pct),
            )
        _, old = _read_meta_row(active_con, user_id, book_id)
        cur_status = old["status"]
        cur_started = old["started_at"]
        cur_finished = old["finished_at"]
        cur_rating = old["rating"]

        target_status = _resolve_progress_status(cur_status, clamped_pct, status_hint)

        new_status = target_status if target_status is not None else cur_status
        new_started = cur_started
        new_finished = cur_finished
        today = _utc_today()
        if new_status == "reading" and cur_status != "reading" and not new_started:
            new_started = today
        if new_status == "read" and cur_status != "read" and not new_finished:
            new_finished = today

        scrobble: ScrobblePayload | None = None
        if new_status != cur_status or new_started != cur_started or new_finished != cur_finished:
            _upsert_meta_row(
                active_con,
                user_id,
                book_id,
                status=new_status,
                rating=cur_rating,
                started_at=new_started,
                finished_at=new_finished,
                review=old["review"],
                tags=old["tags"],
                reread_count=old["reread_count"],
            )
            book_row = active_con.execute(
                "SELECT id, title, authors, isbn FROM books WHERE id=?", (book_id,)
            ).fetchone()
            scrobble = _build_scrobble(
                user_id,
                book_row,
                status=new_status,
                rating=cur_rating,
                started_at=new_started,
                finished_at=new_finished,
            )

        ts = active_con.execute(
            "SELECT updated_at FROM reading_progress WHERE user_id=? AND book_id=?",
            (user_id, book_id),
        ).fetchone()["updated_at"]
    return ProgressResult(
        pct=clamped_pct,
        cfi=new_cfi,
        updated_at=ts,
        session_logged=session_logged,
        status=new_status,
        scrobble=scrobble,
    )


def update_book_meta(
    user_id: int,
    book_id: int,
    *,
    status: Any = UNSET,
    rating: Any = UNSET,
    started_at: Any = UNSET,
    finished_at: Any = UNSET,
    review: Any = UNSET,
    tags: Any = UNSET,
    reread_count: Any = UNSET,
    con: sqlite3.Connection | None = None,
) -> MetaUpdateResult:
    """Update explicit Reading Status / journal metadata fields for a visible book."""
    provided: set[str] = set()
    if status is not UNSET:
        if status is not None and status not in VALID_STATUSES:
            raise errors.ValidationError(f"invalid status: {status!r}")
        provided.add("status")
    if rating is not UNSET:
        try:
            validated_rating = validate_half_star(rating)
        except ValueError as exc:
            raise errors.ValidationError(str(exc)) from exc
        provided.add("rating")
    else:
        validated_rating = None
    if started_at is not UNSET:
        try:
            validated_started = validate_iso_date(started_at)
        except ValueError as exc:
            raise errors.ValidationError(str(exc)) from exc
        provided.add("started_at")
    else:
        validated_started = None
    if finished_at is not UNSET:
        try:
            validated_finished = validate_iso_date(finished_at)
        except ValueError as exc:
            raise errors.ValidationError(str(exc)) from exc
        provided.add("finished_at")
    else:
        validated_finished = None
    if review is not UNSET:
        cleaned_review = "" if review is None else str(review)
        if len(cleaned_review) > 8000:
            raise errors.ValidationError("review must be at most 8000 characters")
        provided.add("review")
    else:
        cleaned_review = ""
    if tags is not UNSET:
        if tags is not None and len(str(tags)) > 1000:
            raise errors.ValidationError("tags must be at most 1000 characters")
        cleaned_tags = normalize_tags(tags)
        provided.add("tags")
    else:
        cleaned_tags = ""
    if reread_count is not UNSET:
        cleaned_reread = 0 if reread_count is None else _validate_reread_count(reread_count)
        provided.add("reread_count")
    else:
        cleaned_reread = 0

    if not provided:
        raise EmptyUpdateError("nothing to update")

    with _use_conn(con) as active_con:
        if not book_visible(active_con, user_id, book_id):
            raise BookNotVisibleError(f"book {book_id} not visible to user {user_id}")
        book_row = active_con.execute(
            "SELECT id, title, authors, isbn FROM books WHERE id=?", (book_id,)
        ).fetchone()
        existing, old = _read_meta_row(active_con, user_id, book_id)
        old_status = old["status"]
        old_rating = old["rating"]
        old_started = old["started_at"]
        old_finished = old["finished_at"]
        old_review = old["review"]
        old_tags = old["tags"]
        old_reread = old["reread_count"]

        new_status = status if "status" in provided else old_status
        new_rating = normalize_rating(validated_rating) if "rating" in provided else old_rating
        new_started = validated_started if "started_at" in provided else old_started
        new_finished = validated_finished if "finished_at" in provided else old_finished
        new_review = cleaned_review if "review" in provided else old_review
        new_tags = cleaned_tags if "tags" in provided else old_tags
        new_reread = cleaned_reread if "reread_count" in provided else old_reread

        today = _utc_today()
        if (
            "status" in provided
            and new_status == "reading"
            and old_status != "reading"
            and "started_at" not in provided
            and not new_started
        ):
            new_started = today
        if (
            "status" in provided
            and new_status == "read"
            and old_status != "read"
            and "finished_at" not in provided
            and not new_finished
        ):
            new_finished = today

        scrobble_changed = (
            new_status != old_status
            or new_rating != old_rating
            or new_started != old_started
            or new_finished != old_finished
        )
        changed = (
            existing is None
            or scrobble_changed
            or new_review != old_review
            or new_tags != old_tags
            or new_reread != old_reread
        )
        if changed:
            _upsert_meta_row(
                active_con,
                user_id,
                book_id,
                status=new_status,
                rating=new_rating,
                started_at=new_started,
                finished_at=new_finished,
                review=new_review,
                tags=new_tags,
                reread_count=new_reread,
            )
        scrobble = (
            _build_scrobble(
                user_id,
                book_row,
                status=new_status,
                rating=new_rating,
                started_at=new_started,
                finished_at=new_finished,
            )
            if scrobble_changed
            else None
        )
    return MetaUpdateResult(
        meta={
            "status": new_status,
            "rating": new_rating,
            "started_at": new_started,
            "finished_at": new_finished,
            "review": new_review,
            "tags": new_tags,
            "reread_count": new_reread,
        },
        changed=changed,
        scrobble=scrobble,
    )


def merge_imported_meta(
    user_id: int,
    book_id: int,
    *,
    status: str | None = None,
    rating: float | int | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    review: str = "",
    tags: str = "",
    reread_count: int = 0,
    con: sqlite3.Connection | None = None,
) -> bool:
    """Merge imported reading metadata (Goodreads/StoryGraph/Calibre) into user_book_meta.

    Unlike interactive updates, historical ``read`` rows without a finish date do
    NOT auto-fill today's UTC date, and no-op merges skip writing so ``updated_at``
    is not bumped. Returns ``True`` when a row was inserted or modified.
    """
    if status is not None and status not in VALID_STATUSES:
        raise errors.ValidationError(f"invalid status: {status!r}")
    try:
        norm_in_rating = (
            None if rating is None else normalize_rating(validate_half_star(float(rating)))
        )
        val_started = validate_iso_date(started_at)
        val_finished = validate_iso_date(finished_at)
    except ValueError as exc:
        raise errors.ValidationError(str(exc)) from exc
    cleaned_reread = _validate_reread_count(reread_count)

    with _use_conn(con) as active_con:
        existing, old = _read_meta_row(active_con, user_id, book_id)
        old_status = old["status"]
        old_rating = old["rating"]
        old_started = old["started_at"]
        old_finished = old["finished_at"]
        old_review = old["review"]
        old_tags = old["tags"]
        old_reread = old["reread_count"]

        new_status = status if status is not None else old_status
        new_rating = norm_in_rating if norm_in_rating is not None else old_rating
        new_started = val_started if val_started is not None else old_started
        new_finished = val_finished if val_finished is not None else old_finished
        review_str = (review or "").strip()
        new_review = review_str[:8000] if review_str else old_review
        tags_str = (tags or "").strip()
        merged_tags = normalize_tags(f"{old_tags}, {tags_str}") if tags_str else old_tags
        new_reread = max(old_reread, cleaned_reread)

        changed = (
            existing is None
            or new_status != old_status
            or new_rating != old_rating
            or new_started != old_started
            or new_finished != old_finished
            or new_review != old_review
            or merged_tags != old_tags
            or new_reread != old_reread
        )
        if changed:
            _upsert_meta_row(
                active_con,
                user_id,
                book_id,
                status=new_status,
                rating=new_rating,
                started_at=new_started,
                finished_at=new_finished,
                review=new_review,
                tags=merged_tags,
                reread_count=new_reread,
            )
    return changed


def list_read_logs(
    user_id: int,
    book_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Return read-log entries for a visible book ordered newest-first."""
    with _use_conn(con) as active_con:
        if not book_visible(active_con, user_id, book_id):
            raise BookNotVisibleError(f"book {book_id} not visible to user {user_id}")
        rows = active_con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log
               WHERE user_id=? AND book_id=?
               ORDER BY COALESCE(finished_at, started_at, created_at) DESC, id DESC""",
            (user_id, book_id),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["rating"] = normalize_rating(d.get("rating"))
        out.append(d)
    return out


def create_read_log(
    user_id: int,
    book_id: int,
    *,
    started_at: str | None = None,
    finished_at: str | None = None,
    rating: float | None = None,
    notes: str = "",
    con: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Insert a read-log entry and update user_book_meta.reread_count invariants."""
    try:
        val_started = validate_iso_date(started_at)
        val_finished = validate_iso_date(finished_at)
        val_rating = validate_half_star(rating)
    except ValueError as exc:
        raise errors.ValidationError(str(exc)) from exc
    norm_rating = normalize_rating(val_rating)
    cleaned_notes = (notes or "").strip()
    if len(cleaned_notes) > 4000:
        raise errors.ValidationError("notes must be at most 4000 characters")

    with _use_conn(con) as active_con:
        if not book_visible(active_con, user_id, book_id):
            raise BookNotVisibleError(f"book {book_id} not visible to user {user_id}")
        existing_count = active_con.execute(
            "SELECT COUNT(*) c FROM reading_log WHERE user_id=? AND book_id=?",
            (user_id, book_id),
        ).fetchone()["c"]
        meta_row = active_con.execute(
            "SELECT status, reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
            (user_id, book_id),
        ).fetchone()
        cur = active_con.execute(
            """INSERT INTO reading_log(user_id, book_id, started_at, finished_at, rating, notes)
               VALUES(?,?,?,?,?,?)""",
            (user_id, book_id, val_started, val_finished, norm_rating, cleaned_notes),
        )
        cur_status = meta_row["status"] if meta_row else None
        cur_reread = (meta_row["reread_count"] or 0) if meta_row else 0
        if existing_count >= 1 or cur_status == "read":
            new_reread = cur_reread + 1
            active_con.execute(
                """INSERT INTO user_book_meta(user_id, book_id, reread_count, updated_at)
                   VALUES(?,?,?,datetime('now'))
                   ON CONFLICT(user_id, book_id) DO UPDATE SET
                     reread_count=excluded.reread_count,
                     updated_at=datetime('now')""",
                (user_id, book_id, new_reread),
            )
        else:
            new_reread = cur_reread
        row = active_con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log WHERE id=?""",
            (cur.lastrowid,),
        ).fetchone()
    out = dict(row)
    out["rating"] = normalize_rating(out.get("rating"))
    out["reread_count"] = new_reread
    return out


def delete_read_log(
    user_id: int,
    book_id: int,
    log_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> None:
    """Delete a read-log entry and decrement user_book_meta.reread_count when appropriate."""
    with _use_conn(con) as active_con:
        row = active_con.execute(
            "SELECT id FROM reading_log WHERE id=? AND book_id=? AND user_id=?",
            (log_id, book_id, user_id),
        ).fetchone()
        if not row:
            raise ReadLogNotFoundError(f"read log {log_id} not found for book {book_id}")
        active_con.execute("DELETE FROM reading_log WHERE id=?", (log_id,))
        meta_row = active_con.execute(
            "SELECT reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
            (user_id, book_id),
        ).fetchone()
        if meta_row and (meta_row["reread_count"] or 0) > 0:
            new_reread = meta_row["reread_count"] - 1
            active_con.execute(
                "UPDATE user_book_meta SET reread_count=?, updated_at=datetime('now') WHERE user_id=? AND book_id=?",
                (new_reread, user_id, book_id),
            )


def _finished_this_year(con: sqlite3.Connection, user_id: int) -> int:
    """Count distinct books finished this UTC year via 100% progress OR read status + finished_at."""
    return con.execute(
        """SELECT COUNT(*) c FROM (
             SELECT rp.book_id
             FROM reading_progress rp
             WHERE rp.user_id=? AND rp.pct>=100 AND rp.updated_at >= datetime('now', 'start of year')
             UNION
             SELECT m.book_id
             FROM user_book_meta m
             WHERE m.user_id=? AND m.status='read'
               AND m.finished_at IS NOT NULL
               AND m.finished_at >= strftime('%Y-01-01', 'now')
               AND m.finished_at < strftime('%Y-01-01', 'now', '+1 year')
           )""",
        (user_id, user_id),
    ).fetchone()["c"]


def get_reading_stats(
    user_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Return reading statistics summary (minutes, UTC streak, finished_year, 30-day series, top_books)."""
    with _use_conn(con) as active_con:
        minutes_month = active_con.execute(
            """SELECT COALESCE(SUM(minutes),0) m FROM reading_sessions
               WHERE user_id=? AND ts >= datetime('now', 'start of month')""",
            (user_id,),
        ).fetchone()["m"]
        minutes_total = active_con.execute(
            "SELECT COALESCE(SUM(minutes),0) m FROM reading_sessions WHERE user_id=?",
            (user_id,),
        ).fetchone()["m"]
        days = {
            r["d"]: r["m"] or 0
            for r in active_con.execute(
                """SELECT date(ts) d, SUM(minutes) m FROM reading_sessions
                   WHERE user_id=? AND date(ts) >= date('now', '-29 days')
                   GROUP BY date(ts)""",
                (user_id,),
            )
        }
        all_days = {
            r["d"]
            for r in active_con.execute(
                "SELECT DISTINCT date(ts) d FROM reading_sessions WHERE user_id=?",
                (user_id,),
            )
        }
        streak = 0
        today = datetime.now(timezone.utc).date()
        probe = today
        if probe.isoformat() not in all_days:
            probe -= timedelta(days=1)
        while probe.isoformat() in all_days:
            streak += 1
            probe -= timedelta(days=1)
        finished_year = _finished_this_year(active_con, user_id)
        top_books = [
            dict(r)
            for r in active_con.execute(
                """SELECT b.id, b.title, ROUND(SUM(s.minutes),0) minutes
                   FROM reading_sessions s JOIN books b ON b.id=s.book_id
                   WHERE s.user_id=? GROUP BY s.book_id ORDER BY minutes DESC LIMIT 5""",
                (user_id,),
            )
        ]
    day_list = [
        {
            "date": (today - timedelta(days=29 - i)).isoformat(),
            "minutes": round(days.get((today - timedelta(days=29 - i)).isoformat(), 0), 1),
        }
        for i in range(30)
    ]
    return {
        "minutes_month": round(minutes_month),
        "minutes_total": round(minutes_total),
        "streak_days": streak,
        "finished_year": finished_year,
        "days": day_list,
        "top_books": top_books,
    }


def get_reading_goals(
    user_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Return reading goals and progress percentages powered by the unified finished_year query."""
    with _use_conn(con) as active_con:
        g = active_con.execute(
            "SELECT yearly_books, daily_minutes FROM reading_goals WHERE user_id=?",
            (user_id,),
        ).fetchone()
        yearly = g["yearly_books"] if g else 0
        daily = g["daily_minutes"] if g else 0
        finished_year = _finished_this_year(active_con, user_id)
        minutes_today = round(
            active_con.execute(
                """SELECT COALESCE(SUM(minutes), 0) m FROM reading_sessions
                   WHERE user_id=? AND date(ts) = date('now')""",
                (user_id,),
            ).fetchone()["m"]
        )
    return {
        "yearly_books": yearly,
        "daily_minutes": daily,
        "finished_year": finished_year,
        "minutes_today": minutes_today,
        "yearly_pct": min(100, round((finished_year / yearly) * 100)) if yearly > 0 else 0,
        "daily_pct": min(100, round((minutes_today / daily) * 100)) if daily > 0 else 0,
    }


def set_reading_goals(
    user_id: int,
    yearly_books: int,
    daily_minutes: int,
    *,
    con: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Persist per-user yearly book and daily minute targets and return computed goals."""
    if isinstance(yearly_books, bool) or not isinstance(yearly_books, int):
        raise errors.ValidationError("yearly_books must be an integer")
    if isinstance(daily_minutes, bool) or not isinstance(daily_minutes, int):
        raise errors.ValidationError("daily_minutes must be an integer")
    if not (0 <= yearly_books <= 1000):
        raise errors.ValidationError("yearly_books must be between 0 and 1000")
    if not (0 <= daily_minutes <= 1440):
        raise errors.ValidationError("daily_minutes must be between 0 and 1440")
    with _use_conn(con) as active_con:
        active_con.execute(
            """INSERT INTO reading_goals(user_id, yearly_books, daily_minutes, updated_at)
               VALUES(?,?,?,datetime('now'))
               ON CONFLICT(user_id) DO UPDATE SET
                 yearly_books=excluded.yearly_books,
                 daily_minutes=excluded.daily_minutes,
                 updated_at=datetime('now')""",
            (user_id, yearly_books, daily_minutes),
        )
        return get_reading_goals(user_id, con=active_con)
