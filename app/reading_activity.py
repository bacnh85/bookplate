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
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import db, errors

VALID_STATUSES = ("want", "reading", "read", "dnf")
STATUS_ORDER = {None: 0, "want": 1, "dnf": 2, "reading": 3, "read": 4}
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


def _visible_ids_sql(uid_param: str = "?") -> str:
    return (
        f"SELECT book_id FROM user_books WHERE user_id={uid_param} AND deleted_at IS NULL "
        f"UNION SELECT s.book_id FROM shares s WHERE s.to_user={uid_param} "
        f"AND NOT EXISTS (SELECT 1 FROM user_books ub_s "
        f"WHERE ub_s.user_id=s.from_user AND ub_s.book_id=s.book_id AND ub_s.deleted_at IS NOT NULL) "
        f"UNION SELECT cb.book_id FROM collection_books cb "
        f"JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
        f"JOIN collections c_s ON c_s.id=cb.collection_id "
        f"WHERE cs.to_user={uid_param} "
        f"AND NOT EXISTS (SELECT 1 FROM user_books ub_c "
        f"WHERE ub_c.user_id=c_s.user_id AND ub_c.book_id=cb.book_id AND ub_c.deleted_at IS NOT NULL)"
    )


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


def _visible_work_group_ids(con: sqlite3.Connection, user_id: int, book_id: int) -> list[int]:
    """Return visible book IDs belonging to the same Work Group as book_id (always includes book_id)."""
    row = con.execute("SELECT work_group_id FROM books WHERE id=?", (book_id,)).fetchone()
    gid = (row["work_group_id"] or "").strip() if row else ""
    if not gid:
        return [book_id]
    sibs = con.execute(
        f"""SELECT b.id FROM books b
            WHERE b.work_group_id=?
              AND b.id IN ({_visible_ids_sql('?')})
            ORDER BY b.id ASC""",
        (gid, user_id, user_id, user_id),
    ).fetchall()
    ids = [r["id"] for r in sibs]
    if book_id not in ids:
        ids.insert(0, book_id)
    return ids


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


def _fan_out_meta(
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
    for target_id in _visible_work_group_ids(con, user_id, book_id):
        _upsert_meta_row(
            con,
            user_id,
            target_id,
            status=status,
            rating=rating,
            started_at=started_at,
            finished_at=finished_at,
            review=review,
            tags=tags,
            reread_count=reread_count,
        )


def _read_log_sig(
    started_at: str | None,
    finished_at: str | None,
    rating: float | int | None,
    notes: str | None,
) -> tuple[str, str, float | int | None, str]:
    return (
        started_at or "",
        finished_at or "",
        normalize_rating(rating),
        (notes or "").strip(),
    )


def _find_matching_sibling_log(
    con: sqlite3.Connection,
    user_id: int,
    sibling_book_id: int,
    sig: tuple[str, str, float | int | None, str],
) -> int | None:
    rows = con.execute(
        """SELECT id, started_at, finished_at, rating, notes
           FROM reading_log WHERE user_id=? AND book_id=?
           ORDER BY id DESC""",
        (user_id, sibling_book_id),
    ).fetchall()
    for r in rows:
        if _read_log_sig(r["started_at"], r["finished_at"], r["rating"], r["notes"]) == sig:
            return r["id"]
    return None


def merge_work_group_journals(
    con: sqlite3.Connection,
    user_id: int,
    book_ids: list[int],
) -> dict[str, Any] | None:
    """Merge Reading Status, Reading Journal, and Read Entries across linked Editions
    for a single user (ADR 0002), writing the unified snapshot to every edition."""
    unique_ids = list(dict.fromkeys(book_ids))
    if len(unique_ids) < 2:
        return None
    ph = ",".join("?" for _ in unique_ids)
    meta_rows = con.execute(
        f"""SELECT book_id, status, rating, started_at, finished_at, review, tags, reread_count, updated_at
            FROM user_book_meta
            WHERE user_id=? AND book_id IN ({ph})
            ORDER BY updated_at DESC, book_id DESC""",
        (user_id, *unique_ids),
    ).fetchall()
    log_rows = con.execute(
        f"""SELECT id, book_id, started_at, finished_at, rating, notes, created_at
            FROM reading_log
            WHERE user_id=? AND book_id IN ({ph})
            ORDER BY created_at ASC, id ASC""",
        (user_id, *unique_ids),
    ).fetchall()
    if not meta_rows and not log_rows:
        return None

    # Union read-log multiset by signature: take max count per signature across editions
    per_book_counts: dict[int, dict[tuple, int]] = {bid: {} for bid in unique_ids}
    sig_sample: dict[tuple, dict[str, Any]] = {}
    max_counts: dict[tuple, int] = {}
    sig_order: list[tuple] = []
    for lr in log_rows:
        sig = _read_log_sig(lr["started_at"], lr["finished_at"], lr["rating"], lr["notes"])
        if sig not in sig_sample:
            sig_sample[sig] = {
                "started_at": lr["started_at"],
                "finished_at": lr["finished_at"],
                "rating": normalize_rating(lr["rating"]),
                "notes": (lr["notes"] or "").strip(),
                "created_at": lr["created_at"],
            }
            sig_order.append(sig)
        bc = per_book_counts[lr["book_id"]]
        bc[sig] = bc.get(sig, 0) + 1
        if bc[sig] > max_counts.get(sig, 0):
            max_counts[sig] = bc[sig]

    for bid in unique_ids:
        bc = per_book_counts[bid]
        for sig in sig_order:
            missing = max_counts[sig] - bc.get(sig, 0)
            sample = sig_sample[sig]
            for _ in range(missing):
                con.execute(
                    """INSERT INTO reading_log(user_id, book_id, started_at, finished_at, rating, notes, created_at)
                       VALUES(?,?,?,?,?,?,COALESCE(?, datetime('now')))""",
                    (
                        user_id,
                        bid,
                        sample["started_at"],
                        sample["finished_at"],
                        sample["rating"],
                        sample["notes"],
                        sample["created_at"],
                    ),
                )

    total_unioned_logs = sum(max_counts.values())

    best_status: str | None = None
    best_rating: float | int | None = None
    started_candidates: list[str] = []
    finished_candidates: list[str] = []
    best_review = ""
    all_tags: list[str] = []
    max_reread = 0

    for mr in meta_rows:
        st = mr["status"]
        if STATUS_ORDER.get(st, 0) > STATUS_ORDER.get(best_status, 0):
            best_status = st
        if best_rating is None:
            nr = normalize_rating(mr["rating"])
            if nr is not None:
                best_rating = nr
        if mr["started_at"]:
            started_candidates.append(mr["started_at"])
        if mr["finished_at"]:
            finished_candidates.append(mr["finished_at"])
        rev = (mr["review"] or "").strip()
        if not best_review and rev:
            best_review = mr["review"] or ""
        if mr["tags"]:
            all_tags.append(mr["tags"])
        rc = mr["reread_count"] or 0
        if rc > max_reread:
            max_reread = rc

    merged_started = min(started_candidates) if started_candidates else None
    merged_finished = max(finished_candidates) if finished_candidates else None
    merged_tags = normalize_tags(", ".join(all_tags))
    merged_reread = max(max_reread, max(0, total_unioned_logs - 1))

    for bid in unique_ids:
        _upsert_meta_row(
            con,
            user_id,
            bid,
            status=best_status,
            rating=best_rating,
            started_at=merged_started,
            finished_at=merged_finished,
            review=best_review,
            tags=merged_tags,
            reread_count=merged_reread,
        )
    return {
        "status": best_status,
        "rating": best_rating,
        "started_at": merged_started,
        "finished_at": merged_finished,
        "review": best_review,
        "tags": merged_tags,
        "reread_count": merged_reread,
    }


def _validate_reread_count(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise errors.ValidationError("reread_count must be a non-negative integer")
    if val < 0 or val > 500:
        raise errors.ValidationError("reread_count must be between 0 and 500")
    return val


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def validate_timezone(tz: str | None) -> str:
    """Validate an IANA timezone name (defaults empty/None to 'UTC')."""
    if tz is None:
        return "UTC"
    if not isinstance(tz, str):
        raise errors.ValidationError("timezone must be a valid IANA timezone name")
    cleaned = tz.strip()
    if not cleaned:
        raise errors.ValidationError("timezone must not be empty")
    if len(cleaned) > 64:
        raise errors.ValidationError("timezone must be at most 64 characters")
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise errors.ValidationError(f"invalid timezone: {cleaned!r}") from exc
    return cleaned


def _resolve_tz(con: sqlite3.Connection, user_id: int) -> ZoneInfo:
    try:
        row = con.execute("SELECT timezone FROM users WHERE id=?", (user_id,)).fetchone()
    except sqlite3.OperationalError:
        return ZoneInfo("UTC")
    name = (row["timezone"] or "UTC").strip() if row else "UTC"
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo("UTC")


def _local_date(ts: str | None, tz: ZoneInfo) -> date | None:
    if not ts:
        return None
    s = str(ts).strip().replace(" ", "T")
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date()


def get_user_timezone(
    user_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> str:
    """Return the user's configured IANA timezone name (defaults to 'UTC')."""
    with _use_conn(con) as active_con:
        row = active_con.execute("SELECT timezone FROM users WHERE id=?", (user_id,)).fetchone()
        name = (row["timezone"] or "UTC").strip() if row else "UTC"
    return name or "UTC"


def set_user_timezone(
    user_id: int,
    tz: str,
    *,
    con: sqlite3.Connection | None = None,
) -> str:
    """Validate and persist the user's IANA timezone name."""
    cleaned = validate_timezone(tz)
    with _use_conn(con) as active_con:
        active_con.execute("UPDATE users SET timezone=? WHERE id=?", (cleaned, user_id))
    return cleaned


MAX_SESSION_MINUTES = 1440.0
MAX_DURATION_SEC = 86400.0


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
    duration_sec: float | None = None,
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
    ds: float | None = None
    if duration_sec is not None:
        if isinstance(duration_sec, bool):
            raise errors.ValidationError("invalid duration_sec")
        try:
            ds = float(duration_sec)
        except (TypeError, ValueError, OverflowError) as exc:
            raise errors.ValidationError("invalid duration_sec") from exc
        if not math.isfinite(ds) or ds < 0 or ds > MAX_DURATION_SEC:
            raise errors.ValidationError("duration_sec must be finite and between 0 and 86400")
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

        # Always preserve explicitly reported active duration / offline session minutes,
        # even if progress position is older than server state or pct did not advance.
        # Fall back to %-delta estimation only when no duration was reported.
        session_logged = False
        explicit_mins: float | None = None
        if sm is not None:
            explicit_mins = sm
        elif ds is not None:
            explicit_mins = min(IDLE_SESSION_CAP_MINUTES, ds / 60.0)
        if explicit_mins is not None:
            if explicit_mins > 0:
                active_con.execute(
                    """INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes)
                       VALUES(?,?,?,?,?)""",
                    (
                        user_id,
                        book_id,
                        prev["pct"] if prev else clamped_pct,
                        clamped_pct,
                        round(explicit_mins, 2),
                    ),
                )
                session_logged = True
        elif not is_stale and prev is not None and clamped_pct > prev["pct"]:
            mins = _resolve_session_minutes(prev["updated_at"], None)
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
        today = datetime.now(_resolve_tz(active_con, user_id)).strftime("%Y-%m-%d")
        if new_status == "reading" and cur_status != "reading" and not new_started:
            new_started = today
        if new_status == "read" and cur_status != "read" and not new_finished:
            new_finished = today

        scrobble: ScrobblePayload | None = None
        if new_status != cur_status or new_started != cur_started or new_finished != cur_finished:
            _fan_out_meta(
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

        today = datetime.now(_resolve_tz(active_con, user_id)).strftime("%Y-%m-%d")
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
            _fan_out_meta(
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
            _fan_out_meta(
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
        created_id = cur.lastrowid
        row = active_con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log WHERE id=?""",
            (created_id,),
        ).fetchone()
        siblings = _visible_work_group_ids(active_con, user_id, book_id)
        for sib_id in siblings:
            if sib_id == book_id:
                continue
            active_con.execute(
                """INSERT INTO reading_log(user_id, book_id, started_at, finished_at, rating, notes, created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (user_id, sib_id, val_started, val_finished, norm_rating, cleaned_notes, row["created_at"]),
            )
        cur_status = meta_row["status"] if meta_row else None
        cur_reread = (meta_row["reread_count"] or 0) if meta_row else 0
        if existing_count >= 1 or cur_status == "read":
            new_reread = cur_reread + 1
        else:
            new_reread = cur_reread
        if meta_row is not None or existing_count >= 1:
            _, old_meta = _read_meta_row(active_con, user_id, book_id)
            new_status = old_meta["status"]
            new_started = old_meta["started_at"]
            new_finished = old_meta["finished_at"]
            if val_finished is not None and new_status in (None, "want", "reading"):
                new_status = "read"
            if val_finished is not None and not new_finished:
                new_finished = val_finished
            if val_started is not None and not new_started:
                new_started = val_started
            _fan_out_meta(
                active_con,
                user_id,
                book_id,
                status=new_status,
                rating=old_meta["rating"],
                started_at=new_started,
                finished_at=new_finished,
                review=old_meta["review"],
                tags=old_meta["tags"],
                reread_count=new_reread,
            )
    out = dict(row)
    out["rating"] = normalize_rating(out.get("rating"))
    out["reread_count"] = new_reread
    return out


def update_read_log(
    user_id: int,
    book_id: int,
    log_id: int,
    *,
    started_at: Any = UNSET,
    finished_at: Any = UNSET,
    rating: Any = UNSET,
    notes: Any = UNSET,
    con: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Update a read-log entry, propagate to sibling Editions, and sync summary dates/status."""
    provided: set[str] = set()
    val_started: str | None = None
    val_finished: str | None = None
    norm_rating: float | int | None = None
    cleaned_notes = ""

    if started_at is not UNSET:
        try:
            val_started = validate_iso_date(started_at)
        except ValueError as exc:
            raise errors.ValidationError(str(exc)) from exc
        provided.add("started_at")
    if finished_at is not UNSET:
        try:
            val_finished = validate_iso_date(finished_at)
        except ValueError as exc:
            raise errors.ValidationError(str(exc)) from exc
        provided.add("finished_at")
    if rating is not UNSET:
        try:
            val_rating = validate_half_star(rating)
        except ValueError as exc:
            raise errors.ValidationError(str(exc)) from exc
        norm_rating = normalize_rating(val_rating)
        provided.add("rating")
    if notes is not UNSET:
        cleaned_notes = "" if notes is None else str(notes).strip()
        if len(cleaned_notes) > 4000:
            raise errors.ValidationError("notes must be at most 4000 characters")
        provided.add("notes")

    if not provided:
        raise EmptyUpdateError("nothing to update")

    with _use_conn(con) as active_con:
        old_row = active_con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log WHERE id=? AND book_id=? AND user_id=?""",
            (log_id, book_id, user_id),
        ).fetchone()
        if not old_row:
            raise ReadLogNotFoundError(f"read log {log_id} not found for book {book_id}")
        old_sig = _read_log_sig(
            old_row["started_at"], old_row["finished_at"], old_row["rating"], old_row["notes"]
        )
        new_started = val_started if "started_at" in provided else old_row["started_at"]
        new_finished = val_finished if "finished_at" in provided else old_row["finished_at"]
        new_rating = norm_rating if "rating" in provided else normalize_rating(old_row["rating"])
        new_notes = cleaned_notes if "notes" in provided else (old_row["notes"] or "")

        active_con.execute(
            """UPDATE reading_log
               SET started_at=?, finished_at=?, rating=?, notes=?
               WHERE id=?""",
            (new_started, new_finished, new_rating, new_notes, log_id),
        )
        for sib_id in _visible_work_group_ids(active_con, user_id, book_id):
            if sib_id == book_id:
                continue
            sib_log_id = _find_matching_sibling_log(active_con, user_id, sib_id, old_sig)
            if sib_log_id is not None:
                active_con.execute(
                    """UPDATE reading_log
                       SET started_at=?, finished_at=?, rating=?, notes=?
                       WHERE id=?""",
                    (new_started, new_finished, new_rating, new_notes, sib_log_id),
                )

        meta_row, old_meta = _read_meta_row(active_con, user_id, book_id)
        if meta_row is not None:
            m_status = old_meta["status"]
            m_started = old_meta["started_at"]
            m_finished = old_meta["finished_at"]
            if new_finished is not None and m_status in (None, "want", "reading"):
                m_status = "read"
            if "finished_at" in provided and (not m_finished or m_finished == old_row["finished_at"]):
                m_finished = new_finished
            if "started_at" in provided and (not m_started or m_started == old_row["started_at"]):
                m_started = new_started
            _fan_out_meta(
                active_con,
                user_id,
                book_id,
                status=m_status,
                rating=old_meta["rating"],
                started_at=m_started,
                finished_at=m_finished,
                review=old_meta["review"],
                tags=old_meta["tags"],
                reread_count=old_meta["reread_count"],
            )
            reread_out = old_meta["reread_count"]
        else:
            reread_out = 0

        updated = active_con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log WHERE id=?""",
            (log_id,),
        ).fetchone()
    out = dict(updated)
    out["rating"] = normalize_rating(out.get("rating"))
    out["reread_count"] = reread_out
    return out


def delete_read_log(
    user_id: int,
    book_id: int,
    log_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> None:
    """Delete a read-log entry across sibling Editions and decrement reread_count when appropriate."""
    with _use_conn(con) as active_con:
        row = active_con.execute(
            "SELECT id, started_at, finished_at, rating, notes FROM reading_log "
            "WHERE id=? AND book_id=? AND user_id=?",
            (log_id, book_id, user_id),
        ).fetchone()
        if not row:
            raise ReadLogNotFoundError(f"read log {log_id} not found for book {book_id}")
        old_sig = _read_log_sig(row["started_at"], row["finished_at"], row["rating"], row["notes"])
        active_con.execute("DELETE FROM reading_log WHERE id=?", (log_id,))
        for sib_id in _visible_work_group_ids(active_con, user_id, book_id):
            if sib_id == book_id:
                continue
            sib_log_id = _find_matching_sibling_log(active_con, user_id, sib_id, old_sig)
            if sib_log_id is not None:
                active_con.execute("DELETE FROM reading_log WHERE id=?", (sib_log_id,))
        meta_row, old_meta = _read_meta_row(active_con, user_id, book_id)
        if meta_row is not None and (old_meta["reread_count"] or 0) > 0:
            new_reread = old_meta["reread_count"] - 1
            _fan_out_meta(
                active_con,
                user_id,
                book_id,
                status=old_meta["status"],
                rating=old_meta["rating"],
                started_at=old_meta["started_at"],
                finished_at=old_meta["finished_at"],
                review=old_meta["review"],
                tags=old_meta["tags"],
                reread_count=new_reread,
            )


def _finished_this_year(
    con: sqlite3.Connection,
    user_id: int,
    tz: ZoneInfo | None = None,
) -> int:
    """Count reads finished this local year across 100% progress, read status + finished_at,
    and Read Entries (re-reads), deduplicating synced sibling Editions by Work Group."""
    eff_tz = tz if tz is not None else _resolve_tz(con, user_id)
    local_year = datetime.now(eff_tz).year
    year_start = f"{local_year:04d}-01-01"
    next_year_start = f"{local_year + 1:04d}-01-01"

    prog_groups = set()
    for r in con.execute(
        """SELECT COALESCE(NULLIF(TRIM(b.work_group_id), ''), 'book:' || b.id) AS gkey,
                  rp.updated_at
           FROM reading_progress rp
           JOIN books b ON b.id=rp.book_id
           WHERE rp.user_id=? AND rp.pct>=100""",
        (user_id,),
    ):
        ld = _local_date(r["updated_at"], eff_tz)
        if ld is not None and ld.year == local_year:
            prog_groups.add(r["gkey"])

    meta_fin_by_group: dict[str, str] = {}
    for r in con.execute(
        """SELECT COALESCE(NULLIF(TRIM(b.work_group_id), ''), 'book:' || b.id) AS gkey,
                  MAX(m.finished_at) AS fin
           FROM user_book_meta m
           JOIN books b ON b.id=m.book_id
           WHERE m.user_id=? AND m.status='read'
             AND m.finished_at IS NOT NULL
             AND m.finished_at >= ?
             AND m.finished_at < ?
           GROUP BY gkey""",
        (user_id, year_start, next_year_start),
    ):
        meta_fin_by_group[r["gkey"]] = r["fin"]

    # Deduplicate reading_log entries within each Work Group using max multiplicity per signature
    per_group_book_counts: dict[str, dict[int, dict[tuple, int]]] = {}
    for r in con.execute(
        """SELECT COALESCE(NULLIF(TRIM(b.work_group_id), ''), 'book:' || b.id) AS gkey,
                  rl.book_id, rl.started_at, rl.finished_at, rl.rating, rl.notes
           FROM reading_log rl
           JOIN books b ON b.id=rl.book_id
           WHERE rl.user_id=?
             AND rl.finished_at IS NOT NULL
             AND rl.finished_at >= ?
             AND rl.finished_at < ?""",
        (user_id, year_start, next_year_start),
    ):
        sig = _read_log_sig(r["started_at"], r["finished_at"], r["rating"], r["notes"])
        by_book = per_group_book_counts.setdefault(r["gkey"], {})
        by_sig = by_book.setdefault(r["book_id"], {})
        by_sig[sig] = by_sig.get(sig, 0) + 1

    all_groups = prog_groups | set(meta_fin_by_group.keys()) | set(per_group_book_counts.keys())
    total = 0
    for gkey in all_groups:
        has_prog = gkey in prog_groups
        meta_fin = meta_fin_by_group.get(gkey)
        by_book = per_group_book_counts.get(gkey)
        if not by_book:
            total += 1
            continue
        max_per_sig: dict[tuple, int] = {}
        for by_sig in by_book.values():
            for sig, cnt in by_sig.items():
                if cnt > max_per_sig.get(sig, 0):
                    max_per_sig[sig] = cnt
        log_count = sum(max_per_sig.values())
        if (has_prog or meta_fin) and log_count == 1:
            only_sig = next(iter(max_per_sig))
            entry_fin = only_sig[1]
            if meta_fin and meta_fin != entry_fin:
                total += 2
            else:
                total += 1
        else:
            total += log_count
    return total


def get_reading_stats(
    user_id: int,
    *,
    con: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Return reading statistics summary (minutes, local-tz streak, finished_year, 30-day series, top_books)."""
    with _use_conn(con) as active_con:
        tz = _resolve_tz(active_con, user_id)
        today = datetime.now(tz).date()
        window_start = today - timedelta(days=29)
        minutes_month = 0.0
        minutes_total = 0.0
        days: dict[str, float] = {}
        all_days: set[str] = set()
        for r in active_con.execute(
            "SELECT ts, minutes FROM reading_sessions WHERE user_id=?",
            (user_id,),
        ):
            mins = float(r["minutes"] or 0)
            minutes_total += mins
            ld = _local_date(r["ts"], tz)
            if ld is None:
                continue
            iso = ld.isoformat()
            all_days.add(iso)
            if ld.year == today.year and ld.month == today.month:
                minutes_month += mins
            if ld >= window_start and ld <= today:
                days[iso] = days.get(iso, 0.0) + mins

        streak = 0
        probe = today
        if probe.isoformat() not in all_days:
            probe -= timedelta(days=1)
        while probe.isoformat() in all_days:
            streak += 1
            probe -= timedelta(days=1)
        finished_year = _finished_this_year(active_con, user_id, tz=tz)
        top_books = [
            dict(r)
            for r in active_con.execute(
                f"""SELECT b.id, b.title, ROUND(SUM(s.minutes),0) minutes
                    FROM reading_sessions s JOIN books b ON b.id=s.book_id
                    WHERE s.user_id=?
                      AND b.id IN ({_visible_ids_sql('?')})
                    GROUP BY s.book_id ORDER BY minutes DESC LIMIT 5""",
                (user_id, user_id, user_id, user_id),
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
        tz = _resolve_tz(active_con, user_id)
        today = datetime.now(tz).date()
        g = active_con.execute(
            "SELECT yearly_books, daily_minutes FROM reading_goals WHERE user_id=?",
            (user_id,),
        ).fetchone()
        yearly = g["yearly_books"] if g else 0
        daily = g["daily_minutes"] if g else 0
        finished_year = _finished_this_year(active_con, user_id, tz=tz)
        total_today = 0.0
        for r in active_con.execute(
            """SELECT ts, minutes FROM reading_sessions
               WHERE user_id=? AND ts >= datetime('now', '-2 days')""",
            (user_id,),
        ):
            if _local_date(r["ts"], tz) == today:
                total_today += float(r["minutes"] or 0)
        minutes_today = round(total_today)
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
