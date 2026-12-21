"""Unified Notebook, Vocabulary Builder, Hybrid Daily Review (SM-2 + resurfacing),
and Kindle/Kobo highlight & word-list importers."""
import asyncio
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from .. import db, services
from ..auth import UserDep

router = APIRouter(prefix="/api")

MAX_CLIPPINGS_BYTES = 20 * 1024 * 1024
MAX_KOBO_DB_BYTES = 100 * 1024 * 1024
MAX_IMPORT_HIGHLIGHTS = 25000
MAX_IMPORT_VOCAB = 10000
MAX_SM2_INTERVAL_DAYS = 3650.0
SQLITE_MAGIC = b"SQLite format 3\x00"


# ---------- shared helpers ----------

def _norm_word(word: str) -> str:
    s = unicodedata.normalize("NFC", (word or "").strip().lower())
    # Strip only leading/trailing non-(letter, number, combining mark) chars so
    # NFD diacritics and Indic/Thai/Arabic combining marks are preserved cleanly.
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


def _dedup_hash(source: str, title: str, text: str, location: str) -> str:
    nt = services.norm_title(title or "")
    body = re.sub(r"\s+", " ", (text or "").strip().lower())[:200]
    loc = re.sub(r"\s+", " ", (location or "").strip().lower())[:120]
    raw = f"{source}|{nt}|{body}|{loc}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:32]


def _author_tokens(raw: str | None) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (raw or "").lower()) if len(t) >= 2}


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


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
    d["is_external"] = d.get("book_id") is None
    d["display_title"] = (d.get("book_title") or d.get("source_title") or "").strip()
    d["display_authors"] = (d.get("book_authors") or d.get("source_authors") or "").strip()
    d["tags_list"] = _tags_list(d.get("tags"))
    return d


def _load_visible_books(con, user_id: int) -> list[dict]:
    return [
        dict(r)
        for r in con.execute(
            f"""SELECT b.id, b.title, b.norm_title, b.authors, b.isbn, b.ext, b.cover_ext, b.cover_mtime
                FROM books b
                WHERE b.id IN ({services.visible_book_ids_sql('?')})
                ORDER BY b.title COLLATE NOCASE, b.id""",
            (user_id, user_id, user_id),
        ).fetchall()
    ]


def _match_shelf_book(
    books: list[dict], title: str, authors: str = "", isbn: str = ""
) -> dict | None:
    clean_isbn = re.sub(r"[^0-9Xx]", "", isbn or "").upper()
    if clean_isbn and len(clean_isbn) >= 10:
        for b in books:
            bi = re.sub(r"[^0-9Xx]", "", b.get("isbn") or "").upper()
            if bi and bi == clean_isbn:
                return b
    nt = services.norm_title(title or "")
    if not nt:
        return None
    title_hits = [b for b in books if (b.get("norm_title") or services.norm_title(b.get("title") or "")) == nt]
    if not title_hits:
        return None
    atoks = _author_tokens(authors)
    if atoks:
        for b in title_hits:
            if atoks & _author_tokens(b.get("authors")):
                return b
    if len(title_hits) == 1:
        return title_hits[0]
    return title_hits[0] if not atoks else None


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


def _review_streak_days(con, user_id: int) -> int:
    all_days = {
        r["d"]
        for r in con.execute(
            "SELECT DISTINCT date(reviewed_at) d FROM review_logs WHERE user_id=?",
            (user_id,),
        )
    }
    if not all_days:
        return 0
    streak = 0
    probe = datetime.now(timezone.utc).date()
    if probe.isoformat() not in all_days:
        probe -= timedelta(days=1)
    while probe.isoformat() in all_days:
        streak += 1
        probe -= timedelta(days=1)
    return streak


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
    favorited: int = 0,
    limit: int | None = 100,
    offset: int = 0,
) -> tuple[list[dict], int]:
    base_params: list = []
    wheres: list[str] = []

    if source == "shared":
        base_sql = f"""SELECT a.*, u.username,
                         b.title AS book_title, b.authors AS book_authors,
                         b.ext, b.cover_ext, b.cover_mtime
                  FROM annotations a
                  JOIN users u ON u.id=a.user_id
                  JOIN books b ON b.id=a.book_id
                  WHERE a.shared=1 AND a.book_id IN ({services.visible_book_ids_sql('?')})"""
        base_params.extend([user_id, user_id, user_id])
    else:
        base_sql = f"""SELECT a.*, u.username,
                         b.title AS book_title, b.authors AS book_authors,
                         b.ext, b.cover_ext, b.cover_mtime
                  FROM annotations a
                  JOIN users u ON u.id=a.user_id
                  LEFT JOIN books b ON b.id=a.book_id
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
    if color in ("yellow", "green", "blue", "red", "under"):
        wheres.append("a.color=?")
        base_params.append(color)
    if kind in ("highlight", "underline", "bookmark"):
        wheres.append("a.kind=?")
        base_params.append(kind)
    if favorited and source != "shared":
        wheres.append("a.favorited=1")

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
        sql += " ORDER BY a.created_at DESC, a.id DESC"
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
        wheres.append("v.book_id=?")
        base_params.append(book_id)
    if state in ("new", "learning", "review", "suspended"):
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
        sql = f"""SELECT v.*, b.title AS book_title, b.authors AS book_authors
                  FROM vocab_items v
                  LEFT JOIN books b ON b.id=v.book_id
                  WHERE {' AND '.join(q_wheres)}
                  ORDER BY v.updated_at DESC, v.id DESC"""
        return [dict(r) for r in con.execute(sql, params).fetchall()]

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


def _upsert_vocab(con, user_id: int, data: dict) -> tuple[dict, bool]:
    word = (data.get("word") or "").strip()[:200]
    norm = _norm_word(word)
    if not norm:
        raise HTTPException(422, "word must not be empty")

    book_id = data.get("book_id")
    source_title = (data.get("source_title") or "").strip()[:300]
    source_authors = (data.get("source_authors") or "").strip()[:300]
    if book_id is not None:
        if not services.book_visible(con, user_id, book_id):
            raise HTTPException(404, "book not found")
        if not source_title:
            brow = con.execute("SELECT title, authors FROM books WHERE id=?", (book_id,)).fetchone()
            if brow:
                source_title = (brow["title"] or "").strip()[:300]
                if not source_authors:
                    source_authors = (brow["authors"] or "").strip()[:300]

    definition = (data.get("definition") or "").strip()[:4000]
    translation = (data.get("translation") or "").strip()[:2000]
    target_lang = (data.get("target_lang") or "").strip()[:40]
    context_sentence = (data.get("context_sentence") or "").strip()[:2000]
    notes = (data.get("notes") or "").strip()[:2000]
    tags = services.normalize_tags(data.get("tags") or "")
    cfi = (data.get("cfi") or "").strip()[:512]
    source_kind = (data.get("source_kind") or "bookplate").strip()[:32]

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


def _review_counts(con, user_id: int, settings: dict) -> dict:
    inc_ext = settings["include_external"]
    ext_clause = "1=1" if inc_ext else "a.book_id IS NOT NULL"
    due_h = con.execute(
        f"""SELECT COUNT(*) c FROM annotations a
            WHERE a.user_id=?
              AND a.kind IN ('highlight','underline')
              AND a.review_state='active'
              AND (a.book_id IS NULL OR a.book_id IN ({services.visible_book_ids_sql('?')}))
              AND ({ext_clause})
              AND (a.next_review_at IS NULL OR a.next_review_at <= datetime('now'))""",
        (user_id, user_id, user_id, user_id),
    ).fetchone()["c"]
    due_v = con.execute(
        """SELECT COUNT(*) c FROM vocab_items v
           WHERE v.user_id=?
             AND v.state != 'suspended'
             AND (v.next_review_at IS NULL OR v.next_review_at <= datetime('now'))""",
        (user_id,),
    ).fetchone()["c"]
    rev_h = con.execute(
        """SELECT COUNT(*) c FROM review_logs
           WHERE user_id=? AND item_type='highlight' AND date(reviewed_at)=date('now')""",
        (user_id,),
    ).fetchone()["c"]
    rev_v = con.execute(
        """SELECT COUNT(*) c FROM review_logs
           WHERE user_id=? AND item_type='vocab' AND date(reviewed_at)=date('now')""",
        (user_id,),
    ).fetchone()["c"]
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
        "streak_days": _review_streak_days(con, user_id),
    }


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


# ---------- A. Cross-Book Notebook & Tags ----------

@router.get("/notebook/highlights")
def list_notebook_highlights(
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    color: str = "",
    kind: str = "",
    source: str = "all",
    favorited: int = 0,
    limit: int = 100,
    offset: int = 0,
    user=UserDep,
):
    if source not in ("all", "shelf", "external", "shared"):
        raise HTTPException(400, "invalid source filter")
    with db.conn() as con:
        items, total = _fetch_highlights(
            con,
            user["id"],
            q=q,
            book_id=book_id,
            tag=tag,
            color=color,
            kind=kind,
            source=source,
            favorited=favorited,
            limit=limit,
            offset=offset,
        )
        book_rows = con.execute(
            f"""SELECT b.id, b.title, b.authors, COUNT(a.id) AS count
                FROM annotations a
                JOIN books b ON b.id=a.book_id
                WHERE a.user_id=? AND a.book_id IN ({services.visible_book_ids_sql('?')})
                GROUP BY b.id
                ORDER BY count DESC, b.title COLLATE NOCASE""",
            (user["id"], user["id"], user["id"], user["id"]),
        ).fetchall()
        ext_rows = con.execute(
            """SELECT source_title, source_authors, source_kind, COUNT(*) AS count
               FROM annotations
               WHERE user_id=? AND book_id IS NULL
               GROUP BY LOWER(source_title), LOWER(source_authors)
               ORDER BY count DESC, source_title COLLATE NOCASE""",
            (user["id"],),
        ).fetchall()
    return {
        "items": items,
        "total": total,
        "books": [dict(r) for r in book_rows],
        "external_groups": [dict(r) for r in ext_rows],
    }


@router.get("/notebook/tags")
def list_notebook_tags(user=UserDep):
    with db.conn() as con:
        arows = con.execute(
            f"""SELECT a.tags FROM annotations a
                WHERE a.user_id=? AND a.tags != ''
                  AND (a.book_id IS NULL OR a.book_id IN ({services.visible_book_ids_sql('?')}))""",
            (user["id"], user["id"], user["id"], user["id"]),
        ).fetchall()
        vrows = con.execute(
            "SELECT tags FROM vocab_items WHERE user_id=? AND tags != ''",
            (user["id"],),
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


class LinkExternalReq(BaseModel):
    book_id: int
    source_title: str = ""
    source_authors: str = ""
    annotation_ids: list[int] | None = None


@router.post("/notebook/link")
def link_external_highlights(req: LinkExternalReq, user=UserDep):
    with db.conn() as con:
        if not services.book_visible(con, user["id"], req.book_id):
            raise HTTPException(404, "book not found")
        linked = 0
        vocab_linked = 0
        if req.annotation_ids:
            ids = [int(i) for i in req.annotation_ids[:500]]
            placeholders = ",".join("?" for _ in ids)
            cur = con.execute(
                f"""UPDATE annotations
                    SET book_id=?
                    WHERE user_id=? AND book_id IS NULL AND id IN ({placeholders})""",
                [req.book_id, user["id"], *ids],
            )
            linked = cur.rowcount
        elif req.source_title.strip():
            title_clean = req.source_title.strip()
            author_clean = req.source_authors.strip()
            if author_clean:
                cur = con.execute(
                    """UPDATE annotations
                       SET book_id=?
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)
                         AND LOWER(TRIM(source_authors))=LOWER(?)""",
                    (req.book_id, user["id"], title_clean, author_clean),
                )
                vcur = con.execute(
                    """UPDATE vocab_items
                       SET book_id=?, updated_at=datetime('now')
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)
                         AND LOWER(TRIM(source_authors))=LOWER(?)""",
                    (req.book_id, user["id"], title_clean, author_clean),
                )
            else:
                cur = con.execute(
                    """UPDATE annotations
                       SET book_id=?
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)""",
                    (req.book_id, user["id"], title_clean),
                )
                vcur = con.execute(
                    """UPDATE vocab_items
                       SET book_id=?, updated_at=datetime('now')
                       WHERE user_id=? AND book_id IS NULL
                         AND LOWER(TRIM(source_title))=LOWER(?)""",
                    (req.book_id, user["id"], title_clean),
                )
            linked = cur.rowcount
            vocab_linked = vcur.rowcount
        else:
            raise HTTPException(400, "provide source_title or annotation_ids")
    return {"linked": linked, "vocab_linked": vocab_linked}


def _yaml_scalar(val) -> str:
    return json.dumps("" if val is None else str(val))


@router.get("/notebook/export")
def export_notebook(
    format: str = "markdown",
    q: str = "",
    tag: str = "",
    book_id: int | None = None,
    source: str = "all",
    color: str = "",
    kind: str = "",
    favorited: int = 0,
    user=UserDep,
):
    if format not in ("markdown", "obsidian", "json"):
        raise HTTPException(400, "format must be markdown, obsidian, or json")
    eff_source = source if source in ("all", "shelf", "external", "shared") else "all"
    with db.conn() as con:
        items, _ = _fetch_highlights(
            con,
            user["id"],
            q=q,
            book_id=book_id,
            tag=tag if eff_source != "shared" else "",
            color=color,
            kind=kind,
            source=eff_source,
            favorited=favorited if eff_source != "shared" else 0,
            limit=None,
            offset=0,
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
                "favorited": r["favorited"] if r["is_own"] else False,
                "highlighted_at": r["created_at"],
                **({"username": r["username"], "is_own": r["is_own"]} if eff_source == "shared" else {}),
            }
            for r in items
        ]
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="bookplate-notebook.json"'},
        )

    lines: list[str] = []
    if format == "obsidian":
        lines.extend([
            "---",
            'title: "Bookplate Notebook"',
            'source: "Bookplate"',
            f"count: {len(items)}",
            "---",
            "",
        ])
    lines.append("# Bookplate Notebook\n")

    grouped: dict[str, list[dict]] = {}
    for it in items:
        key = f"{it['display_title']}|{it['display_authors']}"
        grouped.setdefault(key, []).append(it)

    for grp in grouped.values():
        head = grp[0]
        title = head["display_title"]
        author = head["display_authors"]
        ext_badge = " (external)" if head["is_external"] else ""
        lines.append(f"## {title}{ext_badge}")
        if author:
            lines.append(f"*by {author}*")
        lines.append("")
        for r in grp:
            shared_by = f" — shared by {r['username']}" if (not r["is_own"] and r.get("username")) else ""
            tag_suffix = f"  \nTags: {', '.join('#' + t.replace(' ', '_') for t in r['tags_list'])}" if r["tags_list"] else ""
            if format == "obsidian":
                callout = "bookmark" if r["kind"] == "bookmark" else "quote"
                lines.append(f"> [!{callout}]")
                body_text = r["text"] if r["text"] else f"Location: `{r['cfi'] or r['source_location']}`"
                for ln in body_text.splitlines():
                    lines.append(f"> {ln}")
                if shared_by:
                    lines.append(">")
                    lines.append(f"> *{shared_by.lstrip(' — ')}*")
                if r["note"]:
                    lines.append(">")
                    lines.append(f"> **Note:** {r['note']}")
                if r["tags_list"]:
                    lines.append(">")
                    lines.append("> " + " ".join(f"#{t.replace(' ', '_')}" for t in r["tags_list"]))
                lines.append("")
            else:
                if r["kind"] == "bookmark":
                    lines.append(f"- **Bookmark** (`{r['cfi'] or r['source_location']}`){shared_by}{(' — ' + r['note']) if r['note'] else ''}{tag_suffix}")
                else:
                    lines.append(f"> {r['text']}")
                    if shared_by:
                        lines.append(f"\n*{shared_by.lstrip(' — ')}*")
                    if r["note"]:
                        lines.append(f"\n*Note:* {r['note']}")
                    if r["tags_list"]:
                        lines.append(f"\n*Tags:* {', '.join(r['tags_list'])}")
                lines.append("")

    fname = "bookplate-notebook-obsidian.md" if format == "obsidian" else "bookplate-notebook.md"
    return Response(
        "\n".join(lines).rstrip() + "\n",
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# ---------- B. Vocabulary Builder ----------

class VocabCreateReq(BaseModel):
    word: str = Field(min_length=1, max_length=200)
    definition: str = Field(default="", max_length=4000)
    translation: str = Field(default="", max_length=2000)
    target_lang: str = Field(default="", max_length=40)
    context_sentence: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=2000)
    tags: str = Field(default="", max_length=500)
    book_id: int | None = None
    cfi: str = Field(default="", max_length=512)
    source_title: str = Field(default="", max_length=300)
    source_authors: str = Field(default="", max_length=300)
    source_kind: str = Field(default="bookplate", max_length=32)


class VocabPatchReq(BaseModel):
    word: str | None = Field(default=None, min_length=1, max_length=200)
    definition: str | None = Field(default=None, max_length=4000)
    translation: str | None = Field(default=None, max_length=2000)
    target_lang: str | None = Field(default=None, max_length=40)
    context_sentence: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=2000)
    tags: str | None = Field(default=None, max_length=500)
    state: str | None = Field(default=None, pattern="^(new|learning|review|suspended)$")


@router.get("/vocab")
def list_vocab(
    q: str = "",
    book_id: int | None = None,
    tag: str = "",
    state: str = "",
    limit: int = 100,
    offset: int = 0,
    user=UserDep,
):
    with db.conn() as con:
        items, total = _fetch_vocab(
            con, user["id"], q=q, book_id=book_id, tag=tag, state=state, limit=limit, offset=offset
        )
    return {"items": items, "total": total}


@router.post("/vocab")
def save_vocab(req: VocabCreateReq, user=UserDep):
    with db.conn() as con:
        item, merged = _upsert_vocab(con, user["id"], req.model_dump())
    return {"item": item, "merged": merged}


@router.patch("/vocab/{vocab_id}")
def update_vocab(vocab_id: int, req: VocabPatchReq, user=UserDep):
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(400, "nothing to update")
    with db.conn() as con:
        existing = con.execute(
            "SELECT * FROM vocab_items WHERE id=? AND user_id=?", (vocab_id, user["id"])
        ).fetchone()
        if not existing:
            raise HTTPException(404, "not found")
        if "word" in fields:
            norm = _norm_word(fields["word"])
            if not norm:
                raise HTTPException(422, "word must not be empty")
            dup = con.execute(
                "SELECT id FROM vocab_items WHERE user_id=? AND norm_word=? AND id != ?",
                (user["id"], norm, vocab_id),
            ).fetchone()
            if dup:
                raise HTTPException(409, "another vocabulary card already has this word")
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


@router.delete("/vocab/{vocab_id}")
def delete_vocab(vocab_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute("DELETE FROM vocab_items WHERE id=? AND user_id=?", (vocab_id, user["id"]))
    if not cur.rowcount:
        raise HTTPException(404, "not found")
    return {"ok": True}


def _anki_cell(text: str) -> str:
    clean = (text or "").replace("\t", " ").replace("\r\n", "\n").replace("\r", "\n")
    return _html.escape(clean).replace("\n", "<br>")


def _csv_safe(val: str) -> str:
    s = str(val if val is not None else "")
    if s and (s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + s
    return s


@router.get("/vocab/export")
def export_vocab(
    format: str = "anki",
    q: str = "",
    tag: str = "",
    state: str = "",
    book_id: int | None = None,
    user=UserDep,
):
    if format not in ("anki", "csv", "json"):
        raise HTTPException(400, "format must be anki, csv, or json")
    with db.conn() as con:
        items, _ = _fetch_vocab(
            con, user["id"], q=q, tag=tag, state=state, book_id=book_id, limit=None, offset=0
        )

    if format == "json":
        return Response(
            json.dumps(items, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="bookplate-vocab.json"'},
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
        return Response(
            buf.getvalue().encode("utf-8-sig"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="bookplate-vocab.csv"'},
        )

    # Anki 2.1+ header-annotated TSV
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
            # Anki treats lines starting with '#' as comments/directives
            front = "&#35;" + front[1:]
        lines.append("\t".join([
            front,
            _anki_cell("\n".join(back_parts)),
            _anki_cell(it["context_sentence"]),
            _anki_cell(src),
            anki_tags.replace("\t", " "),
        ]))
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/tab-separated-values; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="bookplate-vocab-anki.tsv"'},
    )


# ---------- C. Hybrid Daily Review & SM-2 Scheduler ----------

class ReviewSettingsReq(BaseModel):
    daily_highlights: int = Field(ge=0, le=50, default=5)
    daily_vocab: int = Field(ge=0, le=100, default=10)
    include_external: bool = True


@router.get("/review/settings")
def get_review_settings(user=UserDep):
    with db.conn() as con:
        return _get_review_settings(con, user["id"])


@router.put("/review/settings")
def update_review_settings(req: ReviewSettingsReq, user=UserDep):
    with db.conn() as con:
        con.execute(
            """INSERT INTO review_settings(user_id, daily_highlights, daily_vocab, include_external, updated_at)
               VALUES(?,?,?,?,datetime('now'))
               ON CONFLICT(user_id) DO UPDATE SET
                 daily_highlights=excluded.daily_highlights,
                 daily_vocab=excluded.daily_vocab,
                 include_external=excluded.include_external,
                 updated_at=datetime('now')""",
            (user["id"], req.daily_highlights, req.daily_vocab, 1 if req.include_external else 0),
        )
        return _get_review_settings(con, user["id"])


@router.get("/review/today")
def get_daily_review(user=UserDep):
    with db.conn() as con:
        cfg = _get_review_settings(con, user["id"])
        counts = _review_counts(con, user["id"], cfg)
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
                (user["id"], user["id"], user["id"], user["id"], counts["due_highlights"]),
            ).fetchall()
            highlights = [_format_anno_row(dict(r), user["id"]) for r in rows]

        vocab = []
        if counts["due_vocab"] > 0:
            vrows = con.execute(
                """SELECT v.*, b.title AS book_title, b.authors AS book_authors
                   FROM vocab_items v
                   LEFT JOIN books b ON b.id=v.book_id
                   WHERE v.user_id=?
                     AND v.state != 'suspended'
                     AND (v.next_review_at IS NULL OR v.next_review_at <= datetime('now'))
                   ORDER BY CASE v.state WHEN 'learning' THEN 0 WHEN 'review' THEN 1 ELSE 2 END,
                            v.next_review_at IS NOT NULL, v.next_review_at ASC, v.id ASC
                   LIMIT ?""",
                (user["id"], counts["due_vocab"]),
            ).fetchall()
            vocab = [_format_vocab_row(dict(r)) for r in vrows]

    return {
        "highlights": highlights,
        "vocab": vocab,
        "counts": counts,
        "settings": cfg,
    }


class ReviewSubmitReq(BaseModel):
    item_type: str = Field(pattern="^(highlight|vocab)$")
    item_id: int
    action: str


def _apply_sm2(ef: float, interval: float, reps: int, lapses: int, action: str) -> tuple[float, float, int, int, str]:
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
        raise HTTPException(400, "invalid vocab review action (expected again/hard/good/easy)")
    interval = min(MAX_SM2_INTERVAL_DAYS, max(1.0, interval))
    return ef, interval, reps, lapses, state


@router.post("/review/submit")
def submit_review(req: ReviewSubmitReq, user=UserDep):
    now = datetime.now(timezone.utc)
    with db.conn() as con:
        if req.item_type == "highlight":
            if req.action not in ("keep", "favorite", "archive", "snooze"):
                raise HTTPException(400, "invalid highlight review action (expected keep/favorite/archive/snooze)")
            row = con.execute(
                "SELECT * FROM annotations WHERE id=? AND user_id=?",
                (req.item_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(404, "highlight not found")
            if row["kind"] not in ("highlight", "underline"):
                raise HTTPException(400, "bookmarks cannot be reviewed")
            cur_int = float(row["review_interval_days"] or 1)
            cur_cnt = int(row["review_count"] or 0)
            fav = int(row["favorited"] or 0)
            rev_state = row["review_state"] or "active"
            next_at: str | None = None
            if req.action == "keep":
                cur_cnt += 1
                cur_int = min(180.0, max(3.0, round(cur_int * 1.8, 1)))
                next_at = (now + timedelta(days=cur_int)).strftime("%Y-%m-%d %H:%M:%S")
            elif req.action == "favorite":
                fav = 1
                cur_cnt += 1
                cur_int = min(30.0, max(3.0, round(cur_int * 1.25, 1)))
                next_at = (now + timedelta(days=cur_int)).strftime("%Y-%m-%d %H:%M:%S")
            elif req.action == "snooze":
                next_at = (now + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            elif req.action == "archive":
                rev_state = "archived"
                next_at = None
            con.execute(
                """UPDATE annotations
                   SET favorited=?, review_state=?, review_count=?, review_interval_days=?,
                       next_review_at=?, last_reviewed_at=datetime('now')
                   WHERE id=?""",
                (fav, rev_state, cur_cnt, cur_int, next_at, req.item_id),
            )
            con.execute(
                "INSERT INTO review_logs(user_id, item_type, item_id, action) VALUES(?,?,?,?)",
                (user["id"], "highlight", req.item_id, req.action),
            )
            updated = con.execute(
                """SELECT a.*, u.username, b.title AS book_title, b.authors AS book_authors,
                          b.ext, b.cover_ext, b.cover_mtime
                   FROM annotations a
                   JOIN users u ON u.id=a.user_id
                   LEFT JOIN books b ON b.id=a.book_id
                   WHERE a.id=?""",
                (req.item_id,),
            ).fetchone()
            item_out = _format_anno_row(dict(updated), user["id"])
        else:
            row = con.execute(
                "SELECT * FROM vocab_items WHERE id=? AND user_id=?",
                (req.item_id, user["id"]),
            ).fetchone()
            if not row:
                raise HTTPException(404, "vocab item not found")
            ef, interval, reps, lapses, state = _apply_sm2(
                row["ease_factor"], row["interval_days"], row["repetitions"], row["lapses"], req.action
            )
            next_at = (now + timedelta(days=interval)).strftime("%Y-%m-%d %H:%M:%S")
            con.execute(
                """UPDATE vocab_items
                   SET ease_factor=?, interval_days=?, repetitions=?, lapses=?, state=?,
                       next_review_at=?, last_reviewed_at=datetime('now'), updated_at=datetime('now')
                   WHERE id=?""",
                (ef, interval, reps, lapses, state, next_at, req.item_id),
            )
            con.execute(
                "INSERT INTO review_logs(user_id, item_type, item_id, action) VALUES(?,?,?,?)",
                (user["id"], "vocab", req.item_id, req.action),
            )
            updated = con.execute(
                """SELECT v.*, b.title AS book_title, b.authors AS book_authors
                   FROM vocab_items v LEFT JOIN books b ON b.id=v.book_id
                   WHERE v.id=?""",
                (req.item_id,),
            ).fetchone()
            item_out = _format_vocab_row(dict(updated))
        cfg = _get_review_settings(con, user["id"])
        counts = _review_counts(con, user["id"], cfg)
    return {"item": item_out, "counts": counts}


# ---------- D. Kindle & Kobo Importers (with Dry-Run Preview) ----------

def _parse_title_author(line: str) -> tuple[str, str]:
    s = line.strip().lstrip("\ufeff")
    if s.endswith(")") and "(" in s:
        # Walk backwards to balance nested parentheses cleanly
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


def _parse_kindle_clippings(text: str) -> list[dict]:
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


def _parse_kobo_sqlite(tmp_path: str) -> tuple[list[dict], list[dict]]:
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
                    if not raw_word or not _norm_word(raw_word):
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
        raise HTTPException(400, f"failed to read Kobo SQLite database: {exc}") from exc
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
        books = _load_visible_books(con, user_id)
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
            mbook = _match_shelf_book(books, h["source_title"], h["source_authors"], h.get("isbn", ""))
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
            nw = _norm_word(v["word"])
            if not nw:
                continue
            if nw in existing_vocab or nw in seen_words:
                dup_v += 1
                continue
            seen_words.add(nw)
            new_v += 1
            mbook = _match_shelf_book(books, v.get("source_title", ""), v.get("source_authors", ""), v.get("isbn", ""))
            if not dry_run:
                _upsert_vocab(con, user_id, {
                    "word": v["word"],
                    "book_id": mbook["id"] if mbook else None,
                    "source_title": v.get("source_title", ""),
                    "source_authors": v.get("source_authors", ""),
                    "source_kind": source_kind,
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


@router.post("/notebook/import/kindle")
async def import_kindle_clippings(
    file: UploadFile = File(...),
    dry_run: bool = Form(False),
    add_unmatched_to_wishlist: bool = Form(False),
    user=UserDep,
):
    raw = await file.read(MAX_CLIPPINGS_BYTES + 1)
    if len(raw) > MAX_CLIPPINGS_BYTES:
        raise HTTPException(413, "Clippings file exceeds 20 MB limit")
    if not raw:
        raise HTTPException(400, "empty file")

    def _run():
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1", errors="replace")
        highlights = _parse_kindle_clippings(text)
        if not highlights:
            raise HTTPException(400, "no Kindle highlights found — expected a My Clippings.txt file")
        return _process_import(
            "kindle", user["id"], highlights, [], dry_run=dry_run, add_unmatched_to_wishlist=add_unmatched_to_wishlist
        )

    return await asyncio.to_thread(_run)


@router.post("/notebook/import/kobo")
async def import_kobo_sqlite(
    file: UploadFile = File(...),
    dry_run: bool = Form(False),
    add_unmatched_to_wishlist: bool = Form(False),
    user=UserDep,
):
    raw = await file.read(MAX_KOBO_DB_BYTES + 1)
    if len(raw) > MAX_KOBO_DB_BYTES:
        raise HTTPException(413, "Kobo database exceeds 100 MB limit")
    if len(raw) < 16 or raw[:16] != SQLITE_MAGIC:
        raise HTTPException(400, "invalid SQLite database file (expected KoboReader.sqlite)")

    def _run():
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="kobo-import-", suffix=".sqlite")
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            highlights, vocab = _parse_kobo_sqlite(tmp_path)
        finally:
            if tmp_path:
                Path(tmp_path).unlink(missing_ok=True)
        return _process_import(
            "kobo", user["id"], highlights, vocab, dry_run=dry_run, add_unmatched_to_wishlist=add_unmatched_to_wishlist
        )

    return await asyncio.to_thread(_run)
