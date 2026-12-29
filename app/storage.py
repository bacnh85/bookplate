"""Content-addressed file store: /data/books/<aa>/<bb>/<sha256>.<ext>, covers likewise.
PDFs additionally get a REGENERABLE linearized derivative under /data/linearized —
identity (dedupe/OPDS) always keys on the ORIGINAL's sha256, never the derivative."""
from collections import OrderedDict
import hashlib
import os
import shutil
from pathlib import Path

import threading

from .db import DATA_DIR

BOOKS_DIR = DATA_DIR / "books"
COVERS_DIR = DATA_DIR / "covers"


def sha256_file(path: Path) -> str:
    return file_hashes(path)[0]


def file_hashes(path: Path) -> tuple[str, str]:
    """Compute (sha256_hex, md5_hex) in a single streaming pass."""
    h256 = hashlib.sha256()
    hmd5 = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h256.update(chunk)
            hmd5.update(chunk)
    return h256.hexdigest(), hmd5.hexdigest()


_KOREADER_CHUNK_SIZE = 1024
# Matches KOReader's frontend/util.lua partialMD5 loop (for i = -1, 10 do lshift(1024, 2*i)):
# In LuaJIT BitOp, lshift(1024, -2) wraps to 0 mod 2^32, so the sampled offsets are
# 0 followed by 1024 * 4^i for i = 0..10 (1024 .. 1,073,741,824).
_KOREADER_OFFSETS = (0, *(1024 << (2 * i) for i in range(11)))


def koreader_partial_md5(path: Path) -> str:
    """Compute KOReader's partial MD5 fingerprint for kosync document matching."""
    hmd5 = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for off in _KOREADER_OFFSETS:
            f.seek(off)
            sample = f.read(_KOREADER_CHUNK_SIZE)
            if not sample:
                break
            hmd5.update(sample)
    return hmd5.hexdigest()


def book_path(sha: str, ext: str, *, mkdir: bool = True) -> Path:
    p = BOOKS_DIR / sha[:2] / sha[2:4]
    if mkdir:
        p.mkdir(parents=True, exist_ok=True)
    return p / f"{sha}.{ext}"


def cover_path(sha: str, ext: str, *, mkdir: bool = True) -> Path:
    p = COVERS_DIR / sha[:2]
    if mkdir:
        p.mkdir(parents=True, exist_ok=True)
    return p / f"{sha}.{ext}"


LINEARIZED_DIR = DATA_DIR / "linearized"
_LIN_LOCKS: OrderedDict[str, threading.Lock] = OrderedDict()
_LIN_LOCKS_GUARD = threading.Lock()
_MAX_LIN_LOCKS = 256


def linearized_path(sha: str, *, mkdir: bool = True) -> Path:
    """Reader-optimized PDF derivative (may not exist — build on demand)."""
    p = LINEARIZED_DIR / sha[:2]
    if mkdir:
        p.mkdir(parents=True, exist_ok=True)
    return p / f"{sha}.pdf"


def _get_lin_lock(sha: str) -> threading.Lock:
    with _LIN_LOCKS_GUARD:
        lock = _LIN_LOCKS.get(sha)
        if lock is None:
            lock = threading.Lock()
            _LIN_LOCKS[sha] = lock
        else:
            _LIN_LOCKS.move_to_end(sha)
        if len(_LIN_LOCKS) > _MAX_LIN_LOCKS:
            for k in list(_LIN_LOCKS):
                if len(_LIN_LOCKS) <= _MAX_LIN_LOCKS:
                    break
                if k != sha and not _LIN_LOCKS[k].locked():
                    _LIN_LOCKS.pop(k, None)
        return lock


def ensure_linearized(original: Path, sha: str) -> Path | None:
    """Build the linearized PDF derivative for `sha` if missing. CPU-bound —
    callers on the event loop must run this via asyncio.to_thread. Returns the
    derivative path, or None on failure (corrupt/encrypted PDF — original kept)."""
    dest = linearized_path(sha)
    if dest.exists():
        return dest
    import pikepdf  # heavy import — keep off the hot path
    # per-sha lock (threading — callers are worker threads): two cold requests
    # for the same book must not interleave on one tmp file (a torn write would
    # install a corrupt derivative forever)
    lock = _get_lin_lock(sha)
    with lock:
        if dest.exists():  # loser of the lock wait: winner already built it
            return dest
        tmp = dest.with_suffix(".tmp")
        try:
            with pikepdf.open(original) as pdf:
                pdf.save(tmp, linearize=True)
            _validate_linearized(tmp, sha)  # torn/failed build must never install
            tmp.replace(dest)  # atomic: a crash never leaves a partial derivative
        except Exception:
            tmp.unlink(missing_ok=True)
            return None
        return dest


def _validate_linearized(path: Path, sha: str) -> None:
    """Sanity-check a freshly built derivative before it becomes cacheable.
    The linearized bytes differ from the original (that's the point), so the
    check is only that pikepdf certifies it linearized — a torn/failed build
    must never install."""
    import pikepdf

    with pikepdf.open(path) as pdf:
        if not pdf.is_linearized:
            raise ValueError("save(linearize=True) did not linearize")


def store_file(tmp: Path, sha: str, ext: str) -> tuple[Path, bool]:
    """Move tmp file into the store; no-op if content already present.
    Returns (dest, created)."""
    dest = book_path(sha, ext)
    if not dest.exists():
        shutil.move(str(tmp), dest)
        return dest, True
    return dest, False


def write_bytes_atomic(dest: Path, data: bytes) -> None:
    """Write bytes atomically via a thread-unique sibling temp file + os.replace()."""
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
