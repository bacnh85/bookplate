"""Transport-agnostic domain module for Collections and Smart Shelves."""
import json
import sqlite3
from pathlib import Path
from typing import Any

from . import db, services
from .errors import ConflictError, ForbiddenError, NotFoundError, ValidationError


def editable_collection(con: sqlite3.Connection, collection_id: int, user_id: int):
    """Return collection row if `user_id` owns it or has collaborative edit access."""
    row = con.execute(
        """SELECT c.id, c.user_id, cs.to_user, cs.can_edit
           FROM collections c
           LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
           WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
        (user_id, collection_id, user_id),
    ).fetchone()
    if not row:
        raise NotFoundError("not found")
    if row["user_id"] != user_id and not row["can_edit"]:
        raise ForbiddenError("collection is read-only")
    return row


def own_collection(con: sqlite3.Connection, collection_id: int, user_id: int) -> None:
    if not con.execute(
        "SELECT 1 FROM collections WHERE id=? AND user_id=?",
        (collection_id, user_id),
    ).fetchone():
        raise NotFoundError("not found")


def list_collections(
    user_id: int,
    *,
    book_id: int | None = None,
    editable_only: bool = False,
) -> list[dict]:
    """List collections owned by or shared with `user_id`."""
    edit_filter = " AND (c.user_id=:uid OR cs.can_edit=1)" if editable_only else ""
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT c.id, c.name, COUNT(cb2.book_id) AS book_count,
                      EXISTS(SELECT 1 FROM collection_books cb
                             WHERE cb.collection_id=c.id AND cb.book_id=:bid) AS member,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE 0 END AS own,
                      CASE WHEN c.user_id=:uid THEN NULL ELSE u.username END AS shared_by,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE COALESCE(cs.can_edit, 0) END AS can_edit
               FROM collections c
               JOIN users u ON u.id=c.user_id
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
               LEFT JOIN collection_books cb2 ON cb2.collection_id=c.id
                    AND cb2.book_id IN ({services.visible_book_ids_sql(':uid')})
               WHERE (c.user_id=:uid OR cs.to_user IS NOT NULL){edit_filter}
               GROUP BY c.id ORDER BY c.name COLLATE NOCASE""",
            {"uid": user_id, "bid": book_id if book_id is not None else -1},
        ).fetchall()
    return [dict(r) for r in rows]


def create_collection(
    user_id: int,
    name: str,
    book_ids: list[int] | None = None,
) -> dict:
    """Create a collection for `user_id`, optionally adding visible `book_ids` atomically."""
    clean = (name or "").strip()
    if not clean:
        raise ValidationError("name required")
    ids = list(dict.fromkeys(book_ids or []))
    with db.conn() as con:
        for bid in ids:
            if not services.book_visible(con, user_id, bid):
                raise NotFoundError("not found")
        try:
            cur = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (user_id, clean),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"collection '{clean}' already exists") from exc
        cid = cur.lastrowid
        for bid in ids:
            con.execute(
                "INSERT OR IGNORE INTO collection_books(collection_id, book_id) VALUES(?,?)",
                (cid, bid),
            )
    return {
        "id": cid,
        "name": clean,
        "book_count": len(ids),
        "own": 1,
        "shared_by": None,
        "can_edit": 1,
    }


def rename_collection(user_id: int, collection_id: int, name: str) -> dict:
    """Rename a collection owned by `user_id`."""
    clean = (name or "").strip()
    if not clean:
        raise ValidationError("name required")
    with db.conn() as con:
        own_collection(con, collection_id, user_id)
        try:
            con.execute("UPDATE collections SET name=? WHERE id=?", (clean, collection_id))
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"collection '{clean}' already exists") from exc
    return {"ok": True}


def delete_collection(user_id: int, collection_id: int) -> dict:
    """Delete an owned collection, prune orphan memberships, and unlink unreferenced files."""
    unlink_targets: list[Path] = []
    with db.conn() as con:
        cand_ids = [
            r["book_id"]
            for r in con.execute(
                "SELECT book_id FROM collection_books WHERE collection_id=?",
                (collection_id,),
            ).fetchall()
        ]
        cur = con.execute(
            "DELETE FROM collections WHERE id=? AND user_id=?",
            (collection_id, user_id),
        )
        if not cur.rowcount:
            raise NotFoundError("not found")
        for bid in cand_ids:
            services.prune_orphan_collection_memberships(con, bid)
        unlink_targets = services.cleanup_unreferenced_books(con, cand_ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


def get_collection(user_id: int, collection_id: int) -> dict:
    """Return collection metadata and visible member books for `user_id`."""
    with db.conn() as con:
        c = con.execute(
            """SELECT c.id, c.name,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE 0 END AS own,
                      CASE WHEN c.user_id=:uid THEN NULL ELSE u.username END AS shared_by,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE COALESCE(cs.can_edit, 0) END AS can_edit
               FROM collections c
               JOIN users u ON u.id=c.user_id
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
               WHERE c.id=:cid AND (c.user_id=:uid OR cs.to_user IS NOT NULL)""",
            {"cid": collection_id, "uid": user_id},
        ).fetchone()
        if not c:
            raise NotFoundError("not found")
        rows = [
            dict(r)
            for r in con.execute(
                f"""SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                        WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                    EXISTS(SELECT 1 FROM shares s WHERE s.book_id=b.id AND s.to_user=:uid) AS direct_shared,
                    {services.shared_by_sql(':uid')} AS shared_by,
                    rp.pct AS progress_pct, m.status AS status, m.rating AS rating
                    FROM books b JOIN collection_books cb ON cb.book_id=b.id
                    LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
                    LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
                    WHERE cb.collection_id=:cid AND b.id IN ({services.visible_book_ids_sql(':uid')})
                    ORDER BY cb.added_at DESC, b.id DESC""",
                {"uid": user_id, "cid": collection_id},
            )
        ]
    return {
        "id": c["id"],
        "name": c["name"],
        "own": c["own"],
        "shared_by": c["shared_by"],
        "can_edit": c["can_edit"],
        "books": services.with_cover_v(rows),
    }


def add_books_to_collection(user_id: int, collection_id: int, book_ids: list[int]) -> dict:
    """Atomically validate and add `book_ids` to an editable collection."""
    ids = list(dict.fromkeys(book_ids))
    with db.conn() as con:
        col = editable_collection(con, collection_id, user_id)
        for bid in ids:
            if not services.book_visible(con, user_id, bid):
                raise NotFoundError("not found")
            if col["user_id"] != user_id and not services.book_visible(con, col["user_id"], bid):
                raise ForbiddenError("only books accessible to the collection owner can be added")
        for bid in ids:
            con.execute(
                "INSERT OR IGNORE INTO collection_books(collection_id, book_id) VALUES(?,?)",
                (collection_id, bid),
            )
    return {"ok": True, "added": len(ids)}


def add_book_to_collection(user_id: int, collection_id: int, book_id: int) -> dict:
    """Add a single book to an editable collection."""
    add_books_to_collection(user_id, collection_id, [book_id])
    return {"ok": True}


def remove_books_from_collection(user_id: int, collection_id: int, book_ids: list[int]) -> dict:
    """Atomically validate membership of all `book_ids`, remove them, prune orphans, and unlink files."""
    unlink_targets: list[Path] = []
    ids = list(dict.fromkeys(book_ids))
    with db.conn() as con:
        editable_collection(con, collection_id, user_id)
        for bid in ids:
            if not con.execute(
                "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                (collection_id, bid),
            ).fetchone():
                raise NotFoundError("not found")
        for bid in ids:
            con.execute(
                "DELETE FROM collection_books WHERE collection_id=? AND book_id=?",
                (collection_id, bid),
            )
        for bid in ids:
            services.prune_orphan_collection_memberships(con, bid)
        unlink_targets = services.cleanup_unreferenced_books(con, ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True, "removed": len(ids)}


def remove_book_from_collection(user_id: int, collection_id: int, book_id: int) -> dict:
    """Remove a single book from an editable collection."""
    remove_books_from_collection(user_id, collection_id, [book_id])
    return {"ok": True}


# ---------- Smart Shelves (rule-based dynamic shelves) ----------

MAX_RULES = 20

SORT_MAP = {
    "recent": "b.created_at DESC, b.id DESC",
    "title": "COALESCE(NULLIF(b.norm_title, ''), LOWER(b.title)) ASC, b.id ASC",
    "author": "LOWER(b.authors) ASC, b.title ASC",
    "rating": "COALESCE(m.rating, 0) DESC, b.created_at DESC, b.id DESC",
    "year": "b.year IS NULL, b.year DESC, b.title ASC",
    "progress": "COALESCE(rp.pct, 0) DESC, rp.updated_at DESC, b.id DESC",
}

_NUM_OPS = {
    "gte": ">=",
    "lte": "<=",
    "eq": "=",
    "gt": ">",
    "lt": "<",
}

_STATUS_VALUES = {"want", "reading", "read", "dnf", "unset"}


def _parse_int(val: Any, field: str, *, min_v: int | None = None, max_v: int | None = None) -> int:
    if isinstance(val, bool) or val is None:
        raise ValidationError(f"invalid integer for {field}")
    if isinstance(val, float):
        if not val.is_integer():
            raise ValidationError(f"invalid integer for {field}")
        num = int(val)
    elif isinstance(val, int):
        num = val
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValidationError(f"invalid integer for {field}")
        try:
            num = int(s)
        except ValueError as exc:
            raise ValidationError(f"invalid integer for {field}") from exc
    else:
        raise ValidationError(f"invalid integer for {field}")
    if min_v is not None and num < min_v:
        raise ValidationError(f"{field} must be >= {min_v}")
    if max_v is not None and num > max_v:
        raise ValidationError(f"{field} must be <= {max_v}")
    return num


def _parse_num(val: Any, field: str, *, min_v: float = 0.0, max_v: float = 5.0) -> float:
    if isinstance(val, bool) or val is None:
        raise ValidationError(f"invalid number for {field}")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid number for {field}") from exc
    if num != num or num < min_v or num > max_v:  # NaN or out of range
        raise ValidationError(f"{field} must be between {min_v} and {max_v}")
    return num


def _parse_nonempty_str(val: Any, field: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(f"non-empty string required for {field}")
    return val.strip()


def _compile_rule(rule: Any, idx: int, params: dict[str, Any]) -> str:
    if not isinstance(rule, dict):
        raise ValidationError("each rule must be an object")
    field = rule.get("field")
    op = rule.get("op")
    val = rule.get("value")
    if not isinstance(field, str) or not isinstance(op, str):
        raise ValidationError("rule field and op must be strings")

    pname = f"p{idx}"

    if field == "status":
        if op not in ("eq", "neq"):
            raise ValidationError(f"invalid op '{op}' for status")
        if not isinstance(val, str) or val not in _STATUS_VALUES:
            raise ValidationError("invalid status value")
        if val == "unset":
            return "m.status IS NULL" if op == "eq" else "m.status IS NOT NULL"
        params[pname] = val
        return f"m.status = :{pname}" if op == "eq" else f"(m.status IS NULL OR m.status != :{pname})"

    if field == "rating":
        if op == "is_empty":
            return "(m.rating IS NULL OR m.rating <= 0)"
        if op == "is_set":
            return "(m.rating IS NOT NULL AND m.rating > 0)"
        if op not in _NUM_OPS:
            raise ValidationError(f"invalid op '{op}' for rating")
        num = _parse_num(val, "rating", min_v=0.0, max_v=5.0)
        if op == "eq" and num == 0:
            return "(m.rating IS NULL OR m.rating = 0)"
        params[pname] = num
        if op in ("lte", "lt"):
            return f"(m.rating IS NOT NULL AND m.rating > 0 AND m.rating {_NUM_OPS[op]} :{pname})"
        return f"(m.rating IS NOT NULL AND m.rating {_NUM_OPS[op]} :{pname})"

    if field == "ext":
        if op == "eq":
            params[pname] = _parse_nonempty_str(val, "ext").lower()
            return f"LOWER(b.ext) = :{pname}"
        if op == "in":
            if isinstance(val, str):
                items = [x.strip().lower() for x in val.split(",") if x.strip()]
            elif isinstance(val, list):
                items = [str(x).strip().lower() for x in val if isinstance(x, str) and x.strip()]
            else:
                raise ValidationError("ext 'in' value must be a list or comma-separated string")
            if not items:
                raise ValidationError("ext 'in' list cannot be empty")
            if len(items) > 20:
                raise ValidationError("ext 'in' list too long (max 20)")
            placeholders = []
            for j, item in enumerate(items):
                key = f"{pname}_{j}"
                params[key] = item
                placeholders.append(f":{key}")
            return f"LOWER(b.ext) IN ({', '.join(placeholders)})"
        raise ValidationError(f"invalid op '{op}' for ext")

    if field == "language":
        if op == "is_set":
            return "(b.language IS NOT NULL AND TRIM(b.language) != '')"
        if op == "is_empty":
            return "(b.language IS NULL OR TRIM(b.language) = '')"
        s = _parse_nonempty_str(val, "language").lower()
        if op == "eq":
            params[pname] = s
            return f"LOWER(COALESCE(b.language, '')) = :{pname}"
        if op == "neq":
            params[pname] = s
            return f"LOWER(COALESCE(b.language, '')) != :{pname}"
        if op == "contains":
            params[pname] = f"%{services.escape_like(s)}%"
            return f"LOWER(COALESCE(b.language, '')) LIKE :{pname} ESCAPE '\\'"
        if op == "not_contains":
            params[pname] = f"%{services.escape_like(s)}%"
            return f"LOWER(COALESCE(b.language, '')) NOT LIKE :{pname} ESCAPE '\\'"
        raise ValidationError(f"invalid op '{op}' for language")

    if field == "title":
        if op == "is_empty":
            return "(b.title IS NULL OR TRIM(b.title) = '')"
        if op == "is_set":
            return "(b.title IS NOT NULL AND TRIM(b.title) != '')"
        s = _parse_nonempty_str(val, "title").lower()
        if op == "eq":
            params[pname] = s
            return f"LOWER(COALESCE(b.title, '')) = :{pname}"
        if op == "contains":
            params[pname] = f"%{services.escape_like(s)}%"
            return f"LOWER(COALESCE(b.title, '')) LIKE :{pname} ESCAPE '\\'"
        if op == "not_contains":
            params[pname] = f"%{services.escape_like(s)}%"
            return f"LOWER(COALESCE(b.title, '')) NOT LIKE :{pname} ESCAPE '\\'"
        raise ValidationError(f"invalid op '{op}' for title")

    if field == "authors":
        if op == "is_set":
            return "(b.authors IS NOT NULL AND TRIM(b.authors) != '')"
        if op == "is_empty":
            return "(b.authors IS NULL OR TRIM(b.authors) = '')"
        if op not in ("contains", "not_contains"):
            raise ValidationError(f"invalid op '{op}' for authors")
        s = _parse_nonempty_str(val, "authors").lower()
        params[pname] = f"%{services.escape_like(s)}%"
        kw = "LIKE" if op == "contains" else "NOT LIKE"
        return f"LOWER(COALESCE(b.authors, '')) {kw} :{pname} ESCAPE '\\'"

    if field == "categories":
        if op == "is_set":
            return "(b.categories IS NOT NULL AND TRIM(b.categories) != '')"
        if op == "is_empty":
            return "(b.categories IS NULL OR TRIM(b.categories) = '')"
        if op not in ("contains", "not_contains"):
            raise ValidationError(f"invalid op '{op}' for categories")
        s = _parse_nonempty_str(val, "categories").lower()
        params[pname] = f"%{services.escape_like(s)}%"
        kw = "LIKE" if op == "contains" else "NOT LIKE"
        return f"LOWER(COALESCE(b.categories, '')) {kw} :{pname} ESCAPE '\\'"

    if field == "series":
        if op == "is_set":
            return "(b.series IS NOT NULL AND TRIM(b.series) != '')"
        if op == "is_empty":
            return "(b.series IS NULL OR TRIM(b.series) = '')"
        if op in ("contains", "not_contains"):
            s = _parse_nonempty_str(val, "series").lower()
            params[pname] = f"%{services.escape_like(s)}%"
            kw = "LIKE" if op == "contains" else "NOT LIKE"
            return f"LOWER(COALESCE(b.series, '')) {kw} :{pname} ESCAPE '\\'"
        raise ValidationError(f"invalid op '{op}' for series")

    if field == "year":
        if op not in ("gte", "lte", "eq"):
            raise ValidationError(f"invalid op '{op}' for year")
        params[pname] = _parse_int(val, "year", min_v=1, max_v=9999)
        return f"(b.year IS NOT NULL AND b.year {_NUM_OPS[op]} :{pname})"

    if field == "pct":
        if op not in ("gte", "lte", "eq"):
            raise ValidationError(f"invalid op '{op}' for pct")
        params[pname] = _parse_int(val, "pct", min_v=0, max_v=100)
        return f"COALESCE(rp.pct, 0) {_NUM_OPS[op]} :{pname}"

    if field == "added_days":
        if op not in ("lte", "gte"):
            raise ValidationError(f"invalid op '{op}' for added_days")
        params[pname] = _parse_int(val, "added_days", min_v=0, max_v=36500)
        added_expr = (
            "COALESCE("
            "ub.added_at, "
            "(SELECT s.created_at FROM shares s WHERE s.book_id=b.id AND s.to_user=:uid "
            "ORDER BY s.created_at DESC LIMIT 1), "
            "(SELECT cs.created_at FROM collection_books cb "
            "JOIN collection_shares cs ON cs.collection_id=cb.collection_id "
            "WHERE cb.book_id=b.id AND cs.to_user=:uid ORDER BY cs.created_at DESC LIMIT 1), "
            "b.created_at)"
        )
        return f"(julianday('now') - julianday({added_expr})) {_NUM_OPS[op]} :{pname}"

    if field == "tags":
        if op == "is_empty":
            return "(m.tags IS NULL OR TRIM(m.tags) = '')"
        if op == "is_set":
            return "(m.tags IS NOT NULL AND TRIM(m.tags) != '')"
        if op in ("eq", "neq"):
            s = _parse_nonempty_str(val, "tags").lower()
            params[pname] = s
            exact_sql = (
                "EXISTS (WITH RECURSIVE _ts(t, r) AS ("
                "SELECT '', LOWER(COALESCE(m.tags, '')) || ',' "
                "UNION ALL "
                "SELECT TRIM(SUBSTR(r, 1, INSTR(r, ',') - 1)), SUBSTR(r, INSTR(r, ',') + 1) "
                "FROM _ts WHERE r != ''"
                f") SELECT 1 FROM _ts WHERE t = :{pname})"
            )
            return exact_sql if op == "eq" else f"NOT {exact_sql}"
        if op in ("contains", "not_contains"):
            s = _parse_nonempty_str(val, "tags").lower()
            params[pname] = f"%{services.escape_like(s)}%"
            kw = "LIKE" if op == "contains" else "NOT LIKE"
            return f"LOWER(COALESCE(m.tags, '')) {kw} :{pname} ESCAPE '\\'"
        raise ValidationError(f"invalid op '{op}' for tags")

    if field == "ownership":
        if op not in ("eq", "neq"):
            raise ValidationError(f"invalid op '{op}' for ownership")
        if not isinstance(val, str) or val.strip().lower() not in ("owned", "shared"):
            raise ValidationError("ownership value must be 'owned' or 'shared'")
        is_owned = val.strip().lower() == "owned"
        want_owned = is_owned if op == "eq" else not is_owned
        return "ub.user_id IS NOT NULL" if want_owned else "ub.user_id IS NULL"

    if field == "in_collection":
        if op == "is_set":
            return (
                "EXISTS (SELECT 1 FROM collection_books cb "
                "JOIN collections c ON c.id=cb.collection_id "
                "WHERE cb.book_id=b.id AND c.user_id=:uid)"
            )
        if op == "is_empty":
            return (
                "NOT EXISTS (SELECT 1 FROM collection_books cb "
                "JOIN collections c ON c.id=cb.collection_id "
                "WHERE cb.book_id=b.id AND c.user_id=:uid)"
            )
        if op in ("eq", "neq"):
            raw_v = str(val).strip() if val is not None else ""
            if not raw_v:
                raise ValidationError("collection id or name required for in_collection")
            if raw_v.isdigit():
                params[pname] = int(raw_v)
                match_sql = (
                    "EXISTS (SELECT 1 FROM collection_books cb "
                    "JOIN collections c ON c.id=cb.collection_id "
                    f"WHERE cb.book_id=b.id AND c.id=:{pname} "
                    "AND (c.user_id=:uid OR EXISTS (SELECT 1 FROM collection_shares cs "
                    "WHERE cs.collection_id=c.id AND cs.to_user=:uid)))"
                )
            else:
                params[pname] = raw_v.lower()
                match_sql = (
                    "EXISTS (SELECT 1 FROM collection_books cb "
                    "JOIN collections c ON c.id=cb.collection_id "
                    f"WHERE cb.book_id=b.id AND LOWER(c.name)=:{pname} "
                    "AND (c.user_id=:uid OR EXISTS (SELECT 1 FROM collection_shares cs "
                    "WHERE cs.collection_id=c.id AND cs.to_user=:uid)))"
                )
            return match_sql if op == "eq" else f"NOT {match_sql}"
        raise ValidationError(f"invalid op '{op}' for in_collection")

    if field == "has_highlights":
        exists_sql = "EXISTS (SELECT 1 FROM annotations a WHERE a.user_id=:uid AND a.book_id=b.id)"
        if op == "is_set":
            return exists_sql
        if op == "is_empty":
            return f"NOT {exists_sql}"
        if op in ("eq", "neq"):
            if isinstance(val, bool):
                want = val
            elif isinstance(val, str) and val.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
                want = val.strip().lower() in ("true", "1", "yes")
            else:
                raise ValidationError("has_highlights value must be boolean")
            if op == "neq":
                want = not want
            return exists_sql if want else f"NOT {exists_sql}"
        raise ValidationError(f"invalid op '{op}' for has_highlights")

    if field == "reread_count":
        if op not in _NUM_OPS:
            raise ValidationError(f"invalid op '{op}' for reread_count")
        params[pname] = _parse_int(val, "reread_count", min_v=0, max_v=1000)
        return f"COALESCE(m.reread_count, 0) {_NUM_OPS[op]} :{pname}"

    if field in ("started_at", "finished_at"):
        col = f"m.{field}"
        if op == "is_set":
            return f"({col} IS NOT NULL AND TRIM({col}) != '')"
        if op == "is_empty":
            return f"({col} IS NULL OR TRIM({col}) = '')"
        if op not in ("gte", "lte", "eq"):
            raise ValidationError(f"invalid op '{op}' for {field}")
        s = _parse_nonempty_str(val, field)
        try:
            iso = services.validate_iso_date(s)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if not iso:
            raise ValidationError(f"valid YYYY-MM-DD date required for {field}")
        params[pname] = iso
        return f"({col} IS NOT NULL AND TRIM({col}) != '' AND {col} {_NUM_OPS[op]} :{pname})"

    raise ValidationError(f"unsupported rule field '{field}'")


def validate_and_compile(rules_dict: Any, sort_by: str = "recent") -> tuple[str, list[str], dict[str, Any], str, dict]:
    if not isinstance(rules_dict, dict):
        raise ValidationError("rules must be an object")
    match = rules_dict.get("match", "all")
    if match not in ("all", "any"):
        raise ValidationError("match must be 'all' or 'any'")
    raw_rules = rules_dict.get("rules", [])
    if not isinstance(raw_rules, list):
        raise ValidationError("rules.rules must be a list")
    if len(raw_rules) > MAX_RULES:
        raise ValidationError(f"too many rules (max {MAX_RULES})")
    if sort_by not in SORT_MAP:
        raise ValidationError(f"invalid sort_by '{sort_by}'")

    params: dict[str, Any] = {}
    clauses = [_compile_rule(r, i, params) for i, r in enumerate(raw_rules)]
    normalized = {"match": match, "rules": raw_rules}
    return match, clauses, params, SORT_MAP[sort_by], normalized


def evaluate_smart_shelf(
    con: sqlite3.Connection,
    user_id: int,
    rules_dict: dict,
    sort_by: str = "recent",
    limit: int | None = None,
) -> list[dict]:
    """Evaluate a smart shelf's rules for `user_id` with strictly parameterized SQL."""
    match, clauses, params, order_by, _ = validate_and_compile(rules_dict, sort_by)
    params["uid"] = user_id

    where_extra = ""
    if clauses:
        joiner = " AND " if match == "all" else " OR "
        where_extra = f" AND ({joiner.join(clauses)})"

    limit_sql = ""
    if limit is not None:
        params["lim"] = max(1, int(limit))
        limit_sql = " LIMIT :lim"

    sql = f"""
        SELECT b.*,
               EXISTS(SELECT 1 FROM user_books ub2
                      WHERE ub2.user_id=:uid AND ub2.book_id=b.id AND ub2.deleted_at IS NULL) AS own,
               EXISTS(SELECT 1 FROM shares s WHERE s.book_id=b.id AND s.to_user=:uid) AS direct_shared,
               {services.shared_by_sql(':uid')} AS shared_by,
               rp.pct AS progress_pct, rp.updated_at AS progress_at,
               m.status AS status, m.rating AS rating, COALESCE(m.tags, '') AS tags
        FROM books b
        LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
        LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
        LEFT JOIN user_books ub ON ub.book_id=b.id AND ub.user_id=:uid AND ub.deleted_at IS NULL
        WHERE b.id IN ({services.visible_book_ids_sql(':uid')})
        {where_extra}
        ORDER BY {order_by}{limit_sql}
    """
    rows = [dict(r) for r in con.execute(sql, params)]
    return services.with_cover_v(rows)


def _validate_shelf_name(raw_name: str) -> str:
    name = (raw_name or "").strip()
    if not name:
        raise ValidationError("name required")
    if len(name) > 80:
        raise ValidationError("name must be at most 80 characters")
    return name


def _shelf_row_to_dict(
    con: sqlite3.Connection,
    user_id: int,
    row: sqlite3.Row,
    *,
    include_count: bool = True,
) -> dict:
    rules = json.loads(row["rules_json"] or "{}")
    if not rules:
        rules = {"match": "all", "rules": []}
    book_count: int | None = None
    if include_count:
        book_count = len(evaluate_smart_shelf(con, user_id, rules, row["sort_by"]))
    return {
        "id": row["id"],
        "name": row["name"],
        "rules": rules,
        "sort_by": row["sort_by"],
        "book_count": book_count,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_smart_shelves(user_id: int, *, include_counts: bool = False) -> list[dict]:
    """List smart shelves owned by `user_id`; skip full rule evaluation unless `include_counts` is True."""
    with db.conn() as con:
        rows = con.execute(
            "SELECT * FROM smart_shelves WHERE user_id=? ORDER BY name COLLATE NOCASE",
            (user_id,),
        ).fetchall()
        return [_shelf_row_to_dict(con, user_id, r, include_count=include_counts) for r in rows]


def preview_smart_shelf(
    user_id: int,
    *,
    match: str = "all",
    rules: list | None = None,
    sort_by: str = "recent",
) -> dict:
    """Preview matching books for an unsaved smart-shelf rule set."""
    rules_dict = {"match": match, "rules": rules if rules is not None else []}
    with db.conn() as con:
        books = evaluate_smart_shelf(con, user_id, rules_dict, sort_by)
    return {"count": len(books), "books": books[:12]}


def create_smart_shelf(
    user_id: int,
    *,
    name: str,
    rules: dict,
    sort_by: str = "recent",
) -> dict:
    """Create a smart shelf for `user_id`."""
    clean = _validate_shelf_name(name)
    _, _, _, _, normalized = validate_and_compile(rules, sort_by)
    rules_json = json.dumps(normalized)
    with db.conn() as con:
        try:
            cur = con.execute(
                "INSERT INTO smart_shelves(user_id, name, rules_json, sort_by) VALUES(?,?,?,?)",
                (user_id, clean, rules_json, sort_by),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"smart shelf '{clean}' already exists") from exc
        row = con.execute("SELECT * FROM smart_shelves WHERE id=?", (cur.lastrowid,)).fetchone()
        return _shelf_row_to_dict(con, user_id, row)


def update_smart_shelf(
    user_id: int,
    shelf_id: int,
    *,
    name: str | None = None,
    rules: dict | None = None,
    sort_by: str | None = None,
) -> dict:
    """Update a smart shelf owned by `user_id`."""
    with db.conn() as con:
        existing = con.execute(
            "SELECT * FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user_id),
        ).fetchone()
        if not existing:
            raise NotFoundError("not found")

        new_name = _validate_shelf_name(name) if name is not None else existing["name"]
        rules_obj = rules if rules is not None else json.loads(existing["rules_json"] or "{}")
        new_sort = sort_by if sort_by is not None else existing["sort_by"]
        _, _, _, _, normalized = validate_and_compile(rules_obj, new_sort)

        try:
            con.execute(
                "UPDATE smart_shelves SET name=?, rules_json=?, sort_by=?, updated_at=datetime('now') WHERE id=? AND user_id=?",
                (new_name, json.dumps(normalized), new_sort, shelf_id, user_id),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"smart shelf '{new_name}' already exists") from exc
        row = con.execute("SELECT * FROM smart_shelves WHERE id=?", (shelf_id,)).fetchone()
        return _shelf_row_to_dict(con, user_id, row)


def delete_smart_shelf(user_id: int, shelf_id: int) -> dict:
    """Delete a smart shelf owned by `user_id`."""
    with db.conn() as con:
        cur = con.execute(
            "DELETE FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user_id),
        )
    if not cur.rowcount:
        raise NotFoundError("not found")
    return {"ok": True}


def get_smart_shelf_books(user_id: int, shelf_id: int) -> dict:
    """Evaluate and return all visible books matching a smart shelf owned by `user_id`."""
    with db.conn() as con:
        row = con.execute(
            "SELECT * FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user_id),
        ).fetchone()
        if not row:
            raise NotFoundError("not found")
        rules = json.loads(row["rules_json"] or "{}")
        if not rules:
            rules = {"match": "all", "rules": []}
        books = evaluate_smart_shelf(con, user_id, rules, row["sort_by"])
    return {
        "id": row["id"],
        "name": row["name"],
        "rules": rules,
        "sort_by": row["sort_by"],
        "books": books,
    }
