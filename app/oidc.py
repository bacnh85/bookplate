"""OpenID Connect 1.0 (Authorization Code + PKCE S256) Relying Party for Pocket ID."""
import base64
import hashlib
import ipaddress
import os
import secrets
import sqlite3
import time
from urllib.parse import urlencode, urlparse

import httpx
import jwt
from fastapi import Request

from . import settings
from .auth import NO_PASSWORD_HASH
from .kindle import normalize_email

ALLOWED_ALGS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "EdDSA")
_CACHE_TTL = 3600
_STATE_TTL = 600
_STATE_MAX = 1000

_discovery_cache: dict[str, tuple[float, dict]] = {}
_jwks_cache: dict[str, tuple[float, list[dict]]] = {}
_states: dict[str, dict] = {}


class OidcError(Exception):
    """User-facing OIDC authentication or configuration error."""


class OidcPendingError(Exception):
    """Newly provisioned SSO user is awaiting admin approval."""


def clear_cache() -> None:
    """Drop cached discovery and JWKS metadata (called when OIDC settings change)."""
    _discovery_cache.clear()
    _jwks_cache.clear()


def configured() -> bool:
    return (
        settings.get("oidc.enabled") == "1"
        and bool(settings.get("oidc.issuer").strip())
        and bool(settings.get("oidc.client_id").strip())
    )


def display_name() -> str:
    return settings.get("oidc.display_name", "Pocket ID").strip() or "Pocket ID"


def local_login_allowed() -> bool:
    if os.getenv("BOOKPLATE_ALLOW_LOCAL_LOGIN") == "1":
        return True
    return not (configured() and settings.get("oidc.disable_local_login") == "1")


def public_config() -> dict:
    return {
        "oidc_enabled": configured(),
        "oidc_name": display_name(),
        "local_login": local_login_allowed(),
        "registration": settings.get("registration", "approval"),
    }


def _is_trusted_proxy(request: Request) -> bool:
    if os.getenv("BOOKPLATE_TRUST_PROXY") == "1":
        return True
    host = request.client.host if request.client else ""
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _forwarded_proto(request: Request) -> str:
    if not _is_trusted_proxy(request):
        return ""
    raw = request.headers.get("x-forwarded-proto", "")
    proto = raw.split(",")[0].strip().lower()
    return proto if proto in ("http", "https") else ""


def is_https(request: Request) -> bool:
    proto = _forwarded_proto(request)
    if proto:
        return proto == "https"
    return request.url.scheme == "https"


def build_redirect_uri(request: Request) -> str:
    public_url = settings.get("oidc.public_url").strip()
    if public_url:
        return f"{public_url.rstrip('/')}/api/auth/oidc/callback"
    if _is_trusted_proxy(request):
        xf_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if xf_host:
            proto = _forwarded_proto(request) or request.url.scheme
            return f"{proto}://{xf_host}/api/auth/oidc/callback"
    return f"{str(request.base_url).rstrip('/')}/api/auth/oidc/callback"


def _validate_http_url(url: str, label: str) -> str:
    clean = url.strip().rstrip("/")
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise OidcError(f"invalid {label}: must be an http(s) URL")
    return clean


async def fetch_discovery(issuer: str, force: bool = False) -> dict:
    base = _validate_http_url(issuer, "issuer URL")
    now = time.monotonic()
    if not force:
        cached = _discovery_cache.get(base)
        if cached and now < cached[0]:
            return cached[1]
    url = f"{base}/.well-known/openid-configuration"
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
            r = await cx.get(url)
    except httpx.HTTPError as e:
        raise OidcError(f"could not reach OIDC discovery endpoint: {e}") from e
    if r.status_code != 200:
        raise OidcError(f"OIDC discovery returned HTTP {r.status_code}")
    try:
        doc = r.json()
    except ValueError as e:
        raise OidcError("OIDC discovery did not return valid JSON") from e
    for req_key in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(doc.get(req_key), str) or not doc[req_key]:
            raise OidcError(f"OIDC discovery missing '{req_key}'")
    if doc["issuer"].rstrip("/") != base.rstrip("/"):
        raise OidcError("OIDC discovery issuer mismatch")
    _discovery_cache[base] = (now + _CACHE_TTL, doc)
    return doc


async def fetch_jwks(jwks_uri: str, force: bool = False) -> list[dict]:
    _validate_http_url(jwks_uri, "JWKS URI")
    now = time.monotonic()
    if not force:
        cached = _jwks_cache.get(jwks_uri)
        if cached and now < cached[0]:
            return cached[1]
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
            r = await cx.get(jwks_uri)
    except httpx.HTTPError as e:
        raise OidcError(f"could not reach JWKS endpoint: {e}") from e
    if r.status_code != 200:
        raise OidcError(f"JWKS endpoint returned HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError as e:
        raise OidcError("JWKS endpoint did not return valid JSON") from e
    keys = data.get("keys")
    if not isinstance(keys, list) or not keys:
        raise OidcError("JWKS response contains no signing keys")
    _jwks_cache[jwks_uri] = (now + _CACHE_TTL, keys)
    return keys


async def test_connection(issuer: str | None = None) -> dict:
    target = (issuer if issuer is not None else settings.get("oidc.issuer")).strip()
    if not target:
        raise OidcError("issuer URL is required")
    doc = await fetch_discovery(target, force=True)
    keys = await fetch_jwks(doc["jwks_uri"], force=True)
    return {
        "ok": True,
        "issuer": doc["issuer"],
        "authorization_endpoint": doc["authorization_endpoint"],
        "token_endpoint": doc["token_endpoint"],
        "jwks_keys": len(keys),
        "algorithms": doc.get("id_token_signing_alg_values_supported", []),
    }


def _prune_states(now: float) -> None:
    expired = [k for k, v in _states.items() if now >= v["exp"]]
    for k in expired:
        _states.pop(k, None)
    while len(_states) >= _STATE_MAX:
        oldest = next(iter(_states))
        _states.pop(oldest, None)


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def begin_auth(
    request: Request,
    mode: str = "login",
    link_user_id: int | None = None,
) -> tuple[str, str]:
    if not configured():
        raise OidcError("SSO is not configured")
    issuer = settings.get("oidc.issuer").strip()
    client_id = settings.get("oidc.client_id").strip()
    doc = await fetch_discovery(issuer)
    redirect_uri = build_redirect_uri(request)

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = _pkce_challenge(code_verifier)
    cookie_token = hashlib.sha256(state.encode()).hexdigest()

    raw_scopes = settings.get("oidc.scopes", "openid profile email groups").split()
    scopes = list(dict.fromkeys(["openid", *[s for s in raw_scopes if s]]))

    now = time.monotonic()
    _prune_states(now)
    _states[state] = {
        "exp": now + _STATE_TTL,
        "nonce": nonce,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "mode": mode,
        "link_user_id": link_user_id,
        "cookie_token": cookie_token,
    }

    params = urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })
    sep = "&" if "?" in doc["authorization_endpoint"] else "?"
    return f"{doc['authorization_endpoint']}{sep}{params}", cookie_token


def consume_state(state: str, cookie_token: str | None) -> dict:
    if not state:
        raise OidcError("missing OIDC state")
    entry = _states.pop(state, None)
    if not entry or time.monotonic() >= entry["exp"]:
        raise OidcError("SSO login session expired — please try again")
    if not cookie_token or not secrets.compare_digest(entry["cookie_token"], cookie_token):
        raise OidcError("invalid SSO session state")
    return entry


async def exchange_code(
    discovery: dict,
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict:
    client_id = settings.get("oidc.client_id").strip()
    client_secret = settings.get("oidc.client_secret")
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    auth = None
    if client_secret:
        methods = discovery.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if "client_secret_basic" in methods:
            auth = (client_id, client_secret)
        else:
            data["client_id"] = client_id
            data["client_secret"] = client_secret
    else:
        data["client_id"] = client_id

    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
            r = await cx.post(discovery["token_endpoint"], data=data, auth=auth)
    except httpx.HTTPError as e:
        raise OidcError(f"token exchange failed: {e}") from e

    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200:
        detail = body.get("error_description") or body.get("error") or f"HTTP {r.status_code}"
        raise OidcError(f"token exchange failed: {detail}")
    if not isinstance(body, dict) or not body.get("id_token"):
        raise OidcError("token response missing id_token")
    return body


def _match_jwk(keys: list[dict], kid: str | None, alg: str) -> dict | None:
    if kid:
        for k in keys:
            if k.get("kid") == kid:
                return k
        return None
    kty = "RSA" if alg.startswith("RS") else "EC" if alg.startswith("ES") else "OKP"
    candidates = [
        k for k in keys
        if k.get("use", "sig") == "sig" and k.get("kty") == kty
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(keys) == 1:
        return keys[0]
    return None


async def verify_id_token(
    id_token: str,
    discovery: dict,
    client_id: str,
    expected_nonce: str,
) -> dict:
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as e:
        raise OidcError(f"invalid ID token header: {e}") from e
    alg = header.get("alg")
    if alg not in ALLOWED_ALGS:
        raise OidcError(f"unsupported ID token signing algorithm: {alg or 'none'}")
    kid = header.get("kid")

    keys = await fetch_jwks(discovery["jwks_uri"])
    jwk = _match_jwk(keys, kid, alg)
    if jwk is None:
        keys = await fetch_jwks(discovery["jwks_uri"], force=True)
        jwk = _match_jwk(keys, kid, alg)
    if jwk is None:
        raise OidcError("no matching signing key found in JWKS")

    try:
        signing_key = jwt.PyJWK.from_dict(jwk).key
        claims = jwt.decode(
            id_token,
            signing_key,
            algorithms=[alg],
            audience=client_id,
            issuer=discovery["issuer"],
            leeway=60,
            options={"require": ["exp", "sub", "iss", "aud"]},
        )
    except jwt.PyJWTError as e:
        raise OidcError(f"ID token verification failed: {e}") from e

    nonce = str(claims.get("nonce") or "")
    if not nonce or not secrets.compare_digest(nonce, expected_nonce):
        raise OidcError("ID token nonce mismatch")
    return claims


async def fetch_userinfo(discovery: dict, access_token: str, expected_sub: str) -> dict:
    endpoint = discovery.get("userinfo_endpoint")
    if not endpoint or not access_token:
        return {}
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as cx:
            r = await cx.get(endpoint, headers={"Authorization": f"Bearer {access_token}"})
        if r.status_code != 200:
            return {}
        info = r.json()
    except (httpx.HTTPError, ValueError):
        return {}
    if not isinstance(info, dict):
        return {}
    if "sub" in info and str(info["sub"]) != expected_sub:
        raise OidcError("userinfo subject mismatch")
    return info


def merge_claims(id_claims: dict, userinfo: dict) -> dict:
    merged = dict(id_claims)
    for key in ("preferred_username", "email", "name"):
        if not merged.get(key) and userinfo.get(key):
            merged[key] = userinfo[key]
    if "email_verified" not in merged and "email_verified" in userinfo:
        merged["email_verified"] = userinfo["email_verified"]
    if "groups" not in merged and isinstance(userinfo.get("groups"), list):
        merged["groups"] = userinfo["groups"]
    return merged


def _safe_email(raw: str) -> str:
    try:
        return normalize_email(raw)
    except ValueError:
        return ""


def _backfill_email(con: sqlite3.Connection, row: sqlite3.Row, email: str) -> sqlite3.Row:
    """Populate users.email from OIDC only when currently blank."""
    safe = _safe_email(email)
    if safe and not (row["email"] if "email" in row.keys() else ""):
        con.execute("UPDATE users SET email=? WHERE id=? AND email=''", (safe, row["id"]))
        return con.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
    return row


def _check_user_status(row: sqlite3.Row) -> None:
    if row["status"] == "pending":
        raise OidcPendingError("account awaiting admin approval")
    if row["status"] == "disabled":
        raise OidcError("account disabled")


def _sync_role(con: sqlite3.Connection, row: sqlite3.Row, admin_group: str, in_admin_group: bool) -> sqlite3.Row:
    if not admin_group:
        return row
    if in_admin_group and row["role"] != "admin":
        con.execute("UPDATE users SET role='admin' WHERE id=?", (row["id"],))
        return con.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
    if not in_admin_group and row["role"] == "admin":
        others = con.execute(
            "SELECT COUNT(*) c FROM users WHERE role='admin' AND status='active' AND id != ?",
            (row["id"],),
        ).fetchone()["c"]
        if others > 0:
            con.execute("UPDATE users SET role='user' WHERE id=?", (row["id"],))
            return con.execute("SELECT * FROM users WHERE id=?", (row["id"],)).fetchone()
    return row


def resolve_user(
    con: sqlite3.Connection,
    issuer: str,
    claims: dict,
    mode: str = "login",
    link_user_id: int | None = None,
) -> sqlite3.Row:
    sub = str(claims["sub"])
    email = str(claims.get("email") or "").strip().lower()
    email_verified = bool(claims.get("email_verified"))
    preferred_username = str(claims.get("preferred_username") or "").strip().lower()
    raw_groups = claims.get("groups")
    groups = {str(g) for g in raw_groups} if isinstance(raw_groups, list) else set()

    allowed_raw = settings.get("oidc.allowed_group").strip()
    if allowed_raw:
        allowed = {g.strip() for g in allowed_raw.split(",") if g.strip()}
        if allowed and not (groups & allowed):
            raise OidcError("your account is not in an allowed group")

    admin_group = settings.get("oidc.admin_group").strip()
    in_admin_group = bool(admin_group and admin_group in groups)

    if mode == "link":
        if link_user_id is None:
            raise OidcError("missing link target user")
        target = con.execute("SELECT * FROM users WHERE id=?", (link_user_id,)).fetchone()
        if not target or target["status"] != "active":
            raise OidcError("account is not active")
        existing = con.execute(
            "SELECT * FROM oidc_identities WHERE issuer=? AND sub=?",
            (issuer, sub),
        ).fetchone()
        if existing:
            if existing["user_id"] != link_user_id:
                raise OidcError("this SSO account is already linked to another Bookplate user — ask an admin to unlink it in Admin → Users")
            if email and existing["email"] != email:
                con.execute("UPDATE oidc_identities SET email=? WHERE id=?", (email, existing["id"]))
            return _backfill_email(con, target, email)
        con.execute(
            "INSERT INTO oidc_identities(user_id, issuer, sub, email) VALUES(?,?,?,?)",
            (link_user_id, issuer, sub, email),
        )
        return _backfill_email(con, target, email)

    # 1. Existing linked identity
    ident = con.execute(
        "SELECT * FROM oidc_identities WHERE issuer=? AND sub=?",
        (issuer, sub),
    ).fetchone()
    if ident:
        row = con.execute("SELECT * FROM users WHERE id=?", (ident["user_id"],)).fetchone()
        if not row:
            raise OidcError("linked user not found")
        if email and ident["email"] != email:
            con.execute("UPDATE oidc_identities SET email=? WHERE id=?", (email, ident["id"]))
        _check_user_status(row)
        row = _backfill_email(con, row, email)
        return _sync_role(con, row, admin_group, in_admin_group)

    # 2. Optional auto-link for pre-existing local accounts
    auto_link = settings.get("oidc.auto_link", "off")
    matched = None
    if auto_link == "email" and email and email_verified:
        email_matches = con.execute(
            "SELECT * FROM users WHERE LOWER(email)=?", (email,)
        ).fetchall()
        if len(email_matches) > 1:
            raise OidcError(
                "multiple accounts share this email — sign in locally and link SSO in Settings"
            )
        if len(email_matches) == 1:
            matched = email_matches[0]
        else:
            matched = con.execute("SELECT * FROM users WHERE username=?", (email,)).fetchone()
    elif auto_link == "username":
        lookup = preferred_username or (email if email_verified else "")
        if lookup:
            matched = con.execute("SELECT * FROM users WHERE username=?", (lookup,)).fetchone()

    if matched is not None:
        already = con.execute(
            "SELECT 1 FROM oidc_identities WHERE user_id=? AND issuer=?",
            (matched["id"], issuer),
        ).fetchone()
        if not already:
            _check_user_status(matched)
            con.execute(
                "INSERT INTO oidc_identities(user_id, issuer, sub, email) VALUES(?,?,?,?)",
                (matched["id"], issuer, sub, email),
            )
            matched = _backfill_email(con, matched, email)
            return _sync_role(con, matched, admin_group, in_admin_group)

    # 3. Provisioning new user
    provision_mode = settings.get("oidc.provision_mode", "auto")
    if provision_mode == "existing_only":
        raise OidcError("no Bookplate account is linked to this SSO identity")

    candidate = preferred_username or email or f"oidc_{sub[:12].lower()}"
    if con.execute("SELECT 1 FROM users WHERE username=?", (candidate,)).fetchone():
        raise OidcError(
            f"username '{candidate}' already exists — sign in locally and link SSO in Settings"
        )

    status = "pending" if provision_mode == "approval" else "active"
    role = "admin" if in_admin_group else "user"
    try:
        cur = con.execute(
            "INSERT INTO users(username, email, password_hash, role, status) VALUES(?,?,?,?,?)",
            (candidate, _safe_email(email), NO_PASSWORD_HASH, role, status),
        )
    except sqlite3.IntegrityError as e:
        raise OidcError(
            f"username '{candidate}' already exists — sign in locally and link SSO in Settings"
        ) from e

    uid = cur.lastrowid
    con.execute(
        "INSERT INTO oidc_identities(user_id, issuer, sub, email) VALUES(?,?,?,?)",
        (uid, issuer, sub, email),
    )
    if status == "pending":
        raise OidcPendingError("account created — waiting for admin approval")
    return con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
