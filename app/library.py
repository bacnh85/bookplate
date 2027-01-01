"""Transport-agnostic Library domain module (Shelf, Trash, Series, Authors,
Work Groups, Tags, Wishlist, and unified book-download preparation).

Zero direct or transitive FastAPI imports; raises app.errors.* exceptions.
"""
import re
import uuid
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from . import ai, collections, db, epub_tools, reading_activity, services, shelf_matcher
from .errors import ForbiddenError, NotFoundError, ValidationError
from .storage import book_path, cover_path


def list_books(
    user_id: int,
    *,
    q: str = "",
    limit: int = 0,
    offset: int = 0,
    group_editions: bool = False,
    status: str = "",
    ext: str = "",
    sort: str = "recent",
) -> tuple[list[dict], int | None]:
    """Return (books, total_count_or_none) visible to `user_id`."""
    eff_status = (status or "").strip().lower()
    if eff_status and eff_status not in ("none", *reading_activity.VALID_STATUSES):
        raise ValidationError(
            "status must be one of 'want', 'reading', 'read', 'dnf', 'none', or ''"
        )
    eff_ext = (ext or "").strip().lower().lstrip(".")
    if eff_ext and not re.fullmatch(r"[a-z0-9]{1,10}", eff_ext):
        raise ValidationError("invalid format filter")
    eff_sort = (sort or "recent").strip().lower()
    if eff_sort not in collections.SORT_MAP:
        valid = ", ".join(repr(k) for k in collections.SORT_MAP)
        raise ValidationError(f"sort must be one of {valid}")
    order_by = collections.SORT_MAP[eff_sort]

    base_sql = f"""FROM books b LEFT JOIN reading_progress rp
                      ON rp.book_id=b.id AND rp.user_id=:uid
                  LEFT JOIN user_book_meta m
                      ON m.book_id=b.id AND m.user_id=:uid
                  WHERE b.id IN ({services.visible_book_ids_sql(':uid')})"""
    params: dict = {"uid": user_id}
    if eff_status == "none":
        base_sql += " AND (m.status IS NULL OR m.status = '')"
    elif eff_status:
        base_sql += " AND m.status = :status"
        params["status"] = eff_status
    if eff_ext:
        base_sql += " AND LOWER(b.ext) = :ext"
        params["ext"] = eff_ext
    if q.strip():
        for i, term in enumerate(services.fts_terms(q)):
            pname = f"q{i}"
            base_sql += (
                f" AND (b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH :{pname})"
                f" OR b.id IN (SELECT book_id FROM user_book_meta_fts"
                f" WHERE user_id=:uid AND user_book_meta_fts MATCH :{pname}))"
            )
            params[pname] = term
    select_cols = f"""SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                         WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                     EXISTS(SELECT 1 FROM shares s WHERE s.book_id=b.id AND s.to_user=:uid) AS direct_shared,
                     {services.shared_by_sql(':uid')} AS shared_by,
                     rp.pct AS progress_pct, rp.updated_at AS progress_at,
                     m.status AS status, m.rating AS rating,
                     COALESCE(m.tags, '') AS tags, m.started_at AS started_at,
                     m.finished_at AS finished_at, COALESCE(m.reread_count, 0) AS reread_count """
    sql = select_cols + base_sql + f" ORDER BY {order_by}"
    total: int | None = None
    with db.conn() as con:
        if group_editions:
            all_rows = [dict(r) for r in con.execute(sql, params)]
            siblings_by_group: dict[str, list[dict]] | None = None
            gids = {
                (r.get("work_group_id") or "").strip()
                for r in all_rows
                if (r.get("work_group_id") or "").strip()
            }
            if gids and (q.strip() or eff_ext or eff_status):
                ph = ",".join("?" for _ in gids)
                sib_rows = con.execute(
                    f"""SELECT b.id, b.ext, b.size, b.work_group_id
                        FROM books b
                        WHERE b.work_group_id IN ({ph})
                          AND b.id IN ({services.visible_book_ids_sql('?')})""",
                    (*sorted(gids), user_id, user_id, user_id),
                ).fetchall()
                siblings_by_group = {}
                for sr in sib_rows:
                    siblings_by_group.setdefault(sr["work_group_id"], []).append(dict(sr))
            rows = services.collapse_work_groups(all_rows, siblings_by_group)
            if limit > 0:
                total = len(rows)
                off = max(0, offset)
                lim = min(limit, 500)
                rows = rows[off : off + lim]
        else:
            if limit > 0:
                total = con.execute("SELECT COUNT(*) c " + base_sql, params).fetchone()["c"]
                sql += " LIMIT :lim OFFSET :off"
                params["lim"] = min(limit, 500)
                params["off"] = max(0, offset)
            rows = [dict(r) for r in con.execute(sql, params)]
    for r in rows:
        r["rating"] = services.normalize_rating(r.get("rating"))
    return services.with_cover_v(rows), total


def mark_shelf_rows(user_id: int, results: list[dict]) -> list[dict]:
    """Annotate Book Store results already on the user's shelf with in_library=True and book_id."""
    if not results:
        return results
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.id, b.title, b.norm_title, b.authors, b.isbn,
                       b.zlib_id, b.md5
                FROM books b
                WHERE b.id IN ({services.visible_book_ids_sql('?')})
                ORDER BY b.id ASC""",
            (user_id, user_id, user_id),
        ).fetchall()
    if not rows:
        return results
    by_zid: dict[str, int] = {}
    by_md5: dict[str, int] = {}
    shelf_dicts: list[dict] = []
    for row in rows:
        d = dict(row)
        shelf_dicts.append(d)
        if d.get("zlib_id"):
            by_zid.setdefault(str(d["zlib_id"]), d["id"])
        if d.get("md5"):
            by_md5.setdefault(str(d["md5"]).lower(), d["id"])
    index = shelf_matcher.build_shelf_index(shelf_dicts)
    for r in results:
        rid = str(r.get("id") or "").strip()
        bid = by_zid.get(rid) or by_md5.get(rid.lower())
        if bid is None:
            raw_isbn = r.get("isbn")
            isbns = [raw_isbn] if isinstance(raw_isbn, str) else (raw_isbn or ())
            if isinstance(raw_isbn, str) and "," in raw_isbn:
                isbns = [p.strip() for p in raw_isbn.split(",") if p.strip()]
            matched = shelf_matcher.match_book(
                index,
                isbns=isbns,
                title=str(r.get("name") or r.get("title") or ""),
                authors=str(r.get("authors") or ""),
            )
            if matched is not None:
                bid = matched["id"]
        if bid is not None:
            r["in_library"] = True
            r["book_id"] = bid
    return results


_VALID_BULK_ACTIONS = frozenset(
    {"status", "delete", "collection_add", "collection_remove", "tag_add", "tag_remove", "group"}
)


def bulk_books(
    user: dict,
    book_ids: list[int],
    action: str,
    *,
    status: str | None = None,
    collection_id: int | None = None,
    tag: str | None = None,
) -> tuple[int, list[reading_activity.ScrobblePayload]]:
    """Run a synchronous bulk book operation. Returns ``(affected_count, scrobbles)``."""
    if not book_ids or len(book_ids) > 200:
        raise ValidationError("book_ids must contain 1..200 items")
    if action not in _VALID_BULK_ACTIONS:
        raise ValidationError(f"unsupported bulk action {action!r}")
    if status is not None and status not in reading_activity.VALID_STATUSES:
        raise ValidationError("invalid status")
    if tag is not None and len(tag) > 200:
        raise ValidationError("tag exceeds 200 characters")

    ids = list(dict.fromkeys(int(b) for b in book_ids))
    if action == "group":
        if len(ids) < 2:
            raise ValidationError("select at least two books to link as editions")
        linked = 0
        for other_id in ids[1:]:
            try:
                group_books(user, ids[0], other_id)
                linked += 1
            except (NotFoundError, ForbiddenError):
                continue
        return (linked + 1 if linked else 0), []

    target_tags: list[str] = []
    if action in ("tag_add", "tag_remove"):
        norm_in = services.normalize_tags(tag or "")
        if not norm_in:
            raise ValidationError("tag is required")
        target_tags = [t.strip() for t in norm_in.split(",") if t.strip()]

    unlink_targets: list[Path] = []
    scrobbles: list[reading_activity.ScrobblePayload] = []
    affected = 0
    with db.conn() as con:
        col = None
        if action in ("collection_add", "collection_remove"):
            if collection_id is None:
                raise ValidationError("collection_id is required")
            col = collections.editable_collection(con, collection_id, user["id"])
        for bid in ids:
            if action == "status":
                try:
                    res = reading_activity.update_book_meta(
                        user["id"], bid, status=status, con=con
                    )
                except reading_activity.BookNotVisibleError:
                    continue
                affected += 1
                if res.scrobble is not None:
                    scrobbles.append(res.scrobble)
            elif action in ("tag_add", "tag_remove"):
                if not services.book_visible(con, user["id"], bid):
                    continue
                row = con.execute(
                    "SELECT tags FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (user["id"], bid),
                ).fetchone()
                cur_norm = services.normalize_tags(row["tags"] if row else "")
                cur_list = [t.strip() for t in cur_norm.split(",") if t.strip()] if cur_norm else []
                if action == "tag_add":
                    seen = {t.lower() for t in cur_list}
                    for t in target_tags:
                        if t.lower() not in seen:
                            cur_list.append(t)
                            seen.add(t.lower())
                else:
                    drop = {t.lower() for t in target_tags}
                    cur_list = [t for t in cur_list if t.lower() not in drop]
                try:
                    res = reading_activity.update_book_meta(
                        user["id"], bid, tags=", ".join(cur_list), con=con
                    )
                except reading_activity.BookNotVisibleError:
                    continue
                affected += 1
                if res.scrobble is not None:
                    scrobbles.append(res.scrobble)
            elif action == "collection_add":
                if not services.book_visible(con, user["id"], bid):
                    continue
                if col["user_id"] != user["id"] and not services.book_visible(con, col["user_id"], bid):
                    raise ForbiddenError("only books accessible to the collection owner can be added")
                con.execute(
                    "INSERT OR IGNORE INTO collection_books(collection_id, book_id) VALUES(?,?)",
                    (collection_id, bid),
                )
                affected += 1
            elif action == "collection_remove":
                cur = con.execute(
                    "DELETE FROM collection_books WHERE collection_id=? AND book_id=?",
                    (collection_id, bid),
                )
                if cur.rowcount:
                    affected += 1
            elif action == "delete":
                try:
                    unlink_targets.extend(
                        services.soft_or_hard_remove_book(con, bid, user["id"], trash=True)
                    )
                except NotFoundError:
                    continue
                affected += 1
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return affected, scrobbles


def get_book(user_id: int, book_id: int) -> dict:
    """Return full metadata for a single visible book."""
    with db.conn() as con:
        if not services.book_visible(con, user_id, book_id):
            raise NotFoundError("not found")
        row = con.execute(
            """SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                          WHERE ub.user_id=? AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                      EXISTS(SELECT 1 FROM shares s WHERE s.book_id=b.id AND s.to_user=?) AS direct_shared,
                      rp.cfi AS progress_cfi, rp.pct AS progress_pct,
                      rp.updated_at AS progress_at, m.status AS status, m.rating AS rating,
                      m.started_at AS started_at, m.finished_at AS finished_at,
                      COALESCE(m.review, '') AS review, COALESCE(m.tags, '') AS tags,
                      COALESCE(m.reread_count, 0) AS reread_count
               FROM books b LEFT JOIN reading_progress rp
                   ON rp.book_id=b.id AND rp.user_id=?
               LEFT JOIN user_book_meta m
                   ON m.book_id=b.id AND m.user_id=?
               WHERE b.id=?""",
            (user_id, user_id, user_id, user_id, book_id),
        ).fetchone()
        if not row:
            raise NotFoundError("not found")
        out = services.with_cover_v([dict(row)])[0]
        out["rating"] = services.normalize_rating(out.get("rating"))
        gid = (out.get("work_group_id") or "").strip()
        if gid:
            sibs = con.execute(
                f"""SELECT b.id, b.ext, b.size
                   FROM books b
                   WHERE b.work_group_id=? AND b.id!=?
                     AND b.id IN ({services.visible_book_ids_sql('?')})
                   ORDER BY b.id ASC""",
                (gid, book_id, user_id, user_id, user_id),
            ).fetchall()
            out["alt_formats"] = [dict(s) for s in sibs]
        else:
            out["alt_formats"] = []
        out["ai_enabled"] = ai.ai_enabled()
        return out


def remove_book(
    user_id: int,
    book_id: int,
    *,
    trash: bool = False,
    purge_trashed: bool = False,
) -> dict:
    """Remove a book from the user's shelf; unlinks unreferenced files after commit.

    When `trash=False` and `purge_trashed=True`, falls back to `purge_from_trash`
    if the book is no longer on the active shelf.
    """
    try:
        with db.conn() as con:
            unlink_targets = services.soft_or_hard_remove_book(con, book_id, user_id, trash=trash)
    except NotFoundError:
        if not trash and purge_trashed:
            return purge_from_trash(user_id, book_id)
        raise
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


def list_trash(user_id: int) -> list[dict]:
    """List books currently in `user_id`'s Trash."""
    with db.conn() as con:
        rows = [
            dict(r)
            for r in con.execute(
                """SELECT b.*, ub.deleted_at, 1 AS own
                   FROM user_books ub JOIN books b ON b.id=ub.book_id
                   WHERE ub.user_id=? AND ub.deleted_at IS NOT NULL
                   ORDER BY ub.deleted_at DESC, b.id DESC""",
                (user_id,),
            )
        ]
    return services.with_cover_v(rows)


def restore_from_trash(user_id: int, book_id: int) -> dict:
    """Restore a soft-deleted book from `user_id`'s Trash back to their shelf."""
    with db.conn() as con:
        cur = con.execute(
            "UPDATE user_books SET deleted_at=NULL WHERE user_id=? AND book_id=? AND deleted_at IS NOT NULL",
            (user_id, book_id),
        )
    if not cur.rowcount:
        raise NotFoundError("not found in trash")
    return {"ok": True}


def restore_all_from_trash(user_id: int) -> dict:
    """Restore all soft-deleted books currently in `user_id`'s Trash back to their shelf."""
    with db.conn() as con:
        cur = con.execute(
            "UPDATE user_books SET deleted_at=NULL WHERE user_id=? AND deleted_at IS NOT NULL",
            (user_id,),
        )
    return {"ok": True, "restored": cur.rowcount}


def purge_from_trash(user_id: int, book_id: int) -> dict:
    """Permanently purge a single trashed book for `user_id`."""
    unlink_targets: list[Path] = []
    with db.conn() as con:
        row = con.execute(
            """SELECT b.* FROM user_books ub JOIN books b ON b.id=ub.book_id
               WHERE ub.user_id=? AND ub.book_id=? AND ub.deleted_at IS NOT NULL""",
            (user_id, book_id),
        ).fetchone()
        if not row:
            raise NotFoundError("not found in trash")
        con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user_id, book_id))
        con.execute("DELETE FROM shares WHERE from_user=? AND book_id=?", (user_id, book_id))
        services.prune_book_collection_memberships(con, book_id, user_id)
        unlink_targets = services.cleanup_unreferenced_books(con, [book_id])
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


def empty_trash(user_id: int) -> dict:
    """Permanently purge all books currently in `user_id`'s Trash."""
    unlink_targets: list[Path] = []
    purged = 0
    with db.conn() as con:
        trashed = con.execute(
            """SELECT b.* FROM user_books ub JOIN books b ON b.id=ub.book_id
               WHERE ub.user_id=? AND ub.deleted_at IS NOT NULL""",
            (user_id,),
        ).fetchall()
        trashed_ids: list[int] = []
        for row in trashed:
            bid = row["id"]
            trashed_ids.append(bid)
            con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user_id, bid))
            con.execute("DELETE FROM shares WHERE from_user=? AND book_id=?", (user_id, bid))
            services.prune_book_collection_memberships(con, bid, user_id)
            purged += 1
        unlink_targets = services.cleanup_unreferenced_books(con, trashed_ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True, "purged": purged}


def group_books(user: dict, book_id: int, other_book_id: int) -> dict:
    """Group two editable books as format editions of the same work."""
    if book_id == other_book_id:
        raise ValidationError("cannot group a book with itself")
    with db.conn() as con:
        b1 = services.editable_book(con, book_id, user)
        b2 = services.editable_book(con, other_book_id, user)
        g1 = (b1["work_group_id"] or "").strip()
        g2 = (b2["work_group_id"] or "").strip()
        if g1 and g2:
            gid = g1
            if g1 != g2:
                is_admin = 1 if user["role"] == "admin" else 0
                con.execute(
                    """UPDATE books SET work_group_id=?
                       WHERE work_group_id=?
                         AND (?=1 OR EXISTS(
                           SELECT 1 FROM user_books ub
                           WHERE ub.book_id=books.id AND ub.user_id=? AND ub.deleted_at IS NULL
                         ))""",
                    (gid, g2, is_admin, user["id"]),
                )
        elif g1:
            gid = g1
            con.execute("UPDATE books SET work_group_id=? WHERE id=?", (gid, other_book_id))
        elif g2:
            gid = g2
            con.execute("UPDATE books SET work_group_id=? WHERE id=?", (gid, book_id))
        else:
            gid = uuid.uuid4().hex[:16]
            con.execute("UPDATE books SET work_group_id=? WHERE id IN (?,?)", (gid, book_id, other_book_id))

        all_gid_rows = con.execute(
            "SELECT id FROM books WHERE work_group_id=? ORDER BY id ASC", (gid,)
        ).fetchall()
        all_gid_ids = [r["id"] for r in all_gid_rows]
        if len(all_gid_ids) >= 2:
            ph = ",".join("?" for _ in all_gid_ids)
            affected_users = {user["id"]}
            for r in con.execute(
                f"SELECT DISTINCT user_id FROM user_book_meta WHERE book_id IN ({ph}) "
                f"UNION SELECT DISTINCT user_id FROM reading_log WHERE book_id IN ({ph})",
                (*all_gid_ids, *all_gid_ids),
            ):
                affected_users.add(r["user_id"])
            for uid in affected_users:
                vis_rows = con.execute(
                    f"""SELECT b.id FROM books b
                        WHERE b.work_group_id=?
                          AND b.id IN ({services.visible_book_ids_sql('?')})
                        ORDER BY b.id ASC""",
                    (gid, uid, uid, uid),
                ).fetchall()
                vis_ids = [vr["id"] for vr in vis_rows]
                if len(vis_ids) >= 2:
                    reading_activity.merge_work_group_journals(con, uid, vis_ids)

        fmts = con.execute(
            f"""SELECT b.id, b.title, b.ext, b.size
               FROM books b
               WHERE b.work_group_id=?
                 AND b.id IN ({services.visible_book_ids_sql('?')})
               ORDER BY b.id ASC""",
            (gid, user["id"], user["id"], user["id"]),
        ).fetchall()
    return {"work_group_id": gid, "formats": [dict(r) for r in fmts]}


def ungroup_book(user: dict, book_id: int) -> dict:
    """Detach an editable book from its multi-format work group."""
    with db.conn() as con:
        b = services.editable_book(con, book_id, user)
        gid = (b["work_group_id"] or "").strip()
        con.execute("UPDATE books SET work_group_id=NULL WHERE id=?", (book_id,))
        if gid:
            rem = con.execute("SELECT id FROM books WHERE work_group_id=?", (gid,)).fetchall()
            if len(rem) == 1:
                rem_id = rem[0]["id"]
                is_owner = user["role"] == "admin" or bool(
                    con.execute(
                        "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                        (user["id"], rem_id),
                    ).fetchone()
                )
                if is_owner:
                    con.execute("UPDATE books SET work_group_id=NULL WHERE id=?", (rem_id,))
    return {"ok": True}


def list_series(user_id: int) -> list[dict]:
    """Visible books grouped by series, ordered by series name then index."""
    with db.conn() as con:
        rows = [
            dict(r)
            for r in con.execute(
                f"""SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                       WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                   {services.shared_by_sql(':uid')} AS shared_by,
                   rp.pct AS progress_pct, m.status AS status, m.rating AS rating
                   FROM books b LEFT JOIN reading_progress rp
                       ON rp.book_id=b.id AND rp.user_id=:uid
                   LEFT JOIN user_book_meta m
                       ON m.book_id=b.id AND m.user_id=:uid
                   WHERE b.series IS NOT NULL AND b.series != '' AND b.id IN ({services.visible_book_ids_sql(':uid')})
                   ORDER BY b.series COLLATE NOCASE, b.series_index IS NULL, b.series_index, b.title""",
                {"uid": user_id},
            )
        ]
    rows = services.collapse_work_groups(rows)
    for r in rows:
        r["rating"] = services.normalize_rating(r.get("rating"))
    rows = services.with_cover_v(rows)
    groups: dict[str, tuple[str, list]] = {}
    for r in rows:
        key = r["series"].casefold()
        if key not in groups:
            groups[key] = (r["series"], [])
        groups[key][1].append(r)
    return [{"series": name, "count": len(bs), "books": bs} for name, bs in groups.values()]


_INITIAL_RE = re.compile(r"^(?:[A-Za-z]\.?|[A-Za-z]\.(?:[A-Za-z]\.)+)$")


def _looks_like_given_name_part(s: str) -> bool:
    tokens = s.split()
    if not tokens:
        return False
    if len(tokens) == 1:
        return True
    if all(_INITIAL_RE.match(t) for t in tokens):
        return True
    return bool(all(_INITIAL_RE.match(t) for t in tokens[1:]))


def split_authors(raw: str | None) -> list[str]:
    """Split an author string while preserving 'Last, First' single-author forms."""
    text = (raw or "").strip()
    if not text:
        return []
    segments = [seg.strip() for seg in re.split(r";|\s+&\s+", text) if seg.strip()]
    out: list[str] = []
    for seg in segments:
        parts = [p.strip() for p in seg.split(",") if p.strip()]
        if len(parts) <= 1:
            if parts:
                out.append(parts[0])
            continue
        if len(parts) == 2:
            left, right = parts
            left_words = left.split()
            right_words = right.split()
            has_initial_in_right = any(re.match(r"^[A-Za-z]\.$", t) or re.match(r"^(?:[A-Za-z]\.){2,}$", t) for t in right_words)
            if (len(left_words) == 1 and _looks_like_given_name_part(right)) or (
                has_initial_in_right and _looks_like_given_name_part(right)
            ):
                out.append(f"{left}, {right}")
                continue
        out.extend(parts)
    return out


def _split_authors(raw: str | None) -> list[str]:
    return split_authors(raw)


def list_authors(user_id: int) -> list[dict]:
    """List authors across `user_id`'s visible library with counts."""
    with db.conn() as con:
        rows = [
            dict(r)
            for r in con.execute(
                f"""SELECT b.id, b.authors, b.series, b.cover_ext, b.cover_mtime, b.sha256,
                          b.work_group_id, b.ext, b.size, m.status
                   FROM books b
                   LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
                   WHERE b.id IN ({services.visible_book_ids_sql(':uid')})
                   ORDER BY b.created_at DESC, b.id DESC""",
                {"uid": user_id},
            )
        ]
    rows = services.collapse_work_groups(rows)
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


def get_author_hub(user_id: int, author_name: str) -> dict:
    """Return an author's library hub (books grouped by series + standalone + stats)."""
    target = (author_name or "").strip().casefold()
    if not target:
        raise NotFoundError("author not found")

    with db.conn() as con:
        rows = [
            dict(r)
            for r in con.execute(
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
                {"uid": user_id},
            )
        ]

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
        raise NotFoundError("author not found")

    matched = services.collapse_work_groups(matched)
    for b in matched:
        b["rating"] = services.normalize_rating(b.get("rating"))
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


def list_tags(user_id: int) -> list[dict]:
    """List personal tags with counts across `user_id`'s visible books (deduped by Work Group)."""
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT m.tags, b.id AS book_id, b.work_group_id
               FROM user_book_meta m
               JOIN books b ON b.id=m.book_id
               WHERE m.user_id=? AND m.tags != ''
                 AND m.book_id IN ({services.visible_book_ids_sql('?')})""",
            (user_id, user_id, user_id, user_id),
        ).fetchall()
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    seen_group_tags: set[tuple[str, str]] = set()
    for r in rows:
        normed = services.normalize_tags(r["tags"])
        if not normed:
            continue
        gid = (r["work_group_id"] or "").strip()
        gkey = f"wg:{gid}" if gid else f"b:{r['book_id']}"
        for tag in normed.split(", "):
            key = tag.lower()
            if (gkey, key) in seen_group_tags:
                continue
            seen_group_tags.add((gkey, key))
            labels.setdefault(key, tag)
            counts[key] += 1
    return [
        {"tag": labels[k], "count": c}
        for k, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def search_library_for_ai(
    user_id: int,
    query: str = "",
    *,
    status: str | None = None,
    limit: int = 10,
) -> list[dict]:
    """Search across all visible Shelf books for AI Assistant grounding."""
    clean_q = (query or "").strip()
    clean_status = status if status in reading_activity.VALID_STATUSES else None
    lim = max(1, min(25, int(limit or 10)))

    where = [f"b.id IN ({services.visible_book_ids_sql(':uid')})"]
    params: dict[str, Any] = {"uid": user_id, "lim": lim}
    if clean_status:
        where.append("m.status = :status")
        params["status"] = clean_status
    if clean_q:
        terms = services.fts_query(clean_q)
        escaped_q = services.escape_like(clean_q.lower())
        like_pat = f"%{escaped_q}%"
        params["tag_like"] = like_pat
        if terms:
            where.append(
                "(b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH :q) "
                "OR LOWER(COALESCE(m.tags, '')) LIKE :tag_like ESCAPE '\\')"
            )
            params["q"] = terms
        else:
            where.append(
                "(LOWER(b.title) LIKE :tag_like ESCAPE '\\' OR LOWER(b.authors) LIKE :tag_like ESCAPE '\\' "
                "OR LOWER(COALESCE(b.series, '')) LIKE :tag_like ESCAPE '\\' "
                "OR LOWER(COALESCE(m.tags, '')) LIKE :tag_like ESCAPE '\\')"
            )

    sql = f"""SELECT b.id, b.title, b.authors, b.series, b.series_index,
                     b.categories, b.year, b.ext,
                     m.status AS status, rp.pct AS progress_pct,
                     m.rating AS rating, COALESCE(m.tags, '') AS tags
              FROM books b
              LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
              LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
              WHERE {' AND '.join(where)}
              ORDER BY b.created_at DESC, b.id DESC
              LIMIT :lim"""
    with db.conn() as con:
        rows = con.execute(sql, params).fetchall()
    out: list[dict] = []
    for r in rows:
        item: dict[str, Any] = {
            "id": r["id"],
            "title": r["title"],
            "authors": r["authors"] or "",
            "ext": r["ext"] or "",
        }
        if r["series"]:
            item["series"] = r["series"]
        if r["series_index"] is not None:
            idx = r["series_index"]
            item["series_index"] = int(idx) if float(idx).is_integer() else idx
        if r["categories"]:
            item["categories"] = r["categories"]
        if r["year"]:
            item["year"] = r["year"]
        if r["status"]:
            item["status"] = r["status"]
        if r["progress_pct"] is not None:
            item["progress_pct"] = r["progress_pct"]
        rating = services.normalize_rating(r["rating"])
        if rating is not None:
            item["rating"] = rating
        if r["tags"]:
            item["tags"] = r["tags"]
        out.append(item)
    return out


def list_wishlist(user_id: int) -> list[dict]:
    """List items on `user_id`'s reading wishlist."""
    with db.conn() as con:
        rows = con.execute(
            "SELECT * FROM wishlist WHERE user_id=? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _check_max_len(val: str, field: str, limit: int) -> str:
    if len(val) > limit:
        raise ValidationError(f"{field} must be at most {limit} characters")
    return val


def create_wishlist_item(
    user_id: int,
    *,
    title: str,
    authors: str = "",
    isbn: str = "",
    series: str = "",
    series_index: float | None = None,
    cover_url: str = "",
    notes: str = "",
    source: str = "manual",
) -> dict:
    """Validate and insert a wishlist entry for `user_id`."""
    clean_title = _check_max_len((title or "").strip(), "title", 500)
    if not clean_title:
        raise ValidationError("title is required")
    clean_authors = _check_max_len((authors or "").strip(), "authors", 500)
    clean_isbn = _check_max_len((isbn or "").strip(), "isbn", 64)
    clean_series = _check_max_len((series or "").strip(), "series", 300)
    clean_notes = _check_max_len((notes or "").strip(), "notes", 4000)
    clean_source = _check_max_len((source or "manual").strip() or "manual", "source", 40)

    clean_index = services.validate_series_index(series_index) if series_index is not None else None

    clean_cover = _check_max_len((cover_url or "").strip(), "cover_url", 2000)
    if clean_cover:
        u = urlparse(clean_cover)
        if u.scheme not in ("http", "https") or not u.netloc:
            raise ValidationError("cover_url must be an http or https URL")

    with db.conn() as con:
        cur = con.execute(
            """INSERT INTO wishlist(user_id, title, authors, isbn, series, series_index, cover_url, notes, source)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                user_id,
                clean_title,
                clean_authors,
                clean_isbn,
                clean_series,
                clean_index,
                clean_cover,
                clean_notes,
                clean_source,
            ),
        )
        row = con.execute("SELECT * FROM wishlist WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def update_wishlist_item(user_id: int, item_id: int, **fields: Any) -> dict:
    """Validate and update allowed fields on `user_id`'s wishlist item."""
    allowed = {"title", "authors", "isbn", "series", "series_index", "cover_url", "notes"}
    updates: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "title":
            clean = _check_max_len((str(v) if v is not None else "").strip(), "title", 500)
            if not clean:
                raise ValidationError("title is required")
            updates[k] = clean
        elif k in ("authors", "isbn", "series", "notes"):
            limits = {"authors": 500, "isbn": 64, "series": 300, "notes": 4000}
            updates[k] = _check_max_len((str(v) if v is not None else "").strip(), k, limits[k])
        elif k == "series_index":
            updates[k] = services.validate_series_index(v) if v is not None else None
        elif k == "cover_url":
            clean_cover = _check_max_len((str(v) if v is not None else "").strip(), "cover_url", 2000)
            if clean_cover:
                u = urlparse(clean_cover)
                if u.scheme not in ("http", "https") or not u.netloc:
                    raise ValidationError("cover_url must be an http or https URL")
            updates[k] = clean_cover

    with db.conn() as con:
        existing = con.execute(
            "SELECT * FROM wishlist WHERE id=? AND user_id=?",
            (item_id, user_id),
        ).fetchone()
        if not existing:
            raise NotFoundError("not found")
        if updates:
            set_sql = ", ".join(f"{col}=?" for col in updates)
            con.execute(
                f"UPDATE wishlist SET {set_sql} WHERE id=? AND user_id=?",
                (*updates.values(), item_id, user_id),
            )
        row = con.execute("SELECT * FROM wishlist WHERE id=?", (item_id,)).fetchone()
    return dict(row)


def fulfill_wishlist_for_book(
    con,
    user_id: int,
    *,
    isbn: str = "",
    title: str = "",
    authors: str = "",
) -> int:
    """Remove wishlist entries for `user_id` that match an acquired book."""
    rows = con.execute(
        "SELECT id, title, authors, isbn FROM wishlist WHERE user_id=?",
        (user_id,),
    ).fetchall()
    if not rows:
        return 0
    raw_isbns = [p.strip() for p in (isbn or "").split(",") if p.strip()]
    idx = shelf_matcher.build_shelf_index(
        [
            {
                "id": 1,
                "title": title or "",
                "norm_title": shelf_matcher.norm_title(title or ""),
                "authors": authors or "",
                "isbn": raw_isbns[0] if raw_isbns else "",
            }
        ]
    )
    matched_ids: list[int] = []
    for r in rows:
        if shelf_matcher.match_book(
            idx,
            isbns=r["isbn"] or "",
            title=r["title"] or "",
            authors=r["authors"] or "",
        ) is not None:
            matched_ids.append(int(r["id"]))
    if not matched_ids:
        return 0
    ph = ", ".join("?" for _ in matched_ids)
    cur = con.execute(
        f"DELETE FROM wishlist WHERE user_id=? AND id IN ({ph})",
        (user_id, *matched_ids),
    )
    return cur.rowcount


def delete_wishlist_item(user_id: int, item_id: int) -> dict:
    """Delete an item from `user_id`'s reading wishlist."""
    with db.conn() as con:
        cur = con.execute("DELETE FROM wishlist WHERE id=? AND user_id=?", (item_id, user_id))
        if cur.rowcount == 0:
            raise NotFoundError("not found")
    return {"ok": True}


def sanitize_download_filename(
    title: str | None,
    ext: str | None,
    *,
    default_ext: str | None = None,
    strict_ext: bool = False,
) -> str:
    """Build a safe download filename from a book title and extension."""
    raw_title = re.sub(r"[^A-Za-z0-9 _-]+", "_", (title or "book")).strip(" _")
    stem = (raw_title or "book")[:120]
    if strict_ext:
        raw_ext = (ext or default_ext or "").lower()
        clean_ext = re.sub(r"[^A-Za-z0-9]+", "", raw_ext) or (default_ext or "")
    else:
        clean_ext = (ext or default_ext or "").lstrip(".")
    return f"{stem}.{clean_ext}" if clean_ext else stem


def format_byte_limit(max_bytes: int) -> str:
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"{max_bytes // (1024 * 1024)} MB"
    return f"{max_bytes} bytes"


@dataclass(frozen=True)
class PreparedDownload:
    book_id: int
    ext: str
    filename: str
    path: Path
    embedded_bytes: bytes | None
    book: dict


def prepare_book_download(
    user_id: int,
    book_id: int,
    *,
    embed_meta: bool = False,
    max_bytes: int | None = None,
    use_title_filename: bool = True,
) -> PreparedDownload:
    """Authorize and prepare a visible book for download (HTTP or MCP)."""
    with db.conn() as con:
        if not services.book_visible(con, user_id, book_id):
            raise NotFoundError("not found")
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not row:
            raise NotFoundError("not found")
        b = dict(row)

    path = book_path(b["sha256"], b["ext"], mkdir=False)
    if not path.exists():
        raise NotFoundError("not found")

    if max_bytes is not None and path.stat().st_size > max_bytes:
        raise ValidationError(f"book exceeds maximum transfer size ({format_byte_limit(max_bytes)})")

    embedded_bytes: bytes | None = None
    if embed_meta and b["ext"] == "epub":
        cover_file = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None
        try:
            embedded_bytes = epub_tools.embed_metadata_in_epub(path, b, cover_file)
        except (zipfile.BadZipFile, ET.ParseError, zlib.error, EOFError, ValueError, KeyError):
            embedded_bytes = None

    if max_bytes is not None and embedded_bytes is not None and len(embedded_bytes) > max_bytes:
        raise ValidationError(f"book exceeds maximum transfer size ({format_byte_limit(max_bytes)})")

    filename = sanitize_download_filename(b["title"], b["ext"]) if use_title_filename else path.name
    return PreparedDownload(
        book_id=b["id"],
        ext=b["ext"],
        filename=filename,
        path=path,
        embedded_bytes=embedded_bytes,
        book=b,
    )
