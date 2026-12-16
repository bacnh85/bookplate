"""Operational healthcheck, SQLite online backup, orphan GC, audit log, and trash routes."""
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from .. import db, services, storage
from ..auth import AdminDep, UserDep

router = APIRouter(prefix="/api")


@router.get("/health")
def healthcheck():
    """Unauthenticated liveness/readiness probe for Docker/orchestrators."""
    try:
        if not db.DATA_DIR.exists():
            raise RuntimeError("data dir missing")
        with db.conn() as con:
            con.execute("SELECT 1").fetchone()
        return {"status": "ok", "db": "ok"}
    except Exception as e:
        return JSONResponse({"status": "error", "detail": str(e)[:120]}, status_code=503)


@router.get("/admin/audit")
def list_audit_log(limit: int = 100, admin=AdminDep):
    lim = max(1, min(500, limit))
    with db.conn() as con:
        rows = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (lim,)).fetchall()
    return [dict(r) for r in rows]


@router.get("/admin/backup")
def download_backup(admin=AdminDep):
    """Consistent online SQLite snapshot via VACUUM INTO."""
    tmp_dir = db.DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    snap = tmp_dir / f"backup-{secrets.token_hex(8)}.db"
    try:
        with db.conn() as con:
            con.execute("VACUUM INTO ?", (str(snap),))
    except Exception as e:
        snap.unlink(missing_ok=True)
        raise HTTPException(500, f"backup failed: {e}") from e
    services.log_audit(admin, "admin.backup", snap.name)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return FileResponse(
        snap,
        media_type="application/x-sqlite3",
        filename=f"bookplate-backup-{stamp}.db",
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(snap.unlink, missing_ok=True),
    )


_GC_GRACE_SEC = 300


@router.post("/admin/gc")
def garbage_collect_files(dry_run: bool = False, admin=AdminDep):
    """Scan storage dirs for files not referenced by any `books` row."""
    with db.conn() as con:
        rows = con.execute("SELECT sha256, ext, cover_ext FROM books").fetchall()
    live_books = {f"{r['sha256']}.{r['ext']}" for r in rows}
    live_covers = {f"{r['sha256']}.{r['cover_ext']}" for r in rows if r["cover_ext"]}
    live_lin = {f"{r['sha256']}.pdf" for r in rows if r["ext"] == "pdf"}

    now_ts = time.time()
    orphans: list[Path] = []
    reclaimed = 0
    for root, live_set in (
        (storage.BOOKS_DIR, live_books),
        (storage.COVERS_DIR, live_covers),
        (storage.LINEARIZED_DIR, live_lin),
    ):
        if not root.is_dir():
            continue
        for p in root.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            # Grace window prevents racing concurrent in-flight _ingest/_write_cover writes
            if p.name.endswith(".tmp") and (now_ts - st.st_mtime) < 3600:
                continue
            if (now_ts - st.st_mtime) < _GC_GRACE_SEC:
                continue
            if p.name not in live_set:
                orphans.append(p)
                reclaimed += st.st_size
    if not dry_run:
        for p in orphans:
            p.unlink(missing_ok=True)
        services.log_audit(admin, "admin.gc", detail=f"removed {len(orphans)} orphan(s), {reclaimed} bytes")
    return {
        "dry_run": dry_run,
        "orphan_count": len(orphans),
        "reclaimed_bytes": reclaimed,
        "files": [str(p.relative_to(db.DATA_DIR)) for p in orphans[:200]],
    }


@router.get("/trash")
def list_trash(user=UserDep):
    with db.conn() as con:
        rows = [dict(r) for r in con.execute(
            """SELECT b.*, ub.deleted_at, 1 AS own
               FROM user_books ub JOIN books b ON b.id=ub.book_id
               WHERE ub.user_id=? AND ub.deleted_at IS NOT NULL
               ORDER BY ub.deleted_at DESC, b.id DESC""",
            (user["id"],),
        )]
    return services.with_cover_v(rows)


@router.post("/trash/{book_id}/restore")
def restore_from_trash(book_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute(
            "UPDATE user_books SET deleted_at=NULL WHERE user_id=? AND book_id=? AND deleted_at IS NOT NULL",
            (user["id"], book_id),
        )
    if not cur.rowcount:
        raise HTTPException(404, "not found in trash")
    return {"ok": True}


@router.delete("/trash/{book_id}")
def purge_from_trash(book_id: int, user=UserDep):
    unlink_targets: list[Path] = []
    with db.conn() as con:
        row = con.execute(
            """SELECT b.* FROM user_books ub JOIN books b ON b.id=ub.book_id
               WHERE ub.user_id=? AND ub.book_id=? AND ub.deleted_at IS NOT NULL""",
            (user["id"], book_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "not found in trash")
        con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user["id"], book_id))
        left = con.execute("SELECT COUNT(*) c FROM user_books WHERE book_id=?", (book_id,)).fetchone()["c"]
        shared = con.execute("SELECT COUNT(*) c FROM shares WHERE book_id=?", (book_id,)).fetchone()["c"]
        if left == 0 and shared == 0:
            con.execute("DELETE FROM books WHERE id=?", (book_id,))
            unlink_targets = services.unlink_book_files(row["sha256"], row["ext"], row["cover_ext"])
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


@router.post("/trash/empty")
def empty_trash(user=UserDep):
    unlink_targets: list[Path] = []
    purged = 0
    with db.conn() as con:
        trashed = con.execute(
            """SELECT b.* FROM user_books ub JOIN books b ON b.id=ub.book_id
               WHERE ub.user_id=? AND ub.deleted_at IS NOT NULL""",
            (user["id"],),
        ).fetchall()
        for row in trashed:
            bid = row["id"]
            con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user["id"], bid))
            purged += 1
            left = con.execute("SELECT COUNT(*) c FROM user_books WHERE book_id=?", (bid,)).fetchone()["c"]
            shared = con.execute("SELECT COUNT(*) c FROM shares WHERE book_id=?", (bid,)).fetchone()["c"]
            if left == 0 and shared == 0:
                con.execute("DELETE FROM books WHERE id=?", (bid,))
                unlink_targets.extend(services.unlink_book_files(row["sha256"], row["ext"], row["cover_ext"]))
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True, "purged": purged}
