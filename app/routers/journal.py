"""Reading journal (re-read log, tags), multi-format grouping, wishlist,
Goodreads/StoryGraph/Calibre importers, and Hardcover scrobbling."""
import csv
import io
import math
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, field_validator

from .. import db, library, reading_activity, services, shelf_matcher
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
    return reading_activity.list_read_logs(user["id"], book_id)


@router.post("/books/{book_id}/reads", status_code=201)
def create_read_log(book_id: int, req: ReadLogReq, user=UserDep):
    return reading_activity.create_read_log(
        user["id"],
        book_id,
        started_at=req.started_at,
        finished_at=req.finished_at,
        rating=req.rating,
        notes=req.notes,
    )


class ReadLogPatchReq(BaseModel):
    started_at: str | None = Field(default=None, max_length=32)
    finished_at: str | None = Field(default=None, max_length=32)
    rating: float | None = Field(default=None, ge=0, le=5)
    notes: str | None = Field(default=None, max_length=4000)

    @field_validator("rating")
    @classmethod
    def _check_rating(cls, v: float | None) -> float | None:
        return services.validate_half_star(v)

    @field_validator("started_at", "finished_at")
    @classmethod
    def _check_dates(cls, v: str | None) -> str | None:
        return services.validate_iso_date(v)


@router.patch("/books/{book_id}/reads/{log_id}")
def update_read_log(book_id: int, log_id: int, req: ReadLogPatchReq, user=UserDep):
    fields = req.model_dump(exclude_unset=True)
    return reading_activity.update_read_log(
        user["id"],
        book_id,
        log_id,
        started_at=fields.get("started_at", reading_activity.UNSET),
        finished_at=fields.get("finished_at", reading_activity.UNSET),
        rating=fields.get("rating", reading_activity.UNSET),
        notes=fields.get("notes", reading_activity.UNSET),
    )


@router.delete("/books/{book_id}/reads/{log_id}")
def delete_read_log(book_id: int, log_id: int, user=UserDep):
    reading_activity.delete_read_log(user["id"], book_id, log_id)
    return {"ok": True}


# ---------- Tags ----------

@router.get("/tags")
def list_tags(user=UserDep):
    return library.list_tags(user["id"])


# ---------- Multi-format grouping ----------

class GroupBooksReq(BaseModel):
    other_book_id: int


@router.post("/books/{book_id}/group")
def group_books(book_id: int, req: GroupBooksReq, user=UserDep):
    return library.group_books(user, book_id, req.other_book_id)


@router.delete("/books/{book_id}/group")
def ungroup_book(book_id: int, user=UserDep):
    return library.ungroup_book(user, book_id)


# ---------- Wishlist ----------

class WishlistReq(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    authors: str = Field(default="", max_length=500)
    isbn: str = Field(default="", max_length=64)
    series: str = Field(default="", max_length=300)
    series_index: float | None = None
    cover_url: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=4000)
    source: str = Field(default="manual", max_length=40)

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


class WishlistPatchReq(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    authors: str | None = Field(default=None, max_length=500)
    isbn: str | None = Field(default=None, max_length=64)
    series: str | None = Field(default=None, max_length=300)
    series_index: float | None = None
    cover_url: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=4000)


@router.get("/wishlist")
def list_wishlist(user=UserDep):
    return library.list_wishlist(user["id"])


@router.post("/wishlist", status_code=201)
def create_wishlist_item(req: WishlistReq, user=UserDep):
    return library.create_wishlist_item(
        user["id"],
        title=req.title,
        authors=req.authors,
        isbn=req.isbn,
        series=req.series,
        series_index=req.series_index,
        cover_url=req.cover_url,
        notes=req.notes,
        source=req.source,
    )


@router.patch("/wishlist/{item_id}")
def update_wishlist_item(item_id: int, req: WishlistPatchReq, user=UserDep):
    fields = req.model_dump(exclude_unset=True)
    return library.update_wishlist_item(user["id"], item_id, **fields)


@router.delete("/wishlist/{item_id}")
def delete_wishlist_item(item_id: int, user=UserDep):
    return library.delete_wishlist_item(user["id"], item_id)


# ---------- Importers (Goodreads / StoryGraph / Calibre) ----------

def _load_visible_shelf_index(con: sqlite3.Connection, user_id: int) -> shelf_matcher.ShelfIndex:
    rows = con.execute(
        f"""SELECT b.id, b.title, b.norm_title, b.authors, b.isbn, b.series, b.series_index,
                  b.description, b.year, b.language, b.locked_fields, b.added_by,
                  EXISTS(SELECT 1 FROM user_books ub
                         WHERE ub.user_id=? AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own
           FROM books b
           WHERE b.id IN ({services.visible_book_ids_sql('?')})
           ORDER BY b.id ASC""",
        (user_id, user_id, user_id, user_id),
    ).fetchall()
    return shelf_matcher.build_shelf_index(dict(r) for r in rows)


def _load_wishlist_keys(con: sqlite3.Connection, user_id: int) -> tuple[set[str], set[tuple[str, str]]]:
    rows = con.execute("SELECT title, authors, isbn FROM wishlist WHERE user_id=?", (user_id,)).fetchall()
    isbns: set[str] = set()
    tas: set[tuple[str, str]] = set()
    for r in rows:
        for k in shelf_matcher.isbn_keys(r["isbn"]):
            isbns.add(k)
        nt = services.norm_title(r["title"] or "")
        avs = shelf_matcher.norm_author_variants(r["authors"] or "")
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
    iks = shelf_matcher.isbn_keys(isbn)
    if any(k in wl_isbns for k in iks):
        return False
    nt = services.norm_title(clean_t)
    avs = shelf_matcher.norm_author_variants(authors)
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
        # Handle multiple comma/semicolon-separated ranges by taking the most recent segment
        segments = [seg.strip() for seg in re.split(r"[,;]", rd) if re.search(r"\d{4}[-/]\d{2}[-/]\d{2}", seg)]
        target = segments[-1] if segments else rd
        m = re.findall(r"\d{4}[-/]\d{2}[-/]\d{2}", target)
        if len(m) >= 2:
            started = _parse_import_date(m[0])
            finished = _parse_import_date(m[-1])
        elif len(m) == 1:
            finished = _parse_import_date(m[0])
    if not finished and last_read:
        finished = _parse_import_date(last_read)
    return started, finished


def _parse_storygraph_reread_count(read_dates: str | None, read_count_raw: str | None) -> int:
    dates_n = 0
    if read_dates:
        segments = [seg.strip() for seg in re.split(r"[,;]", read_dates) if re.search(r"\d{4}[-/]\d{2}[-/]\d{2}", seg)]
        dates_n = len(segments)
    rc = 0
    if read_count_raw:
        try:
            rc = int(float(str(read_count_raw).strip()))
        except ValueError:
            rc = 0
    return max(0, max(rc, dates_n) - 1)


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
        shelf_index = _load_visible_shelf_index(con, user["id"])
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
                reread_count = _parse_storygraph_reread_count(
                    row.get("Read Dates"), row.get("Read Count")
                )

            book = shelf_matcher.match_book(
                shelf_index,
                isbns=isbns,
                title=title,
                authors=authors,
            )
            if book:
                matched += 1
                if reading_activity.merge_imported_meta(
                    user["id"],
                    book["id"],
                    status=status,
                    rating=rating,
                    started_at=started_at,
                    finished_at=finished_at,
                    review=review,
                    tags=tags,
                    reread_count=reread_count,
                    con=con,
                ):
                    updated += 1
            elif add_unmatched_to_wishlist:
                best_isbn = next((k for x in isbns for k in shelf_matcher.isbn_keys(x)), "")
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
        pubdate_col = "pubdate" if "pubdate" in bcols else "'' AS pubdate"
        book_rows = cal_con.execute(
            f"SELECT id, title, {si_col}, {isbn_col}, {pubdate_col} FROM books ORDER BY id ASC"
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

        lang_map: dict[int, list[str]] = {}
        if {"languages", "books_languages_link"}.issubset(tables):
            for r in cal_con.execute(
                """SELECT l.book, lg.lang_code
                   FROM books_languages_link l JOIN languages lg ON lg.id=l.lang_code
                   ORDER BY l.id ASC"""
            ):
                if r["lang_code"]:
                    lang_map.setdefault(r["book"], []).append(str(r["lang_code"]).strip())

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
            year_val: int | None = None
            pd_raw = str(br["pubdate"] or "").strip()
            m_yr = re.match(r"^(\d{4})", pd_raw)
            if m_yr:
                yv = int(m_yr.group(1))
                # Ignore Calibre's placeholder sentinel 0101-01-01
                if 1000 <= yv < 3000:
                    year_val = yv
            out.append({
                "title": (br["title"] or "").strip(),
                "authors": ", ".join(authors_map.get(bid, [])),
                "isbns": isbns,
                "series": sname,
                "series_index": s_idx,
                "tags": services.normalize_tags(", ".join(tags_map.get(bid, []))),
                "rating": rating_map.get(bid),
                "comment": comment_map.get(bid, ""),
                "year": year_val,
                "language": ", ".join(lang_map.get(bid, [])),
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
        shelf_index = _load_visible_shelf_index(con, user["id"])
        wl_isbns, wl_tas = _load_wishlist_keys(con, user["id"])

        for cb in cal_books:
            if not cb["title"]:
                continue
            total_books += 1
            book = shelf_matcher.match_book(
                shelf_index,
                isbns=cb["isbns"],
                title=cb["title"],
                authors=cb["authors"],
            )
            if book:
                matched += 1
                meta_changed = reading_activity.merge_imported_meta(
                    user["id"],
                    book["id"],
                    rating=cb["rating"],
                    tags=cb["tags"],
                    con=con,
                )
                book_changed = False
                can_edit = bool(book.get("own")) or user["role"] == "admin"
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
                    best_isbn = next((k for x in cb["isbns"] for k in shelf_matcher.isbn_keys(x)), "")
                    if best_isbn and "isbn" not in locked and not (book.get("isbn") or "").strip():
                        updates["isbn"] = best_isbn
                    if cb["comment"] and "description" not in locked and not (book.get("description") or "").strip():
                        updates["description"] = cb["comment"]
                    if cb["year"] is not None and "year" not in locked and book.get("year") is None:
                        updates["year"] = cb["year"]
                    if cb["language"] and "language" not in locked and not (book.get("language") or "").strip():
                        updates["language"] = cb["language"]
                    if updates:
                        sets = ", ".join(f"{k}=?" for k in updates)
                        con.execute(f"UPDATE books SET {sets} WHERE id=?", (*updates.values(), book["id"]))
                        book_changed = True
                if meta_changed or book_changed:
                    updated += 1
            elif add_unmatched_to_wishlist:
                best_isbn = next((k for x in cb["isbns"] for k in shelf_matcher.isbn_keys(x)), "")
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


def schedule_scrobble(background_tasks, scrobble) -> None:
    """Enqueue a Hardcover scrobble task when both task runner and payload are present."""
    if scrobble is not None and background_tasks is not None:
        background_tasks.add_task(
            scrobble_to_hardcover,
            scrobble.user_id,
            scrobble.book,
            scrobble.meta,
        )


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

        isbn = shelf_matcher.clean_isbn(book.get("isbn"))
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
