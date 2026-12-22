"""Bookplate API — FastAPI + SQLite/FTS5 + content-addressed store."""
import asyncio
import base64
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile
import zlib as _zlib
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode, urlparse
from xml.etree import ElementTree as ET

from fastapi import BackgroundTasks, Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import ai, broadcast, db, epub_tools, ingest_watch, metadata, oidc, opds, services, settings
from .sources import SourceConfigError, SourceUnavailable, libgen_source, registry, zlib_source
from .sources.libgen import DEFAULT_MIRRORS as LIBGEN_DEFAULT_MIRRORS, validate_mirror_urls
from .auth import (
    AdminDep,
    UserDep,
    admin_required,
    check_rate_limit,
    clear_attempts,
    client_ip,
    has_password,
    hash_password,
    make_api_token,
    make_token,
    record_attempt,
    session_user,
    verify_password,
)
from .kindle import EMAIL_RE, KindleError, normalize_email, smtp_ready, send as kindle_send
from .storage import book_path, cover_path, ensure_linearized, file_hashes, linearized_path, sha256_file, store_file, write_bytes_atomic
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
from .webfetch import MAX_COVER_BYTES, _fetch_bytes, _resolve_public_ip
from .zlib_client import ZlibConfigError, ZlibUnavailable, parse_size, zlib, with_account
from . import zlib_accounts
from . import zlib_eapi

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
    worker = asyncio.create_task(download_worker())
    poller = asyncio.create_task(_quota_poller())
    watcher = asyncio.create_task(ingest_watch.ingest_watcher(_ingest))
    bc_worker = asyncio.create_task(broadcast.broadcast_worker())
    # the mounted MCP app's session manager needs its lifespan run explicitly —
    # FastAPI only runs the root app's lifespan, not mounted sub-apps'
    async with mcp.session_manager.run():
        yield
    bc_worker.cancel()
    watcher.cancel()
    poller.cancel()
    worker.cancel()
    with suppress(asyncio.CancelledError):
        await bc_worker
    with suppress(asyncio.CancelledError):
        await watcher
    with suppress(asyncio.CancelledError):
        await poller
    with suppress(asyncio.CancelledError):
        await worker


app = FastAPI(title="Ebook Manager", lifespan=lifespan)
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


@app.post("/api/auth/logout-all")
def auth_logout_all(response: Response, user=UserDep, request: Request = None):
    with db.conn() as con:
        con.execute("UPDATE users SET token_version=token_version+1 WHERE id=?", (user["id"],))
    response.delete_cookie(
        "session",
        path="/",
        samesite="lax",
        httponly=True,
        secure=oidc.is_https(request) if request else False,
    )
    return {"ok": True}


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
        con.execute("DELETE FROM oidc_identities WHERE user_id=?", (user["id"],))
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
        return _oidc_redirect({"sso": "linked"}, request)

    token = make_token(user["id"])
    resp = _oidc_redirect({"sso": "1"}, request)
    _set_session(resp, token, request)
    return resp


@app.get("/api/me")
def me(user=UserDep):
    devices = _devices(user["id"])
    with db.conn() as con:
        oidc_linked = bool(
            con.execute("SELECT 1 FROM oidc_identities WHERE user_id=? LIMIT 1", (user["id"],)).fetchone()
        )
    return {"id": user["id"], "username": user["username"],
            "email": user["email"] if "email" in user.keys() else "",
            "role": user["role"], "status": user["status"],
            "has_password": has_password(user),
            "oidc_linked": oidc_linked,
            "oidc_enabled": oidc.configured(),
            "oidc_name": oidc.display_name(),
            "smtp_ready": smtp_ready(),
            "kindle": bool(smtp_ready() and devices), "devices": devices,
            "sources": {"zlib": zlib_accounts.configured(),
                        "libgen": libgen_source.enabled,
                        "zlib_domain": settings.get("zlib.domain"),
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


# ---------- kindle devices (per-user) ----------


def _devices(user_id: int) -> list[dict]:
    with db.conn() as con:
        rows = con.execute("SELECT id, label, email FROM kindle_devices "
                           "WHERE user_id=? ORDER BY id", (user_id,)).fetchall()
    return [dict(r) for r in rows]


class DeviceReq(BaseModel):
    label: str = ""
    email: str


@app.get("/api/kindle/devices")
def kindle_devices(user=UserDep):
    return _devices(user["id"])


@app.post("/api/kindle/devices")
def kindle_device_add(req: DeviceReq, user=UserDep):
    email = req.email.strip()
    if not EMAIL_RE.match(email) or not email.lower().endswith("@kindle.com"):
        raise HTTPException(400, "enter your Kindle address (ends in @kindle.com)")
    label = req.label.strip() or email
    with db.conn() as con:
        try:
            con.execute("INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)",
                        (user["id"], label, email))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"{email} is already in your device list")
    return _devices(user["id"])


@app.delete("/api/kindle/devices/{device_id}")
def kindle_device_delete(device_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute("DELETE FROM kindle_devices WHERE id=? AND user_id=?",
                          (device_id, user["id"]))
    if not cur.rowcount:
        raise HTTPException(404, "no such device")
    return {"ok": True}


# ---------- books ----------

def _fts_term(t: str) -> str:
    """Quote an FTS5 prefix term, escaping embedded double quotes."""
    return services.fts_term(t)


def _fts_query(q: str) -> str:
    """Build an FTS5 query preserving "quoted phrases" while escaping raw terms."""
    return services.fts_query(q)


def _norm_title(s: str) -> str:
    """Fold titles for logical-dup detection: strip parentheticals, punctuation, case."""
    return _norm(re.sub(r"\([^)]*\)", "", s))


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _book_visible(con, user_id: int, book_id: int):
    return services.book_visible(con, user_id, book_id)


@app.get("/api/books")
def list_books(
    q: str = "",
    limit: int = 0,
    offset: int = 0,
    group_editions: int = 0,
    response: Response = None,
    user=UserDep,
):
    base_sql = f"""FROM books b LEFT JOIN reading_progress rp
                      ON rp.book_id=b.id AND rp.user_id=:uid
                  LEFT JOIN user_book_meta m
                      ON m.book_id=b.id AND m.user_id=:uid
                  WHERE b.id IN ({services.visible_book_ids_sql(':uid')})"""
    params: dict = {"uid": user["id"]}
    if q.strip():
        terms = _fts_query(q)
        if terms:
            base_sql += " AND b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH :q)"
            params["q"] = terms
    select_cols = f"""SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                         WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                     {services.shared_by_sql(':uid')} AS shared_by,
                     rp.pct AS progress_pct, rp.updated_at AS progress_at,
                     m.status AS status, m.rating AS rating,
                     COALESCE(m.tags, '') AS tags, m.started_at AS started_at,
                     m.finished_at AS finished_at, COALESCE(m.reread_count, 0) AS reread_count """
    sql = select_cols + base_sql + " ORDER BY b.created_at DESC, b.id DESC"
    with db.conn() as con:
        if group_editions:
            all_rows = [dict(r) for r in con.execute(sql, params)]
            siblings_by_group: dict[str, list[dict]] | None = None
            gids = {
                (r.get("work_group_id") or "").strip()
                for r in all_rows
                if (r.get("work_group_id") or "").strip()
            }
            if gids and q.strip():
                ph = ",".join("?" for _ in gids)
                sib_rows = con.execute(
                    f"""SELECT b.id, b.ext, b.size, b.work_group_id
                        FROM books b
                        WHERE b.work_group_id IN ({ph})
                          AND b.id IN ({services.visible_book_ids_sql('?')})""",
                    (*sorted(gids), user["id"], user["id"], user["id"]),
                ).fetchall()
                siblings_by_group = {}
                for sr in sib_rows:
                    siblings_by_group.setdefault(sr["work_group_id"], []).append(dict(sr))
            rows = services.collapse_work_groups(all_rows, siblings_by_group)
            if limit > 0:
                total = len(rows)
                if response is not None:
                    response.headers["X-Total-Count"] = str(total)
                off = max(0, offset)
                lim = min(limit, 500)
                rows = rows[off : off + lim]
        else:
            if limit > 0:
                total = con.execute("SELECT COUNT(*) c " + base_sql, params).fetchone()["c"]
                if response is not None:
                    response.headers["X-Total-Count"] = str(total)
                sql += " LIMIT :lim OFFSET :off"
                params["lim"] = min(limit, 500)
                params["off"] = max(0, offset)
            rows = [dict(r) for r in con.execute(sql, params)]
    for r in rows:
        r["rating"] = services.normalize_rating(r.get("rating"))
    return _with_cover_v(rows)


def _with_cover_v(rows: list[dict]) -> list[dict]:
    return services.with_cover_v(rows)


@app.get("/api/books/{book_id}")
def get_book(book_id: int, user=UserDep):
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        row = con.execute(
            """SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                          WHERE ub.user_id=? AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                      rp.cfi AS progress_cfi, rp.pct AS progress_pct,
                      rp.updated_at AS progress_at, m.status AS status, m.rating AS rating,
                      m.started_at AS started_at, m.finished_at AS finished_at,
                      COALESCE(m.review, '') AS review, COALESCE(m.tags, '') AS tags,
                      COALESCE(m.reread_count, 0) AS reread_count
               FROM books b LEFT JOIN reading_progress rp
                   ON rp.book_id=b.id AND rp.user_id=?
               LEFT JOIN user_book_meta m
                   ON m.book_id=b.id AND m.user_id=?
               WHERE b.id=?""", (user["id"], user["id"], user["id"], book_id)).fetchone()
        if not row:
            _raise404()
        out = _with_cover_v([dict(row)])[0]
        out["rating"] = services.normalize_rating(out.get("rating"))
        gid = (out.get("work_group_id") or "").strip()
        if gid:
            sibs = con.execute(
                f"""SELECT b.id, b.ext, b.size
                   FROM books b
                   WHERE b.work_group_id=? AND b.id!=?
                     AND b.id IN ({services.visible_book_ids_sql('?')})
                   ORDER BY b.id ASC""",
                (gid, book_id, user["id"], user["id"], user["id"]),
            ).fetchall()
            out["alt_formats"] = [dict(s) for s in sibs]
        else:
            out["alt_formats"] = []
        out["ai_enabled"] = ai.ai_enabled()
        return out


class ProgressReq(BaseModel):
    cfi: str = Field(default="", max_length=512)  # real CFIs are <200 chars
    pct: int


@app.put("/api/books/{book_id}/progress")
def put_progress(book_id: int, req: ProgressReq, user=UserDep):
    """Reading position sync from the reader. Per-user; upsert. A forward jump
    also logs a reading session — the single funnel all clients flow through."""
    pct = max(0, min(100, req.pct))
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        prev = con.execute("SELECT pct, updated_at FROM reading_progress WHERE user_id=? AND book_id=?",
                           (user["id"], book_id)).fetchone()
        con.execute(
            """INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at)
               VALUES(?,?,?,?,datetime('now'))
               ON CONFLICT(user_id, book_id)
               DO UPDATE SET cfi=excluded.cfi, pct=excluded.pct,
                             updated_at=datetime('now')""",
            (user["id"], book_id, req.cfi, pct))
        # honest estimate: only forward progress earns time, capped at 30 min
        # (idle-open tabs would otherwise log hours); first-ever progress has no
        # baseline, so no session row.
        if prev and pct > prev["pct"]:
            minutes = min(30.0, max(0.0, (time.time() - _parse_ts(prev["updated_at"])) / 60))
            con.execute(
                """INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes)
                   VALUES(?,?,?,?,?)""",
                (user["id"], book_id, prev["pct"], pct, round(minutes, 2)))
        # auto read-status: first movement marks 'reading', completion marks
        # 'read' — but never overrides an explicit choice ('want'/'dnf'/'read')
        if pct > 0:
            new_status = "read" if pct >= 100 else "reading"
            con.execute(
                """INSERT INTO user_book_meta(user_id, book_id, status) VALUES(?,?,?)
                   ON CONFLICT(user_id, book_id) DO UPDATE SET status=excluded.status,
                     updated_at=datetime('now')
                   WHERE user_book_meta.status IS NULL
                      OR (user_book_meta.status='reading' AND excluded.status='read')""",
                (user["id"], book_id, new_status))
        # server timestamp returned so clients can anchor their clock (skew-proof resume)
        ts = con.execute("SELECT updated_at FROM reading_progress WHERE user_id=? AND book_id=?",
                         (user["id"], book_id)).fetchone()["updated_at"]
    return {"ok": True, "updated_at": ts}


def _parse_ts(ts: str) -> float:
    """SQLite datetime('now') is UTC 'YYYY-MM-DD HH:MM:SS' -> epoch seconds."""
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return time.time()  # unknown format: treat as just-now (no phantom minutes)


@app.get("/api/stats")
def get_stats(user=UserDep):
    with db.conn() as con:
        minutes_month = con.execute(
            """SELECT COALESCE(SUM(minutes),0) m FROM reading_sessions
               WHERE user_id=? AND ts >= datetime('now', 'start of month')""",
            (user["id"],)).fetchone()["m"]
        minutes_total = con.execute(
            "SELECT COALESCE(SUM(minutes),0) m FROM reading_sessions WHERE user_id=?",
            (user["id"],)).fetchone()["m"]
        days = {r["d"]: r["m"] or 0 for r in con.execute(
            """SELECT date(ts) d, SUM(minutes) m FROM reading_sessions
               WHERE user_id=? AND date(ts) >= date('now', '-29 days')
               GROUP BY date(ts)""", (user["id"],))}
        all_days = {r["d"] for r in con.execute(
            "SELECT DISTINCT date(ts) d FROM reading_sessions WHERE user_id=?",
            (user["id"],))}
        streak = 0
        today = datetime.now(timezone.utc).date()
        probe = today
        if probe.isoformat() not in all_days:  # streak may end yesterday (today not read yet)
            probe -= timedelta(days=1)
        while probe.isoformat() in all_days:
            streak += 1
            probe -= timedelta(days=1)
        finished_year = con.execute(
            """SELECT COUNT(*) c FROM reading_progress rp
               WHERE rp.user_id=? AND rp.pct>=100 AND rp.updated_at >= datetime('now', 'start of year')""",
            (user["id"],)).fetchone()["c"]
        top_books = [dict(r) for r in con.execute(
            """SELECT b.id, b.title, ROUND(SUM(s.minutes),0) minutes
               FROM reading_sessions s JOIN books b ON b.id=s.book_id
               WHERE s.user_id=? GROUP BY s.book_id ORDER BY minutes DESC LIMIT 5""",
            (user["id"],))]
    # contiguous last-30-days UTC series matching sqlite date(ts)
    day_list = [{"date": (today - timedelta(days=29 - i)).isoformat(),
                 "minutes": round(days.get((today - timedelta(days=29 - i)).isoformat(), 0), 1)}
                for i in range(30)]
    return {"minutes_month": round(minutes_month), "minutes_total": round(minutes_total),
            "streak_days": streak, "finished_year": finished_year,
            "days": day_list, "top_books": top_books}


class AnnotationReq(BaseModel):
    cfi: str = Field(min_length=1, max_length=512)
    text: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=5000)
    color: str = Field(default="yellow", pattern="^(yellow|green|blue|red|under)$")
    kind: str = Field(default="highlight", pattern="^(highlight|underline|bookmark)$")
    shared: bool = False
    tags: str = Field(default="", max_length=500)


class AnnotationPatch(BaseModel):
    note: str | None = Field(default=None, max_length=5000)
    color: str | None = Field(default=None, pattern="^(yellow|green|blue|red|under)$")
    kind: str | None = Field(default=None, pattern="^(highlight|underline|bookmark)$")
    shared: bool | None = None
    tags: str | None = Field(default=None, max_length=500)
    favorited: bool | None = None
    review_state: str | None = Field(default=None, pattern="^(active|archived)$")


@app.get("/api/books/{book_id}/annotations")
def list_annotations(book_id: int, user=UserDep, include_shared: int = 0):
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        if include_shared:
            rows = con.execute(
                """SELECT a.*, u.username,
                          CASE WHEN a.user_id=? THEN 1 ELSE 0 END AS is_own
                   FROM annotations a
                   JOIN users u ON u.id=a.user_id
                   WHERE a.book_id=? AND (a.user_id=? OR a.shared=1)
                   ORDER BY a.id""",
                (user["id"], book_id, user["id"]),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["is_own"] = bool(d["is_own"])
                out.append(d)
            return out
        rows = con.execute(
            "SELECT * FROM annotations WHERE user_id=? AND book_id=? ORDER BY id",
            (user["id"], book_id)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/books/{book_id}/annotations", status_code=201)
def create_annotation(book_id: int, req: AnnotationReq, user=UserDep):
    tags = services.normalize_tags(req.tags)
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        next_rev = "datetime('now', '+1 day')" if req.kind in ("highlight", "underline") else "NULL"
        cur = con.execute(
            f"""INSERT INTO annotations(user_id, book_id, cfi, text, note, color, kind, shared, tags, next_review_at)
               VALUES(?,?,?,?,?,?,?,?,?,{next_rev})""",
            (user["id"], book_id, req.cfi, req.text, req.note, req.color, req.kind, 1 if req.shared else 0, tags))
        row = con.execute("SELECT * FROM annotations WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def _own_annotation(con, aid: int, user_id: int):
    row = con.execute("SELECT * FROM annotations WHERE id=?", (aid,)).fetchone()
    if not row or row["user_id"] != user_id:
        _raise404()
    return row


@app.patch("/api/annotations/{aid}")
def update_annotation(aid: int, req: AnnotationPatch, user=UserDep):
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    if not fields:
        raise HTTPException(400, "nothing to update")
    if "shared" in fields:
        fields["shared"] = 1 if fields["shared"] else 0
    if "favorited" in fields:
        fields["favorited"] = 1 if fields["favorited"] else 0
    if "tags" in fields:
        fields["tags"] = services.normalize_tags(fields["tags"])
    with db.conn() as con:
        _own_annotation(con, aid, user["id"])
        sets = ", ".join(f"{k}=?" for k in fields)
        con.execute(f"UPDATE annotations SET {sets} WHERE id=?", (*fields.values(), aid))
        row = con.execute("SELECT * FROM annotations WHERE id=?", (aid,)).fetchone()
    return dict(row)


@app.delete("/api/annotations/{aid}")
def delete_annotation(aid: int, user=UserDep):
    with db.conn() as con:
        _own_annotation(con, aid, user["id"])
        con.execute("DELETE FROM annotations WHERE id=?", (aid,))
    return {"ok": True}


def _raise404():
    raise HTTPException(404, "not found")


def _yaml_scalar(val) -> str:
    return json.dumps("" if val is None else str(val))


def _obsidian_callout(kind_tag: str, body_lines: list[str]) -> str:
    out = [f"> [!{kind_tag}]"]
    for line in body_lines:
        if line == "":
            out.append(">")
        else:
            out.append(f"> {line}")
    return "\n".join(out) + "\n"


def _format_obsidian_export(con, user_id: int, book_id: int | None) -> str:
    params: list = [user_id, user_id, user_id, user_id]
    sql = f"""SELECT a.*, b.title, b.authors, b.isbn, b.series, b.series_index,
                    m.status, m.rating, m.tags AS book_tags, m.started_at, m.finished_at
             FROM annotations a
             JOIN books b ON b.id=a.book_id
             LEFT JOIN user_book_meta m ON m.book_id=a.book_id AND m.user_id=a.user_id
             WHERE a.user_id=? AND a.book_id IN ({services.visible_book_ids_sql('?')})"""
    if book_id is not None:
        sql += " AND a.book_id=?"
        params.append(book_id)
    sql += " ORDER BY b.title, a.id"
    rows = [dict(r) for r in con.execute(sql, params)]

    lines: list[str] = []
    if book_id is not None:
        meta = con.execute(
            """SELECT b.title, b.authors, b.isbn, b.series, b.series_index,
                      m.status, m.rating, m.tags, m.started_at, m.finished_at
               FROM books b
               LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=?
               WHERE b.id=?""",
            (user_id, book_id),
        ).fetchone()
        m = dict(meta) if meta else {}
        series_val = (m.get("series") or "").strip()
        if series_val and m.get("series_index") is not None:
            idx = m["series_index"]
            idx_str = str(int(idx)) if float(idx).is_integer() else str(idx)
            series_val = f"{series_val} #{idx_str}"
        tag_list = [t.strip() for t in (m.get("tags") or "").split(",") if t.strip()]
        rating_val = m.get("rating")
        lines.extend([
            "---",
            f"title: {_yaml_scalar(m.get('title'))}",
            f"authors: {_yaml_scalar(m.get('authors'))}",
            f"isbn: {_yaml_scalar(m.get('isbn'))}",
            f"series: {_yaml_scalar(series_val)}",
            f"status: {_yaml_scalar(m.get('status'))}",
            f"rating: {rating_val if rating_val is not None else 'null'}",
            f"tags: [{', '.join(_yaml_scalar(t) for t in tag_list)}]",
            f"started_at: {_yaml_scalar(m.get('started_at'))}",
            f"finished_at: {_yaml_scalar(m.get('finished_at'))}",
            "---",
            "",
            f"# {m.get('title') or 'Untitled'}",
            "",
        ])
    else:
        lines.extend([
            "---",
            'title: "My notes"',
            'source: "Bookplate"',
            "---",
            "",
            "# My notes",
            "",
        ])

    last_bid = None
    for r in rows:
        if book_id is None and r["book_id"] != last_bid:
            lines.append(f"## {r['title']}")
            meta_bits = []
            if r.get("authors"):
                meta_bits.append(f"by {r['authors']}")
            if r.get("status"):
                meta_bits.append(f"status: {r['status']}")
            if r.get("rating") is not None:
                meta_bits.append(f"rating: {r['rating']}/5")
            if r.get("book_tags"):
                meta_bits.append(f"tags: {r['book_tags']}")
            if meta_bits:
                lines.append(f"*{' · '.join(meta_bits)}*")
            lines.append("")
            last_bid = r["book_id"]

        if r["kind"] == "bookmark":
            b_lines = [f"Location: `{r['cfi']}`"]
            if r.get("note"):
                b_lines.extend(["", *str(r["note"]).splitlines()])
            lines.append(_obsidian_callout("bookmark", b_lines))
        else:
            q_lines = str(r.get("text") or "").splitlines() or [""]
            if r.get("note"):
                note_lines = str(r["note"]).splitlines()
                q_lines.append("")
                q_lines.append(f"**Note:** {note_lines[0]}" if note_lines else "**Note:**")
                q_lines.extend(note_lines[1:])
            lines.append(_obsidian_callout("quote", q_lines))
    return "\n".join(lines).rstrip() + "\n"


@app.get("/api/annotations/export.md")
def export_annotations(book_id: int | None = None, format: str = "markdown", user=UserDep):
    """Notes as a Markdown download — one book or the whole shelf."""
    with db.conn() as con:
        if book_id is not None and not _book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        if format == "obsidian":
            body = _format_obsidian_export(con, user["id"], book_id)
            fname = "notes-obsidian" if book_id is None else f"notes-book-{book_id}-obsidian"
            return Response(body, media_type="text/markdown; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{fname}.md"'})
        params: list = [user["id"], user["id"], user["id"], user["id"]]
        sql = f"""SELECT a.*, b.title FROM annotations a JOIN books b ON b.id=a.book_id
                 WHERE a.user_id=? AND a.book_id IN ({services.visible_book_ids_sql('?')})"""
        if book_id is not None:
            sql += " AND a.book_id=?"
            params.append(book_id)
        sql += " ORDER BY b.title, a.id"
        rows = [dict(r) for r in con.execute(sql, params)]
    lines = ["# My notes\n"]
    last_title = None
    for r in rows:
        if r["title"] != last_title:
            lines.append(f"\n## {r['title']}\n")
            last_title = r["title"]
        if r["kind"] == "bookmark":
            lines.append(f"- Bookmark at {r['cfi']}")
            continue
        lines.append(f"> {r['text']}\n")
        if r["note"]:
            lines.append(f"{r['note']}\n")
    body = "\n".join(lines) + "\n"
    fname = "notes" if book_id is None else f"notes-book-{book_id}"
    return Response(body, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.md"'})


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
    allowed = {"status", "rating", "started_at", "finished_at", "review", "tags", "reread_count"}
    fields = req.model_fields_set & allowed
    if not fields:
        raise HTTPException(400, "nothing to update")
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            raise HTTPException(404, "not found")
        book_row = con.execute("SELECT id, title, authors, isbn FROM books WHERE id=?", (book_id,)).fetchone()
        cur_row = con.execute(
            """SELECT status, rating, started_at, finished_at, review, tags, reread_count
               FROM user_book_meta WHERE user_id=? AND book_id=?""",
            (user["id"], book_id)).fetchone()
        cur_status = cur_row["status"] if cur_row else None
        new_status = req.status if "status" in fields else cur_status
        new_rating = (
            (None if req.rating == 0 else services.normalize_rating(req.rating))
            if "rating" in fields
            else (services.normalize_rating(cur_row["rating"]) if cur_row else None)
        )
        new_started = req.started_at if "started_at" in fields else (cur_row["started_at"] if cur_row else None)
        new_finished = req.finished_at if "finished_at" in fields else (cur_row["finished_at"] if cur_row else None)
        new_review = (req.review or "") if "review" in fields else (cur_row["review"] if cur_row else "")
        new_tags = services.normalize_tags(req.tags) if "tags" in fields else (cur_row["tags"] if cur_row else "")
        new_reread = (
            (0 if req.reread_count is None else req.reread_count)
            if "reread_count" in fields
            else (cur_row["reread_count"] if cur_row else 0)
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if "status" in fields and new_status == "reading" and cur_status != "reading" and "started_at" not in fields and not new_started:
            new_started = today
        if "status" in fields and new_status == "read" and cur_status != "read" and "finished_at" not in fields and not new_finished:
            new_finished = today
        con.execute(
            """INSERT INTO user_book_meta(
                 user_id, book_id, status, rating, started_at, finished_at, review, tags, reread_count
               )
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(user_id, book_id) DO UPDATE SET
                 status=excluded.status,
                 rating=excluded.rating,
                 started_at=excluded.started_at,
                 finished_at=excluded.finished_at,
                 review=excluded.review,
                 tags=excluded.tags,
                 reread_count=excluded.reread_count,
                 updated_at=datetime('now')""",
            (user["id"], book_id, new_status, new_rating, new_started, new_finished, new_review, new_tags, new_reread))
        row = con.execute(
            """SELECT status, rating, started_at, finished_at, review, tags, reread_count
               FROM user_book_meta WHERE user_id=? AND book_id=?""",
            (user["id"], book_id)).fetchone()
    norm_rating = services.normalize_rating(row["rating"])
    if background_tasks is not None and book_row:
        background_tasks.add_task(
            journal_router.scrobble_to_hardcover,
            user["id"],
            dict(book_row),
            {
                "status": row["status"],
                "rating": norm_rating,
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
            },
        )
    if req.model_fields_set <= {"status", "rating"}:
        return {"status": row["status"], "rating": norm_rating}
    return {
        "status": row["status"],
        "rating": norm_rating,
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "review": row["review"],
        "tags": row["tags"],
        "reread_count": row["reread_count"],
    }


async def _ingest(tmp: Path, orig_name: str, source: str, user_id: int,
                  fallback: dict | None = None,
                  store_id: str | None = None) -> tuple[dict, bool]:
    """Shared ingest: sha dedup -> metadata (with optional z-lib fallback fields)
    -> store -> insert -> shelf link. Returns (book, duplicate). tmp carries the
    file extension; its bytes are moved into the store on first ingest."""
    sha, md5_hex = await asyncio.to_thread(file_hashes, tmp)
    with db.conn() as con:
        row = con.execute("SELECT * FROM books WHERE sha256=?", (sha,)).fetchone()
        if row:
            book = dict(row)
            if not book.get("md5"):
                con.execute("UPDATE books SET md5=? WHERE id=? AND (md5 IS NULL OR md5='')",
                            (md5_hex, book["id"]))
                book["md5"] = md5_hex
            if store_id and not book["zlib_id"]:
                # shelf dedup hit from a store download — backfill the store link
                con.execute("UPDATE books SET zlib_id=? WHERE id=? AND zlib_id IS NULL",
                            (store_id, book["id"]))
                book["zlib_id"] = store_id
            con.execute(
                "INSERT INTO user_books(user_id, book_id, deleted_at) VALUES(?,?,NULL) "
                "ON CONFLICT(user_id, book_id) DO UPDATE SET deleted_at=NULL",
                (user_id, book["id"]),
            )
            return book, True
    meta = await metadata.build_metadata(tmp, orig_name)
    if fallback:
        if not meta["title"] or meta["title"] == "Unknown title":
            meta["title"] = fallback.get("name") or meta["title"]
        if not meta["authors"]:
            meta["authors"] = fallback.get("authors") or ""
        if not meta["categories"] and fallback.get("categories"):
            meta["categories"] = str(fallback["categories"]).split("-")[-1].strip()
        if not meta["description"] and fallback.get("description"):
            meta["description"] = str(fallback["description"])
        if not meta["isbn"] and fallback.get("isbn"):
            meta["isbn"] = str(fallback["isbn"]).strip()[:32]
        if not meta["language"] and fallback.get("language"):
            meta["language"] = str(fallback["language"]).strip()[:64]
        if not meta["year"] and fallback.get("year"):
            ym = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", str(fallback["year"]))
            if ym:
                meta["year"] = int(ym.group(1))
        if not meta["cover"] and fallback.get("cover"):
            fb_cover = str(fallback["cover"])
            if libgen_source.is_mirror_url(fb_cover):
                fetched = await libgen_source.fetch_cover(fb_cover, prefer_full=True)
                if fetched:
                    meta["cover"], meta["cover_ext"] = fetched
            else:
                img = await _fetch_bytes(fb_cover)
                if img and (img_ext := metadata._image_kind(img)):
                    meta["cover"], meta["cover_ext"] = img, img_ext
    if not meta["cover"]:  # guaranteed thumbnail: deterministic generated cover
        meta["cover"] = metadata.generated_cover(meta["title"], meta["authors"], sha)
        meta["cover_ext"] = "svg"
    size = tmp.stat().st_size
    ext_low = tmp.suffix.lstrip(".").lower()
    dest_book, created_book = await asyncio.to_thread(store_file, tmp, sha, ext_low)
    ccolor = await asyncio.to_thread(metadata.cover_color, meta["cover"], meta["cover_ext"]) if meta["cover"] else None
    cover_mtime: int | None = None
    created_cover: Path | None = None
    if meta["cover"]:
        cp = cover_path(sha, meta["cover_ext"] or "jpg")
        existed = cp.exists()
        await asyncio.to_thread(write_bytes_atomic, cp, meta["cover"])
        if not existed:
            created_cover = cp
        cover_mtime = int(cp.stat().st_mtime)
    try:
        with db.conn() as con:
            try:
                cur = con.execute(
                    """INSERT INTO books(sha256, md5, ext, size, title, norm_title, authors, isbn, language,
                       categories, description, year, series, series_index, zlib_id, cover_ext,
                       cover_color, cover_mtime, source, added_by)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (sha, md5_hex, ext_low, size, meta["title"], _norm_title(meta["title"]),
                     meta["authors"], meta["isbn"], meta["language"], meta["categories"],
                     meta["description"], meta["year"], meta.get("series") or None,
                     meta.get("series_index"), store_id, meta["cover_ext"], ccolor,
                     cover_mtime, source, user_id))
                book = dict(con.execute("SELECT * FROM books WHERE id=?", (cur.lastrowid,)).fetchone())
                dup = False
            except sqlite3.IntegrityError:
                row = con.execute("SELECT * FROM books WHERE sha256=?", (sha,)).fetchone()
                if not row:
                    raise
                book = dict(row)
                if not book.get("md5"):
                    con.execute("UPDATE books SET md5=? WHERE id=? AND (md5 IS NULL OR md5='')",
                                (md5_hex, book["id"]))
                    book["md5"] = md5_hex
                if store_id and not book["zlib_id"]:
                    con.execute("UPDATE books SET zlib_id=? WHERE id=? AND zlib_id IS NULL",
                                (store_id, book["id"]))
                    book["zlib_id"] = store_id
                dup = True
            con.execute(
                "INSERT INTO user_books(user_id, book_id, deleted_at) VALUES(?,?,NULL) "
                "ON CONFLICT(user_id, book_id) DO UPDATE SET deleted_at=NULL",
                (user_id, book["id"]),
            )
            return book, dup
    except BaseException:
        if created_book:
            dest_book.unlink(missing_ok=True)
        if created_cover:
            created_cover.unlink(missing_ok=True)
        raise


@app.post("/api/books")
async def upload(file: UploadFile = File(...), user=UserDep):
    ext = Path(file.filename or "").suffix.lower().lstrip(".")
    if ext not in metadata.EXTS:
        raise HTTPException(400, f"unsupported format, allowed: {', '.join(sorted(metadata.EXTS))}")
    fd, name = tempfile.mkstemp(dir=TMP_DIR, suffix=f".{ext}")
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
        if not metadata.validate_file_magic(tmp, ext):
            raise HTTPException(400, f"file contents do not match .{ext} format")
        book, dup = await _ingest(tmp, file.filename or "", "upload", user["id"])
        similar = []
        if not dup:  # logical dup: same normalized title+author visible to this user
            with db.conn() as con:
                similar = [dict(r) for r in con.execute(
                    f"""SELECT id, title, ext FROM books
                       WHERE id != ? AND norm_title=? AND norm_title != ''
                         AND id IN ({services.visible_book_ids_sql('?')})""",
                    (book["id"], _norm_title(book["title"]), user["id"], user["id"], user["id"]))]
        return {"book": book, "duplicate": dup, "similar": similar}
    finally:
        tmp.unlink(missing_ok=True)


@app.post("/api/books/{book_id}/replace")
async def replace_book(book_id: int, file: UploadFile = File(...), user=UserDep):
    """Upload a revised book file to replace an owned shelf book, migrating owned
    collections, journal metadata, and reading logs, and moving the old copy to Trash."""
    with db.conn() as con:
        own = con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (user["id"], book_id),
        ).fetchone()
        if not own:
            _raise404()
    ext = Path(file.filename or "").suffix.lower().lstrip(".")
    if ext not in metadata.EXTS:
        raise HTTPException(400, f"unsupported format, allowed: {', '.join(sorted(metadata.EXTS))}")
    fd, name = tempfile.mkstemp(dir=TMP_DIR, suffix=f".{ext}")
    os.close(fd)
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
        if not metadata.validate_file_magic(tmp, ext):
            raise HTTPException(400, f"file contents do not match .{ext} format")
        book, dup = await _ingest(tmp, file.filename or "", "upload", user["id"])
    finally:
        tmp.unlink(missing_ok=True)

    replaced_id: int | None = None
    if book["id"] != book_id:
        with db.conn() as con:
            unlink_targets = services.migrate_and_trash_replaced_book(
                con, user["id"], book_id, book["id"]
            )
        for p in unlink_targets:
            p.unlink(missing_ok=True)
        replaced_id = book_id
    book_out = _with_cover_v([book])[0]
    book_out["own"] = 1
    return {"book": book_out, "duplicate": dup, "replaced_book_id": replaced_id}


@app.get("/api/books/{book_id}/file")
async def book_file(book_id: int, dl: int = 0, reader: int = 0, embed_meta: int = 0, user=UserDep):
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            _raise404()
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    path = book_path(b["sha256"], b["ext"], mkdir=False)
    if not path.exists():
        _raise404()
    dispo = "attachment" if dl else "inline"
    dl_name = path.name
    if dl:
        raw_title = re.sub(r'[^A-Za-z0-9 _-]+', "_", (b["title"] or "book")).strip(" _")
        dl_name = f"{(raw_title or 'book')[:120]}.{b['ext']}"
    if embed_meta and b["ext"] == "epub":
        cover_file = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None
        try:
            data = await asyncio.to_thread(epub_tools.embed_metadata_in_epub, path, dict(b), cover_file)
            return Response(
                data,
                media_type="application/epub+zip",
                headers={
                    "Content-Disposition": f'{dispo}; filename="{dl_name}"',
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "sandbox; default-src 'none'",
                },
            )
        except (zipfile.BadZipFile, ET.ParseError, _zlib.error, EOFError, ValueError, KeyError):
            pass  # corrupt/unwritable EPUB — fall back to streaming original file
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
        if not _book_visible(con, user["id"], book_id):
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
    with db.conn() as con:
        unlink_targets = services.soft_or_hard_remove_book(con, book_id, user["id"], trash=bool(trash))
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


# ---------- API tokens (external tools / MCP clients; per-user bearer) ----------

class TokenReq(BaseModel):
    label: str = ""


@app.post("/api/tokens")
def token_create(req: TokenReq, user=UserDep):
    label = req.label.strip()[:80]
    raw, token_hash = make_api_token()
    with db.conn() as con:
        cur = con.execute("INSERT INTO api_tokens(user_id, token_hash, label) VALUES(?,?,?)",
                          (user["id"], token_hash, label))
        created = con.execute("SELECT created_at FROM api_tokens WHERE id=?",
                              (cur.lastrowid,)).fetchone()["created_at"]
    return {"token": raw, "id": cur.lastrowid, "label": label, "created_at": created}


@app.get("/api/tokens")
def token_list(user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            "SELECT id, label, created_at FROM api_tokens WHERE user_id=? ORDER BY id DESC",
            (user["id"],)).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/tokens/{token_id}")
def token_delete(token_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute("DELETE FROM api_tokens WHERE id=? AND user_id=?",
                          (token_id, user["id"]))
        if cur.rowcount == 0:
            _raise404()
    return {"ok": True}


class ShareReq(BaseModel):
    username: str


@app.post("/api/books/{book_id}/share")
def share_book(book_id: int, req: ShareReq, user=UserDep):
    with db.conn() as con:
        if not con.execute("SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                           (user["id"], book_id)).fetchone():
            _raise404()
        to = con.execute("SELECT id FROM users WHERE username=?",
                         (req.username.strip().lower(),)).fetchone()
        if not to:
            raise HTTPException(404, f"no user {req.username}")
        con.execute("INSERT OR IGNORE INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                    (book_id, user["id"], to["id"]))
    return {"ok": True}


@app.get("/api/books/{book_id}/shares")
def list_book_shares(book_id: int, user=UserDep):
    with db.conn() as con:
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b:
            _raise404()
        is_admin = user["role"] == "admin"
        if not is_admin:
            if not _book_visible(con, user["id"], book_id):
                _raise404()
            is_owner = con.execute("SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                                   (user["id"], book_id)).fetchone()
            if not is_owner:
                raise HTTPException(403, "only an owner or admin can view shares")
            rows = con.execute(
                """SELECT s.to_user AS user_id, u.username, s.created_at
                   FROM shares s JOIN users u ON u.id=s.to_user
                   WHERE s.book_id=? AND s.from_user=? ORDER BY s.created_at DESC""",
                (book_id, user["id"])).fetchall()
        else:
            rows = con.execute(
                """SELECT s.to_user AS user_id, u.username, s.created_at
                   FROM shares s JOIN users u ON u.id=s.to_user
                   WHERE s.book_id=? ORDER BY s.created_at DESC""",
                (book_id,)).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/books/{book_id}/shares/{target_user_id}")
def revoke_book_share(book_id: int, target_user_id: int, user=UserDep):
    unlink_targets: list[Path] = []
    with db.conn() as con:
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b:
            _raise404()
        is_admin = user["role"] == "admin"
        if not is_admin:
            if not _book_visible(con, user["id"], book_id):
                _raise404()
            is_owner = con.execute("SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                                   (user["id"], book_id)).fetchone()
            if not is_owner:
                raise HTTPException(403, "only an owner or admin can revoke shares")
            cur = con.execute("DELETE FROM shares WHERE book_id=? AND to_user=? AND from_user=?",
                              (book_id, target_user_id, user["id"]))
        else:
            cur = con.execute("DELETE FROM shares WHERE book_id=? AND to_user=?", (book_id, target_user_id))
        if not cur.rowcount:
            _raise404()
        services.prune_book_collection_memberships(con, book_id, target_user_id)
        unlink_targets = services.cleanup_unreferenced_books(con, [book_id])
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


class BulkBooksReq(BaseModel):
    book_ids: list[int] = Field(min_length=1, max_length=200)
    action: str = Field(pattern="^(status|delete|collection_add)$")
    status: str | None = Field(default=None, pattern="^(want|reading|read|dnf)$")
    collection_id: int | None = None


@app.post("/api/books/bulk")
def bulk_books(req: BulkBooksReq, user=UserDep):
    ids = list(dict.fromkeys(req.book_ids))
    unlink_targets: list[Path] = []
    affected = 0
    with db.conn() as con:
        col = None
        if req.action == "collection_add":
            if req.collection_id is None:
                raise HTTPException(400, "collection_id is required")
            col = _editable_collection(con, req.collection_id, user["id"])
        for bid in ids:
            if not _book_visible(con, user["id"], bid):
                continue
            if req.action == "collection_add" and col["user_id"] != user["id"] and not _book_visible(con, col["user_id"], bid):
                raise HTTPException(403, "only books accessible to the collection owner can be added")
            affected += 1
            if req.action == "status":
                cur_row = con.execute(
                    "SELECT rating FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (user["id"], bid)).fetchone()
                con.execute(
                    """INSERT INTO user_book_meta(user_id, book_id, status, rating)
                       VALUES(?,?,?,?)
                       ON CONFLICT(user_id, book_id) DO UPDATE SET
                         status=excluded.status, updated_at=datetime('now')""",
                    (user["id"], bid, req.status, cur_row["rating"] if cur_row else None))
            elif req.action == "collection_add":
                con.execute("INSERT OR IGNORE INTO collection_books(collection_id, book_id) VALUES(?,?)",
                            (req.collection_id, bid))
            elif req.action == "delete":
                con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (user["id"], bid))
                con.execute("DELETE FROM shares WHERE to_user=? AND book_id=?", (user["id"], bid))
                services.prune_book_collection_memberships(con, bid, user["id"])
                unlink_targets.extend(services.cleanup_unreferenced_books(con, [bid]))
    for p in unlink_targets:
        p.unlink(missing_ok=True)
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
    with db.conn() as con:
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                   WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
               {services.shared_by_sql(':uid')} AS shared_by,
               rp.pct AS progress_pct, m.status AS status, m.rating AS rating
               FROM books b LEFT JOIN reading_progress rp
                   ON rp.book_id=b.id AND rp.user_id=:uid
               LEFT JOIN user_book_meta m
                   ON m.book_id=b.id AND m.user_id=:uid
               WHERE b.series IS NOT NULL AND b.series != '' AND b.id IN ({services.visible_book_ids_sql(':uid')})
               ORDER BY b.series COLLATE NOCASE, b.series_index IS NULL, b.series_index, b.title""",
            {"uid": user["id"]})]
    rows = _with_cover_v(rows)
    groups: dict[str, tuple[str, list]] = {}
    for r in rows:
        key = r["series"].casefold()
        if key not in groups:
            groups[key] = (r["series"], [])
        groups[key][1].append(r)
    return [{"series": name, "count": len(bs), "books": bs} for name, bs in groups.values()]


def _editable_book(con, book_id: int, user):
    """Visible book the requester may modify: uploader or admin (content-addressed
    books are shared by reference — one edit applies to every viewer)."""
    return services.editable_book(con, book_id, user)


@app.patch("/api/books/{book_id}")
def update_book(book_id: int, req: BookPatch, user=UserDep):
    raw_fields = {k: getattr(req, k) for k in req.model_fields_set}
    if not raw_fields:
        raise HTTPException(400, "nothing to update")
    fields = services.normalize_book_fields(raw_fields)
    if not fields:
        raise HTTPException(400, "nothing to update")
    with db.conn() as con:
        _editable_book(con, book_id, user)
        sets = ", ".join(f"{k}=?" for k in fields)
        con.execute(f"UPDATE books SET {sets} WHERE id=?", (*fields.values(), book_id))
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        return _with_cover_v([dict(row)])[0]


async def _rerun_chain(b: dict, query: str) -> dict:
    """Re-run the metadata chain on a stored book. `query` (an 'Author - Title'
    hint, e.g. from the AI or the user) replaces the junk filename for parsing
    and enrichment; without it the existing title/authors seed the search.
    The chain mixes sync CPU parsing (zip reads, PDF raster) with async network —
    run it whole in a worker thread with its own loop so the serving event loop
    stays free."""
    orig = query.strip() or (f"{b['authors']} - {b['title']}" if b["authors"] else b["title"])
    path = book_path(b["sha256"], b["ext"])

    def _run() -> dict:
        return asyncio.run(metadata.build_metadata(path, orig))

    return await asyncio.to_thread(_run)


def _write_cover(sha: str, meta: dict, old_ext: str | None, old_mtime: int | None = None) -> str | None:
    return services.write_cover(sha, meta, old_ext, old_mtime)


@app.post("/api/books/{book_id}/remetadata")
async def remetadata_book(book_id: int, req: RemetaReq, user=UserDep):
    with db.conn() as con:
        b = dict(_editable_book(con, book_id, user))
        before = {k: b[k] for k in META_FIELDS}
    locked = set(parse_locked_fields(b.get("locked_fields")))
    meta = await _rerun_chain(b, req.query)  # no conn held across the slow chain
    sets: dict = {}
    for k in META_FIELDS:
        if not req.force and k in locked:
            continue
        fresh = meta.get(k)
        if fresh in (None, "", "Unknown title"):  # blank never wipes good data
            continue
        sets[k] = fresh
    if "title" in sets:
        sets["norm_title"] = _norm_title(sets["title"])
    ext = None
    if req.force or "cover" not in locked:
        ext = await asyncio.to_thread(_write_cover, b["sha256"], meta, b["cover_ext"], b.get("cover_mtime"))  # enrichment cover, if found
    with db.conn() as con:
        if sets:
            assignments = ", ".join(f"{k}=?" for k in sets)
            con.execute(f"UPDATE books SET {assignments} WHERE id=?", (*sets.values(), book_id))
        if ext:
            con.execute("UPDATE books SET cover_ext=?, cover_color=?, cover_mtime=? WHERE id=?",
                        (ext, meta.get("cover_color"), meta.get("cover_mtime"), book_id))
        row = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        after = {k: row[k] for k in META_FIELDS}
        changed = [k for k in META_FIELDS if (before[k] or None) != (after[k] or None)]
    return {"before": before, "after": after, "changed": changed}


@app.post("/api/books/{book_id}/cover")
async def refetch_cover(
    book_id: int,
    force: bool = False,
    req: Annotated[CoverReq | None, Body()] = None,
    user=UserDep,
):
    eff_force = bool(force or (req.force if req is not None else False))
    with db.conn() as con:
        b = dict(_editable_book(con, book_id, user))
    locked = set(parse_locked_fields(b.get("locked_fields")))
    if "cover" in locked and not eff_force:
        return {"updated": False, "locked": True}
    meta = await _rerun_chain(b, "")
    ext = await asyncio.to_thread(_write_cover, b["sha256"], meta, b["cover_ext"], b.get("cover_mtime"))
    if not ext:
        cur = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None
        if cur and cur.exists():
            return {"updated": False}  # real cover already on disk — leave it
        # app guarantee: every book looks like a book — deterministic placeholder
        meta["cover"] = metadata.generated_cover(b["title"], b["authors"], b["sha256"])
        meta["cover_ext"] = "svg"
        ext = await asyncio.to_thread(_write_cover, b["sha256"], meta, b["cover_ext"], b.get("cover_mtime"))
    if ext:
        with db.conn() as con:
            con.execute("UPDATE books SET cover_ext=?, cover_color=?, cover_mtime=? WHERE id=?",
                        (ext, meta.get("cover_color"), meta.get("cover_mtime"), book_id))
        return {"updated": True, "cover_ext": ext}
    return {"updated": False}


@app.put("/api/books/{book_id}/cover")
async def upload_book_cover(book_id: int, file: UploadFile = File(...), user=UserDep):
    """Upload a custom raster cover image (PNG/JPEG/WebP/GIF, <= 5 MB)."""
    with db.conn() as con:
        b = dict(_editable_book(con, book_id, user))
    buf = bytearray()
    while chunk := await file.read(1 << 16):
        buf += chunk
        if len(buf) > MAX_COVER_BYTES:
            raise HTTPException(413, f"cover exceeds maximum size ({MAX_COVER_BYTES // (1024 * 1024)} MB)")
    raw = bytes(buf)
    ext = metadata._image_kind(raw)
    if not ext:
        raise HTTPException(400, "unsupported image format (use JPEG, PNG, WebP, or GIF)")
    meta = {"cover": raw, "cover_ext": ext}
    written = await asyncio.to_thread(_write_cover, b["sha256"], meta, b["cover_ext"], b.get("cover_mtime"))
    if not written:
        raise HTTPException(500, "failed to store cover")
    with db.conn() as con:
        con.execute("UPDATE books SET cover_ext=?, cover_color=?, cover_mtime=? WHERE id=?",
                    (written, meta.get("cover_color"), meta.get("cover_mtime"), book_id))
    return {"ok": True, "cover_ext": written, "cover_v": meta.get("cover_mtime")}


# ---------- collections (per-user shelves of visible books) ----------

class CollectionReq(BaseModel):
    name: str


class BookIdReq(BaseModel):
    book_id: int


@app.get("/api/collections")
def list_collections(user=UserDep, book_id: int | None = None, editable_only: int = 0):
    """book_id optional: adds a `member` flag so the UI can render
    add-to-collection checkboxes without per-collection probes."""
    edit_filter = " AND (c.user_id=:uid OR cs.can_edit=1)" if editable_only else ""
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT c.id, c.name, COUNT(cb2.book_id) AS book_count,
                      EXISTS(SELECT 1 FROM collection_books cb
                             WHERE cb.collection_id=c.id AND cb.book_id=:bid) AS member,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE 0 END AS own,
                      CASE WHEN c.user_id=:uid THEN NULL ELSE u.username END AS shared_by,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE COALESCE(cs.can_edit, 0) END AS can_edit
               FROM collections c
               JOIN users u ON u.id=c.user_id
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
               LEFT JOIN collection_books cb2 ON cb2.collection_id=c.id
                    AND cb2.book_id IN ({services.visible_book_ids_sql(':uid')})
               WHERE (c.user_id=:uid OR cs.to_user IS NOT NULL){edit_filter}
               GROUP BY c.id ORDER BY c.name COLLATE NOCASE""",
            {"uid": user["id"], "bid": book_id if book_id is not None else -1}).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/collections")
def create_collection(req: CollectionReq, user=UserDep):
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "name required")
    with db.conn() as con:
        try:
            cur = con.execute("INSERT INTO collections(user_id, name) VALUES(?,?)",
                              (user["id"], name))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"collection '{name}' already exists")
    return {"id": cur.lastrowid, "name": name, "book_count": 0, "own": 1, "shared_by": None, "can_edit": 1}


def _own_collection(con, collection_id: int, user_id: int):
    if not con.execute("SELECT 1 FROM collections WHERE id=? AND user_id=?",
                       (collection_id, user_id)).fetchone():
        _raise404()


def _editable_collection(con, collection_id: int, user_id: int):
    row = con.execute(
        """SELECT c.id, c.user_id, cs.to_user, cs.can_edit
           FROM collections c
           LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
           WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
        (user_id, collection_id, user_id),
    ).fetchone()
    if not row:
        _raise404()
    if row["user_id"] != user_id and not row["can_edit"]:
        raise HTTPException(403, "collection is read-only")
    return row


@app.patch("/api/collections/{collection_id}")
def rename_collection(collection_id: int, req: CollectionReq, user=UserDep):
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "name required")
    with db.conn() as con:
        _own_collection(con, collection_id, user["id"])
        try:
            con.execute("UPDATE collections SET name=? WHERE id=?", (name, collection_id))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"collection '{name}' already exists")
    return {"ok": True}


@app.delete("/api/collections/{collection_id}")
def delete_collection(collection_id: int, user=UserDep):
    unlink_targets: list[Path] = []
    with db.conn() as con:
        cand_ids = [
            r["book_id"]
            for r in con.execute(
                "SELECT book_id FROM collection_books WHERE collection_id=?",
                (collection_id,),
            ).fetchall()
        ]
        cur = con.execute("DELETE FROM collections WHERE id=? AND user_id=?",
                          (collection_id, user["id"]))
        if not cur.rowcount:
            _raise404()
        for bid in cand_ids:
            services.prune_orphan_collection_memberships(con, bid)
        unlink_targets = services.cleanup_unreferenced_books(con, cand_ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/collections/{collection_id}")
def get_collection(collection_id: int, user=UserDep):
    with db.conn() as con:
        c = con.execute(
            """SELECT c.id, c.name,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE 0 END AS own,
                      CASE WHEN c.user_id=:uid THEN NULL ELSE u.username END AS shared_by,
                      CASE WHEN c.user_id=:uid THEN 1 ELSE COALESCE(cs.can_edit, 0) END AS can_edit
               FROM collections c
               JOIN users u ON u.id=c.user_id
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=:uid
               WHERE c.id=:cid AND (c.user_id=:uid OR cs.to_user IS NOT NULL)""",
            {"cid": collection_id, "uid": user["id"]}).fetchone()
        if not c:
            _raise404()
        rows = [dict(r) for r in con.execute(
            f"""SELECT b.*, EXISTS(SELECT 1 FROM user_books ub
                    WHERE ub.user_id=:uid AND ub.book_id=b.id AND ub.deleted_at IS NULL) AS own,
                {services.shared_by_sql(':uid')} AS shared_by,
                rp.pct AS progress_pct, m.status AS status, m.rating AS rating
                FROM books b JOIN collection_books cb ON cb.book_id=b.id
                LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
                LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
                WHERE cb.collection_id=:cid AND b.id IN ({services.visible_book_ids_sql(':uid')})
                ORDER BY cb.added_at DESC, b.id DESC""",
            {"uid": user["id"], "cid": collection_id})]
    return {
        "id": c["id"],
        "name": c["name"],
        "own": c["own"],
        "shared_by": c["shared_by"],
        "can_edit": c["can_edit"],
        "books": _with_cover_v(rows),
    }


@app.post("/api/collections/{collection_id}/books")
def collection_add_book(collection_id: int, req: BookIdReq, user=UserDep):
    with db.conn() as con:
        col = _editable_collection(con, collection_id, user["id"])
        if not _book_visible(con, user["id"], req.book_id):
            _raise404()
        if col["user_id"] != user["id"] and not _book_visible(con, col["user_id"], req.book_id):
            raise HTTPException(403, "only books accessible to the collection owner can be added")
        con.execute("INSERT OR IGNORE INTO collection_books(collection_id, book_id) VALUES(?,?)",
                    (collection_id, req.book_id))
    return {"ok": True}


@app.delete("/api/collections/{collection_id}/books/{book_id}")
def collection_remove_book(collection_id: int, book_id: int, user=UserDep):
    unlink_targets: list[Path] = []
    with db.conn() as con:
        _editable_collection(con, collection_id, user["id"])
        cur = con.execute(
            "DELETE FROM collection_books WHERE collection_id=? AND book_id=?",
            (collection_id, book_id))
        if not cur.rowcount:
            _raise404()
        services.prune_orphan_collection_memberships(con, book_id)
        unlink_targets = services.cleanup_unreferenced_books(con, [book_id])
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


class KindleSendReq(BaseModel):
    device_id: int


@app.post("/api/books/{book_id}/send-to-kindle")
def send_to_kindle(book_id: int, req: KindleSendReq, user=UserDep):
    with db.conn() as con:
        if not _book_visible(con, user["id"], book_id):
            _raise404()
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        d = con.execute("SELECT email FROM kindle_devices WHERE id=? AND user_id=?",
                        (req.device_id, user["id"])).fetchone()
    if not b or not d:
        _raise404()
    path = book_path(b["sha256"], b["ext"])
    if not path.exists():
        _raise404()
    cover_file = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None
    try:
        kindle_send(path, b["title"], b["authors"], d["email"], book=dict(b), cover_file=cover_file)
    except KindleError as e:
        raise HTTPException(502, str(e))
    return {"ok": True}


# ---------- book store sources (Z-Library, LibGen, pluggable registry) ----------

def _mark_shelf_rows(user_id: int, results: list[dict]) -> list[dict]:
    """Cross-check visible library books by zlib_id OR lowercase md5 so results
    already on the user's shelf from any source show 'On shelf ✓'."""
    if not results:
        return results
    raw_ids = list({str(r.get("id") or "").strip() for r in results if str(r.get("id") or "").strip()})
    if not raw_ids:
        return results
    lower_md5s = [i.lower() for i in raw_ids if re.fullmatch(r"[a-fA-F0-9]{32}", i)]
    params: dict = {"uid": user_id}
    clauses = []
    id_ph = []
    for idx, rid in enumerate(raw_ids):
        k = f"id_{idx}"
        params[k] = rid
        id_ph.append(f":{k}")
    clauses.append(f"b.zlib_id IN ({', '.join(id_ph)})")
    if lower_md5s:
        m_ph = []
        for idx, m in enumerate(lower_md5s):
            k = f"m_{idx}"
            params[k] = m
            m_ph.append(f":{k}")
        clauses.append(f"(b.md5 IS NOT NULL AND b.md5 != '' AND b.md5 IN ({', '.join(m_ph)}))")
    by_zid: dict[str, int] = {}
    by_md5: dict[str, int] = {}
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.id, b.zlib_id, b.md5 FROM books b
               WHERE b.id IN ({services.visible_book_ids_sql(':uid')})
                 AND ({' OR '.join(clauses)})""",
            params,
        ).fetchall()
    for row in rows:
        if row["zlib_id"]:
            by_zid.setdefault(str(row["zlib_id"]), row["id"])
        if row["md5"]:
            by_md5.setdefault(str(row["md5"]).lower(), row["id"])
    for r in results:
        rid = str(r.get("id") or "").strip()
        bid = by_zid.get(rid) or by_md5.get(rid.lower())
        if bid is not None:
            r["in_library"] = True
            r["book_id"] = bid
    return results


@app.get("/api/sources")
def list_sources(user=UserDep):
    return {"sources": registry.describe(), "default": registry.default_id()}


@app.get("/api/sources/search")
async def sources_search_all(q: str, page: int = 1, ext: str = "", lang: str = "", user=UserDep):
    eff_ext = _check_queue_ext(ext)
    try:
        j = await registry.search_all(q, count=25, page=page, ext=eff_ext, lang=lang.strip())
    except SourceConfigError as e:
        raise HTTPException(400, str(e))
    except SourceUnavailable as e:
        raise HTTPException(503, str(e))
    j["results"] = _mark_shelf_rows(user["id"], j["results"])
    return j


@app.get("/api/sources/queue")
def sources_queue_list(user=UserDep):
    return zlib_queue(user=user)


@app.delete("/api/sources/queue/{job_id}")
def sources_queue_remove(job_id: int, user=UserDep):
    return zlib_queue_remove(job_id, user=user)


@app.post("/api/sources/queue/{job_id}/retry")
def sources_queue_retry(job_id: int, user=UserDep):
    return zlib_queue_retry(job_id, user=user)


@app.get("/api/sources/libgen/cover")
async def libgen_cover_proxy(url: str, user=UserDep):
    """Proxy LibGen cover images with the required Referer header (LibGen serves
    HTTP 200 Content-Length: 0 to hotlinked browser requests). Host-restricted to
    configured/default LibGen mirrors."""
    fetched = await libgen_source.fetch_cover(url)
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
    eff_ext = _check_queue_ext(ext)
    count = 50 if adapter.id == "libgen" else 20
    try:
        j = await adapter.search_page(q, count=count, page=page, ext=eff_ext, lang=lang.strip())
    except SourceConfigError as e:
        raise HTTPException(400, str(e))
    except SourceUnavailable as e:
        raise HTTPException(503, str(e))
    j["results"] = _mark_shelf_rows(user["id"], j["results"])
    return j


@app.get("/api/zlib/search")
async def zlib_search(q: str, page: int = 1, ext: str = "", lang: str = "", user=UserDep):
    try:
        j = await zlib_source.search_page(
            q, count=20, page=page, ext=_check_queue_ext(ext), lang=lang.strip()
        )
    except SourceConfigError as e:
        raise HTTPException(400, str(e))
    except (ZlibUnavailable, SourceUnavailable) as e:
        raise HTTPException(503, str(e))
    j["results"] = _mark_shelf_rows(user["id"], j["results"])
    return j


@app.get("/api/zlib/limits")
async def zlib_limits(user=UserDep):
    """Aggregate pool view: users see remaining/allowed across all enabled
    accounts, not credentials. Cached quota only — no CLI spawns per view."""
    total_remaining = total_allowed = 0
    accounts = []
    for a in zlib_accounts.enabled_accounts():
        q = zlib_accounts.cached_quota(a["id"], ttl=None)  # cache-only, cheap
        remaining = q["remaining"] if q else None
        allowed = q["allowed"] if q else None
        accounts.append({"id": a["id"], "label": a["label"],
                         "email": zlib_accounts._mask_email(a["email"]),
                         "daily_remaining": remaining, "daily_allowed": allowed,
                         "reset_at": q["reset_at"] if q else "",
                         "error": a["last_error"]})
        if isinstance(remaining, int):
            total_remaining += remaining
        if isinstance(allowed, int):
            total_allowed += allowed
    if not accounts:  # no pool — fall back to a live legacy probe
        try:
            return await zlib.limits()
        except ZlibUnavailable as e:
            raise HTTPException(503, str(e))
    return {"total_remaining": total_remaining, "total_allowed": total_allowed,
            "accounts": accounts}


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


def _check_queue_ext(ext: str) -> str:
    """Queue only formats the reader can open. An empty extension is allowed —
    the real format is only known once the file lands (validated in _run_job)."""
    ext = (ext or "").lower().strip()
    if ext and ext not in metadata.EXTS:
        raise HTTPException(400, f"unsupported format '{ext}', allowed: "
                                 f"{', '.join(sorted(metadata.EXTS))}")
    return ext


def _pack_job_meta(req: ZlibQueueReq) -> str:
    extra = {}
    for k in ("isbn", "year", "language", "publisher", "description"):
        val = (getattr(req, k, "") or "").strip()
        if val:
            extra[k] = val[:1000 if k == "description" else 200]
    return json.dumps(extra) if extra else ""


def _enqueue_for_source(source_id: str, req: ZlibQueueReq, user) -> dict:
    adapter = registry.get(source_id)
    if adapter is None:
        raise HTTPException(404, f"unknown source '{source_id}'")
    try:
        bid = adapter.validate_id(req.id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    ext = _check_queue_ext(req.extension)
    meta_json = _pack_job_meta(req)
    with db.conn() as con:
        con.execute(
            """INSERT OR IGNORE INTO download_jobs
               (user_id, zlib_id, title, authors, cover_url, ext, size_text, source, meta_json)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (user["id"], bid, req.name, req.authors, req.cover,
             ext, req.size, adapter.id, meta_json))
        row = con.execute("SELECT * FROM download_jobs WHERE user_id=? AND zlib_id=?",
                          (user["id"], bid)).fetchone()
        if (
            row
            and row["status"] not in ("downloading", "processing")
            and (row["source"] != adapter.id or registry.get(row["source"]) is None)
        ):
            con.execute(
                """UPDATE download_jobs
                   SET source=?, title=?, authors=?, cover_url=?, ext=?, size_text=?, meta_json=?,
                       status='queued', error='', attempts=0, bytes_done=NULL, bytes_total=NULL,
                       next_attempt_at=NULL, updated_at=?
                   WHERE id=?""",
                (adapter.id, req.name, req.authors, req.cover, ext, req.size, meta_json,
                 _now_str(), row["id"]),
            )
            row = con.execute("SELECT * FROM download_jobs WHERE id=?", (row["id"],)).fetchone()
    return dict(row)


@app.post("/api/sources/{source_id}/queue")
def source_enqueue(source_id: str, req: ZlibQueueReq, user=UserDep):
    return _enqueue_for_source(source_id, req, user)


@app.post("/api/zlib/queue")
def zlib_enqueue(req: ZlibQueueReq, user=UserDep):
    return _enqueue_for_source("zlibrary", req, user)


@app.get("/api/zlib/queue")
def zlib_queue(user=UserDep):
    # limits are NOT included: the frontend fetches /api/zlib/limits once per
    # dialog open — calling the zlib CLI on every 3s poll would spawn a process
    # per poll.
    # in_library/book_id: did this store item already land on the user's shelf?
    # Cross-check both books.zlib_id and books.md5.
    with db.conn() as con:
        jobs = [dict(r) for r in con.execute(
            """SELECT j.*,
                      (SELECT b.id FROM books b
                       WHERE (
                           b.zlib_id = j.zlib_id
                           OR (b.md5 IS NOT NULL AND b.md5 != '' AND b.md5 = LOWER(j.zlib_id))
                       )
                       AND EXISTS (SELECT 1 FROM user_books ub
                                   WHERE ub.user_id = j.user_id AND ub.book_id = b.id AND ub.deleted_at IS NULL)
                       LIMIT 1) AS book_id
               FROM download_jobs j
               WHERE j.user_id=? ORDER BY j.id DESC LIMIT 200""",
            (user["id"],))]
    for j in jobs:
        j["in_library"] = 1 if j.get("book_id") is not None else 0
    return {"jobs": jobs}


@app.delete("/api/zlib/queue/{job_id}")
def zlib_queue_remove(job_id: int, user=UserDep):
    with db.conn() as con:
        # atomic: a job claimed by the worker between check and delete must not
        # be removed mid-download (else quota is spent for a book nobody sees)
        cur = con.execute("DELETE FROM download_jobs WHERE id=? AND user_id=? "
                          "AND status NOT IN ('downloading','processing')", (job_id, user["id"]))
        if cur.rowcount == 0:
            row = con.execute("SELECT 1 FROM download_jobs WHERE id=? AND user_id=?",
                              (job_id, user["id"])).fetchone()
            if not row:
                _raise404()
            raise HTTPException(409, "download in progress")
    return {"ok": True}


@app.post("/api/zlib/queue/{job_id}/retry")
def zlib_queue_retry(job_id: int, user=UserDep):
    with db.conn() as con:
        row = con.execute("SELECT status FROM download_jobs WHERE id=? AND user_id=?",
                          (job_id, user["id"])).fetchone()
        if not row:
            _raise404()
        if row["status"] != "failed":
            raise HTTPException(400, "only failed jobs can be retried")
        con.execute("UPDATE download_jobs SET status='queued', error='', attempts=0, "
                    "bytes_done=NULL, bytes_total=NULL, next_attempt_at=NULL, updated_at=? "
                    "WHERE id=?", (_now_str(), job_id))
    return {"ok": True}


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


def _library_context(user_id: int) -> str:
    """Compact shelf snapshot for the system prompt: visible books (own + shared,
    same rule as /api/books), most recent first, capped at 200 lines."""
    with db.conn() as con:
        rows = con.execute(
            f"""SELECT b.id, b.title, b.authors, b.categories, b.year, b.ext
               FROM books b WHERE b.id IN ({services.visible_book_ids_sql(':uid')})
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
    lines = [f"{r['id']}|{r['title']}" + (f" — {r['authors']}" if r["authors"] else "")
             + (f" [{r['categories']}]" if r["categories"] else "")
             + (f" ({r['year']})" if r["year"] else "")
             + (f" .{r['ext']}" if r["ext"] else "")
             for r in rows]
    coll_lines = [f"{c['id']}|{c['name']} ({c['n']} books)" for c in colls]
    parts = []
    if lines:
        trunc = f"\n(shelf truncated — showing the {len(lines)} most recent of {total})" if total > len(lines) else ""
        parts.append("User's shelf (id|title — authors [category] (year) .ext):\n"
                     + "\n".join(lines) + trunc)
    else:
        parts.append("User's shelf is empty.")
    if coll_lines:
        parts.append("User's collections (id|name (count)):\n" + "\n".join(coll_lines))
    return "\n\n".join(parts)


def _build_ai_chat_inputs(req: ChatReq, user_id: int):
    async def search_store(query: str, source: str | None = None,
                           ext: str = "") -> list[dict]:
        src_id = source or registry.default_id()
        adapter = registry.get(src_id)
        if adapter is None:
            raise SourceConfigError(f"unknown source '{src_id}'")
        return await adapter.search(query, count=8, ext=ext)

    def search_notebook(query: str, kind: str = "all") -> dict:
        return notebook_router.search_notebook_for_ai(user_id, query, kind=kind, limit=8)

    src_enum = "|".join(f'"{s}"' for s in registry.ids())
    src_labels = " / ".join(s.label for s in registry.all())
    system = (
        "You are the librarian of Bookplate, a self-hosted ebook library. Today is "
        f"{datetime.now().strftime('%Y-%m-%d')}. "
        "Help the user find books, organize their shelf into collections, and answer "
        "questions about their library. Ground every claim about their shelf in the "
        "context below — never invent book ids.\n\n"
        + _library_context(user_id)
        + "\n\nTools:\n"
        f"- search_store queries the real download stores ({src_labels}) "
        "for books the user could add to their download queue. Use it whenever the user "
        "wants NEW books, not for questions about their shelf.\n"
        "- search_notebook searches the user's personal Notebook (book highlights, notes, "
        "tags, and saved vocabulary). Use it when asked what they highlighted, noted, "
        "learned, or read about a topic.\n"
        "Actions: when the user's request implies concrete actions, END your reply with "
        "a fenced ```actions code block containing a JSON array. Supported types:\n"
        f'- {{"type":"queue","source":{src_enum},"id":"<store id from search_store>",'
        '"name":"","authors":"","cover":"","extension":"","size":"","isbn":"","year":"","language":"","publisher":""} — propose queueing '
        "search results (copy fields verbatim from the tool rows; source is REQUIRED "
        "and must be the store you searched — never queue an id without it).\n"
        '- {"type":"collection_create","name":"<new collection>","book_ids":[<shelf ids>]}\n'
        '- {"type":"collection_add","collection_id":<id>,"book_ids":[<shelf ids>]}\n'
        '- {"type":"remetadata","book_id":<shelf id>,"query":"Author - Title"} — re-run '
        "metadata extraction/enrichment for a shelf book with a junk title or missing "
        "thumbnail; pass the best search hint as query.\n"
        '- {"type":"refetch_cover","book_id":<shelf id>} — re-fetch a book thumbnail.\n'
        '- {"type":"update_meta","book_id":<shelf id>,"fields":{"title":"...","authors":"...","categories":"...","year":1999}} — propose explicit field corrections (whitelisted fields only).\n'
        "Metadata actions apply only to books on the user's shelf (ids from the context); "
        "the user confirms every action before it runs.\n"
        "Only propose actions the user asked for; keep the actions block last; otherwise "
        "reply in plain prose (markdown allowed)."
    )
    msgs = [{"role": m.role, "content": m.content} for m in req.messages[-16:]
            if m.role in ("user", "assistant") and m.content.strip()]
    if not msgs or msgs[-1]["role"] != "user":
        raise HTTPException(400, "last message must be from the user")
    return system, msgs, search_store, search_notebook


@app.get("/api/define")
async def define_word(word: str, user=UserDep):
    """Server-proxied English dictionary lookup so reader CSP stays connect-src 'self'."""
    clean = re.sub(r"^[^A-Za-z-]+|[^A-Za-z-]+$", "", word.strip()).lower()
    if not clean or len(clean) > 64 or not re.fullmatch(r"[a-z-]+", clean):
        raise HTTPException(400, "invalid word")
    import json as _json
    raw = await _fetch_bytes(f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(clean)}", max_bytes=262144)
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


@app.post("/api/ai/chat")
async def ai_chat_endpoint(req: ChatReq, user=UserDep):
    if not ai.ai_enabled():
        raise HTTPException(403, "AI assist is not configured (Admin → Settings)")
    if not _ai_throttle(user["id"]):
        raise HTTPException(429, "too many AI requests — wait a minute")
    system, msgs, search_store, search_notebook = _build_ai_chat_inputs(req, user["id"])
    try:
        return await ai.ai_chat(system, msgs, search_store, search_notebook=search_notebook)
    except ai.AIUnavailable as e:
        raise HTTPException(503, str(e))


@app.post("/api/ai/chat/stream")
async def ai_chat_stream_endpoint(req: ChatReq, user=UserDep):
    import json as _json
    if not ai.ai_enabled():
        raise HTTPException(403, "AI assist is not configured (Admin → Settings)")
    if not _ai_throttle(user["id"]):
        raise HTTPException(429, "too many AI requests — wait a minute")
    system, msgs, search_store, search_notebook = _build_ai_chat_inputs(req, user["id"])

    async def event_gen():
        async for ev in ai.ai_chat_stream(system, msgs, search_store, search_notebook=search_notebook):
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

def _account_ctx(a) -> dict:
    """Runtime ctx handed to with_account(): CLI env sandbox + credentials."""
    return {"id": a["id"], "dir": str(zlib_accounts.account_dir(a["id"])),
            "domain": a["domain"], "creds": (a["email"], a["password"])}


def _first_account() -> sqlite3.Row | None:
    accs = zlib_accounts.enabled_accounts()
    return accs[0] if accs else None


async def _account_limits(a: dict | None = None) -> dict:
    """Profile for one account (pool ctx) or the legacy host session.
    Snapshot each pool account's result into the quota cache + ledger."""
    if a is None:
        return await zlib.limits()
    async with zlib_accounts.POOL_LOCK:
        limits = await with_account(a, zlib.limits)
    zlib_accounts.snapshot(a["id"], limits)
    return limits


async def _quota_poller():
    """Keep the pool quota cache warm: probe stale accounts at startup, then
    every PROFILE_TTL (the cache is in-memory and dies with the process).
    Legacy (no pool) mode is untouched — /api/zlib/limits live-probes then."""
    while True:
        for a in zlib_accounts.enabled_accounts():
            if zlib_accounts.cached_quota(a["id"]):
                continue  # fresh within TTL — skip the CLI spawn
            try:
                await _account_limits(_account_ctx(a))
            except ZlibUnavailable as e:
                zlib_accounts.note_failure(a["id"], str(e))  # surface in admin UI
            except Exception:
                pass  # never let one account kill the loop
        await asyncio.sleep(zlib_accounts.PROFILE_TTL)


async def _account_history(page: int, fmt: str, a: dict | None) -> dict:
    if a is None:
        return await zlib.history(page=page, fmt=fmt)
    async with zlib_accounts.POOL_LOCK:
        return await with_account(a, zlib.history, page, fmt)


async def _account_search_page(q: str, page: int = 1, ext: str = "", count: int = 20) -> dict:
    """Search Z-Library using an enabled pool account (under POOL_LOCK) if
    configured, else fall back to the legacy host session."""
    a = _first_account()
    if a is None:
        return await zlib.search_page(q, count=count, page=page, ext=ext)
    ctx = _account_ctx(a)
    async with zlib_accounts.POOL_LOCK:
        return await with_account(ctx, zlib.search_page, q, count=count, page=page, ext=ext)


zlib_source.set_search_fn(_account_search_page)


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
    out = []
    for a in zlib_accounts.accounts():
        d = dict(a)
        d.pop("password", None)  # never leaves the server
        d["email_masked"] = zlib_accounts._mask_email(a["email"])
        q = zlib_accounts.cached_quota(a["id"], ttl=None)
        d["daily_remaining"] = q["remaining"] if q else None
        d["daily_allowed"] = q["allowed"] if q else None
        d["reset_at"] = q["reset_at"] if q else ""
        out.append(d)
    return out


class ZlibAccountReq(BaseModel):
    label: str = ""
    email: str
    password: str
    domain: str = ""


class ZlibAccountPatch(BaseModel):
    label: str | None = None
    email: str | None = None
    password: str | None = None  # empty string clears; None = untouched
    domain: str | None = None
    enabled: bool | None = None


@app.post("/api/admin/zlib/accounts")
async def admin_zlib_account_add(req: ZlibAccountReq, admin=AdminDep):
    email = req.email.strip().lower()
    if not email or not req.password:
        raise HTTPException(400, "email and password required")
    try:
        a = zlib_accounts.create(req.label.strip(), email, req.password,
                                 req.domain.strip())
    except ValueError as e:
        raise HTTPException(409, str(e))
    # one-time login right away: a bad password/domain is reported at creation,
    # not by the download worker at 3am
    if zlib.enabled:
        try:
            await _account_limits(_account_ctx(a))
        except ZlibUnavailable as e:
            zlib_accounts.note_failure(a["id"], str(e))
    services.log_audit(admin, "admin.zlib.add", f"account:{a['id']}")
    return {"id": a["id"]}


@app.patch("/api/admin/zlib/accounts/{account_id}")
async def admin_zlib_account_patch(account_id: int, req: ZlibAccountPatch,
                                   admin=AdminDep):
    a = zlib_accounts.get(account_id)
    if not a:
        _raise404()
    fields = {k: v for k, v in req.model_dump().items() if v is not None}
    if "email" in fields:
        fields["email"] = fields["email"].strip().lower()
    if "domain" in fields:
        fields["domain"] = fields["domain"].strip()
    if "password" in fields and not fields["password"]:
        del fields["password"]  # empty patch = no-op (secrets never blank by accident)
    if fields:
        async with zlib_accounts.POOL_LOCK:
            try:
                zlib_accounts.update(account_id, **fields)
            except sqlite3.IntegrityError:
                raise HTTPException(409, "email already configured in pool")
            zlib_accounts.delete_session_cache(account_id)
    return {"ok": True}


@app.delete("/api/admin/zlib/accounts/{account_id}")
def admin_zlib_account_delete(account_id: int, admin=AdminDep):
    if not zlib_accounts.get(account_id):
        _raise404()
    zlib_accounts.delete(account_id)
    services.log_audit(admin, "admin.zlib.delete", f"account:{account_id}")
    return {"ok": True}


@app.post("/api/admin/zlib/accounts/{account_id}/verify")
async def admin_zlib_account_verify(account_id: int, admin=AdminDep):
    """One-time login + profile probe: the ledger entry IS the health report."""
    a = zlib_accounts.get(account_id)
    if not a:
        _raise404()
    if not zlib.enabled:
        raise HTTPException(503, "zlib CLI not installed")
    try:
        limits = await _account_limits(_account_ctx(a))
        zlib_accounts.clear_error(account_id)
        return {"ok": True, "daily_remaining": limits.get("daily_remaining"),
                "daily_allowed": limits.get("daily_allowed")}
    except ZlibUnavailable as e:
        zlib_accounts.note_failure(account_id, str(e))
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/usage")
def admin_zlib_usage(limit: int = 100, admin=AdminDep):
    return zlib_accounts.usage(limit)


@app.get("/api/admin/zlib/limits")
async def admin_zlib_limits(account_id: int = 0, admin=AdminDep):
    a = zlib_accounts.get(account_id) if account_id else _first_account()
    try:
        return await _account_limits(_account_ctx(a) if a else None)
    except ZlibUnavailable as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/history")
async def admin_zlib_history(page: int = 1, fmt: str = "", account_id: int = 0,
                             admin=AdminDep):
    a = zlib_accounts.get(account_id) if account_id else _first_account()
    try:
        return await _account_history(page, fmt, _account_ctx(a) if a else None)
    except ZlibUnavailable as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/library")
async def admin_zlib_library(page: int = 1, account_id: int = 0, admin=AdminDep):
    a = zlib_accounts.get(account_id) if account_id else _first_account()
    try:
        return await zlib_eapi.library(page=page, account_id=a["id"] if a else None)
    except ZlibUnavailable as e:
        raise HTTPException(503, str(e))


@app.get("/api/admin/zlib/booklists")
async def admin_zlib_booklists(account_id: int = 0, admin=AdminDep):
    a = zlib_accounts.get(account_id) if account_id else _first_account()
    try:
        return await zlib_eapi.booklists(account_id=a["id"] if a else None)
    except ZlibUnavailable as e:
        raise HTTPException(503, str(e))


# ---------- download queue worker ----------

# ponytail: sequential worker is deliberate — one shared z-lib account; parallel
# downloads would burn quota and stress mirrors. Revisit only with per-account keys.
QUOTA_RECHECK_MIN = 30  # re-poll daily_remaining this often while quota is exhausted
MAX_ATTEMPTS = 3
BACKOFF_MIN = (5, 30)   # retry delay after attempt 1, 2


def _now_str(offset_min: int = 0) -> str:
    """UTC timestamp matching sqlite datetime('now') format, for string compares."""
    dt = datetime.now(timezone.utc) + timedelta(minutes=offset_min)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _job_update(job_id: int, **fields) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.conn() as con:
        con.execute(f"UPDATE download_jobs SET {cols}, updated_at=? WHERE id=?",
                    (*fields.values(), _now_str(), job_id))


def _claim_next_job() -> dict | None:
    """Atomically mark the oldest due job as downloading; None when idle.
    Also reclaims 'downloading' rows gone stale (15 min without an updated_at
    touch — active downloads bump it every second), so a job whose requeue
    update was lost to a DB hiccup self-heals instead of stranding."""
    with db.conn() as con:
        row = con.execute(
            """SELECT * FROM download_jobs
               WHERE (status IN ('queued','waiting_quota')
                      AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                  OR (status IN ('downloading','processing') AND updated_at < ?)
               ORDER BY id LIMIT 1""", (_now_str(), _now_str(-15))).fetchone()
        if not row:
            return None
        con.execute("UPDATE download_jobs SET status='downloading', updated_at=? WHERE id=?",
                    (_now_str(), row["id"]))
        return dict(row)


def _job_backoff(jid: int, job: dict, e: Exception) -> None:
    """Shared retry ladder (both sources): 3 attempts, backoff 5/30 min."""
    attempts = job["attempts"] + 1
    if attempts >= MAX_ATTEMPTS:
        _job_update(jid, status="failed", error=str(e)[:300], attempts=attempts,
                    bytes_done=None, bytes_total=None, next_attempt_at=None)
    else:
        _job_update(jid, status="queued", error=str(e)[:300], attempts=attempts,
                    bytes_done=None, bytes_total=None,
                    next_attempt_at=_now_str(BACKOFF_MIN[attempts - 1]))


def _make_progress_cb(jid: int):
    last_ts = 0.0

    def _on_progress(d: int, t: int | None) -> None:
        nonlocal last_ts
        now = time.monotonic()
        if (t and d >= t) or (now - last_ts >= 1.0):
            last_ts = now
            _job_update(jid, bytes_done=d, bytes_total=t)

    return _on_progress


async def _zlib_download(job: dict, jid: int) -> tuple[bytes, dict]:
    """Download via the account pool: rotate through enabled accounts until one
    has quota (profile-probed under the pool lock), download, ledger the result.
    All accounts exhausted/cold -> waiting_quota at the earliest reset; total
    config failure (no accounts at all) -> legacy host session, as before."""
    tried: set[int] = set()
    last_err: Exception | None = None
    on_progress = _make_progress_cb(jid)
    while True:
        acc = zlib_accounts.pick_next(exclude=tried)
        if acc is None:  # pool dry (or empty -> legacy host session below)
            break
        tried.add(acc["id"])
        ctx = _account_ctx(acc)
        try:
            async with zlib_accounts.POOL_LOCK:
                limits = await with_account(ctx, zlib.limits)
            zlib_accounts.snapshot(acc["id"], limits)
            if isinstance(limits.get("daily_remaining"), int) and limits["daily_remaining"] <= 0:
                continue  # account dry — try the next one
            async with zlib_accounts.POOL_LOCK:
                data, meta = await with_account(
                    ctx, zlib.download, job["zlib_id"],
                    on_progress=on_progress,
                    expected_size=parse_size(job["size_text"]))
            q = zlib_accounts.cached_quota(acc["id"], ttl=None)
            if q and isinstance(q.get("remaining"), int) and q["remaining"] > 0:
                q["remaining"] -= 1  # profile re-probe is pointless — the download just proved it
            zlib_accounts.record_event(acc["id"], "download_ok", detail=job["title"][:200])
            zlib_accounts.clear_error(acc["id"])
            return data, meta
        except ZlibUnavailable as e:
            last_err = e
            zlib_accounts.note_failure(acc["id"], str(e))
            zlib_accounts.record_event(acc["id"], "download_fail", detail=str(e))
            if zlib_accounts.QUOTA_ERR.search(str(e)):
                continue  # quota-shaped: this account is done for today — next one
            raise  # mirror/network trouble: normal backoff ladder, don't rotate
    reset = zlib_accounts.pool_exhausted()
    if reset:
        zlib_accounts.record_event(0, "cooldown", detail=f"pool exhausted, resume {reset}")
        _job_update(jid, status="waiting_quota", next_attempt_at=max(_now_str(), reset),
                    error=f"all Z-Library accounts exhausted — waiting for the daily reset ({reset})")
        raise _StopJob()  # waiting_quota already recorded — skip the backoff ladder
    if tried:
        raise last_err or ZlibUnavailable("no usable Z-Library account")
    # legacy: no pool configured — old single-account behavior (quota probe + download)
    try:
        limits = await zlib.limits()
        if isinstance(limits.get("daily_remaining"), int) and limits["daily_remaining"] <= 0:
            _job_update(jid, status="waiting_quota", next_attempt_at=_now_str(QUOTA_RECHECK_MIN),
                        error="daily Z-Library quota exhausted — waiting for the reset")
            raise _StopJob()
    except ZlibUnavailable:
        pass  # quota probe failed — attempt the download anyway
    return await zlib.download(
        job["zlib_id"],
        on_progress=on_progress,
        expected_size=parse_size(job["size_text"]))


class _StopJob(Exception):
    """Internal: job state was fully handled (waiting_quota) — not an error."""


async def _run_job(job: dict) -> None:
    jid = job["id"]
    src_id = (job.get("source") or "zlibrary").strip().lower()
    adapter = registry.get(src_id)
    try:
        if src_id in ("zlibrary", "zlib"):
            data, meta = await _zlib_download(job, jid)
        elif adapter is None:
            _job_update(
                jid,
                status="failed",
                error=f"source '{src_id}' is no longer available",
                next_attempt_at=None,
            )
            return
        else:
            data, meta = await adapter.download(
                job["zlib_id"],
                on_progress=_make_progress_cb(jid),
                expected_size=parse_size(job["size_text"]),
            )
    except (ZlibConfigError, SourceConfigError) as e:
        _job_update(jid, status="failed", error=str(e)[:300], next_attempt_at=None)
        return
    except _StopJob:
        return  # job state (waiting_quota) already recorded by the pool logic
    except (ZlibUnavailable, SourceUnavailable) as e:
        _job_backoff(jid, job, e)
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
    book_src_tag = adapter.book_source_tag if adapter is not None else src_id
    fd, name = tempfile.mkstemp(dir=TMP_DIR, suffix=f".{ext}")
    os.close(fd)  # mkstemp leaks an fd if the int is discarded
    tmp = Path(name)
    try:
        await asyncio.to_thread(tmp.write_bytes, data)
        if not await asyncio.to_thread(metadata.validate_file_magic, tmp, ext):
            _job_update(
                jid,
                status="failed",
                error=f"downloaded file does not match expected format '{ext}'",
                next_attempt_at=None,
            )
            return
        await _ingest(tmp, meta["_filename"],
                      book_src_tag,
                      job["user_id"],
                      fallback=fallback,
                      store_id=str(job["zlib_id"]))
    finally:
        tmp.unlink(missing_ok=True)
    _job_update(jid, status="done", error="")


async def download_worker():
    while True:
        job = None
        try:
            job = _claim_next_job()
            if job:
                try:  # a poisoned job must fail alone, never kill the queue task
                    await _run_job(job)
                except Exception as e:  # noqa: BLE001
                    _job_update(job["id"], status="failed", error=str(e)[:300], next_attempt_at=None)
            else:
                await asyncio.sleep(5)
        except Exception as e:  # noqa: BLE001 — DB hiccup etc: never let the queue task die
            print(f"download_worker: {e!r}", flush=True)
            if job:  # claim happened before the failure — put it back for a later pass
                try:
                    _job_update(job["id"], status="queued", next_attempt_at=_now_str(1))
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

class NoCacheStaticFiles(StaticFiles):
    """Revalidate every asset each load (ETag -> 304 when unchanged): browsers
    otherwise heuristic-cache JS/HTML and keep running a stale frontend after a
    deploy. Stamp every file response rather than intercepting routes — a
    catch-all route 404s sibling files (reader.html was the casualty)."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/", NoCacheStaticFiles(directory=WEB_DIR, html=True), name="web")
