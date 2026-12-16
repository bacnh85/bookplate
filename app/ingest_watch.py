"""Auto-watch ingest folder (/app/data/ingest) scanner."""
import asyncio
import os
import shutil
import tempfile
import time
from pathlib import Path

from . import db, metadata, settings

POLL_INTERVAL_SEC = 30


def ingest_dir_path() -> Path:
    return db.DATA_DIR / "ingest"


def _move_failed(src: Path, failed_dir: Path) -> None:
    failed_dir.mkdir(parents=True, exist_ok=True)
    dest = failed_dir / src.name
    if dest.exists():
        dest = failed_dir / f"{src.stem}.{os.getpid()}{src.suffix}"
    try:
        shutil.move(str(src), str(dest))
    except OSError:
        pass


def _resolve_target_user_id() -> int | None:
    uid_raw = settings.get("ingest.user_id", "").strip()
    with db.conn() as con:
        if uid_raw.isdigit():
            row = con.execute("SELECT id FROM users WHERE id=? AND status='active'", (int(uid_raw),)).fetchone()
            if row:
                return row["id"]
        row = con.execute("SELECT id FROM users WHERE role='admin' AND status='active' ORDER BY id LIMIT 1").fetchone()
        return row["id"] if row else None


async def scan_ingest_once(ingest_dir: Path, user_id: int, ingest_fn, *, min_age_sec: float = 5.0) -> dict:
    """Scan regular files in `ingest_dir`, validate & ingest them via `ingest_fn`,
    remove ingested originals, and quarantine invalid files into `_failed/`."""
    ingest_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = db.DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    failed_dir = ingest_dir / "_failed"
    now_ts = time.time()
    counts = {"imported": 0, "duplicates": 0, "failed": 0}
    for p in sorted(ingest_dir.iterdir()):
        if p.name.startswith(".") or p.is_symlink() or not p.is_file():
            continue
        try:
            if min_age_sec > 0 and (now_ts - p.stat().st_mtime) < min_age_sec:
                continue
        except OSError:
            continue
        ext = p.suffix.lower().lstrip(".")
        if ext not in metadata.EXTS or not metadata.validate_file_magic(p, ext):
            _move_failed(p, failed_dir)
            counts["failed"] += 1
            continue
        fd, name = tempfile.mkstemp(dir=tmp_dir, suffix=f".{ext}")
        os.close(fd)
        tmp = Path(name)
        try:
            await asyncio.to_thread(shutil.copy2, str(p), str(tmp))
            _, dup = await ingest_fn(tmp, p.name, "ingest", user_id)
            p.unlink(missing_ok=True)
            if dup:
                counts["duplicates"] += 1
            else:
                counts["imported"] += 1
        except Exception:
            _move_failed(p, failed_dir)
            counts["failed"] += 1
        finally:
            tmp.unlink(missing_ok=True)
    return counts


async def ingest_watcher(ingest_fn) -> None:
    """Background loop polling `data/ingest/` when BOOKPLATE_INGEST_WATCH=1 or
    setting `ingest.enabled='1'`."""
    while True:
        try:
            enabled = os.getenv("BOOKPLATE_INGEST_WATCH") == "1" or settings.get("ingest.enabled", "") == "1"
            if enabled:
                uid = _resolve_target_user_id()
                if uid is not None:
                    await scan_ingest_once(ingest_dir_path(), uid, ingest_fn)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(POLL_INTERVAL_SEC)
