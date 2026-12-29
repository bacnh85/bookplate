"""Transport-agnostic Notebook, Annotations, Vocabulary, SM-2 Daily Review,
Kindle/Kobo highlight importers, and unified Markdown/Obsidian/JSON exporters.

Zero direct or transitive FastAPI, Starlette, Pydantic, app.auth, or app.routers imports;
raises app.errors.* exceptions.
"""
from __future__ import annotations

import csv
import hashlib
import html as _html
import io
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import db, services, shelf_matcher
from .errors import ConflictError, NotFoundError, ValidationError

MAX_CLIPPINGS_BYTES = 20 * 1024 * 1024
MAX_KOBO_DB_BYTES = 100 * 1024 * 1024
MAX_IMPORT_HIGHLIGHTS = 25000
MAX_IMPORT_VOCAB = 10000
MAX_SM2_INTERVAL_DAYS = 3650.0
SQLITE_MAGIC = b"SQLite format 3\x00"

VALID_COLORS = frozenset(("yellow", "green", "blue", "red", "under"))
VALID_KINDS = frozenset(("highlight", "underline", "bookmark"))
VALID_REVIEW_STATES = frozenset(("active", "archived"))
VALID_SOURCES = frozenset(("all", "shelf", "external", "shared"))
VALID_VOCAB_STATES = frozenset(("new", "learning", "review", "suspended"))


@dataclass(frozen=True)
class ExportFile:
    """Transport-agnostic export payload produced by Notebook/Annotation/Vocab exporters."""

    body: str | bytes
    media_type: str
    filename: str
    items: list[dict] | None = None


def norm_word(word: str) -> str:
    """Normalize a vocabulary term using NFC while preserving combining marks."""
    s = unicodedata.normalize("NFC", (word or "").strip().lower())
    start = 0
    end = len(s)
    while start < end and unicodedata.category(s[start])[0] not in ("L", "N", "M"):
        start += 1
    while end > start and unicodedata.category(s[end - 1])[0] not in ("L", "N", "M"):
        end -= 1
    return re.sub(r"\s+", " ", s[start:end])


def _tags_list(raw: str | None) -> list[str]:
    norm = services.normalize_tags(raw)
    return [t.strip() for t in norm.split(",") if t.strip()] if norm else []


def _has_tag(raw: str | None, wanted_lower: str) -> bool:
    if not wanted_lower:
        return True
    return any(t.lower() == wanted_lower for t in _tags_list(raw))


def _format_anno_row(row: dict, user_id: int) -> dict:
    d = dict(row)
    book_id = d.get("book_id")
    is_external = book_id is None
    d["is_external"] = is_external
    d["display_title"] = (d.get("book_title") or d.get("source_title") or "Untitled book").strip()
    d["display_authors"] = (d.get("book_authors") or d.get("source_authors") or "").strip()
    d["cover_v"] = d.get("cover_mtime") if d.get("cover_mtime") is not None else 0
    d["tags_list"] = _tags_list(d.get("tags"))
    d["favorited"] = bool(d.get("favorited"))
    d["shared"] = bool(d.get("shared"))
    d["is_own"] = bool(d["user_id"] == user_id)
    if not d["is_own"]:
        # Never expose another household user's private review state
        d["favorited"] = False
        d["review_state"] = "active"
        d["review_count"] = 0
        d["review_interval_days"] = 1
        d["next_review_at"] = None
        d["last_reviewed_at"] = None
    if "username" not in d:
        d["username"] = ""
    return d


def _format_vocab_row(row: dict) -> dict:
    d = dict(row)
    book_vis = d.pop("book_visible", None)
    if d.get("book_id") is not None and book_vis == 0:
        d["is_external"] = True
        d["book_id"] = None
    else:
        d["is_external"] = d.get("book_id") is None
    d["display_title"] = (d.get("book_title") or d.get("source_title") or "").strip()
    d["display_authors"] = (d.get("book_authors") or d.get("source_authors") or "").strip()
    d["tags_list"] = _tags_list(d.get("tags"))
    return d


def _fetch_highlights(
    con,
    user_id: int,
    *,
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    color: str = "",
    kind: str = "",
    source: str = "all",
    member: str = "",
    favorited: int | bool = 0,
    review_state: str = "",
    limit: int | None = 100,
    offset: int = 0,
    include_external: bool = True,
    order_by: str = "a.created_at DESC, a.id DESC",
    include_book_meta: bool = False,
) -> tuple[list[dict], int]:
    """Unified highlight query core shared by Notebook views, AI search, and all exporters."""
    base_params: list = []
    wheres: list[str] = []

    meta_cols = (
        ", b.isbn AS book_isbn, b.series AS book_series, b.series_index AS book_series_index, "
        "m.status AS book_status, m.rating AS book_rating, m.tags AS book_tags, "
        "m.started_at AS book_started_at, m.finished_at AS book_finished_at"
        if include_book_meta
        else ""
    )
    meta_join = (
        " LEFT JOIN user_book_meta m ON m.book_id=a.book_id AND m.user_id=a.user_id"
        if include_book_meta
        else ""
    )

    if source == "shared":
        base_sql = f"""SELECT a.*, u.username,
                         b.title AS book_title, b.authors AS book_authors,
                         b.ext, b.cover_ext, b.cover_mtime{meta_cols}
                  FROM annotations a
                  JOIN users u ON u.id=a.user_id
                  JOIN books b ON b.id=a.book_id{meta_join}
                  WHERE a.shared=1 AND a.book_id IN ({services.visible_book_ids_sql('?')})"""
        base_params.extend([user_id, user_id, user_id])
    elif not include_external:
        base_sql = f"""SELECT a.*, u.username,
                         b.title AS book_title, b.authors AS book_authors,
                         b.ext, b.cover_ext, b.cover_mtime{meta_cols}
                  FROM annotations a
                  JOIN users u ON u.id=a.user_id
                  JOIN books b ON b.id=a.book_id{meta_join}
                  WHERE a.user_id=?
                    AND a.book_id IN ({services.visible_book_ids_sql('?')})"""
        base_params.extend([user_id, user_id, user_id, user_id])
    else:
        base_sql = f"""SELECT a.*, u.username,
                         b.title AS book_title, b.authors AS book_authors,
                         b.ext, b.cover_ext, b.cover_mtime{meta_cols}
                  FROM annotations a
                  JOIN users u ON u.id=a.user_id
                  LEFT JOIN books b ON b.id=a.book_id{meta_join}
                  WHERE a.user_id=?
                    AND (a.book_id IS NULL OR a.book_id IN ({services.visible_book_ids_sql('?')}))"""
        base_params.extend([user_id, user_id, user_id, user_id])
        if source == "shelf":
            wheres.append("a.book_id IS NOT NULL")
        elif source == "external":
            wheres.append("a.book_id IS NULL")

    if book_id is not None:
        wheres.append("a.book_id=?")
        base_params.append(book_id)
    if color in VALID_COLORS:
        wheres.append("a.color=?")
        base_params.append(color)
    if kind in VALID_KINDS:
        wheres.append("a.kind=?")
        base_params.append(kind)
    member_clean = (member or "").strip()
    if member_clean and source == "shared":
        wheres.append("LOWER(u.username)=LOWER(?)")
        base_params.append(member_clean)
    if favorited and source != "shared":
        wheres.append("a.favorited=1")
    if review_state in VALID_REVIEW_STATES and source != "shared":
        wheres.append("a.review_state=?")
        base_params.append(review_state)

    q_clean = (q or "").replace("\x00", "").strip()
    like = f"%{q_clean}%"
    fts = services.fts_query(q_clean) if q_clean else ""

    def _run_hl(use_fts: bool):
        params = list(base_params)
        q_wheres = list(wheres)
        if q_clean:
            if use_fts and fts:
                q_wheres.append(
                    "(a.id IN (SELECT rowid FROM annotations_fts WHERE annotations_fts MATCH ?) "
                    "OR b.title LIKE ? OR b.authors LIKE ? OR a.source_title LIKE ? OR a.source_authors LIKE ?)"
                )
                params.extend([fts, like, like, like, like])
            else:
                q_wheres.append(
                    "(a.text LIKE ? OR a.note LIKE ? OR a.tags LIKE ? "
                    "OR b.title LIKE ? OR b.authors LIKE ? OR a.source_title LIKE ? OR a.source_authors LIKE ?)"
                )
                params.extend([like, like, like, like, like, like, like])
        sql = base_sql
        if q_wheres:
            sql += " AND " + " AND ".join(q_wheres)
        sql += f" ORDER BY {order_by}"
        return [dict(r) for r in con.execute(sql, params).fetchall()]

    if fts:
        try:
            raw_rows = _run_hl(True)
        except sqlite3.OperationalError:
            raw_rows = _run_hl(False)
    else:
        raw_rows = _run_hl(False)

    tag_lower = (tag or "").strip().lower()
    if tag_lower:
        raw_rows = [r for r in raw_rows if _has_tag(r.get("tags"), tag_lower)]

    total = len(raw_rows)
    if limit is None:
        sliced = raw_rows[max(0, offset):]
    else:
        sliced = raw_rows[max(0, offset): max(0, offset) + max(1, min(500, limit))]
    items = [_format_anno_row(r, user_id) for r in sliced]
    return items, total


def _fetch_vocab(
    con,
    user_id: int,
    *,
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    state: str = "",
    limit: int | None = 100,
    offset: int = 0,
) -> tuple[list[dict], int]:
    base_params: list = [user_id]
    wheres: list[str] = ["v.user_id=?"]
    if book_id is not None:
        wheres.append(f"v.book_id=? AND v.book_id IN ({services.visible_book_ids_sql('?')})")
        base_params.extend([book_id, user_id, user_id, user_id])
    if state in VALID_VOCAB_STATES:
        wheres.append("v.state=?")
        base_params.append(state)

    q_clean = (q or "").replace("\x00", "").strip()
    like = f"%{q_clean}%"
    fts = services.fts_query(q_clean) if q_clean else ""

    def _run_vocab(use_fts: bool):
        params = list(base_params)
        q_wheres = list(wheres)
        if q_clean:
            if use_fts and fts:
                q_wheres.append(
                    "(v.id IN (SELECT rowid FROM vocab_fts WHERE vocab_fts MATCH ?) "
                    "OR v.word LIKE ? OR v.translation LIKE ? OR b.title LIKE ?)"
                )
                params.extend([fts, like, like, like])
            else:
                q_wheres.append(
                    "(v.word LIKE ? OR v.definition LIKE ? OR v.translation LIKE ? "
                    "OR v.context_sentence LIKE ? OR v.notes LIKE ? OR b.title LIKE ?)"
                )
                params.extend([like, like, like, like, like, like])
        sql = f"""SELECT v.*, b.title AS book_title, b.authors AS book_authors,
                         CASE WHEN b.id IS NOT NULL THEN 1 ELSE 0 END AS book_visible
                  FROM vocab_items v
                  LEFT JOIN books b ON b.id=v.book_id AND b.id IN ({services.visible_book_ids_sql('?')})
                  WHERE {' AND '.join(q_wheres)}
                  ORDER BY v.updated_at DESC, v.id DESC"""
        return [dict(r) for r in con.execute(sql, [user_id, user_id, user_id, *params]).fetchall()]

    if fts:
        try:
            raw_rows = _run_vocab(True)
        except sqlite3.OperationalError:
            raw_rows = _run_vocab(False)
    else:
        raw_rows = _run_vocab(False)

    tag_lower = (tag or "").strip().lower()
    if tag_lower:
        raw_rows = [r for r in raw_rows if _has_tag(r.get("tags"), tag_lower)]

    total = len(raw_rows)
    if limit is None:
        sliced = raw_rows[max(0, offset):]
    else:
        sliced = raw_rows[max(0, offset): max(0, offset) + max(1, min(500, limit))]
    return [_format_vocab_row(r) for r in sliced], total


# ---------- Notebook Queries, Tags, Linking & AI Search ----------

def _external_groups(con, user_id: int, *, include_annotations: bool = True, include_vocab: bool = True) -> list[dict]:
    merged: dict[tuple[str, str], dict] = {}
    if include_annotations:
        for r in con.execute(
            """SELECT source_title, source_authors, source_kind, COUNT(*) AS count
               FROM annotations
               WHERE user_id=? AND book_id IS NULL AND TRIM(source_title) != ''
               GROUP BY LOWER(source_title), LOWER(source_authors)""",
            (user_id,),
        ).fetchall():
            key = ((r["source_title"] or "").strip().lower(), (r["source_authors"] or "").strip().lower())
            merged[key] = {
                "source_title": r["source_title"],
                "source_authors": r["source_authors"],
                "source_kind": r["source_kind"],
                "count": int(r["count"]),
            }
    if include_vocab:
        for r in con.execute(
            """SELECT source_title, source_authors, source_kind, COUNT(*) AS count
               FROM vocab_items
               WHERE user_id=? AND book_id IS NULL AND TRIM(source_title) != ''
               GROUP BY LOWER(source_title), LOWER(source_authors)""",
            (user_id,),
        ).fetchall():
            key = ((r["source_title"] or "").strip().lower(), (r["source_authors"] or "").strip().lower())
            if key in merged:
                merged[key]["count"] += int(r["count"])
            else:
                merged[key] = {
                    "source_title": r["source_title"],
                    "source_authors": r["source_authors"],
                    "source_kind": r["source_kind"],
                    "count": int(r["count"]),
                }
    return sorted(
        merged.values(),
        key=lambda g: (-g["count"], (g["source_title"] or "").lower()),
    )


def list_notebook_highlights(
    user_id: int,
    *,
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    color: str = "",
    kind: str = "",
    source: str = "all",
    member: str = "",
    favorited: int | bool = 0,
    review_state: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """Query cross-book Notebook highlights with book & external-group counts."""
    if source not in VALID_SOURCES:
        raise ValidationError("invalid source filter")
    if review_state and review_state != "all" and review_state not in VALID_REVIEW_STATES:
        raise ValidationError("invalid review_state filter")
    with db.conn() as con:
        items, total = _fetch_highlights(
            con,
            user_id,
            q=q,
            book_id=book_id,
            tag=tag,
            color=color,
            kind=kind,
            source=source,
            member=member,
            favorited=favorited,
            review_state="" if review_state == "all" else review_state,
            limit=limit,
            offset=offset,
        )
        member_rows = []
        if source == "shared":
            book_rows = con.execute(
                f"""SELECT b.id, b.title, b.authors, COUNT(a.id) AS count
                    FROM annotations a
                    JOIN books b ON b.id=a.book_id
                    WHERE a.shared=1 AND a.book_id IN ({services.visible_book_ids_sql('?')})
                    GROUP BY b.id
                    ORDER BY count DESC, b.title COLLATE NOCASE""",
                (user_id, user_id, user_id),
            ).fetchall()
            member_rows = con.execute(
                f"""SELECT u.id AS user_id, u.username, COUNT(a.id) AS count
                    FROM annotations a
                    JOIN users u ON u.id=a.user_id
                    WHERE a.shared=1 AND a.book_id IN ({services.visible_book_ids_sql('?')})
                    GROUP BY u.id
                    ORDER BY count DESC, u.username COLLATE NOCASE""",
                (user_id, user_id, user_id),
            ).fetchall()
            ext_groups: list[dict] = []
        else:
            book_rows = con.execute(
                f"""SELECT b.id, b.title, b.authors, COUNT(a.id) AS count
                    FROM annotations a
                    JOIN books b ON b.id=a.book_id
                    WHERE a.user_id=? AND a.book_id IN ({services.visible_book_ids_sql('?')})
                    GROUP BY b.id
                    ORDER BY count DESC, b.title COLLATE NOCASE""",
                (user_id, user_id, user_id, user_id),
            ).fetchall()
            ext_groups = _external_groups(con, user_id, include_annotations=True, include_vocab=True)
    return {
        "items": items,
        "total": total,
        "books": [dict(r) for r in book_rows],
        "members": [dict(r) for r in member_rows],
        "external_groups": ext_groups,
    }


def list_notebook_tags(user_id: int, *, source: str = "all") -> list[dict]:
    """List distinct Notebook tags across annotations and vocab ordered by frequency."""
    if source not in VALID_SOURCES:
        raise ValidationError("invalid source filter")
    with db.conn() as con:
        if source == "shared":
            arows = con.execute(
                f"""SELECT a.tags FROM annotations a
                    WHERE a.shared=1 AND a.tags != ''
                      AND a.book_id IN ({services.visible_book_ids_sql('?')})""",
                (user_id, user_id, user_id),
            ).fetchall()
            vrows = ()
        else:
            arows = con.execute(
                f"""SELECT a.tags FROM annotations a
                    WHERE a.user_id=? AND a.tags != ''
                      AND (a.book_id IS NULL OR a.book_id IN ({services.visible_book_ids_sql('?')}))""",
                (user_id, user_id, user_id, user_id),
            ).fetchall()
            vrows = con.execute(
                f"""SELECT v.tags FROM vocab_items v
                    WHERE v.user_id=? AND v.tags != ''
                      AND (v.book_id IS NULL OR v.book_id IN ({services.visible_book_ids_sql('?')}))""",
                (user_id, user_id, user_id, user_id),
            ).fetchall()
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for r in (*arows, *vrows):
        for t in _tags_list(r["tags"]):
            k = t.lower()
            labels.setdefault(k, t)
            counts[k] += 1
    return [
        {"tag": labels[k], "count": c}
        for k, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def link_external_highlights(
    user_id: int,
    book_id: int,
    *,
    source_title: str = "",
    source_authors: str = "",
    annotation_ids: list[int] | None = None,
) -> dict:
    """Link unlinked external highlights (and matching vocab for source_title) to a visible book."""
    with db.conn() as con:
        if not services.book_visible(con, user_id, book_id):
            raise NotFoundError("book not found")
        linked = 0
        vocab_linked = 0
        if annotation_ids:
            ids = [int(i) for i in annotation_ids[:500]]
            placeholders = ",".join("?" for _ in ids)
            cur = con.execute(
                f"""UPDATE annotations
                    SET book_id=?
                    WHERE user_id=? AND book_id IS NULL AND id IN ({placeholders})""",
                [book_id, user_id, *ids],
            )
            linked = cur.rowcount
        elif (source_title or "").strip():
            title_clean = source_title.strip()
            author_clean = (source_authors or "").strip()
            if author_clean:
                cur = con.execute(
                    """UPDATE annotations
                       SET book_id=?
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)
                         AND LOWER(TRIM(source_authors))=LOWER(?)""",
                    (book_id, user_id, title_clean, author_clean),
                )
                vcur = con.execute(
                    """UPDATE vocab_items
                       SET book_id=?, updated_at=datetime('now')
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)
                         AND LOWER(TRIM(source_authors))=LOWER(?)""",
                    (book_id, user_id, title_clean, author_clean),
                )
            else:
                cur = con.execute(
                    """UPDATE annotations
                       SET book_id=?
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)""",
                    (book_id, user_id, title_clean),
                )
                vcur = con.execute(
                    """UPDATE vocab_items
                       SET book_id=?, updated_at=datetime('now')
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)""",
                    (book_id, user_id, title_clean),
                )
            linked = cur.rowcount
            vocab_linked = vcur.rowcount
        else:
            raise ValidationError("provide source_title or annotation_ids")
    return {"linked": linked, "vocab_linked": vocab_linked}


def search_notebook_for_ai(user_id: int, query: str, kind: str = "all", limit: int = 8) -> dict:
    """Read-only helper used by Ask AI's search_notebook tool."""
    lim = max(1, min(20, int(limit or 8)))
    out: dict = {"highlights": [], "vocab": []}
    with db.conn() as con:
        if kind in ("all", "highlights"):
            items, _ = _fetch_highlights(con, user_id, q=query, source="all", limit=lim, offset=0)
            out["highlights"] = [
                {
                    "id": it["id"],
                    "book_id": it["book_id"],
                    "title": it["display_title"],
                    "authors": it["display_authors"],
                    "text": it["text"][:400],
                    "note": it["note"][:300],
                    "tags": it["tags"],
                    "kind": it["kind"],
                    "favorited": it["favorited"],
                }
                for it in items
            ]
        if kind in ("all", "vocab"):
            vitems, _ = _fetch_vocab(con, user_id, q=query, limit=lim, offset=0)
            out["vocab"] = [
                {
                    "id": v["id"],
                    "word": v["word"],
                    "definition": v["definition"][:300],
                    "translation": v["translation"][:300],
                    "context": v["context_sentence"][:250],
                    "title": v["display_title"],
                    "state": v["state"],
                }
                for v in vitems
            ]
    return out


def _own_annotation(con, annotation_id: int, user_id: int):
    row = con.execute("SELECT * FROM annotations WHERE id=?", (annotation_id,)).fetchone()
    if not row or row["user_id"] != user_id:
        raise NotFoundError("not found")
    return row


# ---------- Annotation CRUD ----------

def list_annotations(user_id: int, book_id: int, *, include_shared: bool | int = 0) -> list[dict]:
    """List annotations for a visible book. Raw DB rows keep shared/favorited as 0/1 ints."""
    with db.conn() as con:
        if not services.book_visible(con, user_id, book_id):
            raise NotFoundError("not found")
        if include_shared:
            rows = con.execute(
                """SELECT a.*, u.username,
                          CASE WHEN a.user_id=? THEN 1 ELSE 0 END AS is_own
                   FROM annotations a
                   JOIN users u ON u.id=a.user_id
                   WHERE a.book_id=? AND (a.user_id=? OR a.shared=1)
                   ORDER BY a.id""",
                (user_id, book_id, user_id),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["is_own"] = bool(d["is_own"])
                out.append(d)
            return out
        rows = con.execute(
            "SELECT * FROM annotations WHERE user_id=? AND book_id=? ORDER BY id",
            (user_id, book_id),
        ).fetchall()
    return [dict(r) for r in rows]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_client_ts(raw: str | None) -> tuple[float, str] | None:
    """Validate and parse an ISO-8601 or SQLite UTC timestamp -> (epoch_sec, normalized_utc_iso)."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 64:
        raise ValidationError("client_ts must be a valid timestamp (max 64 characters)")
    s = raw.strip().replace(" ", "T")
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValidationError("invalid client_ts") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp(), dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _db_ts_epoch(raw: str | None) -> float:
    if not raw:
        return 0.0
    s = str(raw).strip().replace(" ", "T")
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _validate_client_id(client_id: str | None) -> str | None:
    if client_id is None:
        return None
    if not isinstance(client_id, str) or not client_id or len(client_id) > 128:
        raise ValidationError("client_id must be between 1 and 128 characters")
    return client_id


def create_annotation(
    user_id: int,
    book_id: int,
    *,
    cfi: str,
    text: str = "",
    note: str = "",
    color: str = "yellow",
    kind: str = "highlight",
    shared: bool = False,
    tags: str = "",
    client_id: str | None = None,
    client_ts: str | None = None,
) -> dict:
    """Create a single-book annotation and return the raw DB row dict."""
    if not cfi or len(cfi) > 512:
        raise ValidationError("cfi must be between 1 and 512 characters")
    if len(text) > 2000:
        raise ValidationError("text exceeds 2000 characters")
    if len(note) > 5000:
        raise ValidationError("note exceeds 5000 characters")
    if color not in VALID_COLORS:
        raise ValidationError("invalid color")
    if kind not in VALID_KINDS:
        raise ValidationError("invalid kind")
    if len(tags) > 500:
        raise ValidationError("tags exceeds 500 characters")
    cid = _validate_client_id(client_id)
    parsed_ts = _parse_client_ts(client_ts)
    norm_tags = services.normalize_tags(tags)
    with db.conn() as con:
        if not services.book_visible(con, user_id, book_id):
            raise NotFoundError("not found")
        if cid is not None:
            existing = con.execute(
                "SELECT * FROM annotations WHERE user_id=? AND client_id=?",
                (user_id, cid),
            ).fetchone()
            if existing:
                return dict(existing)
        next_rev = "datetime('now', '+1 day')" if kind in ("highlight", "underline") else "NULL"
        default_ts = _utc_now_iso()
        params: list = [
            user_id, book_id, cfi, text, note, color, kind, 1 if shared else 0, norm_tags, cid,
            parsed_ts[1] if parsed_ts is not None else default_ts,
        ]
        try:
            cur = con.execute(
                f"""INSERT INTO annotations(user_id, book_id, cfi, text, note, color, kind, shared, tags, client_id, updated_at, next_review_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,{next_rev})""",
                tuple(params),
            )
            row = con.execute("SELECT * FROM annotations WHERE id=?", (cur.lastrowid,)).fetchone()
        except sqlite3.IntegrityError:
            if cid is None:
                raise
            row = con.execute(
                "SELECT * FROM annotations WHERE user_id=? AND client_id=?",
                (user_id, cid),
            ).fetchone()
            if not row:
                raise
    return dict(row)


def update_annotation(
    user_id: int,
    annotation_id: int,
    *,
    note: str | None = None,
    color: str | None = None,
    kind: str | None = None,
    shared: bool | None = None,
    tags: str | None = None,
    favorited: bool | None = None,
    review_state: str | None = None,
    client_ts: str | None = None,
) -> dict:
    """Update owned annotation fields and return the raw DB row dict."""
    fields: dict = {}
    if note is not None:
        if len(note) > 5000:
            raise ValidationError("note exceeds 5000 characters")
        fields["note"] = note
    if color is not None:
        if color not in VALID_COLORS:
            raise ValidationError("invalid color")
        fields["color"] = color
    if kind is not None:
        if kind not in VALID_KINDS:
            raise ValidationError("invalid kind")
        fields["kind"] = kind
    if shared is not None:
        fields["shared"] = 1 if shared else 0
    if tags is not None:
        if len(tags) > 500:
            raise ValidationError("tags exceeds 500 characters")
        fields["tags"] = services.normalize_tags(tags)
    if favorited is not None:
        fields["favorited"] = 1 if favorited else 0
    if review_state is not None:
        if review_state not in VALID_REVIEW_STATES:
            raise ValidationError("invalid review_state")
        fields["review_state"] = review_state
    parsed_ts = _parse_client_ts(client_ts)
    if not fields:
        raise ValidationError("nothing to update")
    with db.conn() as con:
        existing = _own_annotation(con, annotation_id, user_id)
        if parsed_ts is not None:
            existing_ts = existing["updated_at"] or existing["created_at"]
            if parsed_ts[0] < _db_ts_epoch(existing_ts):
                return dict(existing)
            fields["updated_at"] = parsed_ts[1]
        else:
            fields["updated_at"] = _utc_now_iso()
        sets = ", ".join(f"{k}=?" for k in fields)
        con.execute(f"UPDATE annotations SET {sets} WHERE id=?", (*fields.values(), annotation_id))
        row = con.execute("SELECT * FROM annotations WHERE id=?", (annotation_id,)).fetchone()
    return dict(row)


def delete_annotation(user_id: int, annotation_id: int, *, client_ts: str | None = None) -> dict:
    """Delete an owned annotation (honoring last-write-wins when client_ts is supplied)."""
    parsed_ts = _parse_client_ts(client_ts)
    with db.conn() as con:
        existing = _own_annotation(con, annotation_id, user_id)
        if parsed_ts is not None:
            existing_ts = existing["updated_at"] or existing["created_at"]
            if parsed_ts[0] < _db_ts_epoch(existing_ts):
                return {"ok": True, "deleted": False, "stale": True}
        con.execute("DELETE FROM annotations WHERE id=?", (annotation_id,))
    return {"ok": True}


# ---------- Unified Markdown / Obsidian / JSON Exporters ----------

def yaml_scalar(val) -> str:
    """Serialize a scalar safely for YAML frontmatter using JSON double-quoting."""
    return json.dumps("" if val is None else str(val))


def obsidian_callout(kind_tag: str, body_lines: list[str]) -> str:
    """Format an Obsidian callout block, prefixing every line safely with '>'."""
    out = [f"> [!{kind_tag}]"]
    for line in body_lines:
        if line == "":
            out.append(">")
        else:
            out.append(f"> {line}")
    return "\n".join(out) + "\n"


def _append_multiline_note(lines: list[str], note: str) -> None:
    note_lines = str(note).splitlines()
    lines.append("")
    lines.append(f"**Note:** {note_lines[0]}" if note_lines else "**Note:**")
    lines.extend(note_lines[1:])


def _single_book_frontmatter(con, user_id: int, book_id: int) -> list[str]:
    meta = con.execute(
        """SELECT b.title, b.authors, b.isbn, b.series, b.series_index,
                  m.status, m.rating, m.tags, m.started_at, m.finished_at
           FROM books b
           LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=?
           WHERE b.id=?""",
        (user_id, book_id),
    ).fetchone()
    m = dict(meta) if meta else {}
    series_val = (m.get("series") or "").strip()
    if series_val and m.get("series_index") is not None:
        idx = m["series_index"]
        idx_str = str(int(idx)) if float(idx).is_integer() else str(idx)
        series_val = f"{series_val} #{idx_str}"
    tag_list = [t.strip() for t in (m.get("tags") or "").split(",") if t.strip()]
    rating_val = m.get("rating")
    return [
        "---",
        f"title: {yaml_scalar(m.get('title'))}",
        f"authors: {yaml_scalar(m.get('authors'))}",
        f"isbn: {yaml_scalar(m.get('isbn'))}",
        f"series: {yaml_scalar(series_val)}",
        f"status: {yaml_scalar(m.get('status'))}",
        f"rating: {rating_val if rating_val is not None else 'null'}",
        f"tags: [{', '.join(yaml_scalar(t) for t in tag_list)}]",
        f"started_at: {yaml_scalar(m.get('started_at'))}",
        f"finished_at: {yaml_scalar(m.get('finished_at'))}",
        "---",
        "",
        f"# {m.get('title') or 'Untitled'}",
        "",
    ]


def _format_highlight_obsidian(r: dict) -> str:
    """Shared Obsidian callout renderer for export_annotations and export_notebook."""
    loc = r.get("cfi") or r.get("source_location") or ""
    shared_by = f"shared by {r['username']}" if (not r.get("is_own", True) and r.get("username")) else ""
    if r["kind"] == "bookmark":
        c_lines = [f"Location: `{loc}`"]
        if r.get("note"):
            c_lines.extend(["", *str(r["note"]).splitlines()])
    else:
        body_text = r.get("text") or f"Location: `{loc}`"
        c_lines = str(body_text).splitlines() or [""]
        if shared_by:
            c_lines.extend(["", f"*{shared_by}*"])
        if r.get("note"):
            _append_multiline_note(c_lines, r["note"])
    if r["kind"] == "bookmark" and shared_by:
        c_lines.extend(["", f"*{shared_by}*"])
    if r.get("favorited"):
        c_lines.extend(["", "★ Favorited"])
    if r.get("tags_list"):
        c_lines.extend(["", " ".join(f"#{t.replace(' ', '_')}" for t in r["tags_list"])])
    return obsidian_callout("bookmark" if r["kind"] == "bookmark" else "quote", c_lines)


def _format_highlight_markdown(r: dict) -> list[str]:
    """Shared plain Markdown renderer for export_annotations and export_notebook."""
    loc = r.get("cfi") or r.get("source_location") or ""
    shared_by = f" — shared by {r['username']}" if (not r.get("is_own", True) and r.get("username")) else ""
    tags_list = r.get("tags_list") or []
    fav_inline = " · ★ Favorited" if r.get("favorited") else ""
    if r["kind"] == "bookmark":
        note_part = f" — {r['note']}" if r.get("note") else ""
        tag_part = f"  \nTags: {', '.join('#' + t.replace(' ', '_') for t in tags_list)}" if tags_list else ""
        return [f"- Bookmark at {loc}{shared_by}{note_part}{fav_inline}{tag_part}", ""]
    lines = [f"> {r.get('text') or ''}"]
    if shared_by:
        lines.append(f"\n*{shared_by.lstrip(' — ')}*")
    if r.get("note"):
        lines.append(f"\n*Note:* {r['note']}")
    if r.get("favorited"):
        lines.append("\n★ Favorited")
    if tags_list:
        lines.append(f"\n*Tags:* {', '.join(tags_list)}")
    lines.append("")
    return lines


def export_annotations(
    user_id: int,
    *,
    book_id: int | None = None,
    format: str = "markdown",
) -> ExportFile:
    """Export shelf annotations (single book or whole shelf) in markdown, obsidian, or Readwise JSON."""
    if format not in ("markdown", "obsidian", "json"):
        raise ValidationError("format must be markdown, obsidian, or json")
    with db.conn() as con:
        if book_id is not None and not services.book_visible(con, user_id, book_id):
            raise NotFoundError("not found")
        rows, _ = _fetch_highlights(
            con,
            user_id,
            book_id=book_id,
            source="shelf",
            limit=None,
            offset=0,
            include_external=False,
            order_by="b.title, a.id",
            include_book_meta=(format == "obsidian"),
        )
        frontmatter = _single_book_frontmatter(con, user_id, book_id) if (format == "obsidian" and book_id is not None) else None

    if format == "json":
        payload = [
            {
                "text": r["text"],
                "title": r["book_title"],
                "author": r["book_authors"],
                "note": r["note"],
                "tags": r["tags_list"],
                "location": r["cfi"],
                "color": r["color"],
                "kind": r["kind"],
                "favorited": bool(r["favorited"]),
                "highlighted_at": r["created_at"],
            }
            for r in rows
        ]
        fname = "notes.json" if book_id is None else f"notes-book-{book_id}.json"
        return ExportFile(
            body=json.dumps({"highlights": payload}, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            filename=fname,
            items=payload,
        )

    if format == "obsidian":
        lines: list[str] = []
        if frontmatter is not None:
            lines.extend(frontmatter)
        else:
            lines.extend([
                "---",
                'title: "My notes"',
                'source: "Bookplate"',
                "---",
                "",
                "# My notes",
                "",
            ])
        last_bid = None
        for r in rows:
            if book_id is None and r["book_id"] != last_bid:
                lines.append(f"## {r['book_title']}")
                meta_bits = []
                if r.get("book_authors"):
                    meta_bits.append(f"by {r['book_authors']}")
                if r.get("book_status"):
                    meta_bits.append(f"status: {r['book_status']}")
                if r.get("book_rating") is not None:
                    meta_bits.append(f"rating: {r['book_rating']}/5")
                if r.get("book_tags"):
                    meta_bits.append(f"tags: {r['book_tags']}")
                if meta_bits:
                    lines.append(f"*{' · '.join(meta_bits)}*")
                lines.append("")
                last_bid = r["book_id"]
            lines.append(_format_highlight_obsidian(r))
        fname = "notes-obsidian.md" if book_id is None else f"notes-book-{book_id}-obsidian.md"
        return ExportFile(
            body="\n".join(lines).rstrip() + "\n",
            media_type="text/markdown; charset=utf-8",
            filename=fname,
        )

    lines = ["# My notes\n"]
    last_title = None
    for r in rows:
        if r["book_title"] != last_title:
            lines.append(f"\n## {r['book_title']}\n")
            last_title = r["book_title"]
        lines.extend(_format_highlight_markdown(r))
    fname = "notes.md" if book_id is None else f"notes-book-{book_id}.md"
    return ExportFile(
        body="\n".join(lines).rstrip() + "\n",
        media_type="text/markdown; charset=utf-8",
        filename=fname,
    )


def export_notebook(
    user_id: int,
    *,
    format: str = "markdown",
    q: str = "",
    tag: str = "",
    book_id: int | None = None,
    source: str = "all",
    member: str = "",
    color: str = "",
    kind: str = "",
    favorited: int | bool = 0,
) -> ExportFile:
    """Export filtered Notebook highlights (incl. external/shared) as Markdown, Obsidian, or 12/14-field JSON."""
    if format not in ("markdown", "obsidian", "json"):
        raise ValidationError("format must be markdown, obsidian, or json")
    eff_source = source if source in VALID_SOURCES else "all"
    with db.conn() as con:
        frontmatter = None
        if format == "obsidian" and book_id is not None and services.book_visible(con, user_id, book_id):
            frontmatter = _single_book_frontmatter(con, user_id, book_id)
        items, _ = _fetch_highlights(
            con,
            user_id,
            q=q,
            book_id=book_id,
            tag=tag,
            color=color,
            kind=kind,
            source=eff_source,
            member=member,
            favorited=favorited if eff_source != "shared" else 0,
            limit=None,
            offset=0,
            include_external=True,
            order_by="a.created_at DESC, a.id DESC",
        )

    if format == "json":
        payload = [
            {
                "text": r["text"],
                "title": r["display_title"],
                "author": r["display_authors"],
                "note": r["note"],
                "tags": r["tags_list"],
                "location": r["cfi"] or r["source_location"],
                "color": r["color"],
                "kind": r["kind"],
                "source_kind": r["source_kind"],
                "is_external": r["is_external"],
                "favorited": bool(r["favorited"]) if r["is_own"] else False,
                "highlighted_at": r["created_at"],
                **({"username": r["username"], "is_own": r["is_own"]} if eff_source == "shared" else {}),
            }
            for r in items
        ]
        return ExportFile(
            body=json.dumps({"highlights": payload}, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            filename="bookplate-notebook.json",
            items=payload,
        )

    lines: list[str] = []
    if format == "obsidian":
        if frontmatter is not None:
            lines.extend(frontmatter)
        else:
            lines.extend([
                "---",
                'title: "Bookplate Notebook"',
                'source: "Bookplate"',
                f"count: {len(items)}",
                "---",
                "",
                "# Bookplate Notebook\n",
            ])
    else:
        lines.append("# Bookplate Notebook\n")

    grouped: dict[str, list[dict]] = {}
    for it in items:
        key = f"{it['display_title']}|{it['display_authors']}"
        grouped.setdefault(key, []).append(it)

    for grp in grouped.values():
        head = grp[0]
        if not (format == "obsidian" and frontmatter is not None):
            title = head["display_title"]
            author = head["display_authors"]
            ext_badge = " (external)" if head["is_external"] else ""
            lines.append(f"## {title}{ext_badge}")
            if author:
                lines.append(f"*by {author}*")
            lines.append("")
        for r in grp:
            if format == "obsidian":
                lines.append(_format_highlight_obsidian(r))
            else:
                lines.extend(_format_highlight_markdown(r))

    fname = "bookplate-notebook-obsidian.md" if format == "obsidian" else "bookplate-notebook.md"
    return ExportFile(
        body="\n".join(lines).rstrip() + "\n",
        media_type="text/markdown; charset=utf-8",
        filename=fname,
    )


# ---------- Vocabulary Builder ----------

_VOCAB_MAX_LENGTHS: dict[str, int] = {
    "word": 200,
    "definition": 4000,
    "translation": 2000,
    "target_lang": 40,
    "context_sentence": 2000,
    "notes": 2000,
    "tags": 500,
    "cfi": 512,
    "source_title": 300,
    "source_authors": 300,
    "source_kind": 32,
}


def _validate_vocab_field(name: str, value: str | None) -> None:
    max_len = _VOCAB_MAX_LENGTHS[name]
    if value is not None and len(value) > max_len:
        raise ValidationError(f"{name} exceeds {max_len} characters")


def _upsert_vocab(con, user_id: int, data: dict) -> tuple[dict, bool]:
    word = (data.get("word") or "").strip()
    norm = norm_word(word)
    if not norm:
        raise ValidationError("word must not be empty")

    book_id = data.get("book_id")
    source_title = (data.get("source_title") or "").strip()
    source_authors = (data.get("source_authors") or "").strip()
    if book_id is not None:
        if not services.book_visible(con, user_id, book_id):
            raise NotFoundError("book not found")
        if not source_title:
            brow = con.execute("SELECT title, authors FROM books WHERE id=?", (book_id,)).fetchone()
            if brow:
                source_title = (brow["title"] or "").strip()[:300]
                if not source_authors:
                    source_authors = (brow["authors"] or "").strip()[:300]

    definition = (data.get("definition") or "").strip()
    translation = (data.get("translation") or "").strip()
    target_lang = (data.get("target_lang") or "").strip()
    context_sentence = (data.get("context_sentence") or "").strip()
    notes = (data.get("notes") or "").strip()
    tags = services.normalize_tags(data.get("tags") or "")
    cfi = (data.get("cfi") or "").strip()
    source_kind = (data.get("source_kind") or "bookplate").strip()

    existing = con.execute(
        "SELECT * FROM vocab_items WHERE user_id=? AND norm_word=?",
        (user_id, norm),
    ).fetchone()
    if existing:
        ex = dict(existing)
        merged_tags = services.normalize_tags(f"{ex.get('tags', '')}, {tags}") if tags else ex.get("tags", "")
        con.execute(
            """UPDATE vocab_items
               SET definition=?, translation=?, target_lang=?, context_sentence=?,
                   notes=?, tags=?, book_id=?, cfi=?, source_title=?, source_authors=?,
                   updated_at=datetime('now')
               WHERE id=?""",
            (
                definition or ex.get("definition", ""),
                translation or ex.get("translation", ""),
                target_lang or ex.get("target_lang", ""),
                context_sentence or ex.get("context_sentence", ""),
                notes or ex.get("notes", ""),
                merged_tags,
                ex.get("book_id") if ex.get("book_id") is not None else book_id,
                ex.get("cfi") or cfi,
                ex.get("source_title") or source_title,
                ex.get("source_authors") or source_authors,
                ex["id"],
            ),
        )
        row = con.execute(
            """SELECT v.*, b.title AS book_title, b.authors AS book_authors
               FROM vocab_items v LEFT JOIN books b ON b.id=v.book_id
               WHERE v.id=?""",
            (ex["id"],),
        ).fetchone()
        return _format_vocab_row(dict(row)), True

    cur = con.execute(
        """INSERT INTO vocab_items(
             user_id, book_id, cfi, word, norm_word, definition, translation, target_lang,
             context_sentence, notes, tags, source_title, source_authors, source_kind,
             state, next_review_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new',datetime('now'))""",
        (
            user_id, book_id, cfi, word, norm, definition, translation, target_lang,
            context_sentence, notes, tags, source_title, source_authors, source_kind,
        ),
    )
    row = con.execute(
        """SELECT v.*, b.title AS book_title, b.authors AS book_authors
           FROM vocab_items v LEFT JOIN books b ON b.id=v.book_id
           WHERE v.id=?""",
        (cur.lastrowid,),
    ).fetchone()
    return _format_vocab_row(dict(row)), False


def list_vocab(
    user_id: int,
    *,
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    state: str = "",
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """List saved vocabulary items with optional search/filter/pagination."""
    with db.conn() as con:
        items, total = _fetch_vocab(
            con, user_id, q=q, book_id=book_id, tag=tag, state=state, limit=limit, offset=offset
        )
        book_rows = con.execute(
            f"""SELECT b.id, b.title, b.authors, COUNT(v.id) AS count
                FROM vocab_items v
                JOIN books b ON b.id=v.book_id
                WHERE v.user_id=? AND v.book_id IN ({services.visible_book_ids_sql('?')})
                GROUP BY b.id
                ORDER BY count DESC, b.title COLLATE NOCASE""",
            (user_id, user_id, user_id, user_id),
        ).fetchall()
        ext_groups = _external_groups(con, user_id, include_annotations=False, include_vocab=True)
    return {
        "items": items,
        "total": total,
        "books": [dict(r) for r in book_rows],
        "external_groups": ext_groups,
    }


def save_vocab(
    user_id: int,
    *,
    word: str,
    definition: str = "",
    translation: str = "",
    target_lang: str = "",
    context_sentence: str = "",
    notes: str = "",
    tags: str = "",
    book_id: int | None = None,
    cfi: str = "",
    source_title: str = "",
    source_authors: str = "",
    source_kind: str = "bookplate",
) -> dict:
    """Create or merge a vocabulary card keyed by (user_id, norm_word)."""
    payload = {
        "word": word,
        "definition": definition,
        "translation": translation,
        "target_lang": target_lang,
        "context_sentence": context_sentence,
        "notes": notes,
        "tags": tags,
        "cfi": cfi,
        "source_title": source_title,
        "source_authors": source_authors,
        "source_kind": source_kind,
    }
    for name, val in payload.items():
        _validate_vocab_field(name, val)
    if not norm_word(word):
        raise ValidationError("word must not be empty")
    with db.conn() as con:
        item, merged = _upsert_vocab(con, user_id, {**payload, "book_id": book_id})
    return {"item": item, "merged": merged}


def update_vocab(
    user_id: int,
    vocab_id: int,
    *,
    word: str | None = None,
    definition: str | None = None,
    translation: str | None = None,
    target_lang: str | None = None,
    context_sentence: str | None = None,
    notes: str | None = None,
    tags: str | None = None,
    state: str | None = None,
) -> dict:
    """Update owned vocabulary item fields."""
    fields: dict = {}
    for name, val in (
        ("word", word),
        ("definition", definition),
        ("translation", translation),
        ("target_lang", target_lang),
        ("context_sentence", context_sentence),
        ("notes", notes),
        ("tags", tags),
    ):
        if val is not None:
            _validate_vocab_field(name, val)
            fields[name] = val
    norm: str | None = None
    if "word" in fields:
        norm = norm_word(fields["word"])
        if not norm:
            raise ValidationError("word must not be empty")
    if state is not None:
        if state not in VALID_VOCAB_STATES:
            raise ValidationError("invalid vocab state")
        fields["state"] = state
    if not fields:
        raise ValidationError("nothing to update")

    with db.conn() as con:
        existing = con.execute(
            "SELECT * FROM vocab_items WHERE id=? AND user_id=?", (vocab_id, user_id)
        ).fetchone()
        if not existing:
            raise NotFoundError("not found")
        if norm is not None:
            dup = con.execute(
                "SELECT id FROM vocab_items WHERE user_id=? AND norm_word=? AND id != ?",
                (user_id, norm, vocab_id),
            ).fetchone()
            if dup:
                raise ConflictError("another vocabulary card already has this word")
            fields["word"] = fields["word"].strip()
            fields["norm_word"] = norm
        if "tags" in fields:
            fields["tags"] = services.normalize_tags(fields["tags"])
        sets = ", ".join(f"{k}=?" for k in fields)
        con.execute(
            f"UPDATE vocab_items SET {sets}, updated_at=datetime('now') WHERE id=?",
            (*fields.values(), vocab_id),
        )
        row = con.execute(
            """SELECT v.*, b.title AS book_title, b.authors AS book_authors
               FROM vocab_items v LEFT JOIN books b ON b.id=v.book_id
               WHERE v.id=?""",
            (vocab_id,),
        ).fetchone()
    return _format_vocab_row(dict(row))


def delete_vocab(user_id: int, vocab_id: int) -> dict:
    """Delete an owned vocabulary card."""
    with db.conn() as con:
        cur = con.execute("DELETE FROM vocab_items WHERE id=? AND user_id=?", (vocab_id, user_id))
    if not cur.rowcount:
        raise NotFoundError("not found")
    return {"ok": True}


def _anki_cell(text: str) -> str:
    clean = (text or "").replace("\t", " ").replace("\r\n", "\n").replace("\r", "\n")
    return _html.escape(clean).replace("\n", "<br>")


def _csv_safe(val: str) -> str:
    s = str(val if val is not None else "")
    if s and (s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + s
    return s


def export_vocab(
    user_id: int,
    *,
    format: str = "anki",
    q: str = "",
    tag: str = "",
    state: str = "",
    book_id: int | None = None,
) -> ExportFile:
    """Export filtered vocabulary items as Anki TSV, CSV (UTF-8 BOM + formula-safe), or JSON."""
    if format not in ("anki", "csv", "json"):
        raise ValidationError("format must be anki, csv, or json")
    with db.conn() as con:
        items, _ = _fetch_vocab(
            con, user_id, q=q, tag=tag, state=state, book_id=book_id, limit=None, offset=0
        )

    if format == "json":
        return ExportFile(
            body=json.dumps(items, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            filename="bookplate-vocab.json",
            items=items,
        )

    if format == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Word", "Definition", "Translation", "Target Language", "Context", "Notes", "Source", "Tags", "State"])
        for it in items:
            writer.writerow([
                _csv_safe(it["word"]),
                _csv_safe(it["definition"]),
                _csv_safe(it["translation"]),
                _csv_safe(it["target_lang"]),
                _csv_safe(it["context_sentence"]),
                _csv_safe(it["notes"]),
                _csv_safe(it["display_title"]),
                _csv_safe(it["tags"]),
                _csv_safe(it["state"]),
            ])
        return ExportFile(
            body=buf.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            filename="bookplate-vocab.csv",
        )

    lines = [
        "#separator:tab",
        "#html:true",
        "#columns:Front\tBack\tContext\tSource\tTags",
        "#tags column:5",
    ]
    for it in items:
        back_parts = []
        if it["definition"]:
            back_parts.append(it["definition"])
        if it["translation"]:
            prefix = f"({it['target_lang']}) " if it["target_lang"] else ""
            back_parts.append(f"{prefix}{it['translation']}")
        if it["notes"]:
            back_parts.append(f"Note: {it['notes']}")
        src = it["display_title"]
        if it["display_authors"]:
            src = f"{src} — {it['display_authors']}" if src else it["display_authors"]
        anki_tags = " ".join(re.sub(r"\s+", "_", t) for t in it["tags_list"])
        front = _anki_cell(it["word"])
        if front.startswith("#"):
            front = "&#35;" + front[1:]
        lines.append("\t".join([
            front,
            _anki_cell("\n".join(back_parts)),
            _anki_cell(it["context_sentence"]),
            _anki_cell(src),
            anki_tags.replace("\t", " "),
        ]))
    return ExportFile(
        body="\n".join(lines) + "\n",
        media_type="text/tab-separated-values; charset=utf-8",
        filename="bookplate-vocab-anki.tsv",
    )


# ---------- Hybrid Daily Review & SM-2 Scheduler ----------

def _get_review_settings(con, user_id: int) -> dict:
    row = con.execute(
        "SELECT daily_highlights, daily_vocab, include_external FROM review_settings WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if not row:
        return {"daily_highlights": 5, "daily_vocab": 10, "include_external": True}
    return {
        "daily_highlights": int(row["daily_highlights"]),
        "daily_vocab": int(row["daily_vocab"]),
        "include_external": bool(row["include_external"]),
    }


def _user_tz(con, user_id: int) -> ZoneInfo:
    try:
        row = con.execute("SELECT timezone FROM users WHERE id=?", (user_id,)).fetchone()
    except sqlite3.OperationalError:
        return ZoneInfo("UTC")
    name = (row["timezone"] or "UTC").strip() if row else "UTC"
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo("UTC")


def _local_date_str(ts: str | None, tz: ZoneInfo) -> str | None:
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
    return dt.astimezone(tz).date().isoformat()


def _review_streak_days(con, user_id: int, tz: ZoneInfo | None = None) -> int:
    eff_tz = tz if tz is not None else _user_tz(con, user_id)
    all_days = {
        d
        for r in con.execute(
            "SELECT reviewed_at FROM review_logs WHERE user_id=?",
            (user_id,),
        )
        if (d := _local_date_str(r["reviewed_at"], eff_tz)) is not None
    }
    if not all_days:
        return 0
    streak = 0
    probe = datetime.now(eff_tz).date()
    if probe.isoformat() not in all_days:
        probe -= timedelta(days=1)
    while probe.isoformat() in all_days:
        streak += 1
        probe -= timedelta(days=1)
    return streak


def _review_counts(con, user_id: int, settings: dict) -> dict:
    tz = _user_tz(con, user_id)
    today_iso = datetime.now(tz).date().isoformat()
    inc_ext = settings["include_external"]
    ext_h_clause = "1=1" if inc_ext else "a.book_id IS NOT NULL"
    ext_v_clause = "1=1" if inc_ext else "v.book_id IS NOT NULL"
    due_h = con.execute(
        f"""SELECT COUNT(*) c FROM annotations a
            WHERE a.user_id=?
              AND a.kind IN ('highlight','underline')
              AND a.review_state='active'
              AND (a.book_id IS NULL OR a.book_id IN ({services.visible_book_ids_sql('?')}))
              AND ({ext_h_clause})
              AND (a.next_review_at IS NULL OR a.next_review_at <= datetime('now'))""",
        (user_id, user_id, user_id, user_id),
    ).fetchone()["c"]
    due_v = con.execute(
        f"""SELECT COUNT(*) c FROM vocab_items v
            WHERE v.user_id=?
              AND v.state != 'suspended'
              AND (v.book_id IS NULL OR v.book_id IN ({services.visible_book_ids_sql('?')}))
              AND ({ext_v_clause})
              AND (v.next_review_at IS NULL OR v.next_review_at <= datetime('now'))""",
        (user_id, user_id, user_id, user_id),
    ).fetchone()["c"]
    rev_h = 0
    rev_v = 0
    for r in con.execute(
        """SELECT item_type, reviewed_at FROM review_logs
           WHERE user_id=? AND reviewed_at >= datetime('now', '-2 days')""",
        (user_id,),
    ):
        if _local_date_str(r["reviewed_at"], tz) == today_iso:
            if r["item_type"] == "highlight":
                rev_h += 1
            elif r["item_type"] == "vocab":
                rev_v += 1
    rem_h = max(0, settings["daily_highlights"] - rev_h)
    rem_v = max(0, settings["daily_vocab"] - rev_v)
    return {
        "due_highlights": min(int(due_h), rem_h),
        "due_vocab": min(int(due_v), rem_v),
        "due_highlights_total": int(due_h),
        "due_vocab_total": int(due_v),
        "reviewed_highlights": int(rev_h),
        "reviewed_vocab": int(rev_v),
        "daily_highlights": settings["daily_highlights"],
        "daily_vocab": settings["daily_vocab"],
        "streak_days": _review_streak_days(con, user_id, tz=tz),
    }


def _vocab_next_intervals(row: dict) -> dict[str, int]:
    ef = row.get("ease_factor")
    interval = row.get("interval_days")
    reps = row.get("repetitions")
    lapses = row.get("lapses")
    out: dict[str, int] = {}
    for act in ("again", "hard", "good", "easy"):
        _, iv, _, _, _ = apply_sm2(ef, interval, reps, lapses, act)
        out[act] = int(round(iv))
    return out


def apply_sm2(ef: float, interval: float, reps: int, lapses: int, action: str) -> tuple[float, float, int, int, str]:
    """Compute the next SM-2 scheduling tuple (ef, interval, reps, lapses, state)."""
    ef = float(ef or 2.5)
    interval = float(interval or 0)
    reps = int(reps or 0)
    lapses = int(lapses or 0)
    if action == "again":
        reps = 0
        lapses += 1
        ef = max(1.3, round(ef - 0.2, 2))
        interval = 1.0
        state = "learning"
    elif action == "hard":
        ef = max(1.3, round(ef - 0.15, 2))
        interval = 1.0 if reps == 0 else float(max(1, round(interval * 1.2)))
        reps = max(1, reps + 1)
        state = "review"
    elif action == "good":
        reps += 1
        if reps == 1:
            interval = 1.0
        elif reps == 2:
            interval = 6.0
        else:
            interval = float(max(1, round(interval * ef)))
        state = "review"
    elif action == "easy":
        reps += 1
        ef = min(3.0, round(ef + 0.15, 2))
        if reps == 1:
            interval = 4.0
        else:
            interval = float(round(max(6.0, interval * ef * 1.3)))
        state = "review"
    else:
        raise ValidationError("invalid vocab review action (expected again/hard/good/easy)")
    interval = min(MAX_SM2_INTERVAL_DAYS, max(1.0, interval))
    return ef, interval, reps, lapses, state


def get_review_settings(user_id: int) -> dict:
    """Return Daily Review settings for `user_id`."""
    with db.conn() as con:
        return _get_review_settings(con, user_id)


def update_review_settings(
    user_id: int,
    *,
    daily_highlights: int = 5,
    daily_vocab: int = 10,
    include_external: bool = True,
) -> dict:
    """Validate and persist Daily Review settings for `user_id`."""
    if isinstance(daily_highlights, bool) or not isinstance(daily_highlights, int):
        raise ValidationError("daily_highlights must be an integer between 0 and 50")
    if isinstance(daily_vocab, bool) or not isinstance(daily_vocab, int):
        raise ValidationError("daily_vocab must be an integer between 0 and 100")
    if not (0 <= daily_highlights <= 50):
        raise ValidationError("daily_highlights must be between 0 and 50")
    if not (0 <= daily_vocab <= 100):
        raise ValidationError("daily_vocab must be between 0 and 100")
    with db.conn() as con:
        con.execute(
            """INSERT INTO review_settings(user_id, daily_highlights, daily_vocab, include_external, updated_at)
               VALUES(?,?,?,?,datetime('now'))
               ON CONFLICT(user_id) DO UPDATE SET
                 daily_highlights=excluded.daily_highlights,
                 daily_vocab=excluded.daily_vocab,
                 include_external=excluded.include_external,
                 updated_at=datetime('now')""",
            (user_id, daily_highlights, daily_vocab, 1 if include_external else 0),
        )
        return _get_review_settings(con, user_id)


def get_daily_review(user_id: int) -> dict:
    """Build today's Daily Review queue of due highlights and vocabulary items."""
    with db.conn() as con:
        cfg = _get_review_settings(con, user_id)
        counts = _review_counts(con, user_id, cfg)
        ext_clause = "1=1" if cfg["include_external"] else "a.book_id IS NOT NULL"
        highlights = []
        if counts["due_highlights"] > 0:
            rows = con.execute(
                f"""SELECT a.*, u.username,
                           b.title AS book_title, b.authors AS book_authors,
                           b.ext, b.cover_ext, b.cover_mtime
                    FROM annotations a
                    JOIN users u ON u.id=a.user_id
                    LEFT JOIN books b ON b.id=a.book_id
                    WHERE a.user_id=?
                      AND a.kind IN ('highlight','underline')
                      AND a.review_state='active'
                      AND (a.book_id IS NULL OR a.book_id IN ({services.visible_book_ids_sql('?')}))
                      AND ({ext_clause})
                      AND (a.next_review_at IS NULL OR a.next_review_at <= datetime('now'))
                    ORDER BY a.favorited DESC, a.next_review_at IS NOT NULL, a.next_review_at ASC, RANDOM()
                    LIMIT ?""",
                (user_id, user_id, user_id, user_id, counts["due_highlights"]),
            ).fetchall()
            highlights = [_format_anno_row(dict(r), user_id) for r in rows]

        vocab = []
        if counts["due_vocab"] > 0:
            ext_v_clause = "1=1" if cfg["include_external"] else "v.book_id IS NOT NULL"
            vrows = con.execute(
                f"""SELECT v.*, b.title AS book_title, b.authors AS book_authors
                    FROM vocab_items v
                    LEFT JOIN books b ON b.id=v.book_id
                    WHERE v.user_id=?
                      AND v.state != 'suspended'
                      AND (v.book_id IS NULL OR v.book_id IN ({services.visible_book_ids_sql('?')}))
                      AND ({ext_v_clause})
                      AND (v.next_review_at IS NULL OR v.next_review_at <= datetime('now'))
                    ORDER BY CASE v.state WHEN 'learning' THEN 0 WHEN 'review' THEN 1 ELSE 2 END,
                             v.next_review_at IS NOT NULL, v.next_review_at ASC, v.id ASC
                    LIMIT ?""",
                (user_id, user_id, user_id, user_id, counts["due_vocab"]),
            ).fetchall()
            for r in vrows:
                item = _format_vocab_row(dict(r))
                item["next_intervals"] = _vocab_next_intervals(item)
                vocab.append(item)

    return {
        "highlights": highlights,
        "vocab": vocab,
        "counts": counts,
        "settings": cfg,
    }


def submit_review(user_id: int, *, item_type: str, item_id: int, action: str) -> dict:
    """Record a Daily Review decision for a highlight or vocabulary item."""
    if item_type == "highlight":
        if action not in ("keep", "favorite", "archive", "snooze"):
            raise ValidationError("invalid highlight review action (expected keep/favorite/archive/snooze)")
    elif item_type == "vocab":
        if action not in ("again", "hard", "good", "easy"):
            raise ValidationError("invalid vocab review action (expected again/hard/good/easy)")
    else:
        raise ValidationError("invalid item_type (expected highlight/vocab)")
    now = datetime.now(timezone.utc)
    with db.conn() as con:
        if item_type == "highlight":
            row = con.execute(
                "SELECT * FROM annotations WHERE id=? AND user_id=?",
                (item_id, user_id),
            ).fetchone()
            if not row:
                raise NotFoundError("highlight not found")
            if row["kind"] not in ("highlight", "underline"):
                raise ValidationError("bookmarks cannot be reviewed")
            prev_snapshot = {
                "favorited": row["favorited"],
                "review_state": row["review_state"],
                "review_count": row["review_count"],
                "review_interval_days": row["review_interval_days"],
                "next_review_at": row["next_review_at"],
                "last_reviewed_at": row["last_reviewed_at"],
            }
            cur_int = float(row["review_interval_days"] or 1)
            cur_cnt = int(row["review_count"] or 0)
            fav = int(row["favorited"] or 0)
            rev_state = row["review_state"] or "active"
            next_at: str | None = None
            if action == "keep":
                cur_cnt += 1
                cur_int = min(180.0, max(3.0, round(cur_int * 1.8, 1)))
                next_at = (now + timedelta(days=cur_int)).strftime("%Y-%m-%d %H:%M:%S")
            elif action == "favorite":
                fav = 1
                cur_cnt += 1
                cur_int = min(30.0, max(3.0, round(cur_int * 1.25, 1)))
                next_at = (now + timedelta(days=cur_int)).strftime("%Y-%m-%d %H:%M:%S")
            elif action == "snooze":
                next_at = (now + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            elif action == "archive":
                rev_state = "archived"
                next_at = None
            con.execute(
                """UPDATE annotations
                   SET favorited=?, review_state=?, review_count=?, review_interval_days=?,
                       next_review_at=?, last_reviewed_at=datetime('now')
                   WHERE id=?""",
                (fav, rev_state, cur_cnt, cur_int, next_at, item_id),
            )
            log_cur = con.execute(
                "INSERT INTO review_logs(user_id, item_type, item_id, action, prev_state_json) VALUES(?,?,?,?,?)",
                (user_id, "highlight", item_id, action, json.dumps(prev_snapshot)),
            )
            log_id = log_cur.lastrowid
            updated = con.execute(
                """SELECT a.*, u.username, b.title AS book_title, b.authors AS book_authors,
                          b.ext, b.cover_ext, b.cover_mtime
                   FROM annotations a
                   JOIN users u ON u.id=a.user_id
                   LEFT JOIN books b ON b.id=a.book_id
                   WHERE a.id=?""",
                (item_id,),
            ).fetchone()
            item_out = _format_anno_row(dict(updated), user_id)
        else:
            row = con.execute(
                "SELECT * FROM vocab_items WHERE id=? AND user_id=?",
                (item_id, user_id),
            ).fetchone()
            if not row:
                raise NotFoundError("vocab item not found")
            prev_snapshot = {
                "ease_factor": row["ease_factor"],
                "interval_days": row["interval_days"],
                "repetitions": row["repetitions"],
                "lapses": row["lapses"],
                "state": row["state"],
                "next_review_at": row["next_review_at"],
                "last_reviewed_at": row["last_reviewed_at"],
            }
            ef, interval, reps, lapses, state = apply_sm2(
                row["ease_factor"], row["interval_days"], row["repetitions"], row["lapses"], action
            )
            next_at = (now + timedelta(days=interval)).strftime("%Y-%m-%d %H:%M:%S")
            con.execute(
                """UPDATE vocab_items
                   SET ease_factor=?, interval_days=?, repetitions=?, lapses=?, state=?,
                       next_review_at=?, last_reviewed_at=datetime('now'), updated_at=datetime('now')
                   WHERE id=?""",
                (ef, interval, reps, lapses, state, next_at, item_id),
            )
            log_cur = con.execute(
                "INSERT INTO review_logs(user_id, item_type, item_id, action, prev_state_json) VALUES(?,?,?,?,?)",
                (user_id, "vocab", item_id, action, json.dumps(prev_snapshot)),
            )
            log_id = log_cur.lastrowid
            updated = con.execute(
                """SELECT v.*, b.title AS book_title, b.authors AS book_authors
                   FROM vocab_items v LEFT JOIN books b ON b.id=v.book_id
                   WHERE v.id=?""",
                (item_id,),
            ).fetchone()
            item_out = _format_vocab_row(dict(updated))
            item_out["next_intervals"] = _vocab_next_intervals(item_out)
        cfg = _get_review_settings(con, user_id)
        counts = _review_counts(con, user_id, cfg)
    return {"item": item_out, "counts": counts, "review_log_id": log_id}


def undo_review(user_id: int, *, log_id: int | None = None) -> dict:
    """Undo a Daily Review action (specific log_id or most recent) and restore prior scheduling state."""
    with db.conn() as con:
        if log_id is not None:
            log = con.execute(
                "SELECT * FROM review_logs WHERE id=? AND user_id=?",
                (log_id, user_id),
            ).fetchone()
        else:
            log = con.execute(
                "SELECT * FROM review_logs WHERE user_id=? ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        if not log:
            raise NotFoundError("review action not found")
        raw_prev = log["prev_state_json"] or ""
        try:
            prev = json.loads(raw_prev) if raw_prev else None
        except json.JSONDecodeError:
            prev = None
        if not isinstance(prev, dict):
            raise ValidationError("review action cannot be undone")
        item_type = log["item_type"]
        item_id = log["item_id"]
        if item_type == "highlight":
            con.execute(
                """UPDATE annotations
                   SET favorited=?, review_state=?, review_count=?, review_interval_days=?,
                       next_review_at=?, last_reviewed_at=?
                   WHERE id=? AND user_id=?""",
                (
                    prev.get("favorited", 0),
                    prev.get("review_state", "active"),
                    prev.get("review_count", 0),
                    prev.get("review_interval_days", 1),
                    prev.get("next_review_at"),
                    prev.get("last_reviewed_at"),
                    item_id,
                    user_id,
                ),
            )
            con.execute("DELETE FROM review_logs WHERE id=?", (log["id"],))
            updated = con.execute(
                """SELECT a.*, u.username, b.title AS book_title, b.authors AS book_authors,
                          b.ext, b.cover_ext, b.cover_mtime
                   FROM annotations a
                   JOIN users u ON u.id=a.user_id
                   LEFT JOIN books b ON b.id=a.book_id
                   WHERE a.id=?""",
                (item_id,),
            ).fetchone()
            item_out = _format_anno_row(dict(updated), user_id) if updated else None
        else:
            con.execute(
                """UPDATE vocab_items
                   SET ease_factor=?, interval_days=?, repetitions=?, lapses=?, state=?,
                       next_review_at=?, last_reviewed_at=?, updated_at=datetime('now')
                   WHERE id=? AND user_id=?""",
                (
                    prev.get("ease_factor", 2.5),
                    prev.get("interval_days", 0),
                    prev.get("repetitions", 0),
                    prev.get("lapses", 0),
                    prev.get("state", "new"),
                    prev.get("next_review_at"),
                    prev.get("last_reviewed_at"),
                    item_id,
                    user_id,
                ),
            )
            con.execute("DELETE FROM review_logs WHERE id=?", (log["id"],))
            updated = con.execute(
                """SELECT v.*, b.title AS book_title, b.authors AS book_authors
                   FROM vocab_items v LEFT JOIN books b ON b.id=v.book_id
                   WHERE v.id=?""",
                (item_id,),
            ).fetchone()
            if updated:
                item_out = _format_vocab_row(dict(updated))
                item_out["next_intervals"] = _vocab_next_intervals(item_out)
            else:
                item_out = None
        cfg = _get_review_settings(con, user_id)
        counts = _review_counts(con, user_id, cfg)
    return {
        "ok": True,
        "item_type": item_type,
        "item_id": item_id,
        "item": item_out,
        "counts": counts,
    }


# ---------- Kindle & Kobo Importers ----------

def _dedup_hash(source: str, title: str, text: str, location: str) -> str:
    nt = services.norm_title(title or "")
    body = re.sub(r"\s+", " ", (text or "").strip().lower())[:200]
    loc = re.sub(r"\s+", " ", (location or "").strip().lower())[:120]
    raw = f"{source}|{nt}|{body}|{loc}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:32]


def _load_visible_books(con, user_id: int) -> list[dict]:
    return [
        dict(r)
        for r in con.execute(
            f"""SELECT b.id, b.title, b.norm_title, b.authors, b.isbn
                FROM books b
                WHERE b.id IN ({services.visible_book_ids_sql('?')})
                ORDER BY b.title COLLATE NOCASE, b.id""",
            (user_id, user_id, user_id),
        ).fetchall()
    ]


def _parse_title_author(line: str) -> tuple[str, str]:
    s = line.strip().lstrip("\ufeff")
    if s.endswith(")") and "(" in s:
        depth = 0
        split_idx = -1
        for i in range(len(s) - 1, -1, -1):
            ch = s[i]
            if ch == ")":
                depth += 1
            elif ch == "(":
                depth -= 1
                if depth == 0:
                    split_idx = i
                    break
        if split_idx > 0:
            title = s[:split_idx].strip()
            author = s[split_idx + 1: -1].strip()
            if title:
                return title, author
    return s, ""


def _parse_kindle_loc_range(loc_str: str) -> tuple[int | None, int | None]:
    nums = [int(x) for x in re.findall(r"\d+", loc_str or "")]
    if not nums:
        return None, None
    return nums[0], nums[-1]


_KINDLE_LOC_RE = re.compile(
    r"(?:location|loc\.?|position|posici[oó]n|posizione|位置\s*(?:No\.)?)\s*([\d-]+)",
    re.I,
)
_KINDLE_PAGE_RE = re.compile(
    r"(?:page|p[aá]gina|seite|pagina|ページ|页)\s*([\d-]+)",
    re.I,
)


def parse_kindle_clippings(text: str) -> list[dict]:
    """Parse a Kindle `My Clippings.txt` string into normalized highlight/bookmark entries."""
    entries: list[dict] = []
    blocks = text.replace("\r\n", "\n").replace("\r", "\n").split("==========")
    last_highlight_by_book: dict[str, dict] = {}
    for block in blocks:
        if len(entries) >= MAX_IMPORT_HIGHLIGHTS:
            break
        lines = [ln.rstrip() for ln in block.strip("\n ").split("\n")]
        lines = [ln for ln in lines if ln.strip() != ""]
        if len(lines) < 2:
            continue
        title, authors = _parse_title_author(lines[0])
        title = title[:300]
        authors = authors[:300]
        if not title:
            continue
        meta_line = lines[1].strip()
        meta_lower = meta_line.lower()
        if any(k in meta_lower for k in ("bookmark", "signet", "lesezeichen", "marcador", "segnalibro", "ブックマーク", "书签")):
            kind = "bookmark"
        elif any(k in meta_lower for k in ("note", "notiz", "nota", "メモ", "笔记")):
            kind = "note"
        elif any(k in meta_lower for k in ("highlight", "surlignement", "markierung", "subrayado", "evidenziazione", "ハイライト", "标注")):
            kind = "highlight"
        else:
            kind = "highlight"
        # Match Location/Position BEFORE Page so "on page 12 | Location 180-185" merges notes cleanly
        loc_m = _KINDLE_LOC_RE.search(meta_line) or _KINDLE_PAGE_RE.search(meta_line)
        location = (loc_m.group(0).strip() if loc_m else meta_line.split("|")[0].strip().lstrip("- ").strip())[:512]
        body = "\n".join(lines[2:]).strip()
        if "you have reached the clipping limit" in body.lower():
            continue
        if kind != "bookmark" and not body:
            continue
        text_val = body[:2000] if kind != "note" else ""
        note_val = body[:5000] if kind == "note" else ""
        book_key = services.norm_title(title)
        if kind == "note":
            prev = last_highlight_by_book.get(book_key)
            if prev:
                p1, p2 = _parse_kindle_loc_range(prev.get("location", ""))
                n1, _ = _parse_kindle_loc_range(location)
                if p1 is not None and n1 is not None and (p1 - 5 <= n1 <= (p2 or p1) + 5):
                    prev["note"] = (f"{prev['note']}\n{note_val}".strip() if prev["note"] else note_val)[:5000]
                    continue
        entry = {
            "source_title": title,
            "source_authors": authors,
            "isbn": "",
            "kind": "bookmark" if kind == "bookmark" else "highlight",
            "text": text_val,
            "note": note_val,
            "location": location,
            "dedup_hash": _dedup_hash("kindle", title, body, location),
        }
        entries.append(entry)
        if kind == "highlight":
            last_highlight_by_book[book_key] = entry
    return entries


def parse_kobo_sqlite(tmp_path: str) -> tuple[list[dict], list[dict]]:
    """Read highlights and WordList entries from a KoboReader.sqlite file safely read-only."""
    # immutable=1 handles WAL-mode Kobo DBs safely without creating -wal/-shm sidecars
    uri = f"{Path(tmp_path).resolve().as_uri()}?mode=ro&immutable=1"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA trusted_schema = OFF")
        con.execute("PRAGMA query_only = ON")
        table_map = {
            r[0].lower(): r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND (sql IS NULL OR UPPER(sql) NOT LIKE 'CREATE VIRTUAL TABLE%')"
            ).fetchall()
        }

        def _col_map(tbl: str) -> dict[str, str]:
            return {r[1].lower(): r[1] for r in con.execute(f'PRAGMA table_info("{tbl}")').fetchall()}

        highlights: list[dict] = []
        vocab: list[dict] = []
        content_map: dict[str, dict] = {}
        if "content" in table_map:
            ctbl = table_map["content"]
            cmap = _col_map(ctbl)
            if "contentid" in cmap:
                cid_col = f'"{cmap["contentid"]}"'
                isbn_expr = f'"{cmap["isbn"]}" AS ISBN' if "isbn" in cmap else "'' AS ISBN"
                attr_expr = f'"{cmap["attribution"]}" AS Attribution' if "attribution" in cmap else "'' AS Attribution"
                title_expr = f'"{cmap["title"]}" AS Title' if "title" in cmap else "'' AS Title"
                where_ct = f' WHERE "{cmap["contenttype"]}" = 6' if "contenttype" in cmap else ""
                for r in con.execute(
                    f'SELECT {cid_col} AS ContentID, {title_expr}, {attr_expr}, {isbn_expr} FROM "{ctbl}"{where_ct}'
                ):
                    cid = str(r["ContentID"] or "")
                    if cid:
                        content_map[cid] = {
                            "title": str(r["Title"] or "").strip()[:300],
                            "authors": str(r["Attribution"] or "").strip()[:300],
                            "isbn": str(r["ISBN"] or "").strip()[:64],
                        }

        if "bookmark" in table_map:
            btbl = table_map["bookmark"]
            bmap = _col_map(btbl)
            hidden_expr = f'"{bmap["hidden"]}" AS Hidden' if "hidden" in bmap else "'false' AS Hidden"
            start_expr = f'"{bmap["startcontainerpath"]}" AS StartContainerPath' if "startcontainerpath" in bmap else "'' AS StartContainerPath"
            note_expr = f'"{bmap["annotation"]}" AS Annotation' if "annotation" in bmap else "'' AS Annotation"
            text_expr = f'"{bmap["text"]}" AS Text' if "text" in bmap else "'' AS Text"
            vol_expr = f'"{bmap["volumeid"]}" AS VolumeID' if "volumeid" in bmap else "'' AS VolumeID"
            for r in con.execute(
                f'SELECT {vol_expr}, {text_expr}, {note_expr}, {start_expr}, {hidden_expr} FROM "{btbl}"'
            ):
                if len(highlights) >= MAX_IMPORT_HIGHLIGHTS:
                    break
                if str(r["Hidden"] or "").strip().lower() in ("true", "1"):
                    continue
                text = str(r["Text"] or "").strip()[:2000]
                note = str(r["Annotation"] or "").strip()[:5000]
                if not text and not note:
                    continue
                vol_id = str(r["VolumeID"] or "")
                meta = content_map.get(vol_id) or {}
                title = (meta.get("title") or Path(vol_id).stem or "Unknown Kobo Book")[:300]
                authors = (meta.get("authors") or "")[:300]
                isbn = meta.get("isbn") or ""
                loc = str(r["StartContainerPath"] or "").strip()[:512]
                highlights.append({
                    "source_title": title,
                    "source_authors": authors,
                    "isbn": isbn,
                    "kind": "highlight",
                    "text": text,
                    "note": note,
                    "location": loc,
                    "dedup_hash": _dedup_hash("kobo", title, text or note, loc),
                })

        if "wordlist" in table_map:
            wtbl = table_map["wordlist"]
            wmap = _col_map(wtbl)
            if "text" in wmap:
                text_col = f'"{wmap["text"]}" AS Text'
                vol_expr = f'"{wmap["volumeid"]}" AS VolumeId' if "volumeid" in wmap else "'' AS VolumeId"
                for r in con.execute(f'SELECT {text_col}, {vol_expr} FROM "{wtbl}"'):
                    if len(vocab) >= MAX_IMPORT_VOCAB:
                        break
                    raw_word = str(r["Text"] or "").strip()[:200]
                    if not raw_word or not norm_word(raw_word):
                        continue
                    vol_id = str(r["VolumeId"] or "")
                    meta = content_map.get(vol_id) or {}
                    vocab.append({
                        "word": raw_word,
                        "source_title": (meta.get("title") or "")[:300],
                        "source_authors": (meta.get("authors") or "")[:300],
                        "isbn": meta.get("isbn") or "",
                    })
        return highlights, vocab
    except sqlite3.DatabaseError as exc:
        raise ValidationError(f"failed to read Kobo SQLite database: {exc}") from exc
    finally:
        con.close()


def _process_import(
    source_kind: str,
    user_id: int,
    highlights: list[dict],
    vocab: list[dict],
    *,
    dry_run: bool,
    add_unmatched_to_wishlist: bool,
) -> dict:
    with db.conn() as con:
        shelf_index = shelf_matcher.build_shelf_index(_load_visible_books(con, user_id))
        existing_hashes = {
            r["dedup_hash"]
            for r in con.execute(
                "SELECT dedup_hash FROM annotations WHERE user_id=? AND dedup_hash IS NOT NULL",
                (user_id,),
            ).fetchall()
        }
        existing_vocab = {
            r["norm_word"]
            for r in con.execute("SELECT norm_word FROM vocab_items WHERE user_id=?", (user_id,)).fetchall()
        }
        existing_wishlist = {
            services.norm_title(r["title"])
            for r in con.execute("SELECT title FROM wishlist WHERE user_id=?", (user_id,)).fetchall()
        }

        matched_map: dict[int, dict] = {}
        unmatched_map: dict[str, dict] = {}
        new_h = 0
        dup_h = 0
        seen_hashes: set[str] = set()

        for h in highlights:
            dh = h["dedup_hash"]
            if dh in existing_hashes or dh in seen_hashes:
                dup_h += 1
                continue
            seen_hashes.add(dh)
            new_h += 1
            mbook = shelf_matcher.match_book(
                shelf_index,
                title=h["source_title"],
                authors=h["source_authors"],
                isbns=h.get("isbn", ""),
            )
            if mbook:
                slot = matched_map.setdefault(
                    mbook["id"],
                    {"book_id": mbook["id"], "title": mbook["title"], "authors": mbook["authors"], "count": 0},
                )
                slot["count"] += 1
            else:
                ukey = services.norm_title(h["source_title"]) or h["source_title"].lower()
                slot = unmatched_map.setdefault(
                    ukey,
                    {"title": h["source_title"], "authors": h["source_authors"], "count": 0},
                )
                slot["count"] += 1

            if not dry_run:
                next_rev = "datetime('now', '+1 day')" if h["kind"] == "highlight" else "NULL"
                con.execute(
                    f"""INSERT INTO annotations(
                          user_id, book_id, cfi, text, note, color, kind, shared,
                          tags, source_title, source_authors, source_kind, source_location,
                          dedup_hash, next_review_at
                        ) VALUES(?,?,?,?,?,'yellow',?,0,'',?,?,?,?,?,{next_rev})""",
                    (
                        user_id,
                        mbook["id"] if mbook else None,
                        "",
                        h["text"],
                        h["note"],
                        h["kind"],
                        h["source_title"],
                        h["source_authors"],
                        source_kind,
                        h["location"],
                        dh,
                    ),
                )

        new_v = 0
        dup_v = 0
        seen_words: set[str] = set()
        for v in vocab:
            nw = norm_word(v["word"])
            if not nw:
                continue
            if nw in existing_vocab or nw in seen_words:
                dup_v += 1
                continue
            seen_words.add(nw)
            new_v += 1
            mbook = shelf_matcher.match_book(
                shelf_index,
                title=v.get("source_title", ""),
                authors=v.get("source_authors", ""),
                isbns=v.get("isbn", ""),
            )
            if not dry_run:
                _upsert_vocab(con, user_id, {
                    "word": (v["word"] or "").strip()[:_VOCAB_MAX_LENGTHS["word"]],
                    "book_id": mbook["id"] if mbook else None,
                    "source_title": (v.get("source_title") or "").strip()[:_VOCAB_MAX_LENGTHS["source_title"]],
                    "source_authors": (v.get("source_authors") or "").strip()[:_VOCAB_MAX_LENGTHS["source_authors"]],
                    "source_kind": (source_kind or "bookplate").strip()[:_VOCAB_MAX_LENGTHS["source_kind"]],
                })

        wishlisted = 0
        if not dry_run and add_unmatched_to_wishlist:
            for ukey, ubook in unmatched_map.items():
                if ukey and ukey not in existing_wishlist:
                    con.execute(
                        "INSERT INTO wishlist(user_id, title, authors, source) VALUES(?,?,?,?)",
                        (user_id, ubook["title"], ubook["authors"], source_kind),
                    )
                    existing_wishlist.add(ukey)
                    wishlisted += 1

    return {
        "dry_run": dry_run,
        "source": source_kind,
        "total_highlights": len(highlights),
        "new_highlights": new_h,
        "duplicate_highlights": dup_h,
        "total_vocab": len(vocab),
        "new_vocab": new_v,
        "duplicate_vocab": dup_v,
        "matched_books": sorted(matched_map.values(), key=lambda x: (-x["count"], x["title"].lower())),
        "unmatched_books": sorted(unmatched_map.values(), key=lambda x: (-x["count"], x["title"].lower())),
        "wishlisted": wishlisted,
    }


def import_kindle_clippings(
    user_id: int,
    data: bytes,
    *,
    dry_run: bool = False,
    add_unmatched_to_wishlist: bool = False,
) -> dict:
    """Import raw Kindle `My Clippings.txt` bytes into the user's Notebook."""
    if len(data) > MAX_CLIPPINGS_BYTES:
        raise ValidationError("Clippings file exceeds 20 MB limit")
    if not data:
        raise ValidationError("empty file")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1", errors="replace")
    highlights = parse_kindle_clippings(text)
    if not highlights:
        raise ValidationError("no Kindle highlights found — expected a My Clippings.txt file")
    return _process_import(
        "kindle", user_id, highlights, [], dry_run=dry_run, add_unmatched_to_wishlist=add_unmatched_to_wishlist
    )


def import_kobo_sqlite(
    user_id: int,
    data: bytes,
    *,
    dry_run: bool = False,
    add_unmatched_to_wishlist: bool = False,
) -> dict:
    """Import raw `KoboReader.sqlite` bytes (highlights + WordList) into the user's Notebook."""
    if len(data) > MAX_KOBO_DB_BYTES:
        raise ValidationError("Kobo database exceeds 100 MB limit")
    if len(data) < 16 or data[:16] != SQLITE_MAGIC:
        raise ValidationError("invalid SQLite database file (expected KoboReader.sqlite)")
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="kobo-import-", suffix=".sqlite")
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        highlights, vocab = parse_kobo_sqlite(tmp_path)
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)
    return _process_import(
        "kobo", user_id, highlights, vocab, dry_run=dry_run, add_unmatched_to_wishlist=add_unmatched_to_wishlist
    )
