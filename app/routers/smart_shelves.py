"""Smart / Magic Shelves (rule-based dynamic shelves) & Author Discovery endpoints."""
import json
import sqlite3
from collections import Counter
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import db, services
from ..auth import UserDep

router = APIRouter(prefix="/api")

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


def _like_esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_int(val: Any, field: str, *, min_v: int | None = None, max_v: int | None = None) -> int:
    if isinstance(val, bool) or val is None:
        raise HTTPException(400, f"invalid integer for {field}")
    if isinstance(val, float):
        if not val.is_integer():
            raise HTTPException(400, f"invalid integer for {field}")
        num = int(val)
    elif isinstance(val, int):
        num = val
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise HTTPException(400, f"invalid integer for {field}")
        try:
            num = int(s)
        except ValueError:
            raise HTTPException(400, f"invalid integer for {field}")
    else:
        raise HTTPException(400, f"invalid integer for {field}")
    if min_v is not None and num < min_v:
        raise HTTPException(400, f"{field} must be >= {min_v}")
    if max_v is not None and num > max_v:
        raise HTTPException(400, f"{field} must be <= {max_v}")
    return num


def _parse_num(val: Any, field: str, *, min_v: float = 0.0, max_v: float = 5.0) -> float:
    if isinstance(val, bool) or val is None:
        raise HTTPException(400, f"invalid number for {field}")
    try:
        num = float(val)
    except (TypeError, ValueError):
        raise HTTPException(400, f"invalid number for {field}")
    if num != num or num < min_v or num > max_v:  # NaN or out of range
        raise HTTPException(400, f"{field} must be between {min_v} and {max_v}")
    return num


def _parse_nonempty_str(val: Any, field: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise HTTPException(400, f"non-empty string required for {field}")
    return val.strip()


def _compile_rule(rule: Any, idx: int, params: dict[str, Any]) -> str:
    if not isinstance(rule, dict):
        raise HTTPException(400, "each rule must be an object")
    field = rule.get("field")
    op = rule.get("op")
    val = rule.get("value")
    if not isinstance(field, str) or not isinstance(op, str):
        raise HTTPException(400, "rule field and op must be strings")

    pname = f"p{idx}"

    if field == "status":
        if op not in ("eq", "neq"):
            raise HTTPException(400, f"invalid op '{op}' for status")
        if not isinstance(val, str) or val not in _STATUS_VALUES:
            raise HTTPException(400, "invalid status value")
        if val == "unset":
            return "m.status IS NULL" if op == "eq" else "m.status IS NOT NULL"
        params[pname] = val
        return f"m.status = :{pname}" if op == "eq" else f"(m.status IS NULL OR m.status != :{pname})"

    if field == "rating":
        if op not in _NUM_OPS:
            raise HTTPException(400, f"invalid op '{op}' for rating")
        params[pname] = _parse_num(val, "rating", min_v=0.0, max_v=5.0)
        return f"COALESCE(m.rating, 0) {_NUM_OPS[op]} :{pname}"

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
                raise HTTPException(400, "ext 'in' value must be a list or comma-separated string")
            if not items:
                raise HTTPException(400, "ext 'in' list cannot be empty")
            if len(items) > 20:
                raise HTTPException(400, "ext 'in' list too long (max 20)")
            placeholders = []
            for j, item in enumerate(items):
                key = f"{pname}_{j}"
                params[key] = item
                placeholders.append(f":{key}")
            return f"LOWER(b.ext) IN ({', '.join(placeholders)})"
        raise HTTPException(400, f"invalid op '{op}' for ext")

    if field == "language":
        s = _parse_nonempty_str(val, "language").lower()
        if op == "eq":
            params[pname] = s
            return f"LOWER(b.language) = :{pname}"
        if op == "contains":
            params[pname] = f"%{_like_esc(s)}%"
            return f"LOWER(b.language) LIKE :{pname} ESCAPE '\\'"
        raise HTTPException(400, f"invalid op '{op}' for language")

    if field == "authors":
        if op != "contains":
            raise HTTPException(400, f"invalid op '{op}' for authors")
        s = _parse_nonempty_str(val, "authors").lower()
        params[pname] = f"%{_like_esc(s)}%"
        return f"LOWER(b.authors) LIKE :{pname} ESCAPE '\\'"

    if field == "categories":
        if op != "contains":
            raise HTTPException(400, f"invalid op '{op}' for categories")
        s = _parse_nonempty_str(val, "categories").lower()
        params[pname] = f"%{_like_esc(s)}%"
        return f"LOWER(b.categories) LIKE :{pname} ESCAPE '\\'"

    if field == "series":
        if op == "is_set":
            return "(b.series IS NOT NULL AND TRIM(b.series) != '')"
        if op == "is_empty":
            return "(b.series IS NULL OR TRIM(b.series) = '')"
        if op == "contains":
            s = _parse_nonempty_str(val, "series").lower()
            params[pname] = f"%{_like_esc(s)}%"
            return f"LOWER(COALESCE(b.series, '')) LIKE :{pname} ESCAPE '\\'"
        raise HTTPException(400, f"invalid op '{op}' for series")

    if field == "year":
        if op not in ("gte", "lte", "eq"):
            raise HTTPException(400, f"invalid op '{op}' for year")
        params[pname] = _parse_int(val, "year", min_v=1, max_v=9999)
        return f"(b.year IS NOT NULL AND b.year {_NUM_OPS[op]} :{pname})"

    if field == "pct":
        if op not in ("gte", "lte", "eq"):
            raise HTTPException(400, f"invalid op '{op}' for pct")
        params[pname] = _parse_int(val, "pct", min_v=0, max_v=100)
        return f"COALESCE(rp.pct, 0) {_NUM_OPS[op]} :{pname}"

    if field == "added_days":
        if op not in ("lte", "gte"):
            raise HTTPException(400, f"invalid op '{op}' for added_days")
        params[pname] = _parse_int(val, "added_days", min_v=0, max_v=36500)
        return f"(julianday('now') - julianday(COALESCE(ub.added_at, b.created_at))) {_NUM_OPS[op]} :{pname}"

    if field == "tags":
        if op != "contains":
            raise HTTPException(400, f"invalid op '{op}' for tags")
        s = _parse_nonempty_str(val, "tags").lower()
        params[pname] = f"%{_like_esc(s)}%"
        return f"LOWER(COALESCE(m.tags, '')) LIKE :{pname} ESCAPE '\\'"

    raise HTTPException(400, f"unsupported rule field '{field}'")


def validate_and_compile(rules_dict: Any, sort_by: str = "recent") -> tuple[str, list[str], dict[str, Any], str, dict]:
    if not isinstance(rules_dict, dict):
        raise HTTPException(400, "rules must be an object")
    match = rules_dict.get("match", "all")
    if match not in ("all", "any"):
        raise HTTPException(400, "match must be 'all' or 'any'")
    raw_rules = rules_dict.get("rules", [])
    if not isinstance(raw_rules, list):
        raise HTTPException(400, "rules.rules must be a list")
    if len(raw_rules) > MAX_RULES:
        raise HTTPException(400, f"too many rules (max {MAX_RULES})")
    if sort_by not in SORT_MAP:
        raise HTTPException(400, f"invalid sort_by '{sort_by}'")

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


class SmartShelfCreateReq(BaseModel):
    name: str
    rules: dict = Field(default_factory=lambda: {"match": "all", "rules": []})
    sort_by: str = "recent"


class SmartShelfPatchReq(BaseModel):
    name: str | None = None
    rules: dict | None = None
    sort_by: str | None = None


class SmartShelfPreviewReq(BaseModel):
    match: str = "all"
    rules: list = Field(default_factory=list)
    sort_by: str = "recent"


def _validate_name(raw_name: str) -> str:
    name = (raw_name or "").strip()
    if not name:
        raise HTTPException(400, "name required")
    if len(name) > 80:
        raise HTTPException(400, "name must be at most 80 characters")
    return name


def _shelf_row_to_dict(con: sqlite3.Connection, user_id: int, row: sqlite3.Row) -> dict:
    rules = json.loads(row["rules_json"] or "{}")
    if not rules:
        rules = {"match": "all", "rules": []}
    books = evaluate_smart_shelf(con, user_id, rules, row["sort_by"])
    return {
        "id": row["id"],
        "name": row["name"],
        "rules": rules,
        "sort_by": row["sort_by"],
        "book_count": len(books),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.get("/smart-shelves")
def list_smart_shelves(user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            "SELECT * FROM smart_shelves WHERE user_id=? ORDER BY name COLLATE NOCASE",
            (user["id"],),
        ).fetchall()
        return [_shelf_row_to_dict(con, user["id"], r) for r in rows]


@router.post("/smart-shelves/preview")
def preview_smart_shelf(req: SmartShelfPreviewReq, user=UserDep):
    rules_dict = {"match": req.match, "rules": req.rules}
    with db.conn() as con:
        books = evaluate_smart_shelf(con, user["id"], rules_dict, req.sort_by)
    return {"count": len(books), "books": books[:12]}


@router.post("/smart-shelves")
def create_smart_shelf(req: SmartShelfCreateReq, user=UserDep):
    name = _validate_name(req.name)
    _, _, _, _, normalized = validate_and_compile(req.rules, req.sort_by)
    rules_json = json.dumps(normalized)
    with db.conn() as con:
        try:
            cur = con.execute(
                "INSERT INTO smart_shelves(user_id, name, rules_json, sort_by) VALUES(?,?,?,?)",
                (user["id"], name, rules_json, req.sort_by),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"smart shelf '{name}' already exists")
        row = con.execute("SELECT * FROM smart_shelves WHERE id=?", (cur.lastrowid,)).fetchone()
        return _shelf_row_to_dict(con, user["id"], row)


@router.patch("/smart-shelves/{shelf_id}")
def update_smart_shelf(shelf_id: int, req: SmartShelfPatchReq, user=UserDep):
    with db.conn() as con:
        existing = con.execute(
            "SELECT * FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user["id"]),
        ).fetchone()
        if not existing:
            raise HTTPException(404, "not found")

        name = _validate_name(req.name) if req.name is not None else existing["name"]
        rules_obj = req.rules if req.rules is not None else json.loads(existing["rules_json"] or "{}")
        sort_by = req.sort_by if req.sort_by is not None else existing["sort_by"]
        _, _, _, _, normalized = validate_and_compile(rules_obj, sort_by)

        try:
            con.execute(
                "UPDATE smart_shelves SET name=?, rules_json=?, sort_by=?, updated_at=datetime('now') WHERE id=? AND user_id=?",
                (name, json.dumps(normalized), sort_by, shelf_id, user["id"]),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"smart shelf '{name}' already exists")
        row = con.execute("SELECT * FROM smart_shelves WHERE id=?", (shelf_id,)).fetchone()
        return _shelf_row_to_dict(con, user["id"], row)


@router.delete("/smart-shelves/{shelf_id}")
def delete_smart_shelf(shelf_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute(
            "DELETE FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user["id"]),
        )
    if not cur.rowcount:
        raise HTTPException(404, "not found")
    return {"ok": True}


@router.get("/smart-shelves/{shelf_id}/books")
def get_smart_shelf_books(shelf_id: int, user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT * FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        rules = json.loads(row["rules_json"] or "{}")
        if not rules:
            rules = {"match": "all", "rules": []}
        books = evaluate_smart_shelf(con, user["id"], rules, row["sort_by"])
    return {
        "id": row["id"],
        "name": row["name"],
        "rules": rules,
        "sort_by": row["sort_by"],
        "books": books,
    }


def _split_authors(raw: str | None) -> list[str]:
    return [a.strip() for a in (raw or "").split(",") if a.strip()]


@router.get("/authors")
def list_authors(user=UserDep):
    with db.conn() as con:
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.id, b.authors, b.series, b.cover_ext, b.cover_mtime, b.sha256, m.status
               FROM books b
               LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
               WHERE b.id IN ({services.visible_book_ids_sql(':uid')})
               ORDER BY b.created_at DESC, b.id DESC""",
            {"uid": user["id"]},
        )]
    services.with_cover_v(rows)

    agg: dict[str, dict[str, Any]] = {}
    for r in rows:
        seen_in_book: set[str] = set()
        for tok in _split_authors(r.get("authors")):
            key = tok.casefold()
            if key in seen_in_book:
                continue
            seen_in_book.add(key)
            entry = agg.get(key)
            if entry is None:
                entry = {
                    "names": Counter(),
                    "first_name": tok,
                    "book_count": 0,
                    "series_set": set(),
                    "read_count": 0,
                    "sample_book_id": r["id"],
                    "cover_v": r.get("cover_v"),
                }
                agg[key] = entry
            entry["names"][tok] += 1
            entry["book_count"] += 1
            series_name = (r.get("series") or "").strip()
            if series_name:
                entry["series_set"].add(series_name.casefold())
            if r.get("status") == "read":
                entry["read_count"] += 1
            if entry["cover_v"] is None and r.get("cover_v") is not None:
                entry["sample_book_id"] = r["id"]
                entry["cover_v"] = r.get("cover_v")

    out = []
    for entry in agg.values():
        canonical = entry["names"].most_common(1)[0][0] if entry["names"] else entry["first_name"]
        out.append({
            "name": canonical,
            "book_count": entry["book_count"],
            "series_count": len(entry["series_set"]),
            "read_count": entry["read_count"],
            "sample_book_id": entry["sample_book_id"],
            "cover_v": entry["cover_v"],
        })
    out.sort(key=lambda a: (-a["book_count"], a["name"].casefold()))
    return out


@router.get("/authors/{author_name:path}")
def get_author_hub(author_name: str, user=UserDep):
    target = (author_name or "").strip().casefold()
    if not target:
        raise HTTPException(404, "author not found")

    with db.conn() as con:
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.*,
                      EXISTS(SELECT 1 FROM user_books ub
                             WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                      {services.shared_by_sql(':uid')} AS shared_by,
                      rp.pct AS progress_pct, rp.updated_at AS progress_at,
                      m.status AS status, m.rating AS rating, COALESCE(m.tags, '') AS tags
               FROM books b
               LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
               LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
               WHERE b.id IN ({services.visible_book_ids_sql(':uid')})""",
            {"uid": user["id"]},
        )]

    matched = []
    name_counts: Counter = Counter()
    for r in rows:
        tokens = _split_authors(r.get("authors"))
        hit = [t for t in tokens if t.casefold() == target]
        if hit:
            for t in hit:
                name_counts[t] += 1
            matched.append(r)

    if not matched:
        raise HTTPException(404, "author not found")

    services.with_cover_v(matched)
    canonical_name = name_counts.most_common(1)[0][0] if name_counts else author_name.strip()

    rated = [b["rating"] for b in matched if b.get("rating") is not None and b["rating"] > 0]
    stats = {
        "total": len(matched),
        "read": sum(1 for b in matched if b.get("status") == "read"),
        "reading": sum(1 for b in matched if b.get("status") == "reading"),
        "avg_rating": round(sum(rated) / len(rated), 1) if rated else None,
    }

    series_map: dict[str, dict[str, Any]] = {}
    standalone: list[dict] = []
    for b in matched:
        s_raw = (b.get("series") or "").strip()
        if s_raw:
            s_key = s_raw.casefold()
            if s_key not in series_map:
                series_map[s_key] = {"name": s_raw, "books": []}
            series_map[s_key]["books"].append(b)
        else:
            standalone.append(b)

    series = []
    for s_key in sorted(series_map.keys()):
        grp = series_map[s_key]
        grp["books"].sort(
            key=lambda b: (b.get("series_index") is None, b.get("series_index") or 0, (b.get("title") or "").casefold())
        )
        series.append(grp)

    standalone.sort(
        key=lambda b: (b.get("year") is None, b.get("year") or 0, (b.get("title") or "").casefold())
    )

    return {
        "name": canonical_name,
        "stats": stats,
        "series": series,
        "standalone": standalone,
    }
