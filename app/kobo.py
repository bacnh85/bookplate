"""Pure domain module for Kobo Sync user configuration and token lifecycle.

Zero FastAPI/Starlette/router/auth imports; raises app.errors.* exceptions.
Shared by ``app/routers/kobo.py`` and ``app/mcp_server.py``.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from typing import Any

from . import db, errors, services

VALID_SHELF_TYPES = ("all", "collection", "smart_shelf")


def scope_is_missing(
    con: sqlite3.Connection,
    user_id: int,
    shelf_type: str,
    shelf_id: int | None,
) -> bool:
    if shelf_type == "collection" and shelf_id:
        return not bool(
            con.execute(
                """SELECT 1 FROM collections c
                   LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
                   WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
                (user_id, shelf_id, user_id),
            ).fetchone()
        )
    if shelf_type == "smart_shelf" and shelf_id:
        return not bool(
            con.execute(
                "SELECT 1 FROM smart_shelves WHERE id=? AND user_id=?",
                (shelf_id, user_id),
            ).fetchone()
        )
    return False


def config_response(con: sqlite3.Connection, user_id: int) -> dict[str, Any]:
    row = con.execute("SELECT * FROM kobo_tokens WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return {
            "configured": False,
            "enabled": False,
            "token_prefix": "",
            "shelf_type": "all",
            "shelf_id": None,
            "kepub_enabled": True,
            "last_sync_at": None,
            "synced_count": 0,
            "archived_count": 0,
            "scope_missing": False,
        }
    synced_count = con.execute(
        "SELECT COUNT(*) AS c FROM kobo_synced_books WHERE user_id=? AND archived=0",
        (user_id,),
    ).fetchone()["c"]
    archived_count = con.execute(
        "SELECT COUNT(*) AS c FROM kobo_synced_books WHERE user_id=? AND archived=1",
        (user_id,),
    ).fetchone()["c"]
    return {
        "configured": True,
        "enabled": bool(row["enabled"]),
        "token_prefix": row["token_prefix"],
        "shelf_type": row["shelf_type"],
        "shelf_id": row["shelf_id"],
        "kepub_enabled": bool(row["kepub_enabled"]),
        "last_sync_at": row["last_sync_at"],
        "synced_count": synced_count,
        "archived_count": archived_count,
        "scope_missing": scope_is_missing(con, user_id, row["shelf_type"], row["shelf_id"]),
    }


def get_config(user_id: int) -> dict[str, Any]:
    with db.conn() as con:
        return config_response(con, user_id)


def create_or_rotate_token(user: dict[str, Any], *, base_url: str = "") -> dict[str, Any]:
    raw_token = "kobo_" + secrets.token_urlsafe(24)
    tok_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    tok_prefix = raw_token[:12]
    user_id = int(user["id"])
    with db.conn() as con:
        existed = bool(con.execute("SELECT 1 FROM kobo_tokens WHERE user_id=?", (user_id,)).fetchone())
        con.execute(
            """INSERT INTO kobo_tokens(user_id, token_hash, token_prefix, shelf_type, shelf_id, kepub_enabled, enabled, last_sync_at)
               VALUES(?, ?, ?, 'all', NULL, 1, 1, NULL)
               ON CONFLICT(user_id) DO UPDATE SET
                 token_hash=excluded.token_hash,
                 token_prefix=excluded.token_prefix,
                 enabled=1,
                 last_sync_at=NULL""",
            (user_id, tok_hash, tok_prefix),
        )
        con.execute("DELETE FROM kobo_synced_books WHERE user_id=?", (user_id,))
    services.log_audit(
        user,
        "kobo.token.rotate" if existed else "kobo.token.create",
        f"user:{user_id}",
        f"prefix={tok_prefix}",
    )
    clean_base = (base_url or "").strip().rstrip("/")
    api_endpoint = f"{clean_base}/kobo/{raw_token}" if clean_base else f"/kobo/{raw_token}"
    conf_snippet = f"[OneStoreServices]\napi_endpoint={api_endpoint}\n"
    return {
        "token": raw_token,
        "token_prefix": tok_prefix,
        "api_endpoint": api_endpoint,
        "conf_snippet": conf_snippet,
    }


def update_config(
    user_id: int,
    *,
    shelf_type: str = "all",
    shelf_id: int | None = None,
    kepub_enabled: bool = True,
    enabled: bool = True,
) -> dict[str, Any]:
    if shelf_type not in VALID_SHELF_TYPES:
        raise errors.ValidationError("invalid shelf_type (must be all, collection, or smart_shelf)")
    if shelf_type in ("collection", "smart_shelf") and shelf_id is None:
        raise errors.ValidationError(f"shelf_id required for {shelf_type}")
    with db.conn() as con:
        existing = con.execute("SELECT 1 FROM kobo_tokens WHERE user_id=?", (user_id,)).fetchone()
        if not existing:
            raise errors.NotFoundError("kobo sync not configured — generate a sync URL first")
        eff_shelf_id = shelf_id
        if shelf_type == "all":
            eff_shelf_id = None
        elif shelf_type == "collection":
            if not con.execute(
                """SELECT 1 FROM collections c
                   LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
                   WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
                (user_id, eff_shelf_id, user_id),
            ).fetchone():
                raise errors.NotFoundError("collection not found")
        elif shelf_type == "smart_shelf":
            if not con.execute(
                "SELECT 1 FROM smart_shelves WHERE id=? AND user_id=?",
                (eff_shelf_id, user_id),
            ).fetchone():
                raise errors.NotFoundError("smart shelf not found")
        con.execute(
            """UPDATE kobo_tokens
               SET shelf_type=?, shelf_id=?, kepub_enabled=?, enabled=?
               WHERE user_id=?""",
            (shelf_type, eff_shelf_id, int(bool(kepub_enabled)), int(bool(enabled)), user_id),
        )
        return config_response(con, user_id)


def revoke_token(user: dict[str, Any]) -> dict[str, bool]:
    user_id = int(user["id"])
    with db.conn() as con:
        con.execute("DELETE FROM kobo_synced_books WHERE user_id=?", (user_id,))
        con.execute("DELETE FROM kobo_tokens WHERE user_id=?", (user_id,))
    services.log_audit(user, "kobo.token.revoke", f"user:{user_id}", "")
    return {"ok": True}


def list_archived(user_id: int) -> list[dict[str, Any]]:
    with db.conn() as con:
        rows = con.execute(
            """SELECT ksb.book_id, ksb.synced_at, b.title, b.authors, b.ext
               FROM kobo_synced_books ksb
               JOIN books b ON b.id = ksb.book_id
               WHERE ksb.user_id=? AND ksb.archived=1
               ORDER BY ksb.synced_at DESC, b.id DESC""",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def restore_archived(user_id: int, book_id: int) -> dict[str, Any]:
    with db.conn() as con:
        cur = con.execute(
            "DELETE FROM kobo_synced_books WHERE user_id=? AND book_id=? AND archived=1",
            (user_id, book_id),
        )
    if not cur.rowcount:
        raise errors.NotFoundError("archived book not found")
    return {"ok": True, "book_id": book_id}
