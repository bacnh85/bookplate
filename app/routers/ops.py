"""Operational healthcheck, SQLite online backup, orphan GC, diagnostics, ingest watch, audit log, and trash routes."""
import os
import secrets
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask

from .. import ai, db, ingest_watch, kindle, library, oidc, services, settings, storage
from ..auth import AdminDep, UserDep
from ..sources import libgen_source, zlib_source

router = APIRouter(prefix="/api")


def _app_version() -> str:
    env_ver = (os.getenv("BOOKPLATE_VERSION") or "").strip()
    if env_ver:
        return env_ver
    try:
        root = Path(__file__).resolve().parent.parent.parent
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        if out:
            return f"git:{out}"
    except Exception:
        pass
    return "dev"


def _dir_usage(root: Path, *, exclude_dir_name: str = "") -> dict:
    total_bytes = 0
    file_count = 0
    if not root.is_dir():
        return {"bytes": 0, "files": 0}
    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        if exclude_dir_name:
            try:
                if exclude_dir_name in p.relative_to(root).parts:
                    continue
            except ValueError:
                continue
        try:
            total_bytes += p.stat().st_size
            file_count += 1
        except OSError:
            continue
    return {"bytes": total_bytes, "files": file_count}


def _db_usage() -> dict:
    total = 0
    files = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db.DB_PATH) + suffix)
        if p.is_file():
            try:
                total += p.stat().st_size
                files += 1
            except OSError:
                continue
    return {"bytes": total, "files": files}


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
def list_audit_log(
    limit: int = 100,
    offset: int = 0,
    q: str = "",
    action: str = "",
    include_meta: bool = False,
    response: Response = None,
    admin=AdminDep,
):
    lim = max(1, min(500, limit))
    off = max(0, offset)
    clauses: list[str] = []
    params: list = []
    q_clean = (q or "").strip()
    action_clean = (action or "").strip()
    if q_clean:
        escaped = services.escape_like(q_clean)
        like = f"%{escaped}%"
        clauses.append(
            "(actor_name LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\' "
            "OR target LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like, like])
    if action_clean:
        clauses.append("action = ?")
        params.append(action_clean)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with db.conn() as con:
        total = con.execute(f"SELECT COUNT(*) c FROM audit_log{where}", params).fetchone()["c"]
        rows = con.execute(
            f"SELECT * FROM audit_log{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, lim, off],
        ).fetchall()
        items = [dict(r) for r in rows]
        if include_meta:
            actions = [
                r["action"]
                for r in con.execute("SELECT DISTINCT action FROM audit_log ORDER BY action").fetchall()
            ]
    if response is not None:
        response.headers["X-Total-Count"] = str(total)
    if include_meta:
        return {"items": items, "total": int(total), "offset": off, "limit": lim, "actions": actions}
    return items


@router.get("/admin/diagnostics")
def system_diagnostics(admin=AdminDep):
    """Disk usage breakdown, worker/service health, and version info."""
    ingest_root = ingest_watch.ingest_dir_path()
    with db.conn() as con:
        books_count = con.execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
        users_count = con.execute("SELECT COUNT(*) c FROM users WHERE status='active'").fetchone()["c"]
        download_queued = con.execute(
            "SELECT COUNT(*) c FROM download_jobs WHERE status IN ('queued','waiting_quota','downloading','processing')"
        ).fetchone()["c"]
        broadcast_queued = con.execute(
            "SELECT COUNT(*) c FROM email_broadcasts WHERE status IN ('queued','sending')"
        ).fetchone()["c"]
    disk = {
        "books": _dir_usage(storage.BOOKS_DIR),
        "covers": _dir_usage(storage.COVERS_DIR),
        "linearized": _dir_usage(storage.LINEARIZED_DIR),
        "db": _db_usage(),
        "tmp": _dir_usage(db.DATA_DIR / "tmp"),
        "ingest": _dir_usage(ingest_root, exclude_dir_name="_failed"),
        "ingest_failed": _dir_usage(ingest_root / "_failed"),
    }
    total_bytes = sum(v["bytes"] for v in disk.values())
    ingest_enabled = os.getenv("BOOKPLATE_INGEST_WATCH") == "1" or settings.get("ingest.enabled", "") == "1"
    return {
        "version": _app_version(),
        "books_count": int(books_count),
        "active_users": int(users_count),
        "disk": disk,
        "total_bytes": total_bytes,
        "workers": {
            "ingest_enabled": bool(ingest_enabled),
            "ingest_watch_env": os.getenv("BOOKPLATE_INGEST_WATCH") == "1",
            "download_queued": int(download_queued),
            "broadcast_queued": int(broadcast_queued),
            "smtp_ready": bool(kindle.smtp_ready()),
            "ai_enabled": bool(ai.ai_enabled()),
            "oidc_enabled": bool(oidc.configured()),
            "libgen_enabled": bool(libgen_source.enabled),
            "zlib_accounts_enabled": len(zlib_source.enabled_accounts()),
        },
        "backup_note": "DB backup includes metadata, accounts, notes, and settings only — back up books/ and covers/ separately.",
    }


@router.get("/admin/backup")
def download_backup(admin=AdminDep):
    """Consistent online SQLite snapshot via VACUUM INTO (DB-only; excludes book files/covers)."""
    tmp_dir = db.DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    snap = tmp_dir / f"backup-{secrets.token_hex(8)}.db"
    try:
        with db.conn() as con:
            con.execute("VACUUM INTO ?", (str(snap),))
    except Exception as e:
        snap.unlink(missing_ok=True)
        raise HTTPException(500, f"backup failed: {e}") from e
    services.log_audit(admin, "admin.backup", snap.name, "db-only snapshot")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return FileResponse(
        snap,
        media_type="application/x-sqlite3",
        filename=f"bookplate-backup-{stamp}.db",
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(snap.unlink, missing_ok=True),
    )


_GC_GRACE_SEC = 300
_FAILED_RETENTION_SEC = 7 * 86400


@router.post("/admin/gc")
def garbage_collect_files(dry_run: bool = False, admin=AdminDep):
    """Scan storage dirs, `tmp/`, and `ingest/_failed/` for orphan/stale files."""
    with db.conn() as con:
        rows = con.execute("SELECT sha256, ext, cover_ext FROM books").fetchall()
    live_books = {f"{r['sha256']}.{r['ext']}" for r in rows}
    live_covers = {f"{r['sha256']}.{r['cover_ext']}" for r in rows if r["cover_ext"]}
    live_lin = {f"{r['sha256']}.pdf" for r in rows if r["ext"] == "pdf"}

    now_ts = time.time()
    orphans: list[Path] = []
    reclaimed = 0
    breakdown = {"books": 0, "covers": 0, "linearized": 0, "tmp": 0, "failed": 0}
    for cat, root, live_set in (
        ("books", storage.BOOKS_DIR, live_books),
        ("covers", storage.COVERS_DIR, live_covers),
        ("linearized", storage.LINEARIZED_DIR, live_lin),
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
                breakdown[cat] += 1

    # Stale tmp/ files older than grace window
    tmp_root = db.DATA_DIR / "tmp"
    if tmp_root.is_dir():
        for p in tmp_root.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if (now_ts - st.st_mtime) < _GC_GRACE_SEC:
                continue
            orphans.append(p)
            reclaimed += st.st_size
            breakdown["tmp"] += 1

    # Quarantined ingest/_failed/ files: keep for _FAILED_RETENTION_SEC (7 days)
    # and pair each book file with its .err.json sidecar so GC never leaves orphans.
    failed_root = ingest_watch.ingest_dir_path() / "_failed"
    if failed_root.is_dir():
        groups: dict[str, list[tuple[Path, os.stat_result]]] = {}
        for p in failed_root.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            rel = str(p.relative_to(failed_root))
            err_sfx = ingest_watch.ERR_SUFFIX
            base = rel[: -len(err_sfx)] if rel.endswith(err_sfx) else rel
            groups.setdefault(base, []).append((p, st))
        for entries in groups.values():
            newest_mtime = max(st.st_mtime for _, st in entries)
            if (now_ts - newest_mtime) < _FAILED_RETENTION_SEC:
                continue
            for p, st in entries:
                orphans.append(p)
                reclaimed += st.st_size
                breakdown["failed"] += 1

    if not dry_run:
        for p in orphans:
            p.unlink(missing_ok=True)
        services.log_audit(admin, "admin.gc", detail=f"removed {len(orphans)} orphan(s), {reclaimed} bytes")
    return {
        "dry_run": dry_run,
        "orphan_count": len(orphans),
        "reclaimed_bytes": reclaimed,
        "breakdown": breakdown,
        "files": [str(p.relative_to(db.DATA_DIR)) for p in orphans[:200]],
    }


@router.get("/admin/ingest/failed")
def list_ingest_failed(admin=AdminDep):
    return ingest_watch.list_failed()


@router.post("/admin/ingest/failed/{name}/retry")
def retry_ingest_failed(name: str, admin=AdminDep):
    out = ingest_watch.retry_failed(name)
    services.log_audit(admin, "admin.ingest.retry", name)
    return out


@router.delete("/admin/ingest/failed/{name}")
def delete_ingest_failed(name: str, admin=AdminDep):
    out = ingest_watch.delete_failed(name)
    services.log_audit(admin, "admin.ingest.delete_failed", name)
    return out


@router.post("/admin/ingest/scan")
async def trigger_ingest_scan(admin=AdminDep):
    uid = ingest_watch.resolve_target_user_id()
    if uid is None:
        raise HTTPException(400, "no active target user configured for Watch Folder")
    counts = await ingest_watch.scan_ingest_once(
        ingest_watch.ingest_dir_path(), uid, min_age_sec=0
    )
    services.log_audit(
        admin,
        "admin.ingest.scan",
        f"user:{uid}",
        f"imported={counts['imported']} dup={counts['duplicates']} failed={counts['failed']}",
    )
    return counts


@router.get("/trash")
def list_trash(user=UserDep):
    return library.list_trash(user["id"])


@router.post("/trash/restore-all")
def restore_all_from_trash(user=UserDep):
    return library.restore_all_from_trash(user["id"])


@router.post("/trash/{book_id}/restore")
def restore_from_trash(book_id: int, user=UserDep):
    return library.restore_from_trash(user["id"], book_id)


@router.delete("/trash/{book_id}")
def purge_from_trash(book_id: int, user=UserDep):
    return library.purge_from_trash(user["id"], book_id)


@router.post("/trash/empty")
def empty_trash(user=UserDep):
    return library.empty_trash(user["id"])
