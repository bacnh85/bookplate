"""Shared domain services used by main.py, routers/, and mcp_server.py."""
import re
from pathlib import Path

from fastapi import HTTPException

from . import db
from .storage import book_path, cover_path, linearized_path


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


def book_visible(con, user_id: int, book_id: int):
    return con.execute(
        "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL "
        "UNION SELECT 1 FROM shares WHERE to_user=? AND book_id=?",
        (user_id, book_id, user_id, book_id),
    ).fetchone()


def fts_term(t: str) -> str:
    """Quote an FTS5 prefix term, escaping embedded double quotes."""
    return '"' + t.replace('"', '""') + '"*'


def fts_query(q: str) -> str:
    """Build an FTS5 query preserving "quoted phrases" while escaping raw terms."""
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


def with_cover_v(rows: list[dict]) -> list[dict]:
    """Attach monotonic `cover_v` query token so immutable cover URLs bust on updates."""
    for b in rows:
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
            con.execute(
                "DELETE FROM collection_books WHERE book_id=? AND collection_id IN "
                "(SELECT id FROM collections WHERE user_id=?)",
                (book_id, user_id),
            )
            return []
    con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user_id, book_id))
    con.execute("DELETE FROM shares WHERE to_user=? AND book_id=?", (user_id, book_id))
    con.execute(
        "DELETE FROM collection_books WHERE book_id=? AND collection_id IN "
        "(SELECT id FROM collections WHERE user_id=?)",
        (book_id, user_id),
    )
    left = con.execute("SELECT COUNT(*) c FROM user_books WHERE book_id=?", (book_id,)).fetchone()["c"]
    shared = con.execute("SELECT COUNT(*) c FROM shares WHERE book_id=?", (book_id,)).fetchone()["c"]
    if left == 0 and shared == 0:
        con.execute("DELETE FROM books WHERE id=?", (book_id,))
        return unlink_book_files(b["sha256"], b["ext"], b["cover_ext"])
    return []
