"""Auto-watch ingest folder (/app/data/ingest) scanner."""
import asyncio
import json
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db, errors, ingestion, settings

POLL_INTERVAL_SEC = 30
ERR_SUFFIX = ".err.json"


def ingest_dir_path() -> Path:
    return db.DATA_DIR / "ingest"


def _sidecar_path(failed_file: Path) -> Path:
    return failed_file.with_name(failed_file.name + ERR_SUFFIX)


def _validate_failed_name(name: str) -> str:
    clean = (name or "").strip()
    if (
        not clean
        or clean in (".", "..")
        or "/" in clean
        or "\\" in clean
        or "\x00" in clean
        or "%" in clean
        or clean.endswith(ERR_SUFFIX)
        or clean.startswith(".")
    ):
        raise errors.ValidationError("invalid failed filename")
    return clean


def _move_failed(src: Path, failed_dir: Path, *, error: str = "", rel_path: str = "") -> Path | None:
    failed_dir.mkdir(parents=True, exist_ok=True)
    dest = failed_dir / src.name
    if dest.exists():
        dest = failed_dir / f"{src.stem}.{os.getpid()}{src.suffix}"
    try:
        shutil.move(str(src), str(dest))
    except OSError:
        return None
    meta = {
        "name": dest.name,
        "rel_path": rel_path or src.name,
        "error": (error or "import failed")[:500],
        "failed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        _sidecar_path(dest).write_text(json.dumps(meta), encoding="utf-8")
    except OSError:
        pass
    return dest


def list_failed(ingest_dir: Path | None = None) -> list[dict]:
    """List quarantined files in `_failed/` along with recorded failure reasons."""
    root = ingest_dir or ingest_dir_path()
    failed_dir = root / "_failed"
    if not failed_dir.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(failed_dir.iterdir()):
        if p.name.startswith(".") or p.name.endswith(ERR_SUFFIX) or p.is_symlink() or not p.is_file():
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        error_msg = ""
        failed_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        rel_path = p.name
        sc = _sidecar_path(p)
        if sc.is_file():
            try:
                data = json.loads(sc.read_text(encoding="utf-8"))
                error_msg = str(data.get("error") or "")
                failed_at = str(data.get("failed_at") or failed_at)
                rel_path = str(data.get("rel_path") or p.name)
            except (OSError, ValueError):
                pass
        out.append({
            "name": p.name,
            "rel_path": rel_path,
            "size": st.st_size,
            "error": error_msg or "import failed (no reason recorded)",
            "failed_at": failed_at,
        })
    out.sort(key=lambda x: x["failed_at"], reverse=True)
    return out


def retry_failed(name: str, ingest_dir: Path | None = None) -> dict:
    """Move a quarantined file back to the ingest root and remove its error sidecar."""
    clean = _validate_failed_name(name)
    root = ingest_dir or ingest_dir_path()
    failed_dir = root / "_failed"
    src = failed_dir / clean
    if not src.is_file() or src.is_symlink():
        raise errors.NotFoundError("failed file not found")
    root.mkdir(parents=True, exist_ok=True)
    dest = root / clean
    if dest.exists():
        dest = root / f"{src.stem}.retry.{int(time.time())}{src.suffix}"
    shutil.move(str(src), str(dest))
    _sidecar_path(src).unlink(missing_ok=True)
    try:
        os.utime(dest, None)
    except OSError:
        pass
    return {"ok": True, "name": dest.name}


def delete_failed(name: str, ingest_dir: Path | None = None) -> dict:
    """Delete a quarantined file and its error sidecar from `_failed/`."""
    clean = _validate_failed_name(name)
    root = ingest_dir or ingest_dir_path()
    failed_dir = root / "_failed"
    src = failed_dir / clean
    if not src.is_file() or src.is_symlink():
        raise errors.NotFoundError("failed file not found")
    src.unlink(missing_ok=True)
    _sidecar_path(src).unlink(missing_ok=True)
    return {"ok": True, "name": clean}


def resolve_target_user_id() -> int | None:
    uid_raw = settings.get("ingest.user_id", "").strip()
    with db.conn() as con:
        if uid_raw.isdigit():
            row = con.execute("SELECT id FROM users WHERE id=? AND status='active'", (int(uid_raw),)).fetchone()
            if row:
                return row["id"]
        row = con.execute("SELECT id FROM users WHERE role='admin' AND status='active' ORDER BY id LIMIT 1").fetchone()
        return row["id"] if row else None


_resolve_target_user_id = resolve_target_user_id


def _iter_ingest_files(ingest_dir: Path):
    base = ingest_dir.resolve()
    for p in sorted(ingest_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            rel = p.relative_to(ingest_dir)
        except ValueError:
            continue
        if any(part.startswith(".") or part == "_failed" for part in rel.parts):
            continue
        try:
            p.resolve().relative_to(base)
        except ValueError:
            continue
        yield p, rel.as_posix()


async def scan_ingest_once(ingest_dir: Path, user_id: int, *, min_age_sec: float = 5.0) -> dict:
    """Recursively scan regular files in `ingest_dir`, validate & ingest them via
    `ingestion.ingest_path`, remove ingested originals, and quarantine invalid files
    into `_failed/` with a persisted `.err.json` reason sidecar."""
    ingest_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = ingestion.tmp_dir()
    failed_dir = ingest_dir / "_failed"
    now_ts = time.time()
    counts = {"imported": 0, "duplicates": 0, "failed": 0}
    for p, rel_posix in _iter_ingest_files(ingest_dir):
        try:
            if min_age_sec > 0 and (now_ts - p.stat().st_mtime) < min_age_sec:
                continue
        except OSError:
            continue
        try:
            ext = ingestion.validate_extension(p.name)
        except errors.ValidationError as e:
            _move_failed(p, failed_dir, error=str(e) or "unsupported file extension", rel_path=rel_posix)
            counts["failed"] += 1
            continue
        fd, name = tempfile.mkstemp(dir=tmp_dir, suffix=f".{ext}")
        os.close(fd)
        tmp = Path(name)
        try:
            await asyncio.to_thread(shutil.copy2, str(p), str(tmp))
            _, dup = await ingestion.ingest_path(tmp, p.name, "ingest", user_id)
            p.unlink(missing_ok=True)
            if dup:
                counts["duplicates"] += 1
            else:
                counts["imported"] += 1
        except Exception as e:  # noqa: BLE001 — quarantine and persist reason
            _move_failed(p, failed_dir, error=str(e) or e.__class__.__name__, rel_path=rel_posix)
            counts["failed"] += 1
        finally:
            tmp.unlink(missing_ok=True)
    return counts


async def ingest_watcher() -> None:
    """Background loop polling `data/ingest/` when BOOKPLATE_INGEST_WATCH=1 or
    setting `ingest.enabled='1'`."""
    while True:
        try:
            enabled = os.getenv("BOOKPLATE_INGEST_WATCH") == "1" or settings.get("ingest.enabled", "") == "1"
            if enabled:
                uid = resolve_target_user_id()
                if uid is not None:
                    await scan_ingest_once(ingest_dir_path(), uid)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(POLL_INTERVAL_SEC)
