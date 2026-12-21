"""Shared domain services used by main.py, routers/, and mcp_server.py."""
import json
import math
import re
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from . import db, metadata
from .storage import book_path, cover_path, linearized_path, write_bytes_atomic

META_FIELDS = (
    "title",
    "authors",
    "categories",
    "year",
    "description",
    "language",
    "isbn",
    "series",
    "series_index",
)

LOCKABLE_FIELDS = (
    "title",
    "authors",
    "isbn",
    "language",
    "categories",
    "description",
    "year",
    "series",
    "series_index",
    "cover",
)
_LOCKABLE_SET = set(LOCKABLE_FIELDS)
_META_SET = set(META_FIELDS)


def log_audit(actor, action: str, target: str = "", detail: str = "") -> None:
    """Append an admin/security audit entry (best-effort; never masks primary action)."""
    try:
        info = dict(actor) if actor is not None else {}
        uid = info.get("id")
        uname = str(info.get("username") or "")
        with db.conn() as con:
            con.execute(
                "INSERT INTO audit_log(actor_id, actor_name, action, target, detail) VALUES(?,?,?,?,?)",
                (uid, uname[:80], action[:80], str(target)[:120], str(detail)[:300]),
            )
    except Exception:
        pass


def visible_book_ids_sql(uid_param: str = "?") -> str:
    """SQL SELECT returning book_ids visible to user (`user_books` + `shares` + `collection_shares`)."""
    return (
        f"SELECT book_id FROM user_books WHERE user_id={uid_param} AND deleted_at IS NULL "
        f"UNION SELECT book_id FROM shares WHERE to_user={uid_param} "
        f"UNION SELECT cb.book_id FROM collection_books cb "
        f"JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
        f"WHERE cs.to_user={uid_param}"
    )


def shared_by_sql(uid_param: str = ":uid") -> str:
    """SQL expression returning username of the sharer (direct share or shared collection)."""
    return (
        f"COALESCE("
        f"(SELECT u.username FROM shares s JOIN users u ON u.id=s.from_user "
        f"WHERE s.book_id=b.id AND s.to_user={uid_param} LIMIT 1), "
        f"(SELECT u.username FROM collection_books cb "
        f"JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
        f"JOIN collections c ON c.id=cs.collection_id "
        f"JOIN users u ON u.id=c.user_id "
        f"WHERE cb.book_id=b.id AND cs.to_user={uid_param} LIMIT 1))"
    )


def book_visible(con, user_id: int, book_id: int):
    return con.execute(
        "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL "
        "UNION SELECT 1 FROM shares WHERE to_user=? AND book_id=? "
        "UNION SELECT 1 FROM collection_books cb "
        "JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
        "WHERE cs.to_user=? AND cb.book_id=?",
        (user_id, book_id, user_id, book_id, user_id, book_id),
    ).fetchone()


def book_has_references(con, book_id: int) -> bool:
    """True if any user shelf, direct share, or shared collection still references the book."""
    row = con.execute(
        """SELECT EXISTS(SELECT 1 FROM user_books WHERE book_id=?)
               OR EXISTS(SELECT 1 FROM shares WHERE book_id=?)
               OR EXISTS(SELECT 1 FROM collection_books cb
                         JOIN collection_shares cs ON cs.collection_id=cb.collection_id
                         WHERE cb.book_id=?) AS ref""",
        (book_id, book_id, book_id),
    ).fetchone()
    return bool(row["ref"])


def prune_orphan_collection_memberships(con, book_id: int) -> None:
    """Remove collection_books rows for book_id where the collection owner lacks
    grounded visibility (active user_books row, direct shares row, or
    transitive collection_shares from a grounded owner)."""
    con.execute(
        """WITH RECURSIVE grounded(user_id) AS (
             SELECT user_id FROM user_books WHERE book_id=? AND deleted_at IS NULL
             UNION
             SELECT to_user FROM shares WHERE book_id=?
             UNION
             SELECT cs.to_user
             FROM collection_shares cs
             JOIN collection_books cb ON cb.collection_id=cs.collection_id
             JOIN collections c ON c.id=cb.collection_id
             JOIN grounded g ON g.user_id=c.user_id
             WHERE cb.book_id=?
           )
           DELETE FROM collection_books
           WHERE book_id=?
             AND collection_id IN (
               SELECT c.id FROM collections c
               WHERE NOT EXISTS (SELECT 1 FROM grounded g WHERE g.user_id=c.user_id)
             )""",
        (book_id, book_id, book_id, book_id),
    )


def prune_book_collection_memberships(con, book_id: int, user_id: int) -> None:
    """Remove book_id from collections owned by user_id when user_id no longer has
    any remaining visibility, and prune any downstream orphan collections."""
    if not book_visible(con, user_id, book_id):
        con.execute(
            "DELETE FROM collection_books WHERE book_id=? AND collection_id IN "
            "(SELECT id FROM collections WHERE user_id=?)",
            (book_id, user_id),
        )
    prune_orphan_collection_memberships(con, book_id)


def cleanup_unreferenced_books(con, book_ids: list[int] | set[int]) -> list[Path]:
    """Delete books rows with no remaining references and return storage Paths to unlink."""
    unlink_targets: list[Path] = []
    for bid in dict.fromkeys(book_ids):
        if not book_has_references(con, bid):
            b = con.execute("SELECT sha256, ext, cover_ext FROM books WHERE id=?", (bid,)).fetchone()
            if b:
                con.execute("DELETE FROM books WHERE id=?", (bid,))
                unlink_targets.extend(unlink_book_files(b["sha256"], b["ext"], b["cover_ext"]))
    return unlink_targets


def fts_term(t: str) -> str:
    """Quote an FTS5 prefix term, escaping embedded double quotes."""
    return '"' + t.replace('"', '""') + '"*'


def fts_query(q: str) -> str:
    """Build an FTS5 query preserving "quoted phrases" while escaping raw terms."""
    q = (q or "").replace("\x00", "")
    parts: list[str] = []
    for phrase, tok in re.findall(r'"([^"]+)"|(\S+)', q):
        if phrase:
            clean = " ".join(phrase.split())
            if clean:
                parts.append('"' + clean.replace('"', '""') + '"')
        elif tok:
            clean = tok.strip('"').strip()
            if clean:
                parts.append(fts_term(clean))
    return " AND ".join(parts)


def parse_locked_fields(raw: str | None) -> list[str]:
    """Parse books.locked_fields JSON string into an allowlisted list of field names."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    seen: list[str] = []
    for item in parsed:
        if isinstance(item, str) and item in _LOCKABLE_SET and item not in seen:
            seen.append(item)
    return seen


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


FORMAT_PRIORITY = {
    "epub": 0,
    "azw3": 1,
    "mobi": 1,
    "azw": 2,
    "fb2": 3,
    "prc": 4,
    "pdf": 5,
    "cbz": 6,
}


def collapse_work_groups(
    rows: list[dict],
    siblings_by_group: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """Collapse visible books sharing a non-empty work_group_id into one representative tile."""
    groups: dict[str, list[dict]] = {}
    order: list[tuple[str, dict | None]] = []
    for row in rows:
        gid = (row.get("work_group_id") or "").strip()
        if not gid:
            row["alt_formats"] = []
            order.append(("single", row))
            continue
        if gid not in groups:
            groups[gid] = []
            order.append(("group", {"gid": gid}))
        groups[gid].append(row)

    out: list[dict] = []
    for kind, item in order:
        if kind == "single":
            out.append(item)  # type: ignore[arg-type]
            continue
        gid = item["gid"]  # type: ignore[index]
        g_rows = groups[gid]
        rep = min(
            g_rows,
            key=lambda r: (FORMAT_PRIORITY.get((r.get("ext") or "").lower(), 99), -r["id"]),
        )
        all_members = (siblings_by_group or {}).get(gid) or g_rows
        rep = dict(rep)
        rep["alt_formats"] = [
            {"id": m["id"], "ext": m["ext"], "size": m["size"]}
            for m in sorted(all_members, key=lambda r: (FORMAT_PRIORITY.get((r.get("ext") or "").lower(), 99), r["id"]))
            if m["id"] != rep["id"]
        ]
        out.append(rep)
    return out


def norm_title(s: str) -> str:
    """Fold titles for logical-dup detection: strip parentheticals, punctuation, case."""
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\([^)]*\)", "", s).lower()).strip()


def editable_book(con, book_id: int, user):
    """Visible book the requester may modify: uploader or admin."""
    b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if not b or not book_visible(con, user["id"], book_id):
        raise HTTPException(404, "not found")
    if b["added_by"] != user["id"] and user["role"] != "admin":
        raise HTTPException(403, "only the uploader (or an admin) can modify this book")
    return b


def normalize_book_fields(raw_fields: dict) -> dict:
    """Validate and normalize metadata patch fields for books table updates."""
    fields: dict = {}
    for k, v in raw_fields.items():
        if k not in _META_SET:
            raise HTTPException(400, f"unknown metadata field: {k}")
        if k == "year":
            if v is None or v == "":
                fields[k] = None
            else:
                if isinstance(v, bool):
                    raise HTTPException(400, "year out of range")
                try:
                    yv = int(v)
                except (TypeError, ValueError) as exc:
                    raise HTTPException(400, "year out of range") from exc
                if not 0 < yv < 3000:
                    raise HTTPException(400, "year out of range")
                fields[k] = yv
        elif k == "series_index":
            if v is None or v == "":
                fields[k] = None
            else:
                if isinstance(v, bool):
                    raise HTTPException(400, "invalid series_index")
                try:
                    fields[k] = float(v)
                except (TypeError, ValueError) as exc:
                    raise HTTPException(400, "invalid series_index") from exc
        elif k == "series":
            s = (v or "").strip() if isinstance(v, str) else ("" if v is None else str(v).strip())
            fields[k] = s or None
        elif k == "title":
            t = (v or "").strip() if isinstance(v, str) else ("" if v is None else str(v).strip())
            if t:
                fields["title"] = t
                fields["norm_title"] = norm_title(t)
        elif isinstance(v, str):
            fields[k] = v.strip()
        elif v is None:
            fields[k] = ""
        else:
            fields[k] = str(v).strip()
    return fields


def write_cover(sha: str, meta: dict, old_ext: str | None, old_mtime: int | None = None) -> str | None:
    """Persist a found cover; returns the new cover_ext or None (nothing found —
    existing cover left alone). Old file unlinked when the extension changes."""
    if not meta.get("cover"):
        return None
    ext = meta.get("cover_ext") or "jpg"
    p = cover_path(sha, ext)
    write_bytes_atomic(p, meta["cover"])
    meta["cover_color"] = metadata.cover_color(meta["cover"], ext)
    meta["cover_mtime"] = max(int(p.stat().st_mtime), (old_mtime or 0) + 1)
    if old_ext and old_ext != ext:
        cover_path(sha, old_ext, mkdir=False).unlink(missing_ok=True)
    return ext


def with_cover_v(rows: list[dict]) -> list[dict]:
    """Attach monotonic `cover_v` query token and parsed `locked_fields_list`."""
    for b in rows:
        if "locked_fields" in b:
            b["locked_fields_list"] = parse_locked_fields(b.get("locked_fields"))
        if b.get("cover_ext"):
            if b.get("cover_mtime") is not None:
                b["cover_v"] = int(b["cover_mtime"])
            else:
                try:
                    b["cover_v"] = int(cover_path(b["sha256"], b["cover_ext"], mkdir=False).stat().st_mtime)
                except OSError:
                    b["cover_v"] = 0
    return rows


def unlink_book_files(sha: str, ext: str, cover_ext: str | None) -> list[Path]:
    targets = [book_path(sha, ext, mkdir=False)]
    if ext == "pdf":
        targets.append(linearized_path(sha, mkdir=False))
    if cover_ext:
        targets.append(cover_path(sha, cover_ext, mkdir=False))
    return targets


def soft_or_hard_remove_book(con, book_id: int, user_id: int, *, trash: bool = False) -> list[Path]:
    """Remove a book from user's shelf (soft-delete to trash if owned and trash=True,
    else hard-delete user ownership / received share / collections). Returns storage Paths
    that should be unlinked AFTER the transaction commits."""
    b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if not b or not book_visible(con, user_id, book_id):
        raise HTTPException(404, "not found")
    if trash:
        own = con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (user_id, book_id),
        ).fetchone()
        if own:
            con.execute(
                "UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                (user_id, book_id),
            )
            prune_book_collection_memberships(con, book_id, user_id)
            return []
    con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user_id, book_id))
    con.execute("DELETE FROM shares WHERE to_user=? AND book_id=?", (user_id, book_id))
    prune_book_collection_memberships(con, book_id, user_id)
    return cleanup_unreferenced_books(con, [book_id])


def migrate_and_trash_replaced_book(con, user_id: int, old_book_id: int, new_book_id: int) -> list[Path]:
    """Migrate user-owned collection memberships, journal metadata, and reading logs
    from `old_book_id` to `new_book_id`, then soft-delete `old_book_id` to Trash."""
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
    return soft_or_hard_remove_book(con, old_book_id, user_id, trash=True)
