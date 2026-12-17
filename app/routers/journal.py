"""Reading journal (re-read log, tags), multi-format grouping, wishlist,
Goodreads/StoryGraph/Calibre importers, and Hardcover scrobbling."""
import csv
import io
import math
import os
import re
import sqlite3
import tempfile
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator

from .. import db, services
from ..auth import UserDep

router = APIRouter(prefix="/api")

MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_CALIBRE_BYTES = 50 * 1024 * 1024
SQLITE_MAGIC = b"SQLite format 3\x00"

HARDCOVER_STATUS_IDS = {
    "want": 1,
    "reading": 2,
    "read": 3,
    "dnf": 5,
}


# ---------- Re-read log ----------

class ReadLogReq(BaseModel):
    started_at: str | None = Field(default=None, max_length=32)
    finished_at: str | None = Field(default=None, max_length=32)
    rating: float | None = Field(default=None, ge=0, le=5)
    notes: str = Field(default="", max_length=4000)

    @field_validator("rating")
    @classmethod
    def _check_rating(cls, v: float | None) -> float | None:
        return services.validate_half_star(v)

    @field_validator("started_at", "finished_at")
    @classmethod
    def _check_dates(cls, v: str | None) -> str | None:
        return services.validate_iso_date(v)


@router.get("/books/{book_id}/reads")
def list_read_logs(book_id: int, user=UserDep):
    with db.conn() as con:
        if not services.book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        rows = con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log
               WHERE user_id=? AND book_id=?
               ORDER BY COALESCE(finished_at, started_at, created_at) DESC, id DESC""",
            (user["id"], book_id),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["rating"] = services.normalize_rating(d.get("rating"))
        out.append(d)
    return out


@router.post("/books/{book_id}/reads", status_code=201)
def create_read_log(book_id: int, req: ReadLogReq, user=UserDep):
    with db.conn() as con:
        if not services.book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        existing_count = con.execute(
            "SELECT COUNT(*) c FROM reading_log WHERE user_id=? AND book_id=?",
            (user["id"], book_id),
        ).fetchone()["c"]
        meta_row = con.execute(
            "SELECT status, reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
            (user["id"], book_id),
        ).fetchone()
        norm_rating = services.normalize_rating(req.rating)
        cur = con.execute(
            """INSERT INTO reading_log(user_id, book_id, started_at, finished_at, rating, notes)
               VALUES(?,?,?,?,?,?)""",
            (user["id"], book_id, req.started_at, req.finished_at, norm_rating, req.notes.strip()),
        )
        cur_status = meta_row["status"] if meta_row else None
        cur_reread = (meta_row["reread_count"] or 0) if meta_row else 0
        if existing_count >= 1 or cur_status == "read":
            new_reread = cur_reread + 1
            con.execute(
                """INSERT INTO user_book_meta(user_id, book_id, reread_count, updated_at)
                   VALUES(?,?,?,datetime('now'))
                   ON CONFLICT(user_id, book_id) DO UPDATE SET
                     reread_count=excluded.reread_count,
                     updated_at=datetime('now')""",
                (user["id"], book_id, new_reread),
            )
        else:
            new_reread = cur_reread
        row = con.execute(
            """SELECT id, user_id, book_id, started_at, finished_at, rating, notes, created_at
               FROM reading_log WHERE id=?""",
            (cur.lastrowid,),
        ).fetchone()
    out = dict(row)
    out["rating"] = services.normalize_rating(out.get("rating"))
    out["reread_count"] = new_reread
    return out


@router.delete("/books/{book_id}/reads/{log_id}")
def delete_read_log(book_id: int, log_id: int, user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT id FROM reading_log WHERE id=? AND book_id=? AND user_id=?",
            (log_id, book_id, user["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        con.execute("DELETE FROM reading_log WHERE id=?", (log_id,))
        remaining = con.execute(
            "SELECT COUNT(*) c FROM reading_log WHERE user_id=? AND book_id=?",
            (user["id"], book_id),
        ).fetchone()["c"]
        meta_row = con.execute(
            "SELECT status, reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
            (user["id"], book_id),
        ).fetchone()
        if meta_row and (meta_row["reread_count"] or 0) > 0:
            if remaining >= 1 or meta_row["status"] == "read" or meta_row["reread_count"] > remaining:
                new_reread = max(0, (meta_row["reread_count"] or 0) - 1)
                con.execute(
                    "UPDATE user_book_meta SET reread_count=?, updated_at=datetime('now') WHERE user_id=? AND book_id=?",
                    (new_reread, user["id"], book_id),
                )
    return {"ok": True}


# ---------- Tags ----------

@router.get("/tags")
def list_tags(user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT m.tags
               FROM user_book_meta m
               WHERE m.user_id=? AND m.tags != ''
                 AND m.book_id IN ({services.visible_book_ids_sql('?')})""",
            (user["id"], user["id"], user["id"], user["id"]),
        ).fetchall()
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for r in rows:
        normed = services.normalize_tags(r["tags"])
        if not normed:
            continue
        for tag in normed.split(", "):
            key = tag.lower()
            labels.setdefault(key, tag)
            counts[key] += 1
    return [
        {"tag": labels[k], "count": c}
        for k, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


# ---------- Multi-format grouping ----------

class GroupBooksReq(BaseModel):
    other_book_id: int


@router.post("/books/{book_id}/group")
def group_books(book_id: int, req: GroupBooksReq, user=UserDep):
    if book_id == req.other_book_id:
        raise HTTPException(400, "cannot group a book with itself")
    with db.conn() as con:
        b1 = services.editable_book(con, book_id, user)
        b2 = services.editable_book(con, req.other_book_id, user)
        g1 = (b1["work_group_id"] or "").strip()
        g2 = (b2["work_group_id"] or "").strip()
        if g1 and g2:
            gid = g1
            if g1 != g2:
                is_admin = 1 if user["role"] == "admin" else 0
                con.execute(
                    "UPDATE books SET work_group_id=? WHERE work_group_id=? AND (added_by=? OR ?=1)",
                    (gid, g2, user["id"], is_admin),
                )
        elif g1:
            gid = g1
            con.execute("UPDATE books SET work_group_id=? WHERE id=?", (gid, req.other_book_id))
        elif g2:
            gid = g2
            con.execute("UPDATE books SET work_group_id=? WHERE id=?", (gid, book_id))
        else:
            gid = uuid.uuid4().hex[:16]
            con.execute("UPDATE books SET work_group_id=? WHERE id IN (?,?)", (gid, book_id, req.other_book_id))

        fmts = con.execute(
            f"""SELECT b.id, b.title, b.ext, b.size
               FROM books b
               WHERE b.work_group_id=?
                 AND b.id IN ({services.visible_book_ids_sql('?')})
               ORDER BY b.id ASC""",
            (gid, user["id"], user["id"], user["id"]),
        ).fetchall()
    return {"work_group_id": gid, "formats": [dict(r) for r in fmts]}


@router.delete("/books/{book_id}/group")
def ungroup_book(book_id: int, user=UserDep):
    with db.conn() as con:
        b = services.editable_book(con, book_id, user)
        gid = (b["work_group_id"] or "").strip()
        con.execute("UPDATE books SET work_group_id=NULL WHERE id=?", (book_id,))
        if gid:
            rem = con.execute("SELECT id, added_by FROM books WHERE work_group_id=?", (gid,)).fetchall()
            if len(rem) == 1 and (rem[0]["added_by"] == user["id"] or user["role"] == "admin"):
                con.execute("UPDATE books SET work_group_id=NULL WHERE id=?", (rem[0]["id"],))
    return {"ok": True}


# ---------- Wishlist ----------

class WishlistReq(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    authors: str = Field(default="", max_length=500)
    isbn: str = Field(default="", max_length=64)
    series: str = Field(default="", max_length=300)
    series_index: float | None = None
    cover_url: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=4000)

    @field_validator("title")
    @classmethod
    def _check_title(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("title is required")
        return s

    @field_validator("cover_url")
    @classmethod
    def _check_cover_url(cls, v: str) -> str:
        s = v.strip()
        if not s:
            return ""
        u = urlparse(s)
        if u.scheme not in ("http", "https") or not u.netloc:
            raise ValueError("cover_url must be an http or https URL")
        return s


@router.get("/wishlist")
def list_wishlist(user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            "SELECT * FROM wishlist WHERE user_id=? ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
    return [dict(r) for r in rows]


@router.post("/wishlist", status_code=201)
def create_wishlist_item(req: WishlistReq, user=UserDep):
    with db.conn() as con:
        cur = con.execute(
            """INSERT INTO wishlist(user_id, title, authors, isbn, series, series_index, cover_url, notes, source)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                user["id"],
                req.title,
                req.authors.strip(),
                req.isbn.strip(),
                req.series.strip(),
                req.series_index,
                req.cover_url,
                req.notes.strip(),
                "manual",
            ),
        )
        row = con.execute("SELECT * FROM wishlist WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


@router.delete("/wishlist/{item_id}")
def delete_wishlist_item(item_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute("DELETE FROM wishlist WHERE id=? AND user_id=?", (item_id, user["id"]))
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
    return {"ok": True}


# ---------- Importers (Goodreads / StoryGraph / Calibre) ----------

def _clean_isbn(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"[^0-9Xx]", "", str(raw)).upper()
    return cleaned if len(cleaned) in (10, 13) else ""


def _isbn13_to_10(isbn13: str) -> str | None:
    if len(isbn13) != 13 or not isbn13.startswith("978") or not isbn13[:12].isdigit():
        return None
    core = isbn13[3:12]
    total = sum((10 - i) * int(ch) for i, ch in enumerate(core))
    rem = (11 - (total % 11)) % 11
    chk = "X" if rem == 10 else str(rem)
    return core + chk


def _isbn_keys(raw: str | None) -> list[str]:
    c = _clean_isbn(raw)
    if not c:
        return []
    keys = [c]
    if len(c) == 13:
        c10 = _isbn13_to_10(c)
        if c10:
            keys.append(c10)
    return keys


def _norm_author_variants(authors: str) -> list[str]:
    """Return normalized primary-author forms (handles 'First Last' and 'Last, First')."""
    raw = (authors or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in re.split(r"[;,&]", raw) if p.strip()]
    variants: list[str] = []
    if parts:
        first = re.sub(r"[^a-z0-9]+", " ", parts[0].lower()).strip()
        if first:
            variants.append(first)
            words = sorted(first.split())
            if words:
                variants.append(" ".join(words))
    # Handle "Last, First" stored as a single author in Goodreads/Calibre
    if len(parts) == 2:
        combined = re.sub(r"[^a-z0-9]+", " ", f"{parts[1]} {parts[0]}".lower()).strip()
        if combined and combined not in variants:
            variants.append(combined)
            variants.append(" ".join(sorted(combined.split())))
    return list(dict.fromkeys(variants))


def _load_shelf_index(con: sqlite3.Connection, user_id: int) -> tuple[dict[str, dict], dict[tuple[str, str], dict], dict[str, dict]]:
    rows = con.execute(
        f"""SELECT b.id, b.title, b.norm_title, b.authors, b.isbn, b.series, b.series_index,
                  b.description, b.locked_fields, b.added_by
           FROM books b
           WHERE b.id IN ({services.visible_book_ids_sql('?')})
           ORDER BY b.id ASC""",
        (user_id, user_id, user_id),
    ).fetchall()
    by_isbn: dict[str, dict] = {}
    by_ta: dict[tuple[str, str], dict] = {}
    by_title_only: dict[str, list[dict]] = {}
    for r in rows:
        b = dict(r)
        for k in _isbn_keys(b.get("isbn")):
            by_isbn.setdefault(k, b)
        nt = services.norm_title(b.get("title") or "")
        if nt:
            by_title_only.setdefault(nt, []).append(b)
            for av in _norm_author_variants(b.get("authors") or ""):
                by_ta.setdefault((nt, av), b)
    unique_titles = {nt: lst[0] for nt, lst in by_title_only.items() if len(lst) == 1}
    return by_isbn, by_ta, unique_titles


def _match_book(
    by_isbn: dict[str, dict],
    by_ta: dict[tuple[str, str], dict],
    unique_titles: dict[str, dict],
    *,
    isbns: list[str],
    title: str,
    authors: str,
) -> dict | None:
    for raw_isbn in isbns:
        for k in _isbn_keys(raw_isbn):
            if k in by_isbn:
                return by_isbn[k]
    nt = services.norm_title(title)
    if not nt:
        return None
    for av in _norm_author_variants(authors):
        if (nt, av) in by_ta:
            return by_ta[(nt, av)]
    if not authors.strip() and nt in unique_titles:
        return unique_titles[nt]
    return None


def _load_wishlist_keys(con: sqlite3.Connection, user_id: int) -> tuple[set[str], set[tuple[str, str]]]:
    rows = con.execute("SELECT title, authors, isbn FROM wishlist WHERE user_id=?", (user_id,)).fetchall()
    isbns: set[str] = set()
    tas: set[tuple[str, str]] = set()
    for r in rows:
        for k in _isbn_keys(r["isbn"]):
            isbns.add(k)
        nt = services.norm_title(r["title"] or "")
        avs = _norm_author_variants(r["authors"] or "")
        tas.add((nt, avs[0] if avs else ""))
    return isbns, tas


def _add_wishlist_if_new(
    con: sqlite3.Connection,
    user_id: int,
    wl_isbns: set[str],
    wl_tas: set[tuple[str, str]],
    *,
    title: str,
    authors: str = "",
    isbn: str = "",
    series: str = "",
    series_index: float | None = None,
    notes: str = "",
    source: str,
) -> bool:
    clean_t = title.strip()
    if not clean_t:
        return False
    iks = _isbn_keys(isbn)
    if any(k in wl_isbns for k in iks):
        return False
    nt = services.norm_title(clean_t)
    avs = _norm_author_variants(authors)
    ta_key = (nt, avs[0] if avs else "")
    if ta_key in wl_tas:
        return False
    con.execute(
        """INSERT INTO wishlist(user_id, title, authors, isbn, series, series_index, notes, source)
           VALUES(?,?,?,?,?,?,?,?)""",
        (
            user_id,
            clean_t[:500],
            authors.strip()[:500],
            (iks[0] if iks else isbn.strip())[:64],
            series.strip()[:300],
            series_index,
            notes.strip()[:4000],
            source,
        ),
    )
    for k in iks:
        wl_isbns.add(k)
    wl_tas.add(ta_key)
    return True


def _parse_import_date(raw: str | None) -> str | None:
    s = (raw or "").strip()
    if not s:
        return None
    s = s.split("T", 1)[0].split(" ", 1)[0].strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _parse_storygraph_dates(read_dates: str | None, last_read: str | None) -> tuple[str | None, str | None]:
    started: str | None = None
    finished: str | None = None
    rd = (read_dates or "").strip()
    if rd:
        # Handle ranges like "2024/01/05-2024/01/20" or "2024-01-05 - 2024-01-20"
        m = re.findall(r"\d{4}[-/]\d{2}[-/]\d{2}", rd)
        if len(m) >= 2:
            started = _parse_import_date(m[0])
            finished = _parse_import_date(m[-1])
        elif len(m) == 1:
            finished = _parse_import_date(m[0])
    if not finished and last_read:
        finished = _parse_import_date(last_read)
    return started, finished


def _parse_half_rating(raw: Any) -> float | int | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    v = min(5.0, max(0.0, round(v * 2) / 2))
    return services.normalize_rating(v)


def _merge_user_book_meta(
    con: sqlite3.Connection,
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
) -> bool:
    cur = con.execute(
        """SELECT status, rating, started_at, finished_at, review, tags, reread_count
           FROM user_book_meta WHERE user_id=? AND book_id=?""",
        (user_id, book_id),
    ).fetchone()
    old_status = cur["status"] if cur else None
    old_rating = services.normalize_rating(cur["rating"]) if cur else None
    old_started = cur["started_at"] if cur else None
    old_finished = cur["finished_at"] if cur else None
    old_review = (cur["review"] or "") if cur else ""
    old_tags = (cur["tags"] or "") if cur else ""
    old_reread = (cur["reread_count"] or 0) if cur else 0

    new_status = status if status is not None else old_status
    new_rating = rating if rating is not None else old_rating
    new_started = started_at if started_at is not None else old_started
    new_finished = finished_at if finished_at is not None else old_finished
    new_review = review.strip()[:8000] if review.strip() else old_review
    merged_tags = services.normalize_tags(f"{old_tags}, {tags}") if tags.strip() else old_tags
    new_reread = max(old_reread, reread_count)

    changed = (
        cur is None
        or new_status != old_status
        or new_rating != old_rating
        or new_started != old_started
        or new_finished != old_finished
        or new_review != old_review
        or merged_tags != old_tags
        or new_reread != old_reread
    )
    con.execute(
        """INSERT INTO user_book_meta(
             user_id, book_id, status, rating, started_at, finished_at,
             review, tags, reread_count, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,datetime('now'))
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
            new_status,
            new_rating,
            new_started,
            new_finished,
            new_review,
            merged_tags,
            new_reread,
        ),
    )
    return changed


def _detect_csv_format(headers: set[str]) -> str | None:
    if "Title" not in headers:
        return None
    if headers & {"Exclusive Shelf", "Book Id", "My Rating", "Bookshelves"}:
        return "goodreads"
    if headers & {"Read Status", "Star Rating", "Read Dates", "Last Date Read"}:
        return "storygraph"
    if "Authors" in headers and ("Format" in headers or "Tags" in headers or "Moods" in headers):
        return "storygraph"
    return None


@router.post("/import/goodreads")
async def import_goodreads_or_storygraph(
    file: UploadFile = File(...),
    add_unmatched_to_wishlist: bool = Form(False),
    user=UserDep,
):
    raw = await file.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        raise HTTPException(413, "CSV file exceeds 10 MB limit")
    if not raw:
        raise HTTPException(400, "empty CSV file")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(400, "CSV file must be UTF-8 encoded") from exc
    if "\x00" in text:
        raise HTTPException(400, "malformed CSV")

    try:
        reader = csv.DictReader(io.StringIO(text, newline=""))
        if not reader.fieldnames:
            raise HTTPException(400, "empty or invalid CSV")
        fieldnames = [h.strip() for h in reader.fieldnames if h is not None]
        reader.fieldnames = fieldnames
        fmt = _detect_csv_format(set(fieldnames))
        if not fmt:
            raise HTTPException(400, "unrecognized CSV format; expected Goodreads or StoryGraph export")
        rows = list(reader)
    except csv.Error as exc:
        raise HTTPException(400, "malformed CSV") from exc
    total_rows = 0
    matched = 0
    updated = 0
    wishlisted = 0
    skipped = 0

    gr_status_map = {
        "to-read": "want",
        "currently-reading": "reading",
        "read": "read",
        "dnf": "dnf",
        "did-not-finish": "dnf",
        "abandoned": "dnf",
    }
    sg_status_map = {
        "to-read": "want",
        "currently-reading": "reading",
        "read": "read",
        "did-not-finish": "dnf",
        "dnf": "dnf",
    }

    with db.conn() as con:
        by_isbn, by_ta, unique_titles = _load_shelf_index(con, user["id"])
        wl_isbns, wl_tas = _load_wishlist_keys(con, user["id"])

        for raw_row in rows:
            row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
            title = row.get("Title", "")
            if not title:
                continue
            total_rows += 1

            if fmt == "goodreads":
                author_primary = row.get("Author", "")
                extra_authors = row.get("Additional Authors", "")
                authors = ", ".join(x for x in (author_primary, extra_authors) if x)
                isbns = [row.get("ISBN13", ""), row.get("ISBN", "")]
                shelf_raw = row.get("Exclusive Shelf", "").lower()
                status = gr_status_map.get(shelf_raw)
                rating = _parse_half_rating(row.get("My Rating"))
                started_at = _parse_import_date(row.get("Date Started"))
                finished_at = _parse_import_date(row.get("Date Read"))
                review = row.get("My Review", "")
                raw_shelves = [
                    s.strip()
                    for s in row.get("Bookshelves", "").split(",")
                    if s.strip() and s.strip().lower() not in {"to-read", "currently-reading", "read"}
                ]
                tags = services.normalize_tags(", ".join(raw_shelves))
                try:
                    rc = int(row.get("Read Count") or 0)
                except ValueError:
                    rc = 0
                reread_count = max(0, rc - 1) if rc > 1 else 0
            else:
                authors = row.get("Authors", "")
                isbns = [row.get("ISBN/UID", ""), row.get("ISBN", "")]
                status = sg_status_map.get(row.get("Read Status", "").lower())
                rating = _parse_half_rating(row.get("Star Rating"))
                started_at, finished_at = _parse_storygraph_dates(
                    row.get("Read Dates"), row.get("Last Date Read")
                )
                review = row.get("Review", "")
                tags = services.normalize_tags(row.get("Tags", ""))
                reread_count = 0

            book = _match_book(
                by_isbn,
                by_ta,
                unique_titles,
                isbns=isbns,
                title=title,
                authors=authors,
            )
            if book:
                matched += 1
                if _merge_user_book_meta(
                    con,
                    user["id"],
                    book["id"],
                    status=status,
                    rating=rating,
                    started_at=started_at,
                    finished_at=finished_at,
                    review=review,
                    tags=tags,
                    reread_count=reread_count,
                ):
                    updated += 1
            elif add_unmatched_to_wishlist:
                best_isbn = next((k for x in isbns for k in _isbn_keys(x)), "")
                if _add_wishlist_if_new(
                    con,
                    user["id"],
                    wl_isbns,
                    wl_tas,
                    title=title,
                    authors=authors,
                    isbn=best_isbn,
                    notes=review,
                    source=fmt,
                ):
                    wishlisted += 1
                else:
                    skipped += 1
            else:
                skipped += 1

    return {
        "format_detected": fmt,
        "total_rows": total_rows,
        "matched": matched,
        "updated": updated,
        "wishlisted": wishlisted,
        "skipped": skipped,
    }


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    return re.sub(r"<[^>]+>", " ", raw).strip()


def _extract_calibre_books(tmp_path: str) -> list[dict[str, Any]]:
    cal_uri = f"{Path(tmp_path).resolve().as_uri()}?mode=ro"
    cal_con = sqlite3.connect(cal_uri, uri=True)
    cal_con.row_factory = sqlite3.Row
    try:
        tables = {
            r[0]
            for r in cal_con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "books" not in tables:
            raise HTTPException(400, "invalid Calibre metadata.db (missing books table)")
        bcols = {r["name"] for r in cal_con.execute("PRAGMA table_info(books)").fetchall()}
        if not {"id", "title"}.issubset(bcols):
            raise HTTPException(400, "invalid Calibre metadata.db (missing required columns)")

        si_col = "series_index" if "series_index" in bcols else "NULL AS series_index"
        isbn_col = "isbn" if "isbn" in bcols else "'' AS isbn"
        book_rows = cal_con.execute(
            f"SELECT id, title, {si_col}, {isbn_col} FROM books ORDER BY id ASC"
        ).fetchall()

        authors_map: dict[int, list[str]] = {}
        if {"authors", "books_authors_link"}.issubset(tables):
            for r in cal_con.execute(
                """SELECT l.book, a.name
                   FROM books_authors_link l JOIN authors a ON a.id=l.author
                   ORDER BY l.id ASC"""
            ):
                if r["name"]:
                    authors_map.setdefault(r["book"], []).append(r["name"])

        tags_map: dict[int, list[str]] = {}
        if {"tags", "books_tags_link"}.issubset(tables):
            for r in cal_con.execute(
                """SELECT l.book, t.name
                   FROM books_tags_link l JOIN tags t ON t.id=l.tag"""
            ):
                if r["name"]:
                    tags_map.setdefault(r["book"], []).append(r["name"])

        series_map: dict[int, str] = {}
        if {"series", "books_series_link"}.issubset(tables):
            for r in cal_con.execute(
                """SELECT l.book, s.name
                   FROM books_series_link l JOIN series s ON s.id=l.series"""
            ):
                if r["name"]:
                    series_map[r["book"]] = r["name"]

        rating_map: dict[int, float | int] = {}
        if {"ratings", "books_ratings_link"}.issubset(tables):
            for r in cal_con.execute(
                """SELECT l.book, r.rating
                   FROM books_ratings_link l JOIN ratings r ON r.id=l.rating"""
            ):
                val = r["rating"]
                if val is None:
                    continue
                try:
                    fval = float(val)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(fval) or fval <= 0:
                    continue
                stars = _parse_half_rating(fval / 2.0)
                if stars is not None:
                    rating_map[r["book"]] = stars

        isbn_map: dict[int, list[str]] = {}
        if "identifiers" in tables:
            for r in cal_con.execute(
                "SELECT book, type, val FROM identifiers WHERE LOWER(type) IN ('isbn', 'isbn13')"
            ):
                if r["val"]:
                    isbn_map.setdefault(r["book"], []).append(r["val"])

        comment_map: dict[int, str] = {}
        if "comments" in tables:
            for r in cal_con.execute("SELECT book, text FROM comments"):
                if r["text"]:
                    comment_map[r["book"]] = _strip_html(r["text"])

        out: list[dict[str, Any]] = []
        for br in book_rows:
            bid = br["id"]
            isbns = isbn_map.get(bid, [])
            if br["isbn"]:
                isbns = [br["isbn"], *isbns]
            sname = series_map.get(bid, "")
            s_idx: float | None = None
            if sname and br["series_index"] is not None:
                try:
                    f_idx = float(br["series_index"])
                    if math.isfinite(f_idx):
                        s_idx = f_idx
                except (TypeError, ValueError):
                    pass
            out.append({
                "title": (br["title"] or "").strip(),
                "authors": ", ".join(authors_map.get(bid, [])),
                "isbns": isbns,
                "series": sname,
                "series_index": s_idx,
                "tags": services.normalize_tags(", ".join(tags_map.get(bid, []))),
                "rating": rating_map.get(bid),
                "comment": comment_map.get(bid, ""),
            })
        return out
    except sqlite3.DatabaseError as exc:
        raise HTTPException(400, "corrupt or unreadable SQLite database") from exc
    finally:
        cal_con.close()


@router.post("/import/calibre")
async def import_calibre_db(
    file: UploadFile = File(...),
    add_unmatched_to_wishlist: bool = Form(False),
    user=UserDep,
):
    raw = await file.read(MAX_CALIBRE_BYTES + 1)
    if len(raw) > MAX_CALIBRE_BYTES:
        raise HTTPException(413, "Calibre database exceeds 50 MB limit")
    if len(raw) < 16 or raw[:16] != SQLITE_MAGIC:
        raise HTTPException(400, "invalid SQLite database file")

    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="calibre-import-", suffix=".db")
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        cal_books = _extract_calibre_books(tmp_path)
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)

    total_books = 0
    matched = 0
    updated = 0
    wishlisted = 0
    skipped = 0

    with db.conn() as con:
        by_isbn, by_ta, unique_titles = _load_shelf_index(con, user["id"])
        wl_isbns, wl_tas = _load_wishlist_keys(con, user["id"])

        for cb in cal_books:
            if not cb["title"]:
                continue
            total_books += 1
            book = _match_book(
                by_isbn,
                by_ta,
                unique_titles,
                isbns=cb["isbns"],
                title=cb["title"],
                authors=cb["authors"],
            )
            if book:
                matched += 1
                meta_changed = _merge_user_book_meta(
                    con,
                    user["id"],
                    book["id"],
                    rating=cb["rating"],
                    review=cb["comment"],
                    tags=cb["tags"],
                )
                book_changed = False
                can_edit = book["added_by"] == user["id"] or user["role"] == "admin"
                if can_edit:
                    locked = set(services.parse_locked_fields(book.get("locked_fields")))
                    updates: dict[str, Any] = {}
                    if cb["series"] and "series" not in locked and not (book.get("series") or "").strip():
                        updates["series"] = cb["series"]
                    if (
                        cb["series_index"] is not None
                        and "series_index" not in locked
                        and book.get("series_index") is None
                        and (updates.get("series") or (book.get("series") or "").strip())
                    ):
                        updates["series_index"] = cb["series_index"]
                    best_isbn = next((k for x in cb["isbns"] for k in _isbn_keys(x)), "")
                    if best_isbn and "isbn" not in locked and not (book.get("isbn") or "").strip():
                        updates["isbn"] = best_isbn
                    if updates:
                        sets = ", ".join(f"{k}=?" for k in updates)
                        con.execute(f"UPDATE books SET {sets} WHERE id=?", (*updates.values(), book["id"]))
                        book_changed = True
                if meta_changed or book_changed:
                    updated += 1
            elif add_unmatched_to_wishlist:
                best_isbn = next((k for x in cb["isbns"] for k in _isbn_keys(x)), "")
                if _add_wishlist_if_new(
                    con,
                    user["id"],
                    wl_isbns,
                    wl_tas,
                    title=cb["title"],
                    authors=cb["authors"],
                    isbn=best_isbn,
                    series=cb["series"],
                    series_index=cb["series_index"],
                    notes=cb["comment"],
                    source="calibre",
                ):
                    wishlisted += 1
                else:
                    skipped += 1
            else:
                skipped += 1

    return {
        "total_books": total_books,
        "matched": matched,
        "updated": updated,
        "wishlisted": wishlisted,
        "skipped": skipped,
    }


# ---------- Hardcover Scrobbling ----------

class HardcoverIntegrationReq(BaseModel):
    token: str = Field(default="", max_length=2000)
    enabled: bool = True
    clear: bool = False


def _format_hardcover_row(row: sqlite3.Row | None) -> dict[str, Any]:
    tok = (row["token"] or "") if row else ""
    hint = ("••••" if len(tok) <= 4 else ("…" + tok[-4:])) if tok else ""
    return {
        "configured": bool(tok),
        "enabled": bool(row["enabled"]) if row else False,
        "token_hint": hint,
        "last_sync_at": row["last_sync_at"] if row else None,
    }


@router.get("/integrations/hardcover")
def get_hardcover_integration(user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT token, enabled, last_sync_at FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user["id"],),
        ).fetchone()
    return _format_hardcover_row(row)


@router.put("/integrations/hardcover")
def put_hardcover_integration(req: HardcoverIntegrationReq, user=UserDep):
    with db.conn() as con:
        existing = con.execute(
            "SELECT token, enabled, last_sync_at FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user["id"],),
        ).fetchone()
        if req.clear:
            con.execute(
                "DELETE FROM user_integrations WHERE user_id=? AND provider='hardcover'",
                (user["id"],),
            )
            return _format_hardcover_row(None)
        clean_tok = re.sub(r"^Bearer\s+", "", req.token.strip(), flags=re.I).strip()
        final_tok = clean_tok if clean_tok else ((existing["token"] or "") if existing else "")
        con.execute(
            """INSERT INTO user_integrations(user_id, provider, token, enabled)
               VALUES(?,?,?,?)
               ON CONFLICT(user_id, provider) DO UPDATE SET
                 token=excluded.token,
                 enabled=excluded.enabled""",
            (user["id"], "hardcover", final_tok, 1 if req.enabled else 0),
        )
        row = con.execute(
            "SELECT token, enabled, last_sync_at FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user["id"],),
        ).fetchone()
    return _format_hardcover_row(row)


@router.delete("/integrations/hardcover")
def delete_hardcover_integration(user=UserDep):
    with db.conn() as con:
        con.execute(
            "DELETE FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user["id"],),
        )
    return {"ok": True}


async def scrobble_to_hardcover(user_id: int, book: dict, meta: dict) -> bool:
    """Best-effort scrobble of reading status/rating to Hardcover GraphQL API. Never raises."""
    try:
        with db.conn() as con:
            integ = con.execute(
                "SELECT token, enabled FROM user_integrations WHERE user_id=? AND provider='hardcover'",
                (user_id,),
            ).fetchone()
        if not integ or not integ["enabled"] or not (integ["token"] or "").strip():
            return False
        token = integ["token"].strip()
        status_id = HARDCOVER_STATUS_IDS.get(meta.get("status") or "")
        rating = meta.get("rating")
        if status_id is None and rating is None:
            return False

        isbn = _clean_isbn(book.get("isbn"))
        query_str = isbn or f"{book.get('title') or ''} {book.get('authors') or ''}".strip()
        if not query_str:
            return False

        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        search_gql = (
            "query SearchBooks($q: String!) { "
            'search(query: $q, query_type: "Book", per_page: 1) { results } }'
        )
        async with httpx.AsyncClient(timeout=6.0) as cx:
            sr = await cx.post(
                "https://api.hardcover.app/v1/graphql",
                headers=headers,
                json={"query": search_gql, "variables": {"q": query_str}},
            )
            if sr.status_code != 200:
                return False
            spayload = sr.json() or {}
            raw_res = (((spayload.get("data") or {}).get("search") or {}).get("results"))
            if isinstance(raw_res, str):
                import json
                raw_res = json.loads(raw_res)
            if isinstance(raw_res, dict):
                hits = raw_res.get("hits") or []
                docs = [h.get("document") if isinstance(h, dict) and "document" in h else h for h in hits]
            elif isinstance(raw_res, list):
                docs = raw_res
            else:
                docs = []
            if not docs or not isinstance(docs[0], dict) or not docs[0].get("id"):
                return False
            hc_book_id = int(docs[0]["id"])

            obj: dict[str, Any] = {"book_id": hc_book_id}
            if status_id is not None:
                obj["status_id"] = status_id
            if rating is not None:
                obj["rating"] = float(rating)
            if meta.get("started_at"):
                obj["date_started"] = meta["started_at"]
            if meta.get("finished_at"):
                obj["date_finished"] = meta["finished_at"]

            mut_gql = (
                "mutation UpsertUserBook($object: UserBookCreateInput!) { "
                "insert_user_book(object: $object) { id } }"
            )
            mr = await cx.post(
                "https://api.hardcover.app/v1/graphql",
                headers=headers,
                json={"query": mut_gql, "variables": {"object": obj}},
            )
            if mr.status_code != 200:
                return False
            mpayload = mr.json() or {}
            if mpayload.get("errors"):
                return False

        with db.conn() as con:
            con.execute(
                "UPDATE user_integrations SET last_sync_at=datetime('now') WHERE user_id=? AND provider='hardcover'",
                (user_id,),
            )
        return True
    except Exception:
        return False
