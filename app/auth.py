"""Auth: pbkdf2 password hashing, JWT bearer tokens, Basic-auth fallback (for OPDS apps)."""
import base64
import hashlib
import ipaddress
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import jwt
from fastapi import Depends, HTTPException, Request

from .db import DATA_DIR, conn
from .services import _ITERATIONS, hash_password, verify_password  # noqa: F401 (re-exported)

NO_PASSWORD_HASH = "!oidc"
_MAX_RATE_KEYS = 10_000
_RATE_BUCKETS: dict[tuple[str, str], list[float]] = {}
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


def _row_token_version(row) -> int:
    try:
        return int(row["token_version"])
    except (KeyError, IndexError, TypeError, ValueError):
        return 1


def _is_trusted_proxy_ip(host: str) -> bool:
    if os.getenv("BOOKPLATE_TRUST_PROXY") == "1":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if host != "unknown" and _is_trusted_proxy_ip(host):
        xff = request.headers.get("x-forwarded-for", "")
        last_valid = ""
        for raw_part in reversed(xff.split(",")):
            cand = raw_part.strip()
            if not cand:
                continue
            try:
                addr = ipaddress.ip_address(cand)
            except ValueError:
                break
            last_valid = str(addr)
            if not addr.is_loopback:
                return last_valid
        if last_valid:
            return last_valid
    return host


def check_rate_limit(bucket: str, key: str, limit: int, window_s: int) -> None:
    now = time.monotonic()
    bk = (bucket, key)
    hits = [t for t in _RATE_BUCKETS.get(bk, []) if now - t < window_s]
    if hits:
        _RATE_BUCKETS[bk] = hits
    else:
        _RATE_BUCKETS.pop(bk, None)
    if len(hits) >= limit:
        raise HTTPException(429, "too many authentication attempts — try again later")


def record_attempt(bucket: str, key: str, window_s: int) -> None:
    now = time.monotonic()
    bk = (bucket, key)
    hits = [t for t in _RATE_BUCKETS.get(bk, []) if now - t < window_s]
    hits.append(now)
    if bk not in _RATE_BUCKETS and len(_RATE_BUCKETS) >= _MAX_RATE_KEYS:
        _RATE_BUCKETS.pop(next(iter(_RATE_BUCKETS)), None)
    _RATE_BUCKETS[bk] = hits


def clear_attempts(bucket: str, key: str) -> None:
    _RATE_BUCKETS.pop((bucket, key), None)


def reset_rate_limits() -> None:
    _RATE_BUCKETS.clear()


def make_token(user_id: int, token_version: int | None = None) -> str:
    if token_version is None:
        with conn() as con:
            row = con.execute("SELECT token_version FROM users WHERE id=?", (user_id,)).fetchone()
        token_version = _row_token_version(row) if row else 1
    return jwt.encode(
        {"sub": str(user_id), "tv": int(token_version), "exp": int(time.time()) + 30 * 86400},
        _secret(),
    )


def session_user(token_str: str):
    """Return active user row for a valid session JWT, or None."""
    if not token_str:
        return None
    try:
        payload = jwt.decode(token_str, _secret(), algorithms=["HS256"])
        user_id = int(payload["sub"])
        tok_ver = int(payload.get("tv", 1))
    except Exception:
        return None
    with conn() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row or row["status"] != "active" or tok_ver != _row_token_version(row):
        return None
    return row


def make_api_token() -> tuple[str, str]:
    """External-tool bearer token: raw `bp_…` shown once, sha256 hash stored."""
    raw = "bp_" + secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode()).hexdigest()


def token_prefix(raw_token: str) -> str:
    """Short non-secret display prefix for identifying a stored API token."""
    return (raw_token or "")[:10]


def revoke_user_tokens(user_id: int, *, con=None) -> int:
    """Delete all API tokens belonging to `user_id` and return count removed."""
    if con is None:
        with conn() as c:
            return c.execute("DELETE FROM api_tokens WHERE user_id=?", (user_id,)).rowcount
    return con.execute("DELETE FROM api_tokens WHERE user_id=?", (user_id,)).rowcount


def _parse_utc_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_api_token(
    raw_token: str,
    *,
    active_only: bool = True,
    user_id: int | None = None,
    con=None,
    touch: bool = True,
):
    """Resolve a raw `bp_` API token to its owning user row (or None)."""
    if not raw_token or not raw_token.startswith("bp_"):
        return None
    h = hashlib.sha256(raw_token.encode()).hexdigest()
    sql = "SELECT id, user_id, expires_at, last_used_at FROM api_tokens WHERE token_hash=?"
    params: list = [h]
    if user_id is not None:
        sql += " AND user_id=?"
        params.append(user_id)

    def _lookup(c):
        tok = c.execute(sql, params).fetchone()
        if not tok:
            return None
        exp = _parse_utc_ts(tok["expires_at"])
        if exp is not None and exp <= datetime.now(timezone.utc):
            return None
        row = c.execute("SELECT * FROM users WHERE id=?", (tok["user_id"],)).fetchone()
        if not row:
            return None
        if active_only and row["status"] != "active":
            return None
        if touch:
            now_dt = datetime.now(timezone.utc)
            last_used = _parse_utc_ts(tok["last_used_at"])
            if last_used is None or (now_dt - last_used).total_seconds() >= 60:
                c.execute(
                    "UPDATE api_tokens SET last_used_at=? WHERE id=?",
                    (now_dt.strftime("%Y-%m-%d %H:%M:%S"), tok["id"]),
                )
        return row

    if con is None:
        with conn() as c:
            return _lookup(c)
    return _lookup(con)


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
    ip = client_ip(request)
    check_rate_limit("basic_fail", ip, 10, 300)
    try:
        user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
    except Exception:
        record_attempt("basic_fail", ip, 300)
        return None
    # same normalization as the JSON login path: OPDS clients may send any case
    with conn() as con:
        row = con.execute("SELECT * FROM users WHERE username=?",
                          (user.strip().lower(),)).fetchone()
        if not row:
            record_attempt("basic_fail", ip, 300)
            return None
        if verify_password(pw, row["password_hash"]):
            clear_attempts("basic_fail", ip)
            _reject_inactive(row)
            return row
        if pw.startswith("bp_"):
            if resolve_api_token(pw, active_only=False, user_id=row["id"], con=con):
                clear_attempts("basic_fail", ip)
                _reject_inactive(row)
                return row
    record_attempt("basic_fail", ip, 300)
    return None


def current_user(request: Request):
    """Bearer JWT/API token, Basic auth (takes precedence over ambient cookies), or `session` cookie."""
    token_str = ""
    header = request.headers.get("Authorization", "")
    hdrs = None if request.headers.get("x-requested-with") else {"WWW-Authenticate": "Basic"}
    if header.startswith("Bearer "):
        token_str = header[7:]
        if token_str.startswith("bp_"):  # API token (external tools / MCP clients)
            row = resolve_api_token(token_str, active_only=False)
            if not row:
                raise HTTPException(401, "invalid token")
            _reject_inactive(row)
            return row
    elif header.startswith("Basic "):
        user = _user_from_basic(request)
        if user:
            return user
        raise HTTPException(401, "invalid credentials", headers=hdrs)
    elif request.cookies.get("session"):
        token_str = request.cookies["session"]
    if token_str:
        try:
            payload = jwt.decode(token_str, _secret(), algorithms=["HS256"])
            user_id = int(payload["sub"])
            tok_ver = int(payload.get("tv", 1))
        except Exception:
            raise HTTPException(401, "invalid token")
        with conn() as con:
            row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(401, "user not found")
        _reject_inactive(row)
        if tok_ver != _row_token_version(row):
            raise HTTPException(401, "session revoked")
        return row
    raise HTTPException(401, "unauthenticated", headers=hdrs)


UserDep = Depends(current_user)


def admin_required(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "admin only")
    return user


AdminDep = Depends(admin_required)
