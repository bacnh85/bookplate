"""Bookplate API — FastAPI + SQLite/FTS5 + content-addressed store."""
import asyncio
import base64
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode, urlparse

from fastapi import BackgroundTasks, Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from . import ai, broadcast, collections, db, download_queue, errors, ingest_watch, ingestion, kindle, library, metadata, notebook, oidc, reading_activity, services, settings, sharing, shelf_matcher
from .assets import AssetDelivery
from .sources import SourceConfigError, SourceError, SourceQuotaExhausted, SourceUnavailable, libgen_source, parse_size, registry, zlib_source
from .sources.libgen import DEFAULT_MIRRORS as LIBGEN_DEFAULT_MIRRORS, validate_mirror_urls
from .auth import (
    AdminDep,
    UserDep,
    check_rate_limit,
    clear_attempts,
    client_ip,
    has_password,
    hash_password,
    make_api_token,
    make_token,
    record_attempt,
    revoke_user_tokens,
    session_user,
    token_prefix,
    verify_password,
)
from .kindle import KindleError, normalize_email, smtp_ready, send as kindle_send
from .storage import cover_path, ensure_linearized
from .routers import broadcast as broadcast_router
from .routers import goals as goals_router
from .routers import journal as journal_router
from .routers import kobo as kobo_router
from .routers import koreader as koreader_router
from .routers import metadata_tools as metadata_tools_router
from .routers import notebook as notebook_router
from .routers import opds as opds_router
from .routers import ops as ops_router
from .routers import reader_tools as reader_tools_router
from .routers import sharing as sharing_router
from .routers import smart_shelves as smart_shelves_router
from .webfetch import MAX_COVER_BYTES, fetch_bytes

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
TMP_DIR = db.DATA_DIR / "tmp"
MAX_UPLOAD_BYTES = int(os.getenv("BOOKPLATE_MAX_UPLOAD_MB", "250")) * 1024 * 1024
_ALLOWED_COVER_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "svg"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    now_ts = time.time()
    if TMP_DIR.is_dir():  # sweep orphaned temp files left >24h by crashed uploads/jobs
        for p in TMP_DIR.iterdir():
            try:
                if p.is_file() and now_ts - p.stat().st_mtime > 86400:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    with db.conn() as con:  # resume jobs a previous process left mid-flight
        con.execute("UPDATE download_jobs SET status='queued', next_attempt_at=NULL "
                    "WHERE status IN ('downloading','processing')")
    broadcast.recover_interrupted_broadcasts()
    zlib_source.hydrate_quotas()
    ko_backfill = asyncio.create_task(asyncio.to_thread(ingestion.backfill_koreader_md5, None, limit=5000))
    workers = [
        asyncio.create_task(download_worker(src.id, round_robin=src.has_quota))
        for src in registry.all()
    ]
    poller = asyncio.create_task(zlib_source.run_quota_poller())
    watcher = asyncio.create_task(ingest_watch.ingest_watcher())
    bc_worker = asyncio.create_task(broadcast.broadcast_worker())
    # the mounted MCP app's session manager needs its lifespan run explicitly —
    # FastAPI only runs the root app's lifespan, not mounted sub-apps'
    async with mcp.session_manager.run():
        yield
    bc_worker.cancel()
    watcher.cancel()
    poller.cancel()
    ko_backfill.cancel()
    for w in workers:
        w.cancel()
    with suppress(asyncio.CancelledError):
        await bc_worker
    with suppress(asyncio.CancelledError):
        await watcher
    with suppress(asyncio.CancelledError):
        await poller
    with suppress(asyncio.CancelledError):
        await ko_backfill
    for w in workers:
        with suppress(asyncio.CancelledError):
            await w


app = FastAPI(title="Bookplate", lifespan=lifespan)

_DOMAIN_ERROR_STATUS = (
    (errors.NotFoundError, 404),
    (errors.ForbiddenError, 403),
    (errors.ValidationError, 400),
    (errors.ConflictError, 409),
    (errors.GoneError, 410),
    (errors.UnavailableError, 503),
)


@app.exception_handler(errors.DomainError)
async def _handle_domain_error(_request: Request, exc: errors.DomainError) -> JSONResponse:
    status = 400
    for exc_cls, code in _DOMAIN_ERROR_STATUS:
        if isinstance(exc, exc_cls):
            status = code
            break
    return JSONResponse({"detail": exc.detail}, status_code=status)


db.init()
TMP_DIR.mkdir(exist_ok=True)
# MCP server for external agents (token-authed) - mounted after db.init so the
# tools can reach a live DB; wrapped in the bp_-token auth middleware.
# One raw Starlette route: MCP clients hit exactly /mcp, and a Mount would not
# match the bare path (only /mcp/<rest>); it must precede the static mount.
from starlette.routing import Route  # noqa: E402
from .mcp_server import mcp, mcp_app  # noqa: E402


class _McpExact:
    """ASGI wrapper (Starlette Route needs an app instance, not a function):
    re-scopes the bare /mcp path so the inner app sees its '/' route."""

    async def __call__(self, scope, receive, send):
        scope = dict(scope, root_path=scope.get("root_path", "") + "/mcp", path="/")
        await mcp_app(scope, receive, send)


app.router.routes.append(Route("/mcp", _McpExact(), methods=["GET", "POST", "DELETE"]))


# ---------- auth ----------

class Credentials(BaseModel):
    username: str
    password: str
    email: str = ""


def _parse_optional_email(raw: str) -> str:
    try:
        return normalize_email(raw)
    except ValueError as e:
        raise HTTPException(400, str(e))


def _index_script_hashes() -> str:
    try:
        src = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    except OSError:
        return ""
    hashes = []
    for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", src, re.S | re.I):
        digest = hashlib.sha256(m.group(1).encode("utf-8")).digest()
        hashes.append(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
    return " ".join(hashes)


_INDEX_SCRIPT_CSP = _index_script_hashes()
_READER_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' blob: data:; "
    "img-src 'self' blob: data:; font-src 'self' blob: data:; media-src 'self' blob: data:; "
    "connect-src 'self' blob: data:; frame-src 'self' blob:; worker-src 'self'; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
)


@app.middleware("http")
async def csrf_middleware(request: Request, call_next):
    if (
        request.method in ("POST", "PUT", "PATCH", "DELETE")
        and request.url.path.startswith("/api/")
        and not request.headers.get("authorization")
        and request.cookies.get("session")
        and request.url.path not in ("/api/auth/login", "/api/auth/register")
    ):
        has_xhr = bool(request.headers.get("x-requested-with"))
        sfs = request.headers.get("sec-fetch-site", "").lower()
        origin = request.headers.get("origin", "")
        origin_ok = False
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            req_host = (request.headers.get("host") or "").lower()
            pub_url = settings.get("oidc.public_url").strip()
            pub_host = urlparse(pub_url).netloc.lower() if pub_url else ""
            origin_ok = bool(origin_host and origin_host in (req_host, pub_host))
        if not (has_xhr or sfs in ("same-origin", "none") or origin_ok):
            return JSONResponse({"detail": "CSRF check failed"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    path = request.url.path
    if "content-security-policy" not in resp.headers and path not in ("/docs", "/redoc", "/openapi.json") and not path.startswith("/docs/"):
        if path == "/reader.html":
            resp.headers["Content-Security-Policy"] = _READER_CSP
        elif path in ("/", "/index.html"):
            script_src = f"'self' {_INDEX_SCRIPT_CSP}".strip()
            resp.headers["Content-Security-Policy"] = (
                f"default-src 'self'; script-src {script_src}; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: https: http:; font-src 'self'; connect-src 'self'; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
            )
    return resp


@app.get("/api/auth/config")
def auth_config():
    return oidc.public_config()


@app.post("/api/auth/register")
def register(c: Credentials, request: Request = None):
    if not oidc.local_login_allowed():
        raise HTTPException(403, "local password login is disabled")
    if request is not None:
        ip = client_ip(request)
        check_rate_limit("register", ip, 5, 900)
        record_attempt("register", ip, 900)
    u = c.username.strip().lower()
    if not u or len(c.password) < 6:
        raise HTTPException(400, "username and password (>=6 chars) required")
    if settings.get("registration", "approval") == "closed":
        raise HTTPException(403, "registration is closed")
    email = _parse_optional_email(c.email)
    with db.conn() as con:
        try:
            con.execute(
                "INSERT INTO users(username, email, password_hash, role, status) VALUES(?,?,?,?,?)",
                (u, email, hash_password(c.password), "user", "pending"))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "username already registered")
    return {"status": "pending"}  # an admin approves before first login


@app.post("/api/auth/login")
def login(c: Credentials, response: Response, request: Request = None):
    if not oidc.local_login_allowed():
        raise HTTPException(403, "local password login is disabled")
    u = c.username.strip().lower()
    ip = client_ip(request) if request is not None else ""
    if request is not None:
        check_rate_limit("login_ip", ip, 30, 300)
        check_rate_limit("login_user", f"{ip}:{u}", 10, 300)
    with db.conn() as con:
        row = con.execute(
            "SELECT * FROM users WHERE username=?", (u,)).fetchone()
    if not row or not verify_password(c.password, row["password_hash"]):
        if request is not None:
            record_attempt("login_ip", ip, 300)
            record_attempt("login_user", f"{ip}:{u}", 300)
        raise HTTPException(401, "invalid credentials")
    if request is not None:
        clear_attempts("login_user", f"{ip}:{u}")
    if row["status"] == "pending":
        raise HTTPException(403, "account awaiting admin approval")
    if row["status"] == "disabled":
        raise HTTPException(403, "account disabled")
    token = make_token(row["id"])
    _set_session(response, token, request)
    return {"token": token}


@app.post("/api/auth/session")
def auth_session(request: Request):
    """Check whether the HttpOnly session cookie is valid without exposing the JWT."""
    cookie_tok = request.cookies.get("session", "")
    row = session_user(cookie_tok)
    return {"authenticated": bool(row)}


@app.post("/api/auth/logout")
def auth_logout(response: Response, request: Request = None):
    response.delete_cookie(
        "session",
        path="/",
        samesite="lax",
        httponly=True,
        secure=oidc.is_https(request) if request else False,
    )
    return {"ok": True}


class LogoutAllReq(BaseModel):
    revoke_tokens: bool = False


@app.post("/api/auth/logout-all")
def auth_logout_all(
    response: Response,
    req: LogoutAllReq | None = None,
    user=UserDep,
    request: Request = None,
):
    revoke_tokens = bool(req and req.revoke_tokens)
    revoked_api = 0
    revoked_kobo = 0
    with db.conn() as con:
        con.execute("UPDATE users SET token_version=token_version+1 WHERE id=?", (user["id"],))
        if revoke_tokens:
            revoked_api = revoke_user_tokens(user["id"], con=con)
            revoked_kobo = con.execute(
                "DELETE FROM kobo_tokens WHERE user_id=?", (user["id"],)
            ).rowcount
    services.log_audit(
        user,
        "user.logout_all",
        f"user:{user['id']}",
        f"revoke_tokens={int(revoke_tokens)} api={revoked_api} kobo={revoked_kobo}",
    )
    response.delete_cookie(
        "session",
        path="/",
        samesite="lax",
        httponly=True,
        secure=oidc.is_https(request) if request else False,
    )
    return {
        "ok": True,
        "revoked_api_count": revoked_api,
        "revoked_kobo_count": revoked_kobo,
    }


class ChangePasswordReq(BaseModel):
    current_password: str = Field(default="", max_length=256)
    new_password: str = Field(max_length=256)


@app.post("/api/auth/password")
def auth_change_password(req: ChangePasswordReq, request: Request, response: Response, user=UserDep):
    """Self-service password update: rate-limited, requires current password if set,
    rotates token_version to invalidate other sessions, and re-issues caller's cookie."""
    if len(req.new_password) < 6:
        raise HTTPException(400, "new password must be at least 6 characters")
    ip = client_ip(request)
    rate_key = f"{ip}:{user['id']}"
    check_rate_limit("pw_change", rate_key, 10, 300)
    with db.conn() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        if not row:
            _raise404()
        if has_password(row) and not verify_password(req.current_password, row["password_hash"]):
            record_attempt("pw_change", rate_key, 300)
            raise HTTPException(401, "current password is incorrect")
        clear_attempts("pw_change", rate_key)
        con.execute("UPDATE users SET password_hash=?, token_version=token_version+1 WHERE id=?",
                    (hash_password(req.new_password), user["id"]))
        tv = con.execute("SELECT token_version FROM users WHERE id=?", (user["id"],)).fetchone()["token_version"]
    services.log_audit(user, "user.password_change", f"user:{user['id']}")
    _set_session(response, make_token(user["id"], tv), request)
    return {"ok": True}


def _set_session(response: Response, token: str, request: Request | None = None) -> None:
    """Cookie fallback so <img>/OPDS clients authenticate without headers."""
    response.set_cookie(
        "session",
        token,
        httponly=True,
        samesite="lax",
        secure=oidc.is_https(request) if request else False,
        max_age=30 * 86400,
    )


def _oidc_redirect(params: dict[str, str], request: Request) -> RedirectResponse:
    resp = RedirectResponse("/?" + urlencode(params), status_code=302)
    resp.delete_cookie("oidc_state", path="/", samesite="lax", httponly=True)
    return resp


@app.get("/api/auth/oidc/login")
async def oidc_login(request: Request):
    try:
        auth_url, cookie_token = await oidc.begin_auth(request, mode="login")
    except oidc.OidcError as e:
        return _oidc_redirect({"sso_error": str(e)}, request)
    resp = RedirectResponse(auth_url, status_code=302)
    resp.set_cookie(
        "oidc_state",
        cookie_token,
        httponly=True,
        samesite="lax",
        secure=oidc.is_https(request),
        max_age=600,
    )
    return resp


@app.post("/api/auth/oidc/link")
async def oidc_link_start(request: Request, response: Response, user=UserDep):
    try:
        auth_url, cookie_token = await oidc.begin_auth(
            request, mode="link", link_user_id=user["id"]
        )
    except oidc.OidcError as e:
        raise HTTPException(400, str(e))
    response.set_cookie(
        "oidc_state",
        cookie_token,
        httponly=True,
        samesite="lax",
        secure=oidc.is_https(request),
        max_age=600,
    )
    return {"url": auth_url}


@app.delete("/api/auth/oidc/link")
def oidc_unlink_self(user=UserDep):
    if not has_password(user):
        raise HTTPException(409, "set a local password before unlinking SSO")
    with db.conn() as con:
        cur = con.execute("DELETE FROM oidc_identities WHERE user_id=?", (user["id"],))
    if cur.rowcount:
        services.log_audit(user, "user.oidc.unlink", f"user:{user['id']}")
    return {"ok": True}


@app.get("/api/auth/oidc/callback")
async def oidc_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
):
    if error:
        return _oidc_redirect({"sso_error": error_description or error}, request)
    mode = "login"
    try:
        st = oidc.consume_state(state, request.cookies.get("oidc_state"))
        mode = st.get("mode", "login")
        if not code:
            raise oidc.OidcError("missing authorization code")
        issuer = settings.get("oidc.issuer").strip()
        client_id = settings.get("oidc.client_id").strip()
        doc = await oidc.fetch_discovery(issuer)
        tok = await oidc.exchange_code(doc, code, st["redirect_uri"], st["code_verifier"])
        claims = await oidc.verify_id_token(tok["id_token"], doc, client_id, st["nonce"])
        if tok.get("access_token"):
            userinfo = await oidc.fetch_userinfo(doc, tok["access_token"], str(claims["sub"]))
            claims = oidc.merge_claims(claims, userinfo)
        with db.conn() as con:
            user = oidc.resolve_user(
                con,
                doc["issuer"],
                claims,
                mode=mode,
                link_user_id=st.get("link_user_id"),
            )
    except oidc.OidcPendingError as e:
        return _oidc_redirect({"sso_ok": str(e)}, request)
    except oidc.OidcError as e:
        params = {"sso_error": str(e)}
        if mode == "link":
            params["tab"] = "sso"
        return _oidc_redirect(params, request)

    if mode == "link":
        services.log_audit(user, "user.oidc.link", f"user:{user['id']}", doc["issuer"])
        return _oidc_redirect({"sso": "linked"}, request)

    token = make_token(user["id"])
    resp = _oidc_redirect({"sso": "1"}, request)
    _set_session(resp, token, request)
    return resp


@app.get("/api/me")
def me(user=UserDep):
    devices = kindle.list_devices(user["id"])
    with db.conn() as con:
        oidc_linked = bool(
            con.execute("SELECT 1 FROM oidc_identities WHERE user_id=? LIMIT 1", (user["id"],)).fetchone()
        )
    return {"id": user["id"], "username": user["username"],
            "email": user["email"] if "email" in user.keys() else "",
            "timezone": (user["timezone"] if "timezone" in user.keys() and user["timezone"] else "UTC"),
            "broadcast_kindle_opt_out": bool(user["broadcast_kindle_opt_out"]) if "broadcast_kindle_opt_out" in user.keys() else False,
            "role": user["role"], "status": user["status"],
            "has_password": has_password(user),
            "oidc_linked": oidc_linked,
            "oidc_enabled": oidc.configured(),
            "oidc_name": oidc.display_name(),
            "smtp_ready": smtp_ready(),
            "kindle_from": kindle.sender_address(),
            "kindle": bool(smtp_ready() and devices), "devices": devices,
            "sources": {"zlib": zlib_source.enabled,
                        "libgen": libgen_source.enabled,
                        "zlib_domain": (
                            str(enabled[0]["domain"] or "")
                            if (enabled := zlib_source.enabled_accounts())
                            else ""
                        ),
                        "libgen_mirrors": libgen_source.mirrors(),
                        "ai": ai.ai_enabled(),
                        "items": registry.describe()}}


class EmailReq(BaseModel):
    email: str = ""


@app.put("/api/me/email")
def update_my_email(req: EmailReq, user=UserDep):
    email = _parse_optional_email(req.email)
    with db.conn() as con:
        con.execute("UPDATE users SET email=? WHERE id=?", (email, user["id"]))
    services.log_audit(user, "user.email.update", f"user:{user['id']}", "set" if email else "cleared")
    return {"ok": True, "email": email}


class BroadcastPrefsReq(BaseModel):
    kindle_opt_out: bool


@app.put("/api/me/broadcast-preferences")
def update_my_broadcast_preferences(req: BroadcastPrefsReq, user=UserDep):
    val = 1 if req.kindle_opt_out else 0
    with db.conn() as con:
        con.execute("UPDATE users SET broadcast_kindle_opt_out=? WHERE id=?", (val, user["id"]))
    services.log_audit(
        user,
        "user.broadcast_prefs.update",
        f"user:{user['id']}",
        f"kindle_opt_out={val}",
    )
    return {"ok": True, "kindle_opt_out": bool(val)}


class TimezoneReq(BaseModel):
    timezone: str = Field(min_length=1, max_length=64)


@app.put("/api/me/timezone")
def update_my_timezone(req: TimezoneReq, user=UserDep):
    tz = reading_activity.set_user_timezone(user["id"], req.timezone)
    return {"ok": True, "timezone": tz}


# ---------- kindle devices (per-user) ----------


class DeviceReq(BaseModel):
    label: str = ""
    email: str
    is_default: bool = False


class DeviceUpdateReq(BaseModel):
    label: str | None = None
    is_default: bool | None = None


@app.get("/api/kindle/devices")
def kindle_devices(user=UserDep):
    return kindle.list_devices(user["id"])


@app.post("/api/kindle/devices")
def kindle_device_add(req: DeviceReq, user=UserDep):
    return kindle.add_device(user["id"], req.email, label=req.label, is_default=req.is_default)


@app.patch("/api/kindle/devices/{device_id}")
def kindle_device_update(device_id: int, req: DeviceUpdateReq, user=UserDep):
    return kindle.update_device(
        user["id"],
        device_id,
        label=req.label,
        is_default=req.is_default,
    )


@app.delete("/api/kindle/devices/{device_id}")
def kindle_device_delete(device_id: int, user=UserDep):
    return kindle.delete_device(user["id"], device_id)


# ---------- books ----------


@app.get("/api/books")
def list_books(
    q: str = "",
    limit: int = 0,
    offset: int = 0,
    group_editions: int = 0,
    response: Response = None,
    user=UserDep,
):
    rows, total = library.list_books(
        user["id"],
        q=q,
        limit=limit,
        offset=offset,
        group_editions=bool(group_editions),
    )
    if total is not None and response is not None:
        response.headers["X-Total-Count"] = str(total)
    return rows


@app.get("/api/books/{book_id}")
def get_book(book_id: int, user=UserDep):
    return library.get_book(user["id"], book_id)


class ProgressReq(BaseModel):
    cfi: str = Field(default="", max_length=512)  # real CFIs are <200 chars
    pct: int
    session_minutes: float | None = Field(default=None, ge=0, le=1440)
    duration_sec: float | None = Field(default=None, ge=0, le=86400)
    client_ts: str | None = Field(default=None, max_length=64)


@app.put("/api/books/{book_id}/progress")
def put_progress(
    book_id: int,
    req: ProgressReq,
    user=UserDep,
    background_tasks: BackgroundTasks = None,
):
    """Reading position sync from the reader. Per-user; upsert. A forward jump
    also logs a reading session — delegated to reading_activity."""
    result = reading_activity.record_progress(
        user["id"],
        book_id,
        req.pct,
        cfi=req.cfi,
        locator_mode="replace",
        session_minutes=req.session_minutes,
        duration_sec=req.duration_sec,
        client_ts=req.client_ts,
    )
    journal_router.schedule_scrobble(background_tasks, result.scrobble)
    return {"ok": True, "updated_at": result.updated_at}


@app.get("/api/stats")
def get_stats(user=UserDep):
    return reading_activity.get_reading_stats(user["id"])


class AnnotationReq(BaseModel):
    cfi: str = Field(min_length=1, max_length=512)
    text: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=5000)
    color: str = Field(default="yellow", pattern="^(yellow|green|blue|red|under)$")
    kind: str = Field(default="highlight", pattern="^(highlight|underline|bookmark)$")
    shared: bool = False
    tags: str = Field(default="", max_length=500)
    client_id: str | None = Field(default=None, min_length=1, max_length=128)
    client_ts: str | None = Field(default=None, max_length=64)


class AnnotationPatch(BaseModel):
    note: str | None = Field(default=None, max_length=5000)
    color: str | None = Field(default=None, pattern="^(yellow|green|blue|red|under)$")
    kind: str | None = Field(default=None, pattern="^(highlight|underline|bookmark)$")
    shared: bool | None = None
    tags: str | None = Field(default=None, max_length=500)
    favorited: bool | None = None
    review_state: str | None = Field(default=None, pattern="^(active|archived)$")
    client_ts: str | None = Field(default=None, max_length=64)


@app.get("/api/books/{book_id}/annotations")
def list_annotations(book_id: int, user=UserDep, include_shared: int = 0):
    return notebook.list_annotations(user["id"], book_id, include_shared=include_shared)


@app.post("/api/books/{book_id}/annotations", status_code=201)
def create_annotation(book_id: int, req: AnnotationReq, user=UserDep):
    return notebook.create_annotation(
        user["id"],
        book_id,
        cfi=req.cfi,
        text=req.text,
        note=req.note,
        color=req.color,
        kind=req.kind,
        shared=req.shared,
        tags=req.tags,
        client_id=req.client_id,
        client_ts=req.client_ts,
    )


@app.patch("/api/annotations/{aid}")
def update_annotation(aid: int, req: AnnotationPatch, user=UserDep):
    return notebook.update_annotation(
        user["id"],
        aid,
        note=req.note,
        color=req.color,
        kind=req.kind,
        shared=req.shared,
        tags=req.tags,
        favorited=req.favorited,
        review_state=req.review_state,
        client_ts=req.client_ts,
    )


@app.delete("/api/annotations/{aid}")
def delete_annotation(aid: int, user=UserDep, client_ts: str | None = None):
    return notebook.delete_annotation(user["id"], aid, client_ts=client_ts)


def _raise404():
    raise HTTPException(404, "not found")


@app.get("/api/annotations/export.md")
def export_annotations(book_id: int | None = None, format: str = "markdown", user=UserDep):
    """Notes as a Markdown download — one book or the whole shelf."""
    fmt = "obsidian" if format == "obsidian" else "markdown"
    res = notebook.export_annotations(user["id"], book_id=book_id, format=fmt)
    return Response(
        content=res.body,
        media_type=res.media_type,
        headers={"Content-Disposition": f'attachment; filename="{res.filename}"'},
    )


@app.get("/api/annotations/export.json")
def export_annotations_json(book_id: int | None = None, user=UserDep):
    """Annotations as a Readwise-compatible JSON object ({\"highlights\": [...]})."""
    res = notebook.export_annotations(user["id"], book_id=book_id, format="json")
    return {"highlights": res.items}


class BookMetaReq(BaseModel):
    status: str | None = Field(default=None, pattern="^(want|reading|read|dnf)$")
    rating: float | None = Field(default=None, ge=0, le=5)
    started_at: str | None = Field(default=None, max_length=32)
    finished_at: str | None = Field(default=None, max_length=32)
    review: str | None = Field(default=None, max_length=8000)
    tags: str | None = Field(default=None, max_length=1000)
    reread_count: int | None = Field(default=None, ge=0, le=500)

    @field_validator("rating")
    @classmethod
    def _check_half_star(cls, v: float | None) -> float | None:
        return services.validate_half_star(v)

    @field_validator("started_at", "finished_at")
    @classmethod
    def _check_iso_date(cls, v: str | None) -> str | None:
        return services.validate_iso_date(v)


@app.put("/api/books/{book_id}/meta")
def put_book_meta(
    book_id: int,
    req: BookMetaReq,
    user=UserDep,
    background_tasks: BackgroundTasks = None,
):
    """Per-user read status, rating, and journal fields. Updates only fields
    explicitly passed so clients can clear fields independently."""
    allowed = set(reading_activity.META_FIELDS)
    fields = req.model_fields_set & allowed
    kwargs = {f: getattr(req, f) for f in fields}
    res = reading_activity.update_book_meta(user["id"], book_id, **kwargs)
    journal_router.schedule_scrobble(background_tasks, res.scrobble)
    if req.model_fields_set <= {"status", "rating"}:
        return {"status": res.meta["status"], "rating": res.meta["rating"]}
    return res.meta


@asynccontextmanager
async def _stage_upload(file: UploadFile, ext: str):
    fd, name = tempfile.mkstemp(dir=ingestion.tmp_dir(), suffix=f".{ext}")
    os.close(fd)  # mkstemp leaks an fd if the int is discarded
    tmp = Path(name)
    try:
        total = 0
        with open(tmp, "wb") as f:
            while chunk := await file.read(1 << 20):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        413,
                        f"file exceeds maximum upload size ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB)",
                    )
                f.write(chunk)
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


@app.post("/api/books")
async def upload(file: UploadFile = File(...), user=UserDep):
    ext = ingestion.validate_extension(file.filename or "")
    async with _stage_upload(file, ext) as tmp:
        book, dup, restored = await ingestion.ingest_path_with_status(tmp, file.filename or "", "upload", user["id"])
        similar = [] if dup else ingestion.find_similar_books(user["id"], book["id"], book["title"])
        return {"book": book, "duplicate": dup, "restored": restored, "similar": similar}


@app.post("/api/books/{book_id}/replace")
async def replace_book(book_id: int, file: UploadFile = File(...), user=UserDep):
    """Upload a revised book file to replace an owned shelf book, migrating owned
    collections, journal metadata, and reading logs, and moving the old copy to Trash."""
    ingestion.ensure_owned_book(user["id"], book_id)
    ext = ingestion.validate_extension(file.filename or "")
    async with _stage_upload(file, ext) as tmp:
        return await ingestion.replace_book_from_path(
            user["id"], book_id, tmp, file.filename or "", source="upload"
        )


@app.get("/api/books/{book_id}/file")
async def book_file(book_id: int, dl: int = 0, reader: int = 0, embed_meta: int = 0, user=UserDep):
    prepared = await asyncio.to_thread(
        library.prepare_book_download,
        user["id"],
        book_id,
        embed_meta=bool(embed_meta),
        use_title_filename=bool(dl),
    )
    dispo = "attachment" if dl else "inline"
    dl_name = prepared.filename
    path = prepared.path
    b = prepared.book
    if prepared.embedded_bytes is not None:
        return Response(
            prepared.embedded_bytes,
            media_type="application/epub+zip",
            headers={
                "Content-Disposition": f'{dispo}; filename="{dl_name}"',
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )
    # reader=1: prefer a linearized PDF derivative (regenerable cache keyed by
    # the original sha — identity/dedupe/OPDS always see the original bytes).
    # Build on miss off the event loop; corrupt/encrypted PDFs fall back.
    # Failed builds are negative-cached so a shared corrupt PDF can't be mined
    # for CPU by re-requesting it (retry after _LIN_FAIL_TTL).
    if reader and b["ext"] == "pdf":
        sha = b["sha256"]
        failed_at = _LIN_FAILED.get(sha)
        now = time.monotonic()
        if failed_at and now - failed_at < _LIN_FAIL_TTL:
            lin = None  # recently failed — don't burn CPU again
        else:
            lin = await asyncio.to_thread(ensure_linearized, path, sha)
            if lin is None:
                if len(_LIN_FAILED) >= 500:
                    expired = [k for k, t in _LIN_FAILED.items() if now - t >= _LIN_FAIL_TTL]
                    for k in expired:
                        del _LIN_FAILED[k]
                    while len(_LIN_FAILED) >= 500:
                        _LIN_FAILED.pop(next(iter(_LIN_FAILED)))
                _LIN_FAILED[sha] = now
            else:
                _LIN_FAILED.pop(sha, None)
        if lin:
            path = lin
    return FileResponse(
        path,
        filename=dl_name,
        headers={
            "Content-Disposition": f'{dispo}; filename="{dl_name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


@app.get("/api/books/{book_id}/cover")
def book_cover(book_id: int, user=UserDep):
    with db.conn() as con:
        if not services.book_visible(con, user["id"], book_id):
            _raise404()
        b = con.execute("SELECT sha256, cover_ext FROM books WHERE id=?", (book_id,)).fetchone()
    if not b["cover_ext"] or b["cover_ext"].lower() not in _ALLOWED_COVER_EXTS:
        raise HTTPException(404, "no cover")
    path = cover_path(b["sha256"], b["cover_ext"], mkdir=False)
    if not path.exists():
        raise HTTPException(404, "no cover")
    return FileResponse(
        path,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
        },
    )


@app.delete("/api/books/{book_id}")
def remove_book(book_id: int, user=UserDep, trash: int = 0):
    return library.remove_book(user["id"], book_id, trash=bool(trash))


# ---------- API tokens (external tools / MCP clients; per-user bearer) ----------

class TokenReq(BaseModel):
    label: str = ""
    expires_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: str | None = Field(default=None, max_length=64)


def _normalize_token_expiry(expires_days: int | None, expires_at: str | None) -> str | None:
    now = datetime.now(timezone.utc)
    if expires_days is not None:
        return (now + timedelta(days=int(expires_days))).strftime("%Y-%m-%d %H:%M:%S")
    if expires_at is None or not expires_at.strip():
        return None
    raw = expires_at.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as e:
        raise HTTPException(400, "invalid expires_at timestamp") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if dt <= now:
        raise HTTPException(400, "expires_at must be in the future")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@app.post("/api/tokens")
def token_create(req: TokenReq, user=UserDep):
    label = req.label.strip()[:80]
    expires_at = _normalize_token_expiry(req.expires_days, req.expires_at)
    raw, token_hash = make_api_token()
    prefix = token_prefix(raw)
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO api_tokens(user_id, token_hash, token_prefix, label, expires_at) VALUES(?,?,?,?,?)",
            (user["id"], token_hash, prefix, label, expires_at),
        )
        created = con.execute(
            "SELECT created_at FROM api_tokens WHERE id=?", (cur.lastrowid,)
        ).fetchone()["created_at"]
    services.log_audit(
        user,
        "user.token.create",
        f"token:{cur.lastrowid}",
        f"prefix={prefix} label={label} expires_at={expires_at or 'never'}",
    )
    return {
        "token": raw,
        "id": cur.lastrowid,
        "label": label,
        "token_prefix": prefix,
        "created_at": created,
        "last_used_at": None,
        "expires_at": expires_at,
    }


@app.get("/api/tokens")
def token_list(user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            "SELECT id, label, token_prefix, created_at, last_used_at, expires_at FROM api_tokens WHERE user_id=? ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/tokens/{token_id}")
def token_delete(token_id: int, user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT token_prefix, label FROM api_tokens WHERE id=? AND user_id=?",
            (token_id, user["id"]),
        ).fetchone()
        if not row:
            _raise404()
        con.execute("DELETE FROM api_tokens WHERE id=? AND user_id=?", (token_id, user["id"]))
    services.log_audit(
        user,
        "user.token.revoke",
        f"token:{token_id}",
        f"prefix={row['token_prefix'] or ''} label={row['label'] or ''}",
    )
    return {"ok": True}


class ShareReq(BaseModel):
    username: str


@app.post("/api/books/{book_id}/share")
def share_book(book_id: int, req: ShareReq, user=UserDep):
    return sharing.share_book(user["id"], book_id, req.username)


@app.get("/api/books/{book_id}/shares")
def list_book_shares(book_id: int, user=UserDep):
    return sharing.list_book_shares(user, book_id)


@app.delete("/api/books/{book_id}/shares/{target_user_id}")
def revoke_book_share(book_id: int, target_user_id: int, user=UserDep):
    return sharing.revoke_book_share(user, book_id, target_user_id)


class BulkBooksReq(BaseModel):
    book_ids: list[int] = Field(min_length=1, max_length=200)
    action: str = Field(pattern="^(status|delete|collection_add|collection_remove|tag_add|tag_remove|remetadata|group)$")
    status: str | None = Field(default=None, pattern="^(want|reading|read|dnf)$")
    collection_id: int | None = None
    tag: str | None = Field(default=None, max_length=200)


@app.post("/api/books/bulk")
def bulk_books(
    req: BulkBooksReq,
    user=UserDep,
    background_tasks: BackgroundTasks = None,
):
    ids = list(dict.fromkeys(req.book_ids))
    if req.action == "group":
        if len(ids) < 2:
            raise HTTPException(400, "select at least two books to link as editions")
        linked = 0
        for other_id in ids[1:]:
            try:
                library.group_books(user, ids[0], other_id)
                linked += 1
            except (errors.NotFoundError, errors.ForbiddenError):
                continue
        return {"ok": True, "affected": linked + 1 if linked else 0}
    if req.action == "remetadata":
        affected = 0
        for bid in ids:
            try:
                asyncio.run(ingestion.remetadata_book(user, bid))
                affected += 1
            except (errors.NotFoundError, errors.ForbiddenError):
                continue
        return {"ok": True, "affected": affected}
    target_tags: list[str] = []
    if req.action in ("tag_add", "tag_remove"):
        norm_in = services.normalize_tags(req.tag or "")
        if not norm_in:
            raise HTTPException(400, "tag is required")
        target_tags = [t.strip() for t in norm_in.split(",") if t.strip()]
    unlink_targets: list[Path] = []
    scrobbles: list[reading_activity.ScrobblePayload] = []
    affected = 0
    with db.conn() as con:
        col = None
        if req.action in ("collection_add", "collection_remove"):
            if req.collection_id is None:
                raise HTTPException(400, "collection_id is required")
            col = collections.editable_collection(con, req.collection_id, user["id"])
        for bid in ids:
            if req.action == "status":
                try:
                    res = reading_activity.update_book_meta(
                        user["id"], bid, status=req.status, con=con
                    )
                except reading_activity.BookNotVisibleError:
                    continue
                affected += 1
                if res.scrobble is not None:
                    scrobbles.append(res.scrobble)
            elif req.action in ("tag_add", "tag_remove"):
                if not services.book_visible(con, user["id"], bid):
                    continue
                row = con.execute(
                    "SELECT tags FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (user["id"], bid),
                ).fetchone()
                cur_norm = services.normalize_tags(row["tags"] if row else "")
                cur_list = [t.strip() for t in cur_norm.split(",") if t.strip()] if cur_norm else []
                if req.action == "tag_add":
                    seen = {t.lower() for t in cur_list}
                    for t in target_tags:
                        if t.lower() not in seen:
                            cur_list.append(t)
                            seen.add(t.lower())
                else:
                    drop = {t.lower() for t in target_tags}
                    cur_list = [t for t in cur_list if t.lower() not in drop]
                try:
                    res = reading_activity.update_book_meta(
                        user["id"], bid, tags=", ".join(cur_list), con=con
                    )
                except reading_activity.BookNotVisibleError:
                    continue
                affected += 1
                if res.scrobble is not None:
                    scrobbles.append(res.scrobble)
            elif req.action == "collection_add":
                if not services.book_visible(con, user["id"], bid):
                    continue
                if col["user_id"] != user["id"] and not services.book_visible(con, col["user_id"], bid):
                    raise HTTPException(403, "only books accessible to the collection owner can be added")
                con.execute("INSERT OR IGNORE INTO collection_books(collection_id, book_id) VALUES(?,?)",
                            (req.collection_id, bid))
                affected += 1
            elif req.action == "collection_remove":
                cur = con.execute(
                    "DELETE FROM collection_books WHERE collection_id=? AND book_id=?",
                    (req.collection_id, bid),
                )
                if cur.rowcount:
                    affected += 1
            elif req.action == "delete":
                try:
                    unlink_targets.extend(
                        services.soft_or_hard_remove_book(con, bid, user["id"], trash=True)
                    )
                except errors.NotFoundError:
                    continue
                affected += 1
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    for sc in scrobbles:
        journal_router.schedule_scrobble(background_tasks, sc)
    return {"ok": True, "affected": affected}


# ---------- book metadata / cover management (owner or admin only) ----------

META_FIELDS = services.META_FIELDS
LOCKABLE_FIELDS = services.LOCKABLE_FIELDS
parse_locked_fields = services.parse_locked_fields


class BookPatch(BaseModel):
    title: str | None = None
    authors: str | None = None
    categories: str | None = None
    year: int | None = None
    description: str | None = None
    language: str | None = None
    isbn: str | None = None
    series: str | None = None
    series_index: float | None = None


class RemetaReq(BaseModel):
    query: str = ""
    force: bool = False


class CoverReq(BaseModel):
    force: bool = False


@app.get("/api/series")
def list_series(user=UserDep):
    """Visible books grouped by series, ordered by series name then index."""
    return library.list_series(user["id"])


@app.patch("/api/books/{book_id}")
def update_book(book_id: int, req: BookPatch, user=UserDep):
    raw_fields = {k: getattr(req, k) for k in req.model_fields_set}
    return ingestion.patch_book_metadata(user, book_id, raw_fields)


@app.post("/api/books/{book_id}/remetadata")
async def remetadata_book(book_id: int, req: RemetaReq, user=UserDep):
    return await ingestion.remetadata_book(user, book_id, query=req.query, force=req.force)


@app.post("/api/books/{book_id}/cover")
async def refetch_cover(
    book_id: int,
    force: bool = False,
    req: Annotated[CoverReq | None, Body()] = None,
    user=UserDep,
):
    eff_force = bool(force or (req.force if req is not None else False))
    return await ingestion.refetch_book_cover(user, book_id, force=eff_force)


@app.put("/api/books/{book_id}/cover")
async def upload_book_cover(book_id: int, file: UploadFile = File(...), user=UserDep):
    """Upload a custom raster cover image (PNG/JPEG/WebP/GIF, <= 5 MB)."""
    with db.conn() as con:
        services.editable_book(con, book_id, user)
    buf = bytearray()
    while chunk := await file.read(1 << 16):
        buf += chunk
        if len(buf) > MAX_COVER_BYTES:
            raise HTTPException(413, f"cover exceeds maximum size ({MAX_COVER_BYTES // (1024 * 1024)} MB)")
    return await ingestion.upload_book_cover(user, book_id, bytes(buf), max_bytes=MAX_COVER_BYTES)


# ---------- collections (per-user shelves of visible books) ----------

class CollectionReq(BaseModel):
    name: str


class BookIdReq(BaseModel):
    book_id: int


@app.get("/api/collections")
def list_collections(user=UserDep, book_id: int | None = None, editable_only: int = 0):
    """book_id optional: adds a `member` flag so the UI can render
    add-to-collection checkboxes without per-collection probes."""
    return collections.list_collections(
        user["id"],
        book_id=book_id,
        editable_only=bool(editable_only),
    )


@app.post("/api/collections")
def create_collection(req: CollectionReq, user=UserDep):
    return collections.create_collection(user["id"], req.name)


@app.patch("/api/collections/{collection_id}")
def rename_collection(collection_id: int, req: CollectionReq, user=UserDep):
    return collections.rename_collection(user["id"], collection_id, req.name)


@app.delete("/api/collections/{collection_id}")
def delete_collection(collection_id: int, user=UserDep):
    return collections.delete_collection(user["id"], collection_id)


@app.get("/api/collections/{collection_id}")
def get_collection(collection_id: int, user=UserDep):
    return collections.get_collection(user["id"], collection_id)


@app.post("/api/collections/{collection_id}/books")
def collection_add_book(collection_id: int, req: BookIdReq, user=UserDep):
    return collections.add_book_to_collection(user["id"], collection_id, req.book_id)


@app.delete("/api/collections/{collection_id}/books/{book_id}")
def collection_remove_book(collection_id: int, book_id: int, user=UserDep):
    return collections.remove_book_from_collection(user["id"], collection_id, book_id)


class KindleSendReq(BaseModel):
    device_id: int


@app.post("/api/books/{book_id}/send-to-kindle")
def send_to_kindle(book_id: int, req: KindleSendReq, user=UserDep):
    try:
        return kindle.send_book_to_device(user["id"], book_id, req.device_id, sender=kindle_send)
    except KindleError as e:
        raise HTTPException(502, str(e))


# ---------- book store sources (Z-Library, LibGen, pluggable registry) ----------

def _mark_shelf_rows(user_id: int, results: list[dict]) -> list[dict]:
    """Cross-check visible library books by zlib_id, lowercase md5, or
    shelf_matcher (ISBN / title+author) so uploads and cross-source editions
    show 'On shelf ✓' with their shelf book_id."""
    if not results:
        return results
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.id, b.title, b.norm_title, b.authors, b.isbn,
                       b.zlib_id, b.md5
                FROM books b
                WHERE b.id IN ({services.visible_book_ids_sql('?')})
                ORDER BY b.id ASC""",
            (user_id, user_id, user_id),
        ).fetchall()
    if not rows:
        return results
    by_zid: dict[str, int] = {}
    by_md5: dict[str, int] = {}
    shelf_dicts: list[dict] = []
    for row in rows:
        d = dict(row)
        shelf_dicts.append(d)
        if d.get("zlib_id"):
            by_zid.setdefault(str(d["zlib_id"]), d["id"])
        if d.get("md5"):
            by_md5.setdefault(str(d["md5"]).lower(), d["id"])
    index = shelf_matcher.build_shelf_index(shelf_dicts)
    for r in results:
        rid = str(r.get("id") or "").strip()
        bid = by_zid.get(rid) or by_md5.get(rid.lower())
        if bid is None:
            raw_isbn = r.get("isbn")
            isbns = [raw_isbn] if isinstance(raw_isbn, str) else (raw_isbn or ())
            if isinstance(raw_isbn, str) and "," in raw_isbn:
                isbns = [p.strip() for p in raw_isbn.split(",") if p.strip()]
            matched = shelf_matcher.match_book(
                index,
                isbns=isbns,
                title=str(r.get("name") or r.get("title") or ""),
                authors=str(r.get("authors") or ""),
            )
            if matched is not None:
                bid = matched["id"]
        if bid is not None:
            r["in_library"] = True
            r["book_id"] = bid
    return results


@app.get("/api/sources")
def list_sources(user=UserDep):
    return {"sources": registry.describe(), "default": registry.default_id()}


async def _search_source_response(user_id: int, coro):
    try:
        j = await coro
    except SourceConfigError as e:
        raise HTTPException(400, str(e))
    except SourceUnavailable as e:
        raise HTTPException(503, str(e))
    j["results"] = _mark_shelf_rows(user_id, j["results"])
    return j


@app.get("/api/sources/search")
async def sources_search_all(q: str, page: int = 1, ext: str = "", lang: str = "", user=UserDep):
    eff_ext = download_queue.check_queue_ext(ext)
    return await _search_source_response(
        user["id"],
        registry.search_all(q, count=25, page=page, ext=eff_ext, lang=lang.strip()),
    )


@app.get("/api/sources/queue")
def sources_queue_list(user=UserDep):
    return {"jobs": download_queue.list_queue(user["id"])}


@app.delete("/api/sources/queue")
def sources_queue_clear(status: str = "done", user=UserDep):
    return download_queue.clear_queue_jobs(user["id"], status)


@app.post("/api/sources/queue/retry-failed")
def sources_queue_retry_failed(user=UserDep):
    return download_queue.retry_all_failed(user["id"])


@app.delete("/api/sources/queue/{job_id}")
def sources_queue_remove(job_id: int, user=UserDep):
    return download_queue.remove_queue_job(user["id"], job_id)


@app.post("/api/sources/queue/{job_id}/cancel")
def sources_queue_cancel(job_id: int, user=UserDep):
    res = download_queue.cancel_queue_job(user["id"], job_id)
    task = _ACTIVE_JOB_TASKS.get(job_id)
    if task is not None and not task.done():
        task.cancel()
    return res


@app.post("/api/sources/queue/{job_id}/retry")
def sources_queue_retry(job_id: int, user=UserDep):
    return download_queue.retry_queue_job(user["id"], job_id)


@app.get("/api/sources/libgen/cover")
async def libgen_cover_proxy(url: str, full: int = 0, user=UserDep):
    """Proxy LibGen cover images with the required Referer header (LibGen serves
    HTTP 200 Content-Length: 0 to hotlinked browser requests). Host-restricted to
    configured/default LibGen mirrors."""
    fetched = await libgen_source.fetch_cover(url, prefer_full=bool(full))
    if not fetched:
        raise HTTPException(404, "cover not available")
    data, ext = fetched
    mime_map = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "webp": "image/webp", "gif": "image/gif"}
    return Response(
        data,
        media_type=mime_map.get(ext.lower(), "image/jpeg"),
        headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/sources/{source_id}/search")
async def source_search(source_id: str, q: str, page: int = 1, ext: str = "", lang: str = "", user=UserDep):
    adapter = registry.get(source_id)
    if adapter is None:
        raise HTTPException(404, f"unknown source '{source_id}'")
    eff_ext = download_queue.check_queue_ext(ext)
    count = 50 if adapter.id == "libgen" else 20
    return await _search_source_response(
        user["id"],
        adapter.search_page(q, count=count, page=page, ext=eff_ext, lang=lang.strip()),
    )


@app.get("/api/zlib/search")
async def zlib_search(q: str, page: int = 1, ext: str = "", lang: str = "", user=UserDep):
    return await _search_source_response(
        user["id"],
        zlib_source.search_page(
            q, count=20, page=page, ext=download_queue.check_queue_ext(ext), lang=lang.strip()
        ),
    )


@app.get("/api/zlib/limits")
async def zlib_limits(user=UserDep):
    """Aggregate pool view: users see remaining/allowed across all enabled
    accounts, not credentials. Cached quota only — no CLI spawns per view."""
    return zlib_source.quota_summary()


class ZlibQueueReq(BaseModel):
    id: str
    name: str = ""
    authors: str = ""
    cover: str = ""
    extension: str = ""
    size: str = ""
    isbn: str = ""
    year: str = ""
    language: str = ""
    publisher: str = ""
    description: str = ""


QueueReq = ZlibQueueReq


def _enqueue_source_job(source_id: str, req: ZlibQueueReq, user: dict):
    return download_queue.enqueue_for_source(
        user["id"],
        source_id,
        book_id=req.id,
        name=req.name,
        authors=req.authors,
        cover=req.cover,
        extension=req.extension,
        size=req.size,
        isbn=req.isbn,
        year=req.year,
        language=req.language,
        publisher=req.publisher,
        description=req.description,
    )


@app.post("/api/sources/{source_id}/queue")
def source_enqueue(source_id: str, req: ZlibQueueReq, user=UserDep):
    return _enqueue_source_job(source_id, req, user)


@app.post("/api/zlib/queue")
def zlib_enqueue(req: ZlibQueueReq, user=UserDep):
    return _enqueue_source_job("zlibrary", req, user)


@app.get("/api/zlib/queue")
def zlib_queue(user=UserDep):
    return {"jobs": download_queue.list_queue(user["id"])}


@app.delete("/api/zlib/queue")
def zlib_queue_clear(status: str = "done", user=UserDep):
    return download_queue.clear_queue_jobs(user["id"], status)


@app.post("/api/zlib/queue/retry-failed")
def zlib_queue_retry_failed(user=UserDep):
    return download_queue.retry_all_failed(user["id"])


@app.delete("/api/zlib/queue/{job_id}")
def zlib_queue_remove(job_id: int, user=UserDep):
    return download_queue.remove_queue_job(user["id"], job_id)


@app.post("/api/zlib/queue/{job_id}/cancel")
def zlib_queue_cancel(job_id: int, user=UserDep):
    res = download_queue.cancel_queue_job(user["id"], job_id)
    task = _ACTIVE_JOB_TASKS.get(job_id)
    if task is not None and not task.done():
        task.cancel()
    return res


@app.post("/api/zlib/queue/{job_id}/retry")
def zlib_queue_retry(job_id: int, user=UserDep):
    return download_queue.retry_queue_job(user["id"], job_id)


# ---------- AI assistant chat ----------

class ChatMessage(BaseModel):
    role: str
    content: str = Field(max_length=8000)


class ChatReq(BaseModel):
    messages: list[ChatMessage]


_AI_RATE: dict[int, list[float]] = {}

# linearize build failures (sha -> monotonic time): negative cache so corrupt or
# password-protected PDFs can't be re-mined for CPU on every reader=1 request
_LIN_FAILED: dict[str, float] = {}
_LIN_FAIL_TTL = 3600.0


def _ai_throttle(uid: int) -> bool:
    """Sliding window: 10 chats/min/user. In-memory, single process — a chat
    request costs the admin real money (paid completions + store searches)."""
    now = time.monotonic()
    if len(_AI_RATE) > 500:
        for k in [k for k, ts in _AI_RATE.items() if not ts or now - ts[-1] >= 60]:
            del _AI_RATE[k]
    hits = [t for t in _AI_RATE.get(uid, []) if now - t < 60]
    ok = len(hits) < 10
    if ok:
        hits.append(now)
    _AI_RATE[uid] = hits
    return ok


def _fmt_series_idx(idx) -> str:
    if idx is None:
        return ""
    f = float(idx)
    return str(int(f)) if f.is_integer() else str(f)


def _library_context(user_id: int) -> str:
    """Compact shelf snapshot for the system prompt: visible books (own + shared,
    same rule as /api/books), most recent first, capped at 200 lines, enriched
    with Series, Reading Status, Reading Progress, rating, Personal Tags,
    Collections, Wishlist, and Reading Goals."""
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.id, b.title, b.authors, b.categories, b.year, b.ext,
                       b.series, b.series_index,
                       m.status AS status, m.rating AS rating,
                       COALESCE(m.tags, '') AS tags, rp.pct AS progress_pct
               FROM books b
               LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
               LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
               WHERE b.id IN ({services.visible_book_ids_sql(':uid')})
               ORDER BY b.created_at DESC, b.id DESC LIMIT 200""",
            {"uid": user_id}).fetchall()
        total = con.execute(
            f"""SELECT COUNT(*) FROM books b WHERE b.id IN ({services.visible_book_ids_sql(':uid')})""",
            {"uid": user_id}).fetchone()[0]
        colls = con.execute(
            f"""SELECT c.id, c.name, COUNT(cb.book_id) AS n FROM collections c
               LEFT JOIN collection_books cb ON cb.collection_id=c.id
                    AND cb.book_id IN ({services.visible_book_ids_sql(':uid')})
               WHERE c.user_id=:uid GROUP BY c.id ORDER BY c.name COLLATE NOCASE""",
            {"uid": user_id}).fetchall()
        wishes = con.execute(
            """SELECT id, title, authors, series, series_index, notes
               FROM wishlist WHERE user_id=? ORDER BY id DESC LIMIT 50""",
            (user_id,)).fetchall()
        goals = reading_activity.get_reading_goals(user_id, con=con)

    lines = []
    for r in rows:
        base = (
            f"{r['id']}|{r['title']}"
            + (f" — {r['authors']}" if r["authors"] else "")
            + (
                f" {{{r['series']}"
                + (f" #{_fmt_series_idx(r['series_index'])}" if r["series_index"] is not None else "")
                + "}"
                if r["series"]
                else ""
            )
            + (f" [{r['categories']}]" if r["categories"] else "")
            + (f" ({r['year']})" if r["year"] else "")
            + (f" .{r['ext']}" if r["ext"] else "")
        )
        extras = []
        if r["status"]:
            extras.append(f"status={r['status']}")
        if r["progress_pct"] is not None:
            extras.append(f"{int(round(r['progress_pct']))}%")
        rating = services.normalize_rating(r["rating"])
        if rating is not None:
            r_str = str(int(rating)) if float(rating).is_integer() else str(rating)
            extras.append(f"{r_str}★")
        if r["tags"]:
            extras.append(f"tags:{r['tags']}")
        if extras:
            base += " | " + " ".join(extras)
        lines.append(base)

    coll_lines = [f"{c['id']}|{c['name']} ({c['n']} books)" for c in colls]
    wish_lines = []
    for w in wishes:
        wl = f"{w['id']}|{w['title']}"
        if w["authors"]:
            wl += f" — {w['authors']}"
        if w["series"]:
            idx = _fmt_series_idx(w["series_index"])
            wl += f" {{{w['series']}" + (f" #{idx}" if idx else "") + "}"
        if w["notes"]:
            wl += f" [{str(w['notes']).replace(chr(10), ' ')[:80]}]"
        wish_lines.append(wl)

    parts = []
    if lines:
        trunc = (
            f"\n(shelf truncated — showing the {len(lines)} most recent of {total}; "
            "use search_library for older books)"
            if total > len(lines) else ""
        )
        parts.append(
            "User's shelf (id|title — authors {series #n} [category] (year) .ext | status=% rating tags):\n"
            + "\n".join(lines) + trunc
        )
    else:
        parts.append("User's shelf is empty.")
    if coll_lines:
        parts.append("User's collections (id|name (count)):\n" + "\n".join(coll_lines))
    if wish_lines:
        parts.append("User's wishlist (id|title — authors {series #n} [notes]):\n" + "\n".join(wish_lines))
    goal_parts = []
    if goals["yearly_books"] > 0:
        goal_parts.append(
            f"{goals['finished_year']}/{goals['yearly_books']} books this year ({goals['yearly_pct']}%)"
        )
    elif goals["finished_year"] > 0:
        goal_parts.append(f"{goals['finished_year']} books finished this year")
    if goals["daily_minutes"] > 0:
        goal_parts.append(
            f"{goals['minutes_today']}/{goals['daily_minutes']} min today ({goals['daily_pct']}%)"
        )
    elif goals["minutes_today"] > 0:
        goal_parts.append(f"{goals['minutes_today']} min read today")
    if goal_parts:
        parts.append("Reading goals: " + "; ".join(goal_parts) + ".")
    return "\n\n".join(parts)


def _zlib_quota_exhausted() -> bool:
    adapter = registry.get("zlibrary")
    if adapter is None or not adapter.enabled or not adapter.has_quota:
        return False
    try:
        qsum = adapter.quota_summary()
    except Exception:
        return False
    accts = qsum.get("accounts") or []
    if not accts:
        return False
    known = [a.get("daily_remaining") for a in accts if isinstance(a.get("daily_remaining"), int)]
    return bool(known) and qsum.get("total_remaining", 0) <= 0


def _build_ai_chat_inputs(req: ChatReq, user_id: int):
    async def search_store(query: str, source: str | None = None,
                           ext: str = "", lang: str = "") -> list[dict] | dict:
        eff_ext = ext.strip().lower()
        eff_lang = lang.strip()
        raw_src = (source or "").strip().lower()
        if raw_src == "all":
            res = await registry.search_all(query, count=8, page=1, ext=eff_ext, lang=eff_lang)
            rows = _mark_shelf_rows(user_id, list(res.get("results") or []))
            if _zlib_quota_exhausted():
                return {
                    "results": rows[:8],
                    "note": "Z-Library daily quota is 0 remaining; prefer LibGen / no-quota alternatives.",
                }
            return rows[:8]
        src_id = raw_src or registry.default_id()
        adapter = registry.get(src_id)
        if adapter is None:
            raise SourceConfigError(f"unknown source '{src_id}'")
        if src_id == "zlibrary" and _zlib_quota_exhausted():
            lg = registry.get("libgen")
            if lg is not None and lg.enabled:
                rows = _mark_shelf_rows(
                    user_id,
                    await lg.search(query, count=8, ext=eff_ext, lang=eff_lang),
                )
                return {
                    "results": rows[:8],
                    "source": lg.id,
                    "fallback_from": "zlibrary",
                    "note": "Z-Library daily quota is 0 remaining; searched LibGen (no quota) instead.",
                }
        rows = await adapter.search(query, count=8, ext=eff_ext, lang=eff_lang)
        return _mark_shelf_rows(user_id, list(rows or []))

    def search_notebook(query: str, kind: str = "all") -> dict:
        return notebook.search_notebook_for_ai(user_id, query, kind=kind, limit=8)

    def search_library(query: str, status: str | None = None, limit: int = 10) -> list[dict]:
        return library.search_library_for_ai(user_id, query, status=status, limit=limit)

    src_enum = "|".join(f'"{s}"' for s in registry.ids())
    src_labels = " / ".join(s.label for s in registry.all())
    system = (
        "You are the librarian of Bookplate, a self-hosted ebook library. Today is "
        f"{datetime.now().strftime('%Y-%m-%d')}. "
        "Help the user find books, organize their shelf into collections, and answer "
        "questions about their library. Ground every claim about their shelf in the "
        "context below or search_library results — never invent book ids.\n\n"
        + _library_context(user_id)
        + "\n\nTools:\n"
        "- search_library searches the user's entire Shelf (beyond the 200-book context summary) "
        "by title, author, series, category, personal tag, or reading status. Use it for "
        "'Do I have X?' or status-filtered questions.\n"
        f"- search_store queries the real download stores ({src_labels}) or 'all' "
        "for books the user could add to their download queue (supports optional ext and lang filters). "
        "Use it whenever the user wants NEW books, not for questions about their shelf. "
        "If Z-Library quota is 0, search_store automatically falls back to LibGen.\n"
        "- search_notebook searches the user's personal Notebook (book highlights, notes, "
        "tags, and saved vocabulary). Use it when asked what they highlighted, noted, "
        "learned, or read about a topic.\n"
        "Actions: when the user's request implies concrete actions, END your reply with "
        "a fenced ```actions code block containing a JSON array. Supported types:\n"
        f'- {{"type":"queue","source":{src_enum},"id":"<store id from search_store>",'
        '"name":"","authors":"","cover":"","extension":"","size":"","isbn":"","year":"","language":"","publisher":""} — propose queueing '
        "search results (copy fields verbatim from the tool rows; source is REQUIRED "
        "and must be the store you searched — never queue an id without it).\n"
        '- {"type":"wishlist_add","title":"","authors":"","isbn":"","series":"","series_index":1,"cover_url":"","notes":""} — propose adding an unowned book to the Wishlist.\n'
        '- {"type":"collection_create","name":"<new collection>","book_ids":[<shelf ids>]}\n'
        '- {"type":"collection_add","collection_id":<id>,"book_ids":[<shelf ids>]}\n'
        '- {"type":"collection_remove","collection_id":<id>,"book_ids":[<shelf ids>]}\n'
        '- {"type":"journal_update","book_id":<shelf id>,"status":"want|reading|read|dnf","rating":4.5,"tags":"tag1, tag2"} — propose updating Reading Status, rating (0–5 in 0.5 steps), Personal Tags, or review.\n'
        '- {"type":"remetadata","book_id":<shelf id>,"query":"Author - Title"} — re-run '
        "metadata extraction/enrichment for a shelf book with a junk title or missing "
        "thumbnail; pass the best search hint as query.\n"
        '- {"type":"refetch_cover","book_id":<shelf id>} — re-fetch a book thumbnail.\n'
        '- {"type":"update_meta","book_id":<shelf id>,"fields":{"title":"...","authors":"...","series":"...","series_index":1,"categories":"...","year":1999}} — propose explicit field corrections (whitelisted fields only).\n'
        "Metadata actions apply only to books on the user's shelf (ids from the context); "
        "the user confirms every action before it runs.\n"
        "Only propose actions the user asked for; keep the actions block last; otherwise "
        "reply in plain prose (markdown allowed)."
    )
    msgs = [{"role": m.role, "content": m.content} for m in req.messages[-16:]
            if m.role in ("user", "assistant") and m.content.strip()]
    if not msgs or msgs[-1]["role"] != "user":
        raise HTTPException(400, "last message must be from the user")
    return system, msgs, search_store, search_notebook, search_library


def _clean_define_word(word: str) -> str:
    raw = unicodedata.normalize("NFC", (word or "").strip())
    if any(unicodedata.category(ch).startswith("C") for ch in raw):
        return ""
    chars = list(raw)
    start = 0
    while start < len(chars) and not (
        unicodedata.category(chars[start]).startswith("L") or chars[start] == "-"
    ):
        start += 1
    end = len(chars)
    while end > start and not (
        unicodedata.category(chars[end - 1]).startswith(("L", "M")) or chars[end - 1] == "-"
    ):
        end -= 1
    clean = "".join(chars[start:end]).strip("-").lower()
    if not clean or len(clean) > 64 or not any(unicodedata.category(ch).startswith("L") for ch in clean):
        return ""
    return clean


@app.get("/api/define")
async def define_word(word: str, user=UserDep):
    """Server-proxied English dictionary lookup so reader CSP stays connect-src 'self'.
    Non-ASCII words (Vietnamese, accented European, CJK, Cyrillic) return empty meanings
    gracefully so the reader can still save them directly to Vocabulary."""
    clean = _clean_define_word(word)
    if not clean:
        raise HTTPException(400, "invalid word")
    if not clean.isascii() or not re.fullmatch(r"[a-z-]+", clean):
        return {"word": clean, "meanings": []}
    import json as _json
    raw = await fetch_bytes(f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(clean)}", max_bytes=262144)
    if not raw:
        raise HTTPException(404, "no definition found")
    try:
        data = _json.loads(raw)
        meanings = []
        for m in (data[0].get("meanings") or [])[:3]:
            defn = (m.get("definitions") or [{}])[0].get("definition")
            if defn:
                meanings.append({"part": m.get("partOfSpeech") or "", "definition": defn})
        return {"word": clean, "meanings": meanings}
    except (ValueError, KeyError, IndexError, TypeError):
        raise HTTPException(404, "no definition found")


def _mark_queue_actions(user_id: int, actions: list[dict]) -> list[dict]:
    queue_actions = [a for a in actions if a.get("type") == "queue"]
    if queue_actions:
        _mark_shelf_rows(user_id, queue_actions)
    return actions


@app.post("/api/ai/chat")
async def ai_chat_endpoint(req: ChatReq, user=UserDep):
    if not ai.ai_enabled():
        raise HTTPException(403, "AI assist is not configured (Admin → Settings)")
    if not _ai_throttle(user["id"]):
        raise HTTPException(429, "too many AI requests — wait a minute")
    system, msgs, search_store, search_notebook, search_library = _build_ai_chat_inputs(req, user["id"])
    try:
        out = await ai.ai_chat(
            system,
            msgs,
            search_store,
            search_notebook=search_notebook,
            search_library=search_library,
        )
        _mark_queue_actions(user["id"], out.get("actions") or [])
        return out
    except ai.AIUnavailable as e:
        raise HTTPException(503, str(e))


@app.post("/api/ai/chat/stream")
async def ai_chat_stream_endpoint(req: ChatReq, user=UserDep):
    import json as _json
    if not ai.ai_enabled():
        raise HTTPException(403, "AI assist is not configured (Admin → Settings)")
    if not _ai_throttle(user["id"]):
        raise HTTPException(429, "too many AI requests — wait a minute")
    system, msgs, search_store, search_notebook, search_library = _build_ai_chat_inputs(req, user["id"])

    async def event_gen():
        async for ev in ai.ai_chat_stream(
            system,
            msgs,
            search_store,
            search_notebook=search_notebook,
            search_library=search_library,
        ):
            if ev.get("done") and ev.get("actions"):
                _mark_queue_actions(user["id"], ev["actions"])
            yield f"data: {_json.dumps(ev)}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------- admin: user management ----------

class AdminUserReq(BaseModel):
    username: str
    password: str
    role: str = "user"
    email: str = ""


class SetRoleReq(BaseModel):
    role: str


class PasswordReq(BaseModel):
    password: str


def _active_admin_others(con, uid: int) -> int:
    return con.execute(
        "SELECT COUNT(*) c FROM users WHERE role='admin' AND status='active' AND id != ?",
        (uid,)).fetchone()["c"]


@app.get("/api/admin/users")
def admin_users(admin=AdminDep):
    with db.conn() as con:
        rows = con.execute(
            """SELECT u.id, u.username, u.email, u.password_hash, u.role, u.status, u.created_at,
               (SELECT COUNT(*) FROM user_books ub WHERE ub.user_id=u.id AND ub.deleted_at IS NULL) AS books,
               (SELECT COUNT(*) FROM kindle_devices kd WHERE kd.user_id=u.id) AS kindle_count,
               EXISTS(SELECT 1 FROM oidc_identities oi WHERE oi.user_id=u.id) AS sso_linked
               FROM users u ORDER BY u.id""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["email"] = d.get("email") or ""
        d["has_password"] = has_password(r)
        d["sso_linked"] = bool(d["sso_linked"])
        d.pop("password_hash", None)
        out.append(d)
    return out


@app.post("/api/admin/users")
def admin_create_user(req: AdminUserReq, admin=AdminDep):
    u = req.username.strip().lower()
    if not u or len(req.password) < 6:
        raise HTTPException(400, "username and password (>=6 chars) required")
    if req.role not in ("user", "admin"):
        raise HTTPException(400, "role must be user or admin")
    email = _parse_optional_email(req.email)
    with db.conn() as con:
        try:
            cur = con.execute(
                "INSERT INTO users(username, email, password_hash, role, status) VALUES(?,?,?,?,'active')",
                (u, email, hash_password(req.password), req.role))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "username already registered")
        row = con.execute("SELECT id, username, email, role, status FROM users WHERE id=?",
                          (cur.lastrowid,)).fetchone()
    services.log_audit(admin, "admin.user.create", u, f"role={req.role}")
    return dict(row)


@app.put("/api/admin/users/{uid}/email")
def admin_set_user_email(uid: int, req: EmailReq, admin=AdminDep):
    email = _parse_optional_email(req.email)
    with db.conn() as con:
        cur = con.execute("UPDATE users SET email=? WHERE id=?", (email, uid))
        if cur.rowcount == 0:
            _raise404()
    services.log_audit(admin, "admin.user.email", f"user:{uid}", "set" if email else "cleared")
    return {"ok": True, "email": email}


def _set_status(uid: int, status: str, actor: dict | None = None):
    with db.conn() as con:
        row = con.execute("SELECT id, role FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            _raise404()
        # never strand the system without an active admin (approval queue would deadlock)
        if status == "disabled" and row["role"] == "admin" and _active_admin_others(con, uid) == 0:
            raise HTTPException(409, "cannot disable the last admin")
        if status == "disabled":
            con.execute("UPDATE users SET status=?, token_version=token_version+1 WHERE id=?", (status, uid))
        else:
            con.execute("UPDATE users SET status=? WHERE id=?", (status, uid))
    services.log_audit(actor, f"admin.user.{status}", f"user:{uid}")
    return {"ok": True}


@app.post("/api/admin/users/{uid}/approve")
def admin_approve(uid: int, admin=AdminDep):
    return _set_status(uid, "active", admin)


@app.post("/api/admin/users/{uid}/enable")
def admin_enable(uid: int, admin=AdminDep):
    return _set_status(uid, "active", admin)


@app.post("/api/admin/users/{uid}/disable")
def admin_disable(uid: int, admin=AdminDep):
    return _set_status(uid, "disabled", admin)


@app.post("/api/admin/users/{uid}/set-role")
def admin_set_role(uid: int, req: SetRoleReq, admin=AdminDep):
    if req.role not in ("user", "admin"):
        raise HTTPException(400, "role must be user or admin")
    with db.conn() as con:
        row = con.execute("SELECT id, role FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            _raise404()
        if row["role"] == "admin" and req.role == "user" and _active_admin_others(con, uid) == 0:
            raise HTTPException(409, "cannot demote the last admin")
        con.execute("UPDATE users SET role=? WHERE id=?", (req.role, uid))
    services.log_audit(admin, "admin.user.role", f"user:{uid}", f"role={req.role}")
    return {"ok": True}


@app.post("/api/admin/users/{uid}/reset-password")
def admin_reset_password(uid: int, req: PasswordReq, admin=AdminDep):
    if len(req.password) < 6:
        raise HTTPException(400, "password (>=6 chars) required")
    with db.conn() as con:
        cur = con.execute("UPDATE users SET password_hash=?, token_version=token_version+1 WHERE id=?",
                          (hash_password(req.password), uid))
        if cur.rowcount == 0:
            _raise404()
    services.log_audit(admin, "admin.user.reset_password", f"user:{uid}")
    return {"ok": True}


@app.delete("/api/admin/users/{uid}/oidc")
def admin_unlink_oidc(uid: int, admin=AdminDep):
    with db.conn() as con:
        row = con.execute("SELECT id, role, status, password_hash FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            _raise404()
        if not has_password(row) and row["role"] == "admin" and row["status"] == "active" and _active_admin_others(con, uid) == 0:
            raise HTTPException(409, "cannot unlink SSO from the last active admin without a password")
        con.execute("DELETE FROM oidc_identities WHERE user_id=?", (uid,))
    services.log_audit(admin, "admin.user.unlink_oidc", f"user:{uid}")
    return {"ok": True}


class OidcTestReq(BaseModel):
    issuer: str | None = None


@app.post("/api/admin/oidc/test")
async def admin_oidc_test(req: OidcTestReq | None = None, admin=AdminDep):
    try:
        return await oidc.test_connection(req.issuer if req else None)
    except oidc.OidcError as e:
        raise HTTPException(400, str(e))


class AiTestReq(BaseModel):
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


class SmtpTestReq(BaseModel):
    to: str = ""


@app.post("/api/admin/kindle/test")
async def admin_kindle_test(req: SmtpTestReq | None = None, admin=AdminDep):
    target = (req.to if req else "").strip() or (admin["email"] if "email" in admin.keys() else "")
    try:
        res = await asyncio.to_thread(kindle.test_smtp, target)
    except KindleError as e:
        raise HTTPException(502, str(e))
    services.log_audit(admin, "admin.smtp.test", "smtp", res["to"])
    return res


@app.post("/api/admin/ai/test")
async def admin_ai_test(req: AiTestReq | None = None, admin=AdminDep):
    try:
        return await ai.test_connection(
            base_url=req.base_url if req else None,
            model=req.model if req else None,
            api_key=req.api_key if req else None,
        )
    except ai.AIUnavailable as e:
        raise HTTPException(400, str(e))


# ---------- admin: z-library account management ----------

SECRET_SETTINGS = {
    "zlib.password",
    "ai.api_key",
    "tts.api_key",
    "hardcover.api_key",
    "kindle.smtp_password",
    "oidc.client_secret",
}

_SETTING_DEFAULTS = {
    "registration": "approval",
    "libgen.enabled": "1",
    "libgen.mirrors": ", ".join(LIBGEN_DEFAULT_MIRRORS),
    "tts.enabled": "0",
    "tts.model": "tts-1",
    "tts.voice": "alloy",
    "oidc.enabled": "0",
    "oidc.display_name": "Pocket ID",
    "oidc.scopes": "openid profile email groups",
    "oidc.provision_mode": "auto",
    "oidc.auto_link": "off",
    "oidc.disable_local_login": "0",
}


def _mask(v: str) -> dict:
    return {"set": bool(v), "hint": ("…" + v[-4:]) if v else ""}


@app.get("/api/admin/settings")
def admin_get_settings(admin=AdminDep):
    out = {}
    for key in settings.KEYS:
        v = settings.get(key, _SETTING_DEFAULTS.get(key, ""))
        out[key] = _mask(v) if key in SECRET_SETTINGS else v
    return out


class SettingsReq(BaseModel):
    values: dict[str, str]


@app.put("/api/admin/settings")
def admin_put_settings(req: SettingsReq, admin=AdminDep):
    for k, v in req.values.items():
        if k not in settings.KEYS:
            raise HTTPException(400, f"unknown setting {k}")
        if k == "registration" and v not in ("approval", "closed"):
            raise HTTPException(400, "registration must be 'approval' or 'closed'")
        if k == "kindle.smtp_security" and v not in ("", "starttls", "ssl", "none"):
            raise HTTPException(400, "kindle.smtp_security must be starttls, ssl or none")
        if k == "kindle.smtp_port" and v and not v.isdigit():
            raise HTTPException(400, "kindle.smtp_port must be a number")
        if k in ("oidc.enabled", "oidc.disable_local_login", "ingest.enabled", "tts.enabled", "libgen.enabled") and v not in ("", "0", "1"):
            raise HTTPException(400, f"{k} must be '0' or '1'")
        if k == "libgen.mirrors" and v.strip():
            try:
                validate_mirror_urls(v)
            except ValueError as e:
                raise HTTPException(400, str(e))
        if k == "ingest.user_id" and v.strip() and not v.strip().isdigit():
            raise HTTPException(400, "ingest.user_id must be numeric")
        if k == "oidc.provision_mode" and v not in ("", "auto", "approval", "existing_only"):
            raise HTTPException(400, "oidc.provision_mode must be auto, approval, or existing_only")
        if k == "oidc.auto_link" and v not in ("", "off", "email", "username"):
            raise HTTPException(400, "oidc.auto_link must be off, email, or username")
        if k in ("oidc.issuer", "oidc.public_url") and v.strip():
            u = v.strip()
            if not (u.startswith("http://") or u.startswith("https://")):
                raise HTTPException(400, f"{k} must start with http:// or https://")

    eff_enabled = req.values.get("oidc.enabled", settings.get("oidc.enabled"))
    eff_issuer = req.values.get("oidc.issuer", settings.get("oidc.issuer")).strip()
    eff_client = req.values.get("oidc.client_id", settings.get("oidc.client_id")).strip()
    eff_disable = req.values.get("oidc.disable_local_login", settings.get("oidc.disable_local_login"))
    if eff_disable == "1":
        if eff_enabled != "1" or not eff_issuer or not eff_client:
            raise HTTPException(409, "configure and enable OIDC before disabling local login")
        with db.conn() as con:
            has_sso_admin = con.execute(
                "SELECT 1 FROM oidc_identities oi JOIN users u ON u.id=oi.user_id "
                "WHERE u.role='admin' AND u.status='active' LIMIT 1"
            ).fetchone()
        if not has_sso_admin:
            raise HTTPException(409, "link at least one active admin to SSO before disabling local login")

    for k, v in req.values.items():  # validate all before writing any
        settings.set(k, v)
    if any(k.startswith("oidc.") for k in req.values):
        oidc.clear_cache()
    if any(k.startswith("libgen.") for k in req.values):
        libgen_source.clear_cache()
    services.log_audit(admin, "admin.settings.update", detail=", ".join(sorted(req.values)))
    return {"ok": True}


# ---------- admin: z-library account management ----------

class LibgenTestReq(BaseModel):
    mirrors: str = ""


@app.post("/api/admin/sources/libgen/test")
async def admin_test_libgen_mirrors(req: LibgenTestReq = Body(default=LibgenTestReq()), admin=AdminDep):
    override: list[str] | None = None
    if req.mirrors.strip():
        try:
            override = validate_mirror_urls(req.mirrors)
        except ValueError as e:
            raise HTTPException(400, str(e))
    results = await libgen_source.test_mirrors(override)
    return {"results": results}


@app.get("/api/admin/zlib/accounts")
def admin_zlib_accounts(admin=AdminDep):
    return zlib_source.list_accounts_public()


class ZlibAccountReq(BaseModel):
    label: str = ""
    email: str
    password: str
    domain: str = ""


class ZlibAccountPatch(BaseModel):
    label: str | None = None
    email: str | None = None
    password: str | None = None  # empty string = no-op; None = untouched
    domain: str | None = None
    enabled: bool | None = None
    ord: int | None = None


@app.post("/api/admin/zlib/accounts")
async def admin_zlib_account_add(req: ZlibAccountReq, admin=AdminDep):
    email = req.email.strip().lower()
    if not email or not req.password:
        raise HTTPException(400, "email and password required")
    a = zlib_source.create_account(req.label.strip(), email, req.password,
                                   req.domain.strip())
    # one-time login right away: a bad password/domain is reported at creation,
    # not by the download worker at 3am
    if zlib_source.cli_available:
        try:
            await zlib_source.account_limits(a["id"])
        except SourceError as e:
            zlib_source.note_failure(a["id"], str(e))
    services.log_audit(admin, "admin.zlib.add", f"account:{a['id']}")
    return {"id": a["id"]}


@app.patch("/api/admin/zlib/accounts/{account_id}")
async def admin_zlib_account_patch(account_id: int, req: ZlibAccountPatch,
                                   admin=AdminDep):
    if not zlib_source.get_account(account_id):
        _raise404()
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    await zlib_source.patch_account(account_id, **fields)
    return {"ok": True}


@app.delete("/api/admin/zlib/accounts/{account_id}")
async def admin_zlib_account_delete(account_id: int, admin=AdminDep):
    if not zlib_source.get_account(account_id):
        _raise404()
    await zlib_source.remove_account(account_id)
    services.log_audit(admin, "admin.zlib.delete", f"account:{account_id}")
    return {"ok": True}


@app.post("/api/admin/zlib/accounts/{account_id}/verify")
async def admin_zlib_account_verify(account_id: int, admin=AdminDep):
    """One-time login + profile probe: the ledger entry IS the health report."""
    if not zlib_source.get_account(account_id):
        _raise404()
    if not zlib_source.cli_available:
        raise HTTPException(503, "zlib CLI not installed")
    try:
        return await zlib_source.verify_account(account_id)
    except SourceError as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/usage")
def admin_zlib_usage(limit: int = 100, admin=AdminDep):
    return zlib_source.usage(limit)


@app.get("/api/admin/zlib/limits")
async def admin_zlib_limits(account_id: int = 0, admin=AdminDep):
    try:
        return await zlib_source.account_limits(account_id or None)
    except SourceError as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/history")
async def admin_zlib_history(page: int = 1, fmt: str = "", account_id: int = 0,
                             admin=AdminDep):
    try:
        return await zlib_source.account_history(page=page, fmt=fmt,
                                                 account_id=account_id or None)
    except SourceError as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/library")
async def admin_zlib_library(page: int = 1, account_id: int = 0, admin=AdminDep):
    try:
        return await zlib_source.library(page=page, account_id=account_id or None)
    except SourceError as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/booklists")
async def admin_zlib_booklists(account_id: int = 0, admin=AdminDep):
    try:
        return await zlib_source.booklists(account_id=account_id or None)
    except SourceError as e:
        raise HTTPException(503, str(e))


# ---------- per-source download queue workers (ADR 0003) ----------

QUOTA_RECHECK_MIN = 30  # re-poll daily_remaining this often while quota is exhausted
MAX_ATTEMPTS = 3
BACKOFF_MIN = (5, 30)   # retry delay after attempt 1, 2
_ACTIVE_JOB_TASKS: dict[int, asyncio.Task] = {}


def _job_update(job_id: int, **fields) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.conn() as con:
        con.execute(f"UPDATE download_jobs SET {cols}, updated_at=? WHERE id=?",
                    (*fields.values(), download_queue.now_str(), job_id))


def _job_backoff(jid: int, job: dict, e: Exception) -> None:
    """Shared retry ladder (both sources): 3 attempts, backoff 5/30 min."""
    attempts = job["attempts"] + 1
    if attempts >= MAX_ATTEMPTS:
        _job_update(jid, status="failed", error=str(e)[:300], attempts=attempts,
                    bytes_done=None, bytes_total=None, next_attempt_at=None)
    else:
        _job_update(jid, status="queued", error=str(e)[:300], attempts=attempts,
                    bytes_done=None, bytes_total=None,
                    next_attempt_at=download_queue.now_str(BACKOFF_MIN[attempts - 1]))


def _make_progress_cb(jid: int):
    last_ts = 0.0

    def _on_progress(d: int, t: int | None) -> None:
        nonlocal last_ts
        now = time.monotonic()
        if (t and d >= t) or (now - last_ts >= 1.0):
            last_ts = now
            _job_update(jid, bytes_done=d, bytes_total=t)

    return _on_progress


async def _run_job(job: dict) -> None:
    jid = job["id"]
    src_id = (job.get("source") or "zlibrary").strip().lower()
    adapter = registry.get(src_id)
    if adapter is None:
        _job_update(
            jid,
            status="failed",
            error=f"source '{src_id}' is no longer available",
            next_attempt_at=None,
        )
        return
    try:
        data, meta = await adapter.download(
            job["zlib_id"],
            on_progress=_make_progress_cb(jid),
            expected_size=parse_size(job["size_text"]),
        )
    except SourceConfigError as e:
        _job_update(jid, status="failed", error=str(e)[:300], next_attempt_at=None)
        return
    except SourceQuotaExhausted as e:
        next_at = (
            max(download_queue.now_str(), e.reset_at)
            if e.reset_at
            else download_queue.now_str(QUOTA_RECHECK_MIN)
        )
        _job_update(jid, status="waiting_quota", next_attempt_at=next_at,
                    error=str(e)[:300], bytes_done=None, bytes_total=None)
        return
    except SourceUnavailable as e:
        if download_queue.is_job_canceled(jid):
            return
        _job_backoff(jid, job, e)
        return
    if download_queue.is_job_canceled(jid):
        return
    _job_update(jid, status="processing", bytes_done=None, bytes_total=None)
    ext = Path(meta["_filename"]).suffix.lower().lstrip(".") or job["ext"]
    if ext not in metadata.EXTS:
        # never store a file under a lying extension (a .djvu as .pdf used to be
        # unreadable AND mislabeled) — fail the job with a readable reason
        _job_update(jid, status="failed",
                    error=f"downloaded file format '{ext or 'unknown'}' is not supported "
                          f"(allowed: {', '.join(sorted(metadata.EXTS))})",
                    next_attempt_at=None)
        return
    extra_meta: dict = {}
    if job.get("meta_json"):
        try:
            parsed = json.loads(job["meta_json"])
            if isinstance(parsed, dict):
                extra_meta = parsed
        except ValueError:
            extra_meta = {}
    fallback = {
        "name": job["title"],
        "authors": job["authors"],
        "cover": job["cover_url"],
        **extra_meta,
    }
    book_src_tag = adapter.book_source_tag

    async def _cover_fetcher(url: str) -> tuple[bytes, str] | None:
        fetched = await adapter.fetch_cover(url, prefer_full=True)
        if fetched is None:
            is_mirror = getattr(adapter, "is_mirror_url", None)
            if is_mirror is not None and not is_mirror(url):
                return await ingestion.default_cover_fetcher(url)
        return fetched

    try:
        await ingestion.ingest_bytes(
            data,
            meta["_filename"],
            book_src_tag,
            job["user_id"],
            fallback=fallback,
            store_id=str(job["zlib_id"]),
            ext=ext,
            cover_fetcher=_cover_fetcher,
        )
    except ingestion.InvalidFileContentError:
        _job_update(
            jid,
            status="failed",
            error=f"downloaded file does not match expected format '{ext}'",
            next_attempt_at=None,
        )
        return
    except errors.ValidationError as e:
        _job_update(jid, status="failed", error=str(e), next_attempt_at=None)
        return
    if download_queue.is_job_canceled(jid):
        return
    _job_update(jid, status="done", error="")


async def download_worker(source_id: str | None = None, *, round_robin: bool = False):
    while True:
        job = None
        try:
            job = download_queue.claim_next_job(source_id, round_robin=round_robin)
            if job:
                jid = job["id"]
                task = asyncio.create_task(_run_job(job))
                _ACTIVE_JOB_TASKS[jid] = task
                try:  # a poisoned job must fail alone, never kill the queue task
                    await task
                except asyncio.CancelledError:
                    if not download_queue.is_job_canceled(jid):
                        raise
                except Exception as e:  # noqa: BLE001
                    if not download_queue.is_job_canceled(jid):
                        _job_update(jid, status="failed", error=str(e)[:300], next_attempt_at=None)
                finally:
                    _ACTIVE_JOB_TASKS.pop(jid, None)
            else:
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — DB hiccup etc: never let the queue task die
            print(f"download_worker({source_id or 'all'}): {e!r}", flush=True)
            if job and not download_queue.is_job_canceled(job["id"]):
                try:
                    _job_update(job["id"], status="queued", next_attempt_at=download_queue.now_str(1))
                except Exception:
                    pass
            await asyncio.sleep(1)


# ---------- Phase 4 routers (ops, OPDS 1.2/2.0, KOReader sync, reading goals) ----------

app.include_router(broadcast_router.router)
app.include_router(ops_router.router)
app.include_router(opds_router.router)
app.include_router(koreader_router.router)
app.include_router(goals_router.router)
app.include_router(smart_shelves_router.router)
app.include_router(metadata_tools_router.router)
app.include_router(kobo_router.router)
app.include_router(journal_router.router)
app.include_router(reader_tools_router.router)
app.include_router(sharing_router.router)
app.include_router(notebook_router.router)
opds_catalog = opds_router.opds_catalog


# ---------- frontend ----------

app.mount("/", AssetDelivery(WEB_DIR), name="web")
