"""Transport-agnostic sharing domain module: direct book shares, collection shares,
and public share links.

Zero FastAPI / app.auth imports — raises app.errors.* exceptions mapped at the HTTP edge.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import collections, db, services
from .errors import ForbiddenError, GoneError, NotFoundError, ValidationError
from .storage import book_path


# ---------- Shared Authz Helpers ----------

def _book_share_owner_or_admin(con, user: dict, book_id: int, action: str) -> bool:
    if not con.execute("SELECT 1 FROM books WHERE id=?", (book_id,)).fetchone():
        raise NotFoundError("not found")
    if user["role"] == "admin":
        return True
    if not services.book_visible(con, user["id"], book_id):
        raise NotFoundError("not found")
    is_owner = con.execute(
        "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
        (user["id"], book_id),
    ).fetchone()
    if not is_owner:
        raise ForbiddenError(f"only an owner or admin can {action}")
    return False


# ---------- Direct Book Shares ----------

def share_book(user_id: int, book_id: int, username: str) -> dict:
    with db.conn() as con:
        if not con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (user_id, book_id),
        ).fetchone():
            raise NotFoundError("not found")
        to = con.execute(
            "SELECT id, status FROM users WHERE username=?",
            (username.strip().lower(),),
        ).fetchone()
        if not to or to["status"] != "active":
            raise NotFoundError(f"no user {username}")
        if to["id"] == user_id:
            raise ValidationError("cannot share book with yourself")
        con.execute(
            "INSERT OR IGNORE INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
            (book_id, user_id, to["id"]),
        )
    return {"ok": True}


def list_book_shares(user: dict, book_id: int) -> list[dict]:
    with db.conn() as con:
        is_admin = _book_share_owner_or_admin(con, user, book_id, "view shares")
        if not is_admin:
            rows = con.execute(
                """SELECT s.to_user AS user_id, u.username, s.created_at
                   FROM shares s JOIN users u ON u.id=s.to_user
                   WHERE s.book_id=? AND s.from_user=? ORDER BY s.created_at DESC""",
                (book_id, user["id"]),
            ).fetchall()
        else:
            rows = con.execute(
                """SELECT s.to_user AS user_id, u.username, s.created_at
                   FROM shares s JOIN users u ON u.id=s.to_user
                   WHERE s.book_id=? ORDER BY s.created_at DESC""",
                (book_id,),
            ).fetchall()
    return [dict(r) for r in rows]


def revoke_book_share(user: dict, book_id: int, target_user_id: int) -> dict:
    unlink_targets: list[Path] = []
    with db.conn() as con:
        is_admin = _book_share_owner_or_admin(con, user, book_id, "revoke shares")
        if not is_admin:
            cur = con.execute(
                "DELETE FROM shares WHERE book_id=? AND to_user=? AND from_user=?",
                (book_id, target_user_id, user["id"]),
            )
        else:
            cur = con.execute(
                "DELETE FROM shares WHERE book_id=? AND to_user=?",
                (book_id, target_user_id),
            )
        if not cur.rowcount:
            raise NotFoundError("not found")
        services.prune_book_collection_memberships(con, book_id, target_user_id)
        unlink_targets = services.cleanup_unreferenced_books(con, [book_id])
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


# ---------- Collection Shares ----------

def list_collection_shares(user_id: int, collection_id: int) -> list[dict]:
    with db.conn() as con:
        collections.own_collection(con, collection_id, user_id)
        rows = con.execute(
            """SELECT cs.to_user AS user_id, u.username, cs.can_edit, cs.created_at
               FROM collection_shares cs
               JOIN users u ON u.id=cs.to_user
               WHERE cs.collection_id=?
               ORDER BY cs.created_at DESC, u.username""",
            (collection_id,),
        ).fetchall()
    return [
        {
            "user_id": r["user_id"],
            "username": r["username"],
            "can_edit": bool(r["can_edit"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def share_collection(user_id: int, collection_id: int, username: str, *, can_edit: bool = False) -> dict:
    uname = username.strip().lower()
    with db.conn() as con:
        collections.own_collection(con, collection_id, user_id)
        target = con.execute(
            "SELECT id, username, status FROM users WHERE username=?",
            (uname,),
        ).fetchone()
        if not target or target["status"] != "active":
            raise NotFoundError(f"no user {username}")
        if target["id"] == user_id:
            raise ValidationError("cannot share collection with yourself")
        con.execute(
            """INSERT INTO collection_shares(collection_id, to_user, can_edit)
               VALUES(?,?,?)
               ON CONFLICT(collection_id, to_user) DO UPDATE SET can_edit=excluded.can_edit""",
            (collection_id, target["id"], 1 if can_edit else 0),
        )
        row = con.execute(
            """SELECT cs.to_user AS user_id, u.username, cs.can_edit, cs.created_at
               FROM collection_shares cs
               JOIN users u ON u.id=cs.to_user
               WHERE cs.collection_id=? AND cs.to_user=?""",
            (collection_id, target["id"]),
        ).fetchone()
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "can_edit": bool(row["can_edit"]),
        "created_at": row["created_at"],
    }


def revoke_collection_share(user_id: int, collection_id: int, target_user_id: int) -> dict:
    unlink_targets: list[Path] = []
    with db.conn() as con:
        collections.own_collection(con, collection_id, user_id)
        cand_ids = [
            r["book_id"]
            for r in con.execute(
                "SELECT book_id FROM collection_books WHERE collection_id=?",
                (collection_id,),
            ).fetchall()
        ]
        cur = con.execute(
            "DELETE FROM collection_shares WHERE collection_id=? AND to_user=?",
            (collection_id, target_user_id),
        )
        if cur.rowcount == 0:
            raise NotFoundError("not found")
        for bid in cand_ids:
            services.prune_orphan_collection_memberships(con, bid)
        unlink_targets = services.cleanup_unreferenced_books(con, cand_ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


def leave_collection_share(user_id: int, collection_id: int) -> dict:
    """Allow a shared-collection recipient to leave/hide the shared collection."""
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
            "DELETE FROM collection_shares WHERE collection_id=? AND to_user=?",
            (collection_id, user_id),
        )
        if cur.rowcount == 0:
            raise NotFoundError("not found")
        for bid in cand_ids:
            services.prune_orphan_collection_memberships(con, bid)
        unlink_targets = services.cleanup_unreferenced_books(con, cand_ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


# ---------- Public Links ----------

def _parse_utc_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def list_public_links(
    user_id: int,
    *,
    target_type: str | None = None,
    target_id: int | None = None,
) -> list[dict]:
    if target_type is not None and target_type not in ("book", "collection"):
        raise ValidationError("target_type must be 'book' or 'collection'")
    sql = """SELECT pl.*,
                    CASE
                      WHEN pl.target_type='book' THEN COALESCE((SELECT b.title FROM books b WHERE b.id=pl.target_id), '(deleted book)')
                      WHEN pl.target_type='collection' THEN COALESCE((SELECT c.name FROM collections c WHERE c.id=pl.target_id), '(deleted collection)')
                      ELSE ''
                    END AS target_title
             FROM public_links pl
             WHERE pl.user_id=?"""
    params: list = [user_id]
    if target_type is not None:
        sql += " AND pl.target_type=?"
        params.append(target_type)
    if target_id is not None:
        sql += " AND pl.target_id=?"
        params.append(target_id)
    sql += " ORDER BY pl.created_at DESC, pl.id DESC"
    with db.conn() as con:
        rows = con.execute(sql, params).fetchall()
    return [
        {
            "id": r["id"],
            "token_prefix": r["token_prefix"],
            "url_path": None,
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "target_title": r["target_title"],
            "label": r["label"],
            "has_password": bool(r["password_hash"]),
            "max_downloads": r["max_downloads"],
            "download_count": r["download_count"],
            "expires_at": r["expires_at"],
            "revoked_at": r["revoked_at"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def create_public_link(
    user_id: int,
    *,
    target_type: str,
    target_id: int,
    label: str = "",
    password: str = "",
    max_downloads: int | None = None,
    expires_hours: int | None = None,
) -> dict:
    if target_type not in ("book", "collection"):
        raise ValidationError("target_type must be 'book' or 'collection'")
    if max_downloads is not None and max_downloads < 1:
        raise ValidationError("max_downloads must be >= 1")
    if expires_hours is not None and not (1 <= expires_hours <= 8760):
        raise ValidationError("expires_hours must be between 1 and 8760")

    clean_label = (label or "").strip()
    if len(clean_label) > 120:
        raise ValidationError("label must be at most 120 characters")
    if len(password) > 256:
        raise ValidationError("password must be at most 256 characters")
    pw_hash = services.hash_password(password) if password else ""
    expires_at = (
        (datetime.now(timezone.utc) + timedelta(hours=expires_hours)).strftime("%Y-%m-%d %H:%M:%S")
        if expires_hours is not None
        else None
    )

    with db.conn() as con:
        if target_type == "book":
            if not con.execute(
                "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                (user_id, target_id),
            ).fetchone():
                raise NotFoundError("not found")
        else:
            collections.own_collection(con, target_id, user_id)

        token = "sh_" + secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        token_prefix = token[:10]
        cur = con.execute(
            """INSERT INTO public_links(
                 token_hash, token_prefix, user_id, target_type, target_id,
                 label, password_hash, max_downloads, expires_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                token_hash,
                token_prefix,
                user_id,
                target_type,
                target_id,
                clean_label,
                pw_hash,
                max_downloads,
                expires_at,
            ),
        )
        link_id = cur.lastrowid

    return {
        "id": link_id,
        "token": token,
        "url": f"/s/{token}",
        "token_prefix": token_prefix,
        "target_type": target_type,
        "target_id": target_id,
        "label": clean_label,
        "has_password": bool(pw_hash),
        "max_downloads": max_downloads,
        "download_count": 0,
        "expires_at": expires_at,
    }


def revoke_public_link(user_id: int, link_id: int) -> dict:
    with db.conn() as con:
        row = con.execute(
            "SELECT id, revoked_at FROM public_links WHERE id=? AND user_id=?",
            (link_id, user_id),
        ).fetchone()
        if not row:
            raise NotFoundError("not found")
        if row["revoked_at"] is None:
            con.execute(
                "UPDATE public_links SET revoked_at=datetime('now') WHERE id=? AND user_id=?",
                (link_id, user_id),
            )
    return {"ok": True}


def resolve_public_link(con, token: str) -> dict:
    tok = (token or "").strip()
    if not tok:
        raise NotFoundError("not found")
    h = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    row = con.execute("SELECT * FROM public_links WHERE token_hash=?", (h,)).fetchone()
    if not row or row["revoked_at"] is not None:
        raise NotFoundError("not found")
    link = dict(row)
    owner = con.execute("SELECT status FROM users WHERE id=?", (link["user_id"],)).fetchone()
    if not owner or owner["status"] != "active":
        raise NotFoundError("not found")
    exp_dt = _parse_utc_ts(link.get("expires_at"))
    if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
        raise GoneError("share link expired")
    if link["target_type"] == "book":
        if not con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (link["user_id"], link["target_id"]),
        ).fetchone():
            raise NotFoundError("not found")
        if not con.execute("SELECT 1 FROM books WHERE id=?", (link["target_id"],)).fetchone():
            raise NotFoundError("not found")
    elif link["target_type"] == "collection":
        collections.own_collection(con, link["target_id"], link["user_id"])
    else:
        raise NotFoundError("not found")
    return link


def target_books_for_link(con, link: dict) -> tuple[str, list[dict]]:
    if link["target_type"] == "book":
        b = con.execute("SELECT * FROM books WHERE id=?", (link["target_id"],)).fetchone()
        if not b:
            raise NotFoundError("not found")
        return b["title"] or "Shared Book", [dict(b)]
    col = con.execute(
        "SELECT id, name FROM collections WHERE id=? AND user_id=?",
        (link["target_id"], link["user_id"]),
    ).fetchone()
    if not col:
        raise NotFoundError("not found")
    rows = con.execute(
        """SELECT b.* FROM books b
           JOIN collection_books cb ON cb.book_id=b.id
           WHERE cb.collection_id=?
             AND EXISTS (
               SELECT 1 FROM user_books ub
               WHERE ub.user_id=? AND ub.book_id=b.id AND ub.deleted_at IS NULL
             )
           ORDER BY cb.added_at DESC, b.id DESC""",
        (link["target_id"], link["user_id"]),
    ).fetchall()
    return col["name"], [dict(r) for r in rows]


def resolve_book_in_link(con, link: dict, book_id: int) -> dict:
    if link["target_type"] == "book":
        if book_id != link["target_id"]:
            raise NotFoundError("not found")
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b:
            raise NotFoundError("not found")
        return dict(b)
    b = con.execute(
        """SELECT b.* FROM books b
           JOIN collection_books cb ON cb.book_id=b.id
           WHERE cb.collection_id=? AND b.id=?
             AND EXISTS (
               SELECT 1 FROM user_books ub
               WHERE ub.user_id=? AND ub.book_id=b.id AND ub.deleted_at IS NULL
             )""",
        (link["target_id"], book_id, link["user_id"]),
    ).fetchone()
    if not b:
        raise NotFoundError("not found")
    return dict(b)


def consume_public_link_download(con, link: dict, book_id: int) -> tuple[dict, Path]:
    b = resolve_book_in_link(con, link, book_id)
    path = book_path(b["sha256"], b["ext"], mkdir=False)
    if not path.exists():
        raise NotFoundError("not found")
    cur = con.execute(
        "UPDATE public_links SET download_count = download_count + 1 "
        "WHERE id=? AND revoked_at IS NULL "
        "AND (max_downloads IS NULL OR download_count < max_downloads)",
        (link["id"],),
    )
    if cur.rowcount != 1:
        raise GoneError("Download limit reached")
    return b, path
