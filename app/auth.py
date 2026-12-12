"""Auth: pbkdf2 password hashing, JWT bearer tokens, Basic-auth fallback (for OPDS apps)."""
import base64
import hashlib
import os
import secrets
import time
from pathlib import Path

import jwt
from fastapi import Depends, HTTPException, Request

from .db import DATA_DIR, conn

_ITERATIONS = 200_000
NO_PASSWORD_HASH = "!oidc"
# legacy location (repo-root data/) — migrated to DATA_DIR on first use so
# BOOKPLATE_DATA_DIR deployments keep their secret on the managed volume
_LEGACY_SECRET = Path(__file__).resolve().parent.parent / "data" / ".secret"
_SECRET_FILE = DATA_DIR / ".secret"


def _secret() -> str:
    if not _SECRET_FILE.exists() and _SECRET_FILE != _LEGACY_SECRET \
            and _LEGACY_SECRET.exists():
        _SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(_LEGACY_SECRET.read_text().strip())
    if _SECRET_FILE.exists():
        os.chmod(_SECRET_FILE, 0o600)  # heal perms of files created by older versions
        return _SECRET_FILE.read_text().strip()
    s = secrets.token_hex(32)
    _SECRET_FILE.parent.mkdir(exist_ok=True)
    try:
        fd = os.open(_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(s)
    except FileExistsError:  # racing first boot — use the winner's secret
        return _SECRET_FILE.read_text().strip()
    return s


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, _ITERATIONS)
    return f"{salt.hex()}:{dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split(":")
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), _ITERATIONS)
    return secrets.compare_digest(dk.hex(), dk_hex)


def make_token(user_id: int) -> str:
    return jwt.encode(
        {"sub": str(user_id), "exp": int(time.time()) + 30 * 86400}, _secret()
    )


def session_user(token_str: str):
    """Return active user row for a valid session JWT, or None."""
    if not token_str:
        return None
    try:
        payload = jwt.decode(token_str, _secret(), algorithms=["HS256"])
        user_id = int(payload["sub"])
    except Exception:
        return None
    with conn() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row or row["status"] != "active":
        return None
    return row


def make_api_token() -> tuple[str, str]:
    """External-tool bearer token: raw `bp_…` shown once, sha256 hash stored."""
    raw = "bp_" + secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode()).hexdigest()


def _reject_inactive(row) -> None:
    """Pending/disabled accounts are locked out everywhere (JWT, cookie, OPDS Basic)."""
    if row["status"] == "pending":
        raise HTTPException(403, "account awaiting admin approval")
    if row["status"] == "disabled":
        raise HTTPException(403, "account disabled")


def has_password(row) -> bool:
    """True when the account has a real PBKDF2 hash (False for SSO-only '!oidc' accounts)."""
    pw_hash = row["password_hash"] or ""
    return ":" in pw_hash


def _user_from_basic(request: Request):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return None
    try:
        user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
    except Exception:
        return None
    # same normalization as the JSON login path: OPDS clients may send any case
    with conn() as con:
        row = con.execute("SELECT * FROM users WHERE username=?",
                          (user.strip().lower(),)).fetchone()
        if not row:
            return None
        if verify_password(pw, row["password_hash"]):
            _reject_inactive(row)
            return row
        if not has_password(row) and pw.startswith("bp_"):
            h = hashlib.sha256(pw.encode()).hexdigest()
            if con.execute(
                "SELECT 1 FROM api_tokens WHERE user_id=? AND token_hash=?",
                (row["id"], h),
            ).fetchone():
                _reject_inactive(row)
                return row
    return None


def current_user(request: Request):
    """Bearer JWT header, `session` cookie (set at login, used by <img>/OPDS), or Basic auth."""
    token_str = ""
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        token_str = header[7:]
        if token_str.startswith("bp_"):  # API token (external tools / MCP clients)
            h = hashlib.sha256(token_str.encode()).hexdigest()
            row = conn().execute(
                "SELECT u.* FROM api_tokens t JOIN users u ON u.id=t.user_id "
                "WHERE t.token_hash=?", (h,)).fetchone()
            if not row:
                raise HTTPException(401, "invalid token")
            _reject_inactive(row)
            return row
    elif request.cookies.get("session"):
        token_str = request.cookies["session"]
    if token_str:
        try:
            payload = jwt.decode(token_str, _secret(), algorithms=["HS256"])
            user_id = int(payload["sub"])
        except Exception:
            raise HTTPException(401, "invalid token")
        row = conn().execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(401, "user not found")
        _reject_inactive(row)
        return row
    user = _user_from_basic(request)
    if user:
        return user
    raise HTTPException(401, "unauthenticated", headers={"WWW-Authenticate": "Basic"})


UserDep = Depends(current_user)


def admin_required(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "admin only")
    return user


AdminDep = Depends(admin_required)
