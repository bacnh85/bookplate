"""Expiring Public Share Links (/api/public-links, /s/{token}...) & Collection Shares."""
import hashlib
import hmac
import html
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from .. import auth, db, oidc, services
from ..auth import UserDep
from ..storage import book_path, cover_path

router = APIRouter()

_ALLOWED_COVER_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "svg"}
_SHARE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'"
_SHARE_COOKIE_TTL = 12 * 3600


def _fmt_bytes(n: int | None) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(n or 0)} B"


def _parse_utc_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _safe_dl_filename(title: str | None, ext: str | None) -> str:
    raw = re.sub(r"[^A-Za-z0-9 _-]+", "_", (title or "book")).strip(" _")
    stem = (raw or "book")[:120]
    clean_ext = re.sub(r"[^A-Za-z0-9]+", "", (ext or "bin").lower()) or "bin"
    return f"{stem}.{clean_ext}"


def _share_headers() -> dict[str, str]:
    return {
        "Content-Security-Policy": _SHARE_CSP,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }


def _sign_unlock_cookie(link: dict, exp_ts: int) -> str:
    payload = f"{link['id']}:{link['token_hash'][:16]}:{exp_ts}"
    sig = hmac.new(auth._secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp_ts}.{sig}"


def _valid_unlock_cookie(request: Request, link: dict) -> bool:
    if not link["password_hash"]:
        return True
    raw = request.cookies.get(f"bp_share_{link['id']}", "")
    if not raw or "." not in raw:
        return False
    exp_str, sig = raw.split(".", 1)
    if not exp_str.isdigit():
        return False
    exp_ts = int(exp_str)
    if exp_ts <= int(time.time()):
        return False
    expected = _sign_unlock_cookie(link, exp_ts)
    return hmac.compare_digest(f"{exp_ts}.{sig}", expected)


def _resolve_public_link(con, token: str) -> dict:
    tok = (token or "").strip()
    if not tok:
        raise HTTPException(404, "not found")
    h = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    row = con.execute("SELECT * FROM public_links WHERE token_hash=?", (h,)).fetchone()
    if not row or row["revoked_at"] is not None:
        raise HTTPException(404, "not found")
    link = dict(row)
    exp_dt = _parse_utc_ts(link.get("expires_at"))
    if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
        raise HTTPException(410, "share link expired")
    if link["target_type"] == "book":
        if not con.execute(
            "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
            (link["user_id"], link["target_id"]),
        ).fetchone():
            raise HTTPException(404, "not found")
        if not con.execute("SELECT 1 FROM books WHERE id=?", (link["target_id"],)).fetchone():
            raise HTTPException(404, "not found")
    elif link["target_type"] == "collection":
        col = con.execute(
            "SELECT 1 FROM collections WHERE id=? AND user_id=?",
            (link["target_id"], link["user_id"]),
        ).fetchone()
        if not col:
            raise HTTPException(404, "not found")
    else:
        raise HTTPException(404, "not found")
    return link


def _resolve_public_link_checked(con, token: str, request: Request) -> dict:
    ip = auth.client_ip(request)
    auth.check_rate_limit("public_share", ip, 30, 300)
    try:
        return _resolve_public_link(con, token)
    except HTTPException as exc:
        if exc.status_code == 404:
            auth.record_attempt("public_share", ip, 300)
        raise


def _target_books_for_link(con, link: dict) -> tuple[str, list[dict]]:
    if link["target_type"] == "book":
        b = con.execute("SELECT * FROM books WHERE id=?", (link["target_id"],)).fetchone()
        if not b:
            raise HTTPException(404, "not found")
        return b["title"] or "Shared Book", [dict(b)]
    col = con.execute(
        "SELECT id, name FROM collections WHERE id=? AND user_id=?",
        (link["target_id"], link["user_id"]),
    ).fetchone()
    if not col:
        raise HTTPException(404, "not found")
    rows = con.execute(
        f"""SELECT b.* FROM books b
            JOIN collection_books cb ON cb.book_id=b.id
            WHERE cb.collection_id=?
              AND b.id IN ({services.visible_book_ids_sql("?")})
            ORDER BY cb.added_at DESC, b.id DESC""",
        (link["target_id"], link["user_id"], link["user_id"], link["user_id"]),
    ).fetchall()
    return col["name"], [dict(r) for r in rows]


def _resolve_book_in_link(con, link: dict, book_id: int) -> dict:
    if link["target_type"] == "book":
        if book_id != link["target_id"]:
            raise HTTPException(404, "not found")
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(404, "not found")
        return dict(b)
    b = con.execute(
        f"""SELECT b.* FROM books b
            JOIN collection_books cb ON cb.book_id=b.id
            WHERE cb.collection_id=? AND b.id=?
              AND b.id IN ({services.visible_book_ids_sql("?")})""",
        (link["target_id"], book_id, link["user_id"], link["user_id"], link["user_id"]),
    ).fetchone()
    if not b:
        raise HTTPException(404, "not found")
    return dict(b)


_PAGE_CSS = """
:root { --paper:#F6F3EC; --card:#FFFDF8; --ink:#26221C; --ink-soft:#5C5648; --line:#E3DDD0; --accent:#7C2D2D; --accent-ink:#FFFDF8; --danger:#8A3B3B; }
* { box-sizing:border-box; }
body { margin:0; padding:32px 16px; background:var(--paper); color:var(--ink); font:400 16px/1.5 system-ui,-apple-system,'Segoe UI',sans-serif; }
.wrap { max-width:760px; margin:0 auto; }
.brand { font-family:Georgia,'Palatino Linotype',Palatino,serif; font-size:1.4rem; font-weight:600; margin:0 0 20px; }
.brand span { color:var(--accent); }
.card { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:24px; box-shadow:0 2px 8px rgba(38,34,28,.08); }
.book-row { display:flex; gap:20px; align-items:flex-start; }
.book-row + .book-row { margin-top:20px; padding-top:20px; border-top:1px solid var(--line); }
.cover { width:120px; height:180px; object-fit:cover; border-radius:4px; background:var(--line); flex:none; box-shadow:0 1px 4px rgba(38,34,28,.12); }
.cover-ph { width:120px; height:180px; border-radius:4px; background:var(--line); flex:none; display:flex; align-items:center; justify-content:center; padding:8px; text-align:center; font-family:Georgia,serif; font-size:.9rem; color:var(--ink-soft); }
h1,h2 { font-family:Georgia,'Palatino Linotype',Palatino,serif; margin:0 0 6px; line-height:1.25; }
.authors { color:var(--accent); font-style:italic; margin-bottom:8px; }
.meta { font-size:.875rem; color:var(--ink-soft); margin-bottom:12px; display:flex; flex-wrap:wrap; gap:10px; }
.desc { margin:10px 0 14px; font-size:.95rem; white-space:pre-line; }
.btn { display:inline-block; background:var(--accent); color:var(--accent-ink); text-decoration:none; border:0; border-radius:4px; padding:8px 16px; font:inherit; cursor:pointer; }
.btn-disabled { display:inline-block; background:var(--line); color:var(--ink-soft); border-radius:4px; padding:8px 16px; font-size:.9rem; }
.banner { font-size:.85rem; color:var(--ink-soft); margin-bottom:16px; display:flex; flex-wrap:wrap; gap:12px; }
.pill { border:1px solid var(--line); border-radius:4px; padding:2px 8px; background:var(--paper); }
form { display:flex; flex-direction:column; gap:12px; max-width:340px; }
input[type=password] { font:inherit; padding:8px 12px; border:1px solid var(--line); border-radius:4px; background:var(--paper); color:var(--ink); }
.err { color:var(--danger); font-size:.875rem; }
@media (max-width:560px) { .book-row { flex-direction:column; } }
"""


def _render_password_page(token: str, label: str = "", error: str = "") -> str:
    safe_tok = quote(token, safe="")
    title_txt = html.escape(label) if label else "Password Required"
    err_html = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title_txt} — Bookplate</title>
<style>{_PAGE_CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="brand">Bookplate<span>.</span></div>
  <div class="card">
    <h1>{title_txt}</h1>
    <p class="meta">This shared link is password-protected.</p>
    <form method="post" action="/s/{safe_tok}/unlock">
      <input type="password" name="password" placeholder="Enter password" required autofocus>
      {err_html}
      <div><button class="btn" type="submit">Unlock</button></div>
    </form>
  </div>
</div>
</body>
</html>"""


def _render_share_page(token: str, link: dict, target_title: str, books: list[dict]) -> str:
    safe_tok = quote(token, safe="")
    label = (link.get("label") or "").strip()
    page_title = html.escape(label or target_title or "Shared Book")
    pills: list[str] = []
    if label:
        pills.append(f'<span class="pill">{html.escape(label)}</span>')
    if link.get("max_downloads") is not None:
        rem = max(0, int(link["max_downloads"]) - int(link.get("download_count") or 0))
        pills.append(f'<span class="pill">{rem} download{"s" if rem != 1 else ""} remaining</span>')
    if link.get("expires_at"):
        pills.append(f'<span class="pill">Expires {html.escape(str(link["expires_at"])[:16])} UTC</span>')
    banner = f'<div class="banner">{"".join(pills)}</div>' if pills else ""

    limit_reached = (
        link.get("max_downloads") is not None
        and int(link.get("download_count") or 0) >= int(link["max_downloads"])
    )

    items_html: list[str] = []
    for b in books:
        bid = int(b["id"])
        title = html.escape(b.get("title") or "Untitled")
        authors = html.escape(b.get("authors") or "")
        desc = html.escape((b.get("description") or "")[:1200])
        ext = html.escape((b.get("ext") or "").upper())
        size = html.escape(_fmt_bytes(b.get("size")))
        has_cov = bool(b.get("cover_ext") and b["cover_ext"].lower() in _ALLOWED_COVER_EXTS)
        cov_html = (
            f'<img class="cover" src="/s/{safe_tok}/cover/{bid}" alt="{title}">'
            if has_cov
            else f'<div class="cover-ph">{title}</div>'
        )
        dl_html = (
            '<span class="btn-disabled">Download limit reached</span>'
            if limit_reached
            else f'<a class="btn" href="/s/{safe_tok}/download/{bid}">Download {ext}</a>'
        )
        items_html.append(f"""
        <div class="book-row">
          {cov_html}
          <div>
            <h2>{title}</h2>
            {f'<div class="authors">{authors}</div>' if authors else ''}
            <div class="meta"><span>{ext}</span><span>{size}</span></div>
            {f'<div class="desc">{desc}</div>' if desc else ''}
            {dl_html}
          </div>
        </div>""")

    if not items_html:
        items_html.append('<p class="meta">No books in this shared collection.</p>')

    col_head = (
        f"<h1>{html.escape(target_title)}</h1><p class=\"meta\">{len(books)} book{'s' if len(books) != 1 else ''}</p>"
        if link["target_type"] == "collection"
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{page_title} — Bookplate</title>
<style>{_PAGE_CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="brand">Bookplate<span>.</span></div>
  {banner}
  <div class="card">
    {col_head}
    {"".join(items_html)}
  </div>
</div>
</body>
</html>"""


# ---------- Authenticated Public Share Links API ----------

class PublicLinkReq(BaseModel):
    target_type: str = Field(pattern="^(book|collection)$")
    target_id: int
    label: str = Field(default="", max_length=120)
    password: str = Field(default="", max_length=256)
    max_downloads: int | None = None
    expires_hours: int | None = None


@router.get("/api/public-links")
def list_public_links(
    target_type: str | None = None,
    target_id: int | None = None,
    user=UserDep,
):
    if target_type is not None and target_type not in ("book", "collection"):
        raise HTTPException(400, "target_type must be 'book' or 'collection'")
    sql = """SELECT pl.*,
                    CASE
                      WHEN pl.target_type='book' THEN COALESCE((SELECT b.title FROM books b WHERE b.id=pl.target_id), '(deleted book)')
                      WHEN pl.target_type='collection' THEN COALESCE((SELECT c.name FROM collections c WHERE c.id=pl.target_id), '(deleted collection)')
                      ELSE ''
                    END AS target_title
             FROM public_links pl
             WHERE pl.user_id=?"""
    params: list = [user["id"]]
    if target_type is not None:
        sql += " AND pl.target_type=?"
        params.append(target_type)
    if target_id is not None:
        sql += " AND pl.target_id=?"
        params.append(target_id)
    sql += " ORDER BY pl.created_at DESC, pl.id DESC"
    with db.conn() as con:
        rows = con.execute(sql, params).fetchall()
    return [
        {
            "id": r["id"],
            "token_prefix": r["token_prefix"],
            "url_path": None,
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "target_title": r["target_title"],
            "label": r["label"],
            "has_password": bool(r["password_hash"]),
            "max_downloads": r["max_downloads"],
            "download_count": r["download_count"],
            "expires_at": r["expires_at"],
            "revoked_at": r["revoked_at"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


@router.post("/api/public-links", status_code=201)
def create_public_link(req: PublicLinkReq, user=UserDep):
    if req.max_downloads is not None and req.max_downloads < 1:
        raise HTTPException(400, "max_downloads must be >= 1")
    if req.expires_hours is not None and not (1 <= req.expires_hours <= 8760):
        raise HTTPException(400, "expires_hours must be between 1 and 8760")

    label = req.label.strip()[:120]
    pw_hash = auth.hash_password(req.password) if req.password else ""
    expires_at = (
        (datetime.now(timezone.utc) + timedelta(hours=req.expires_hours)).strftime("%Y-%m-%d %H:%M:%S")
        if req.expires_hours is not None
        else None
    )

    with db.conn() as con:
        if req.target_type == "book":
            if not con.execute(
                "SELECT 1 FROM user_books WHERE user_id=? AND book_id=? AND deleted_at IS NULL",
                (user["id"], req.target_id),
            ).fetchone():
                raise HTTPException(404, "not found")
        else:
            col = con.execute(
                "SELECT 1 FROM collections WHERE id=? AND user_id=?",
                (req.target_id, user["id"]),
            ).fetchone()
            if not col:
                raise HTTPException(404, "not found")

        token = "sh_" + secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        token_prefix = token[:10]
        cur = con.execute(
            """INSERT INTO public_links(
                 token_hash, token_prefix, user_id, target_type, target_id,
                 label, password_hash, max_downloads, expires_at
               ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                token_hash,
                token_prefix,
                user["id"],
                req.target_type,
                req.target_id,
                label,
                pw_hash,
                req.max_downloads,
                expires_at,
            ),
        )
        link_id = cur.lastrowid

    return {
        "id": link_id,
        "token": token,
        "url": f"/s/{token}",
        "token_prefix": token_prefix,
        "target_type": req.target_type,
        "target_id": req.target_id,
        "label": label,
        "has_password": bool(pw_hash),
        "max_downloads": req.max_downloads,
        "download_count": 0,
        "expires_at": expires_at,
    }


@router.delete("/api/public-links/{link_id}")
def revoke_public_link(link_id: int, user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT id, revoked_at FROM public_links WHERE id=? AND user_id=?",
            (link_id, user["id"]),
        ).fetchone()
        if not row:
            raise HTTPException(404, "not found")
        if row["revoked_at"] is None:
            con.execute(
                "UPDATE public_links SET revoked_at=datetime('now') WHERE id=? AND user_id=?",
                (link_id, user["id"]),
            )
    return {"ok": True}


# ---------- Authenticated Collection Shares API ----------

class CollectionShareReq(BaseModel):
    username: str
    can_edit: bool = False


@router.get("/api/collections/{collection_id}/shares")
def list_collection_shares(collection_id: int, user=UserDep):
    with db.conn() as con:
        col = con.execute(
            "SELECT 1 FROM collections WHERE id=? AND user_id=?",
            (collection_id, user["id"]),
        ).fetchone()
        if not col:
            raise HTTPException(404, "not found")
        rows = con.execute(
            """SELECT cs.to_user AS user_id, u.username, cs.can_edit, cs.created_at
               FROM collection_shares cs
               JOIN users u ON u.id=cs.to_user
               WHERE cs.collection_id=?
               ORDER BY cs.created_at DESC, u.username""",
            (collection_id,),
        ).fetchall()
    return [
        {
            "user_id": r["user_id"],
            "username": r["username"],
            "can_edit": bool(r["can_edit"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


@router.post("/api/collections/{collection_id}/shares")
def share_collection(collection_id: int, req: CollectionShareReq, user=UserDep):
    uname = req.username.strip().lower()
    with db.conn() as con:
        col = con.execute(
            "SELECT 1 FROM collections WHERE id=? AND user_id=?",
            (collection_id, user["id"]),
        ).fetchone()
        if not col:
            raise HTTPException(404, "not found")
        target = con.execute(
            "SELECT id, username, status FROM users WHERE username=?",
            (uname,),
        ).fetchone()
        if not target or target["status"] != "active":
            raise HTTPException(404, f"no user {req.username}")
        if target["id"] == user["id"]:
            raise HTTPException(400, "cannot share collection with yourself")
        con.execute(
            """INSERT INTO collection_shares(collection_id, to_user, can_edit)
               VALUES(?,?,?)
               ON CONFLICT(collection_id, to_user) DO UPDATE SET can_edit=excluded.can_edit""",
            (collection_id, target["id"], 1 if req.can_edit else 0),
        )
        row = con.execute(
            """SELECT cs.to_user AS user_id, u.username, cs.can_edit, cs.created_at
               FROM collection_shares cs
               JOIN users u ON u.id=cs.to_user
               WHERE cs.collection_id=? AND cs.to_user=?""",
            (collection_id, target["id"]),
        ).fetchone()
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "can_edit": bool(row["can_edit"]),
        "created_at": row["created_at"],
    }


@router.delete("/api/collections/{collection_id}/shares/{target_user_id}")
def revoke_collection_share(collection_id: int, target_user_id: int, user=UserDep):
    unlink_targets = []
    with db.conn() as con:
        col = con.execute(
            "SELECT 1 FROM collections WHERE id=? AND user_id=?",
            (collection_id, user["id"]),
        ).fetchone()
        if not col:
            raise HTTPException(404, "not found")
        cand_ids = [
            r["book_id"]
            for r in con.execute(
                "SELECT book_id FROM collection_books WHERE collection_id=?",
                (collection_id,),
            ).fetchall()
        ]
        cur = con.execute(
            "DELETE FROM collection_shares WHERE collection_id=? AND to_user=?",
            (collection_id, target_user_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "not found")
        for bid in cand_ids:
            services.prune_orphan_collection_memberships(con, bid)
        unlink_targets = services.cleanup_unreferenced_books(con, cand_ids)
    for p in unlink_targets:
        p.unlink(missing_ok=True)
    return {"ok": True}


# ---------- Public Guest Share Routes (/s/{token}...) ----------

@router.post("/s/{token}/unlock")
def public_link_unlock(token: str, request: Request, password: str = Form("")):
    ip = auth.client_ip(request)
    with db.conn() as con:
        link = _resolve_public_link_checked(con, token, request)
    if not link["password_hash"]:
        return RedirectResponse(f"/s/{quote(token, safe='')}", status_code=303)
    if not auth.verify_password(password, link["password_hash"]):
        auth.record_attempt("public_share", ip, 300)
        return HTMLResponse(
            _render_password_page(token, link["label"], "Incorrect password."),
            status_code=403,
            headers=_share_headers(),
        )
    auth.clear_attempts("public_share", ip)
    exp_ts = int(time.time()) + _SHARE_COOKIE_TTL
    cookie_val = _sign_unlock_cookie(link, exp_ts)
    resp = RedirectResponse(f"/s/{quote(token, safe='')}", status_code=303)
    resp.set_cookie(
        f"bp_share_{link['id']}",
        cookie_val,
        httponly=True,
        samesite="lax",
        secure=oidc.is_https(request),
        path="/s/",
        max_age=_SHARE_COOKIE_TTL,
    )
    return resp


@router.get("/s/{token}")
def public_link_view(token: str, request: Request):
    with db.conn() as con:
        link = _resolve_public_link_checked(con, token, request)
        if link["password_hash"] and not _valid_unlock_cookie(request, link):
            return HTMLResponse(
                _render_password_page(token, link["label"]),
                headers=_share_headers(),
            )
        target_title, books = _target_books_for_link(con, link)
    return HTMLResponse(
        _render_share_page(token, link, target_title, books),
        headers=_share_headers(),
    )


@router.get("/s/{token}/cover/{book_id}")
def public_link_cover(token: str, book_id: int, request: Request):
    with db.conn() as con:
        link = _resolve_public_link_checked(con, token, request)
        if link["password_hash"] and not _valid_unlock_cookie(request, link):
            raise HTTPException(403, "password required")
        b = _resolve_book_in_link(con, link, book_id)
    if not b.get("cover_ext") or b["cover_ext"].lower() not in _ALLOWED_COVER_EXTS:
        raise HTTPException(404, "no cover")
    path = cover_path(b["sha256"], b["cover_ext"], mkdir=False)
    if not path.exists():
        raise HTTPException(404, "no cover")
    return FileResponse(
        path,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
        },
    )


@router.get("/s/{token}/download/{book_id}")
def public_link_download(token: str, book_id: int, request: Request):
    with db.conn() as con:
        link = _resolve_public_link_checked(con, token, request)
        if link["password_hash"] and not _valid_unlock_cookie(request, link):
            raise HTTPException(403, "password required")
        b = _resolve_book_in_link(con, link, book_id)
        path = book_path(b["sha256"], b["ext"], mkdir=False)
        if not path.exists():
            raise HTTPException(404, "not found")
        cur = con.execute(
            "UPDATE public_links SET download_count = download_count + 1 "
            "WHERE id=? AND revoked_at IS NULL "
            "AND (max_downloads IS NULL OR download_count < max_downloads)",
            (link["id"],),
        )
        if cur.rowcount != 1:
            raise HTTPException(410, "Download limit reached")
    dl_name = _safe_dl_filename(b.get("title"), b.get("ext"))
    return FileResponse(
        path,
        filename=dl_name,
        headers={
            "Content-Disposition": f'attachment; filename="{dl_name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "no-store",
        },
    )
