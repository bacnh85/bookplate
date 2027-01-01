"""Shared domain services used by main.py, routers/, and mcp_server.py."""
import hashlib
import json
import math
import re
import secrets
from pathlib import Path

from . import db
from .errors import ForbiddenError, NotFoundError, ValidationError
from .reading_activity import (
    book_visible as book_visible,
    normalize_rating as normalize_rating,
    normalize_tags as normalize_tags,
    validate_half_star as validate_half_star,
    validate_iso_date as validate_iso_date,
)
from .shelf_matcher import norm_title as norm_title
from .storage import book_path, cover_path, linearized_path

_ITERATIONS = 200_000


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, _ITERATIONS)
    return f"{salt.hex()}:{dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split(":")
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), _ITERATIONS)
    return secrets.compare_digest(dk.hex(), dk_hex)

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
    """SQL SELECT returning book_ids visible to user (`user_books` + `shares` + `collection_shares`),
    hiding books that the sharer or collection owner currently holds in Trash."""
    return (
        f"SELECT book_id FROM user_books WHERE user_id={uid_param} AND deleted_at IS NULL "
        f"UNION SELECT s.book_id FROM shares s "
        f"WHERE s.to_user={uid_param} "
        f"AND NOT EXISTS (SELECT 1 FROM user_books ub_s "
        f"WHERE ub_s.user_id=s.from_user AND ub_s.book_id=s.book_id AND ub_s.deleted_at IS NOT NULL) "
        f"UNION SELECT cb.book_id FROM collection_books cb "
        f"JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
        f"JOIN collections c_s ON c_s.id=cb.collection_id "
        f"WHERE cs.to_user={uid_param} "
        f"AND NOT EXISTS (SELECT 1 FROM user_books ub_c "
        f"WHERE ub_c.user_id=c_s.user_id AND ub_c.book_id=cb.book_id AND ub_c.deleted_at IS NOT NULL)"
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
    grounded visibility (user_books row regardless of deleted_at so trashed copies
    preserve collection memberships until permanent purge, direct shares row, or
    transitive collection_shares from a grounded owner)."""
    con.execute(
        """WITH RECURSIVE grounded(user_id) AS (
             SELECT user_id FROM user_books WHERE book_id=?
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


def escape_like(s: str) -> str:
    """Escape SQL LIKE wildcards (\\, %, _) for use with ``ESCAPE '\\'``."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def prune_book_collection_memberships(con, book_id: int, user_id: int) -> None:
    """Remove book_id from collections owned by user_id when user_id no longer has
    an owned copy (including trashed copies) or remaining visibility, and prune any
    downstream orphan collections."""
    has_own_row = con.execute(
        "SELECT 1 FROM user_books WHERE user_id=? AND book_id=?",
        (user_id, book_id),
    ).fetchone()
    if not has_own_row and not book_visible(con, user_id, book_id):
        con.execute(
            "DELETE FROM collection_books WHERE book_id=? AND collection_id IN "
            "(SELECT id FROM collections WHERE user_id=?)",
            (book_id, user_id),
        )
    prune_orphan_collection_memberships(con, book_id)


def cleanup_unreferenced_books(con, book_ids: list[int] | set[int]) -> list[Path]:
    """Demote annotations on unreferenced books to External Clippings, delete the
    books rows, and return storage Paths to unlink."""
    unlink_targets: list[Path] = []
    for bid in dict.fromkeys(book_ids):
        if not book_has_references(con, bid):
            b = con.execute(
                "SELECT sha256, ext, cover_ext, title, authors FROM books WHERE id=?",
                (bid,),
            ).fetchone()
            if b:
                con.execute(
                    """UPDATE annotations
                       SET book_id=NULL,
                           source_title=CASE WHEN COALESCE(source_title, '')='' THEN ? ELSE source_title END,
                           source_authors=CASE WHEN COALESCE(source_authors, '')='' THEN ? ELSE source_authors END
                       WHERE book_id=?""",
                    (b["title"] or "", b["authors"] or "", bid),
                )
                con.execute("DELETE FROM books WHERE id=?", (bid,))
                unlink_targets.extend(unlink_book_files(b["sha256"], b["ext"], b["cover_ext"]))
    return unlink_targets


def fts_term(t: str) -> str:
    """Quote an FTS5 prefix term, escaping embedded double quotes."""
    return '"' + t.replace('"', '""') + '"*'


def fts_terms(q: str) -> list[str]:
    """Split a query into individual FTS5 terms preserving quoted phrases."""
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
    return parts


def fts_query(q: str) -> str:
    """Build an FTS5 query preserving "quoted phrases" while escaping raw terms."""
    return " AND ".join(fts_terms(q))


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


def editable_book(con, book_id: int, user):
    """Visible book the requester may modify: any active Shelf Owner or admin."""
    b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if not b or not book_visible(con, user["id"], book_id):
        raise NotFoundError("not found")
    if user["role"] != "admin":
        is_owner = con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (user["id"], book_id),
        ).fetchone()
        if not is_owner:
            raise ForbiddenError("only a shelf owner (or an admin) can modify this book")
    return b


def validate_series_index(val) -> float:
    """Parse and validate a finite non-boolean series_index value."""
    if isinstance(val, bool):
        raise ValidationError("invalid series_index")
    try:
        idx = float(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid series_index") from exc
    if not math.isfinite(idx):
        raise ValidationError("invalid series_index")
    return idx


def normalize_book_fields(raw_fields: dict) -> dict:
    """Validate and normalize metadata patch fields for books table updates."""
    fields: dict = {}
    for k, v in raw_fields.items():
        if k not in _META_SET:
            raise ValidationError(f"unknown metadata field: {k}")
        if k == "year":
            if v is None or v == "":
                fields[k] = None
            else:
                if isinstance(v, bool):
                    raise ValidationError("year out of range")
                try:
                    yv = int(v)
                except (TypeError, ValueError) as exc:
                    raise ValidationError("year out of range") from exc
                if not 0 < yv < 3000:
                    raise ValidationError("year out of range")
                fields[k] = yv
        elif k == "series_index":
            fields[k] = None if v is None or v == "" else validate_series_index(v)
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
        raise NotFoundError("not found")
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
            return []
    con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user_id, book_id))
    con.execute("DELETE FROM shares WHERE from_user=? AND book_id=?", (user_id, book_id))
    con.execute("DELETE FROM shares WHERE to_user=? AND book_id=?", (user_id, book_id))
    prune_book_collection_memberships(con, book_id, user_id)
    return cleanup_unreferenced_books(con, [book_id])
