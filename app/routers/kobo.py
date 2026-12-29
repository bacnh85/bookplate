"""Native Kobo Sync & Store API emulation (/api/kobo/... and /kobo/{token}/...)."""
import asyncio
import base64
import hashlib
import json
import math
import re
import secrets
import sqlite3
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from .. import auth, db, epub_tools, oidc, reading_activity, services, settings
from ..auth import UserDep
from ..collections import evaluate_smart_shelf
from ..storage import book_path, cover_path
from . import journal as journal_router

router = APIRouter()

_KOBO_FORMATS = ("epub", "pdf", "cbz", "fb2")
_ALLOWED_DOWNLOAD_FMTS = ("epub", "kepub", "pdf", "cbz")
_ALLOWED_COVER_EXTS = ("jpg", "jpeg", "png", "gif", "webp", "svg")
_VALID_SHELF_TYPES = ("all", "collection", "smart_shelf")
SYNC_PAGE_SIZE = 100


def _base_url(request: Request) -> str:
    pub = settings.get("oidc.public_url", "").strip().rstrip("/")
    if pub:
        return pub
    if oidc._is_trusted_proxy(request):
        proto = oidc._forwarded_proto(request) or request.url.scheme
        xf_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if xf_host:
            return f"{proto}://{xf_host}"
        host_hdr = request.headers.get("host", "").strip()
        if host_hdr and proto != request.url.scheme:
            return f"{proto}://{host_hdr}"
    return str(request.base_url).rstrip("/")


def _book_uuid(book_id: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookplate:book:{book_id}"))


def _kobo_ts(ts: str | None = None) -> str:
    if ts:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(ts[:19], fmt).replace(tzinfo=timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                continue
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kobo_auth(token: str, request: Request) -> dict:
    ip = auth.client_ip(request)
    auth.check_rate_limit("kobo_auth", ip, 30, 300)
    tok = (token or "").strip()
    if tok.startswith("kobo_") and len(tok) >= 16:
        h = hashlib.sha256(tok.encode()).hexdigest()
        with db.conn() as con:
            row = con.execute(
                """SELECT kt.*, u.username, u.role, u.status AS user_status
                   FROM kobo_tokens kt
                   JOIN users u ON u.id = kt.user_id
                   WHERE kt.token_hash = ?""",
                (h,),
            ).fetchone()
        if row and row["user_status"] == "active" and row["enabled"] == 1:
            auth.clear_attempts("kobo_auth", ip)
            return dict(row)
    auth.record_attempt("kobo_auth", ip, 300)
    raise HTTPException(401, "invalid or disabled kobo token")


def _visible_kobo_books_map(con: sqlite3.Connection, user_id: int) -> dict[int, dict]:
    rows = con.execute(
        f"""SELECT b.*,
                  rp.pct AS progress_pct, rp.cfi AS cfi, rp.updated_at AS progress_updated_at,
                  m.status AS status, m.rating AS rating, COALESCE(m.tags, '') AS tags,
                  m.updated_at AS meta_updated_at
           FROM books b
           LEFT JOIN reading_progress rp ON rp.book_id=b.id AND rp.user_id=:uid
           LEFT JOIN user_book_meta m ON m.book_id=b.id AND m.user_id=:uid
           WHERE b.id IN ({services.visible_book_ids_sql(':uid')})""",
        {"uid": user_id},
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def _resolve_book_by_uuid(
    con: sqlite3.Connection,
    user_id: int,
    book_uuid: str,
    *,
    include_synced: bool = False,
) -> dict | None:
    target = (book_uuid or "").strip().lower()
    if not target:
        return None
    vis = _visible_kobo_books_map(con, user_id)
    if target.isdigit():
        bid = int(target)
        if bid in vis:
            return vis[bid]
    for bid, b in vis.items():
        if _book_uuid(bid).lower() == target:
            return b
    if include_synced:
        srows = con.execute(
            "SELECT book_id FROM kobo_synced_books WHERE user_id=?",
            (user_id,),
        ).fetchall()
        for r in srows:
            bid = r["book_id"]
            if (target.isdigit() and int(target) == bid) or _book_uuid(bid).lower() == target:
                return {"id": bid}
    return None


def _target_books(con: sqlite3.Connection, user_id: int, cfg: dict) -> tuple[list[dict], bool]:
    """Return ``(books, scope_missing)``. When a scoped Collection/Smart Shelf is
    missing or unshared, ``scope_missing=True`` prevents wiping the Kobo device."""
    vis = _visible_kobo_books_map(con, user_id)
    shelf_type = cfg.get("shelf_type") or "all"
    shelf_id = cfg.get("shelf_id")

    if shelf_type == "collection" and shelf_id:
        col = con.execute(
            """SELECT 1 FROM collections c
               LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
               WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
            (user_id, shelf_id, user_id),
        ).fetchone()
        if not col:
            return [], True
        c_rows = con.execute(
            """SELECT cb.book_id
               FROM collection_books cb
               JOIN books b ON b.id = cb.book_id
               WHERE cb.collection_id=?
               ORDER BY cb.added_at DESC, b.id DESC""",
            (shelf_id,),
        ).fetchall()
        out = []
        for r in c_rows:
            b = vis.get(r["book_id"])
            if b and (b.get("ext") or "").lower() in _KOBO_FORMATS:
                out.append(b)
        return out, False

    if shelf_type == "smart_shelf" and shelf_id:
        ss = con.execute(
            "SELECT rules_json, sort_by FROM smart_shelves WHERE id=? AND user_id=?",
            (shelf_id, user_id),
        ).fetchone()
        if not ss:
            return [], True
        rules = json.loads(ss["rules_json"] or "{}") or {"match": "all", "rules": []}
        matched = evaluate_smart_shelf(con, user_id, rules, ss["sort_by"])
        out = []
        for m in matched:
            b = vis.get(m["id"])
            if b and (b.get("ext") or "").lower() in _KOBO_FORMATS:
                out.append(b)
        return out, False

    out = [b for b in vis.values() if (b.get("ext") or "").lower() in _KOBO_FORMATS]
    out.sort(key=lambda b: (b.get("created_at") or "", b["id"]), reverse=True)
    return out, False


def _meta_fingerprint(b: dict) -> str:
    raw = json.dumps(
        [
            b.get("title") or "",
            b.get("authors") or "",
            b.get("series") or "",
            b.get("series_index"),
            b.get("description") or "",
            b.get("language") or "",
            b.get("categories") or "",
            b.get("year"),
            b.get("cover_ext") or "",
            b.get("cover_mtime") or 0,
            b.get("ext") or "",
            b.get("size") or 0,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _state_fingerprint(b: dict) -> str:
    pct = max(0, min(100, int(b.get("progress_pct") or 0)))
    status = b.get("status") or ""
    cfi = b.get("cfi") or ""
    raw = f"{pct}:{status}:{cfi}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _encode_synctoken(ts: str, fps: dict[int, str], *, is_initial: bool = False) -> str:
    payload: dict = {"v": 1, "ts": ts, "fp": {str(k): v for k, v in fps.items()}}
    if is_initial:
        payload["init"] = True
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_synctoken(token_hdr: str) -> tuple[str | None, dict[int, str], bool]:
    if not token_hdr:
        return None, {}, False
    try:
        padded = token_hdr + "=" * (-len(token_hdr) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if isinstance(data, dict):
            ts = data.get("ts") if isinstance(data.get("ts"), str) else None
            fp_raw = data.get("fp") if isinstance(data.get("fp"), dict) else {}
            fp = {int(k): str(v) for k, v in fp_raw.items() if str(k).isdigit()}
            init_flag = bool(data.get("init", False))
            return ts, fp, init_flag
    except Exception:
        pass
    return None, {}, False


def _book_entitlement(b: dict, book_uuid: str) -> dict:
    created = _kobo_ts(b.get("created_at"))
    return {
        "Accessibility": "Full",
        "ActivePeriod": {"From": created},
        "Created": created,
        "CrossRevisionId": book_uuid,
        "Id": book_uuid,
        "IsHiddenFromArchive": False,
        "IsLocked": False,
        "IsRemoved": False,
        "LastModified": created,
        "OriginCategory": "Imported",
        "RevisionId": book_uuid,
        "Status": "Active",
    }


def _book_metadata(b: dict, book_uuid: str, prefix: str, kepub_enabled: bool) -> dict:
    ext = (b.get("ext") or "epub").lower()
    if ext in ("epub", "fb2"):
        fmt = "kepub" if kepub_enabled else "epub"
    else:
        fmt = ext
    fmt_label = {"kepub": "KEPUB", "epub": "EPUB3", "pdf": "PDF", "cbz": "CBZ"}.get(fmt, fmt.upper())
    authors = [a.strip() for a in (b.get("authors") or "").split(",") if a.strip()]
    categories = [c.strip() for c in (b.get("categories") or "").split(",") if c.strip()]
    year = b.get("year")
    pub_date = f"{int(year):04d}-01-01T00:00:00Z" if year else _kobo_ts(b.get("created_at"))
    meta: dict = {
        "Categories": categories,
        "ContributorRoles": [{"Name": a} for a in authors],
        "Contributors": authors,
        "CoverImageId": book_uuid,
        "CrossRevisionId": book_uuid,
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "Description": b.get("description") or "",
        "DownloadUrls": [
            {
                "Format": fmt_label,
                "Platform": "Generic",
                "Size": int(b.get("size") or 0),
                "Url": f"{prefix}/download/{b['id']}/{fmt}",
            }
        ],
        "EntitlementId": book_uuid,
        "ExternalIds": [],
        "Genre": categories[0] if categories else "",
        "IsEligibleForKoboLove": False,
        "IsSocialEnabled": False,
        "Language": b.get("language") or "en",
        "PublicationDate": pub_date,
        "Publisher": {"Name": "Bookplate"},
        "RevisionId": book_uuid,
        "Title": b.get("title") or "Untitled",
        "WorkId": book_uuid,
    }
    if b.get("series"):
        s_idx = b.get("series_index")
        meta["Series"] = {
            "Id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookplate:series:{b['series']}")),
            "Name": b["series"],
            "Number": str(s_idx) if s_idx is not None else "1",
            "NumberFloat": float(s_idx) if s_idx is not None else 1.0,
        }
    return meta


def _reading_state(b: dict, book_uuid: str, *, spent_minutes: float = 0.0) -> dict:
    pct = max(0, min(100, int(b.get("progress_pct") or 0)))
    meta_status = b.get("status")
    if meta_status == "read" or pct >= 100:
        kobo_status = "Finished"
    elif meta_status == "reading" or 0 < pct < 100:
        kobo_status = "Reading"
    else:
        kobo_status = "ReadyToRead"

    last_mod = _kobo_ts(b.get("progress_updated_at") or b.get("meta_updated_at") or b.get("created_at"))
    cfi = b.get("cfi") or ""
    if cfi:
        location = {
            "Source": cfi,
            "Type": "KoboSpan" if cfi.startswith("kobo.") else "BrowsingTag",
            "Value": cfi,
        }
    else:
        location = {"Source": "", "Type": "BrowsingTag", "Value": ""}

    return {
        "Created": _kobo_ts(b.get("created_at")),
        "CurrentBookmark": {
            "LastModified": last_mod,
            "Location": location,
            "ProgressPercent": pct,
        },
        "EntitlementId": book_uuid,
        "LastModified": last_mod,
        "PriorityTimestamp": last_mod,
        "Statistics": {
            "LastModified": last_mod,
            "RemainingTimeMinutes": 0,
            "SpentReadingMinutes": int(round(max(0.0, spent_minutes))),
        },
        "StatusInfo": {
            "LastModified": last_mod,
            "Status": kobo_status,
            "TimesStartedReading": 1 if kobo_status in ("Reading", "Finished") else 0,
        },
    }


def _scope_is_missing(con: sqlite3.Connection, user_id: int, shelf_type: str, shelf_id: int | None) -> bool:
    if shelf_type == "collection" and shelf_id:
        return not bool(
            con.execute(
                """SELECT 1 FROM collections c
                   LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
                   WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
                (user_id, shelf_id, user_id),
            ).fetchone()
        )
    if shelf_type == "smart_shelf" and shelf_id:
        return not bool(
            con.execute(
                "SELECT 1 FROM smart_shelves WHERE id=? AND user_id=?",
                (shelf_id, user_id),
            ).fetchone()
        )
    return False


def _config_response(con: sqlite3.Connection, user_id: int) -> dict:
    row = con.execute("SELECT * FROM kobo_tokens WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return {
            "configured": False,
            "enabled": False,
            "token_prefix": "",
            "shelf_type": "all",
            "shelf_id": None,
            "kepub_enabled": True,
            "last_sync_at": None,
            "synced_count": 0,
            "archived_count": 0,
            "scope_missing": False,
        }
    synced_count = con.execute(
        "SELECT COUNT(*) AS c FROM kobo_synced_books WHERE user_id=? AND archived=0",
        (user_id,),
    ).fetchone()["c"]
    archived_count = con.execute(
        "SELECT COUNT(*) AS c FROM kobo_synced_books WHERE user_id=? AND archived=1",
        (user_id,),
    ).fetchone()["c"]
    return {
        "configured": True,
        "enabled": bool(row["enabled"]),
        "token_prefix": row["token_prefix"],
        "shelf_type": row["shelf_type"],
        "shelf_id": row["shelf_id"],
        "kepub_enabled": bool(row["kepub_enabled"]),
        "last_sync_at": row["last_sync_at"],
        "synced_count": synced_count,
        "archived_count": archived_count,
        "scope_missing": _scope_is_missing(con, user_id, row["shelf_type"], row["shelf_id"]),
    }


# ---------- Authenticated user config routes (/api/kobo/...) ----------

class KoboConfigReq(BaseModel):
    shelf_type: str = "all"
    shelf_id: int | None = None
    kepub_enabled: bool = True
    enabled: bool = True


@router.get("/api/kobo/config")
def get_kobo_config(user=UserDep):
    with db.conn() as con:
        return _config_response(con, user["id"])


@router.post("/api/kobo/token")
def create_or_rotate_kobo_token(request: Request, user=UserDep):
    raw_token = "kobo_" + secrets.token_urlsafe(24)
    tok_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    tok_prefix = raw_token[:12]
    with db.conn() as con:
        existed = bool(con.execute("SELECT 1 FROM kobo_tokens WHERE user_id=?", (user["id"],)).fetchone())
        con.execute(
            """INSERT INTO kobo_tokens(user_id, token_hash, token_prefix, shelf_type, shelf_id, kepub_enabled, enabled, last_sync_at)
               VALUES(?, ?, ?, 'all', NULL, 1, 1, NULL)
               ON CONFLICT(user_id) DO UPDATE SET
                 token_hash=excluded.token_hash,
                 token_prefix=excluded.token_prefix,
                 enabled=1,
                 last_sync_at=NULL""",
            (user["id"], tok_hash, tok_prefix),
        )
        con.execute("DELETE FROM kobo_synced_books WHERE user_id=?", (user["id"],))
    services.log_audit(
        user,
        "kobo.token.rotate" if existed else "kobo.token.create",
        f"user:{user['id']}",
        f"prefix={tok_prefix}",
    )
    base = _base_url(request)
    api_endpoint = f"{base}/kobo/{raw_token}"
    conf_snippet = f"[OneStoreServices]\napi_endpoint={api_endpoint}\n"
    return {
        "token": raw_token,
        "token_prefix": tok_prefix,
        "api_endpoint": api_endpoint,
        "conf_snippet": conf_snippet,
    }


@router.put("/api/kobo/config")
def update_kobo_config(req: KoboConfigReq, user=UserDep):
    if req.shelf_type not in _VALID_SHELF_TYPES:
        raise HTTPException(400, "invalid shelf_type (must be all, collection, or smart_shelf)")
    shelf_id = req.shelf_id
    with db.conn() as con:
        existing = con.execute("SELECT 1 FROM kobo_tokens WHERE user_id=?", (user["id"],)).fetchone()
        if not existing:
            raise HTTPException(404, "kobo sync not configured — generate a sync URL first")
        if req.shelf_type == "all":
            shelf_id = None
        elif req.shelf_type == "collection":
            if shelf_id is None:
                raise HTTPException(400, "shelf_id required for collection")
            if not con.execute(
                """SELECT 1 FROM collections c
                   LEFT JOIN collection_shares cs ON cs.collection_id=c.id AND cs.to_user=?
                   WHERE c.id=? AND (c.user_id=? OR cs.to_user IS NOT NULL)""",
                (user["id"], shelf_id, user["id"]),
            ).fetchone():
                raise HTTPException(404, "collection not found")
        elif req.shelf_type == "smart_shelf":
            if shelf_id is None:
                raise HTTPException(400, "shelf_id required for smart_shelf")
            if not con.execute("SELECT 1 FROM smart_shelves WHERE id=? AND user_id=?", (shelf_id, user["id"])).fetchone():
                raise HTTPException(404, "smart shelf not found")
        con.execute(
            """UPDATE kobo_tokens
               SET shelf_type=?, shelf_id=?, kepub_enabled=?, enabled=?
               WHERE user_id=?""",
            (req.shelf_type, shelf_id, int(bool(req.kepub_enabled)), int(bool(req.enabled)), user["id"]),
        )
        return _config_response(con, user["id"])


@router.delete("/api/kobo/token")
def revoke_kobo_token(user=UserDep):
    with db.conn() as con:
        con.execute("DELETE FROM kobo_synced_books WHERE user_id=?", (user["id"],))
        con.execute("DELETE FROM kobo_tokens WHERE user_id=?", (user["id"],))
    services.log_audit(user, "kobo.token.revoke", f"user:{user['id']}", "")
    return {"ok": True}


@router.get("/api/kobo/archived")
def list_kobo_archived(user=UserDep):
    with db.conn() as con:
        rows = con.execute(
            """SELECT ksb.book_id, ksb.synced_at, b.title, b.authors, b.ext
               FROM kobo_synced_books ksb
               JOIN books b ON b.id = ksb.book_id
               WHERE ksb.user_id=? AND ksb.archived=1
               ORDER BY ksb.synced_at DESC, b.id DESC""",
            (user["id"],),
        ).fetchall()
    return [dict(r) for r in rows]


@router.post("/api/kobo/archived/{book_id}/restore")
def restore_kobo_archived(book_id: int, user=UserDep):
    with db.conn() as con:
        cur = con.execute(
            "DELETE FROM kobo_synced_books WHERE user_id=? AND book_id=? AND archived=1",
            (user["id"], book_id),
        )
    if not cur.rowcount:
        raise HTTPException(404, "archived book not found")
    return {"ok": True, "book_id": book_id}


# ---------- Kobo Store API emulation (/kobo/{token}/...) ----------

@router.get("/kobo/{token}/v1/initialization")
def kobo_initialization(token: str, request: Request):
    _kobo_auth(token, request)
    prefix = f"{_base_url(request)}/kobo/{token}"
    resources = {
        "account_page": f"{prefix}/v1/user/profile",
        "account_page_rakuten": f"{prefix}/v1/user/profile",
        "add_entitlement": f"{prefix}/v1/library/{{Ids}}",
        "affiliaterequest": f"{prefix}/v1/affiliate",
        "audiobook_subscription_orange_deal_inclusion_url": "",
        "authorproduct_recommendations": f"{prefix}/v1/products/books/recommendations",
        "autocomplete": f"{prefix}/v1/products/books/autocomplete",
        "blackstone_header": {"key": "x-amz-request-id", "value": ""},
        "book": f"{prefix}/v1/products/books/{{ProductId}}",
        "book_detail_page": f"{prefix}/v1/products/books/{{ProductId}}",
        "book_detail_page_rakuten": f"{prefix}/v1/products/books/{{ProductId}}",
        "book_landing_page": f"{prefix}/v1/products/books/{{ProductId}}",
        "book_subscription": f"{prefix}/v1/products/books/subscriptions",
        "categories": f"{prefix}/v1/categories",
        "categories_page": f"{prefix}/v1/categories",
        "category": f"{prefix}/v1/categories/{{CategoryId}}",
        "category_featured_lists": f"{prefix}/v1/categories/{{CategoryId}}/featured",
        "category_products": f"{prefix}/v1/categories/{{CategoryId}}/products",
        "checkout_borrowed_book": f"{prefix}/v1/library/borrow",
        "configuration_page": f"{prefix}/v1/configuration",
        "content_access_book": f"{prefix}/v1/products/books/{{ProductId}}/access",
        "customer_care_live_chat": "",
        "daily_deal": f"{prefix}/v1/deals",
        "deals": f"{prefix}/v1/deals",
        "delete_entitlement": f"{prefix}/v1/library/{{Ids}}",
        "delete_tag": f"{prefix}/v1/library/tags/{{TagId}}",
        "delete_tag_items": f"{prefix}/v1/library/tags/{{TagId}}/items/delete",
        "dictionary_host": "https://ereader-dictionary-cdn.kobo.com",
        "discovery_host": f"{prefix}",
        "ereaderdevices": f"{prefix}/v1/user/devices",
        "featured_list": f"{prefix}/v1/products/featured/{{FeaturedListId}}",
        "featured_lists": f"{prefix}/v1/products/featured",
        "get_download_keys": f"{prefix}/v1/library/downloadkeys",
        "get_download_link": f"{prefix}/v1/library/downloadlink",
        "get_tests": f"{prefix}/v1/analytics/gettests",
        "get_tests_request": f"{prefix}/v1/analytics/gettests",
        "giftcard_redeem": f"{prefix}/v1/giftcards/redeem",
        "giftcard_url": f"{prefix}/v1/giftcards",
        "gpb_flow_enabled": "False",
        "help_page": "",
        "image_host": f"{prefix}",
        "image_url_quality_template": f"{prefix}/cover/{{ImageId}}/{{Width}}/{{Height}}/{{Quality}}/{{IsGreyscale}}/image.jpg",
        "image_url_template": f"{prefix}/cover/{{ImageId}}/{{Width}}/{{Height}}/{{IsGreyscale}}/image.jpg",
        "kobo_native_categories_page": f"{prefix}/v1/categories",
        "kobo_onomastic_subscription_url": "",
        "kobo_plus_subscription_url": "",
        "library_book": f"{prefix}/v1/user/library/books/{{LibraryItemId}}",
        "library_items": f"{prefix}/v1/user/library",
        "library_metadata": f"{prefix}/v1/library/{{Ids}}/metadata",
        "library_search": f"{prefix}/v1/library/search",
        "library_state": f"{prefix}/v1/library/{{Ids}}/state",
        "library_sync": f"{prefix}/v1/library/sync",
        "library_stack": f"{prefix}/v1/library/stacks/{{Ids}}",
        "notifications_registration_issue": f"{prefix}/v1/notifications/registration",
        "oauth_host": f"{prefix}",
        "overdrive_account": f"{prefix}/v1/overdrive/account",
        "overdrive_library": f"{prefix}/v1/overdrive/library",
        "overdrive_library_finder_host": "",
        "overdrive_preview_url": "",
        "overdrive_waitlist": "",
        "parental_control_pin": f"{prefix}/v1/parentalcontrol/pin",
        "pdp_url": f"{prefix}/v1/products/{{ProductId}}",
        "platform_id": "00000000-0000-0000-0000-000000000373",
        "post_analytics_event": f"{prefix}/v1/analytics/event",
        "privacy_page": "",
        "product_nextread": f"{prefix}/v1/products/{{ProductIds}}/nextread",
        "product_prices": f"{prefix}/v1/products/{{ProductIds}}/prices",
        "product_recommendations": f"{prefix}/v1/products/{{ProductId}}/recommendations",
        "product_reviews": f"{prefix}/v1/products/{{ProductIds}}/reviews",
        "products": f"{prefix}/v1/products",
        "quickbuy_checkout": f"{prefix}/v1/store/quickbuy/checkout",
        "quickbuy_create": f"{prefix}/v1/store/quickbuy/create",
        "rating": f"{prefix}/v1/products/{{ProductId}}/rating/{{Rating}}",
        "reading_services_host": f"{prefix}",
        "reading_state": f"{prefix}/v1/library/{{Ids}}/state",
        "redeem_interstitial_page": "",
        "registration_page": "",
        "related_items": f"{prefix}/v1/products/{{Id}}/related",
        "remaining_book_series": f"{prefix}/v1/products/books/series/{{SeriesId}}",
        "rename_tag": f"{prefix}/v1/library/tags/{{TagId}}",
        "review": f"{prefix}/v1/products/reviews/{{ReviewId}}",
        "review_sentiment": f"{prefix}/v1/products/reviews/{{ReviewId}}/sentiment/{{Sentiment}}",
        "shelf_list": f"{prefix}/v1/library/shelves",
        "sign_in_page": "",
        "social_authorization_host": f"{prefix}",
        "store_home": f"{prefix}/v1/store",
        "store_host": f"{prefix}",
        "store_search": f"{prefix}/v1/store/search",
        "subs_landing_page": "",
        "subs_management_page": "",
        "subs_plans_page": "",
        "subscription_publisher_price_page": "",
        "tag_items": f"{prefix}/v1/library/tags/{{TagId}}/Items",
        "tags": f"{prefix}/v1/library/tags",
        "taste_profile": f"{prefix}/v1/products/tasteprofile",
        "terms_of_sale_page": "",
        "terms_of_use_page": "",
        "use_one_store": "True",
        "user_loyalty_benefits": f"{prefix}/v1/user/loyalty/benefits",
        "user_platform": f"{prefix}/v1/user/platform",
        "user_profile": f"{prefix}/v1/user/profile",
        "user_ratings": f"{prefix}/v1/user/ratings",
        "user_recommendations": f"{prefix}/v1/user/recommendations",
        "user_reviews": f"{prefix}/v1/user/reviews",
        "user_wishlist": f"{prefix}/v1/user/wishlist",
        "wishlist_add": f"{prefix}/v1/user/wishlist/add",
        "wishlist_remove": f"{prefix}/v1/user/wishlist/remove",
    }
    return {"Resources": resources}


@router.get("/kobo/{token}/v1/library/sync")
def kobo_library_sync(token: str, request: Request):
    cfg = _kobo_auth(token, request)
    user_id = cfg["user_id"]
    prefix = f"{_base_url(request)}/kobo/{token}"
    sync_hdr = (request.headers.get("x-kobo-synctoken") or "").strip()
    tok_ts, tok_fps, init_flag = _decode_synctoken(sync_hdr)
    is_initial = (not sync_hdr) or init_flag

    events: list[dict] = []
    # Track pending DB ops alongside each event so chunked pagination commits only emitted items
    pending: list[tuple[str, int, dict, str, str]] = []
    with db.conn() as con:
        target_books, scope_missing = _target_books(con, user_id, cfg)
        if scope_missing:
            # Never emit DeletedEntitlement for every book when a scoped Collection/Smart Shelf vanishes
            return JSONResponse(
                [],
                headers={
                    "x-kobo-sync": "done",
                    "x-kobo-synctoken": sync_hdr or _encode_synctoken(_kobo_ts(), tok_fps),
                    "x-kobo-scope-warning": "missing",
                },
            )

        target_ids = {b["id"] for b in target_books}
        synced_rows = con.execute(
            "SELECT book_id, synced_at, archived, meta_hash, spent_minutes FROM kobo_synced_books WHERE user_id=?",
            (user_id,),
        ).fetchall()
        synced_map = {r["book_id"]: dict(r) for r in synced_rows}

        now_row = con.execute("SELECT datetime('now') AS now_ts").fetchone()
        now_ts = now_row["now_ts"]
        next_fps: dict[int, str] = dict(tok_fps)
        kepub_enabled = bool(cfg["kepub_enabled"])

        for b in target_books:
            bid = b["id"]
            buuid = _book_uuid(bid)
            fp = _state_fingerprint(b)
            mfp = _meta_fingerprint(b)
            srow = synced_map.get(bid)
            spent = float(srow["spent_minutes"] or 0.0) if srow else 0.0

            if is_initial or srow is None:
                if is_initial and srow is not None and not srow["archived"] and init_flag:
                    continue
                pending.append((
                    "upsert_init" if is_initial else "upsert",
                    bid,
                    {
                        "NewEntitlement": {
                            "BookEntitlement": _book_entitlement(b, buuid),
                            "BookMetadata": _book_metadata(b, buuid, prefix, kepub_enabled),
                            "ReadingState": _reading_state(b, buuid, spent_minutes=spent),
                        }
                    },
                    fp,
                    mfp,
                ))
            elif not srow["archived"]:
                prev_mfp = srow.get("meta_hash") or ""
                meta_changed = bool(prev_mfp) and prev_mfp != mfp
                baseline_ts = tok_ts or cfg.get("last_sync_at") or srow["synced_at"] or ""
                prog_ts = b.get("progress_updated_at") or ""
                meta_ts = b.get("meta_updated_at") or ""
                prev_fp = tok_fps.get(bid)
                fp_changed = prev_fp is not None and prev_fp != fp
                ts_changed = bool(baseline_ts) and ((prog_ts > baseline_ts) or (meta_ts > baseline_ts))
                if meta_changed:
                    pending.append((
                        "upsert",
                        bid,
                        {
                            "ChangedEntitlement": {
                                "BookEntitlement": _book_entitlement(b, buuid),
                                "BookMetadata": _book_metadata(b, buuid, prefix, kepub_enabled),
                                "ReadingState": _reading_state(b, buuid, spent_minutes=spent),
                            }
                        },
                        fp,
                        mfp,
                    ))
                elif fp_changed or ts_changed:
                    pending.append((
                        "upsert",
                        bid,
                        {
                            "ChangedReadingState": {
                                "ReadingState": _reading_state(b, buuid, spent_minutes=spent),
                            }
                        },
                        fp,
                        mfp,
                    ))
                else:
                    next_fps[bid] = fp
                    if not prev_mfp:
                        con.execute(
                            "UPDATE kobo_synced_books SET meta_hash=? WHERE user_id=? AND book_id=?",
                            (mfp, user_id, bid),
                        )

        for bid, srow in synced_map.items():
            if bid not in target_ids:
                if not is_initial and not srow["archived"]:
                    pending.append((
                        "delete",
                        bid,
                        {
                            "DeletedEntitlement": {
                                "BookEntitlement": {
                                    "Id": _book_uuid(bid),
                                    "IsRemoved": True,
                                }
                            }
                        },
                        "",
                        "",
                    ))
                else:
                    con.execute(
                        "DELETE FROM kobo_synced_books WHERE user_id=? AND book_id=?",
                        (user_id, bid),
                    )

        page_size = max(1, int(SYNC_PAGE_SIZE))
        has_more = len(pending) > page_size
        chunk = pending[:page_size]
        for op, bid, ev, fp, mfp in chunk:
            events.append(ev)
            if op == "delete":
                con.execute(
                    "DELETE FROM kobo_synced_books WHERE user_id=? AND book_id=?",
                    (user_id, bid),
                )
                next_fps.pop(bid, None)
            elif op == "upsert_init":
                con.execute(
                    """INSERT INTO kobo_synced_books(user_id, book_id, synced_at, archived, meta_hash)
                       VALUES(?, ?, ?, 0, ?)
                       ON CONFLICT(user_id, book_id) DO UPDATE SET
                         synced_at=excluded.synced_at, archived=0, meta_hash=excluded.meta_hash""",
                    (user_id, bid, now_ts, mfp),
                )
                next_fps[bid] = fp
            else:
                con.execute(
                    """INSERT INTO kobo_synced_books(user_id, book_id, synced_at, archived, meta_hash)
                       VALUES(?, ?, ?, 0, ?)
                       ON CONFLICT(user_id, book_id) DO UPDATE SET
                         synced_at=excluded.synced_at, meta_hash=excluded.meta_hash""",
                    (user_id, bid, now_ts, mfp),
                )
                next_fps[bid] = fp

        if not has_more:
            con.execute("UPDATE kobo_tokens SET last_sync_at=? WHERE user_id=?", (now_ts, user_id))

    token_ts = tok_ts if (has_more and tok_ts) else now_ts
    next_token = _encode_synctoken(token_ts, next_fps, is_initial=(has_more and is_initial))
    return JSONResponse(
        events,
        headers={
            "x-kobo-sync": "continue" if has_more else "done",
            "x-kobo-synctoken": next_token,
        },
    )


@router.get("/kobo/{token}/v1/library/{book_uuid}/metadata")
def kobo_book_metadata(token: str, book_uuid: str, request: Request):
    cfg = _kobo_auth(token, request)
    prefix = f"{_base_url(request)}/kobo/{token}"
    with db.conn() as con:
        b = _resolve_book_by_uuid(con, cfg["user_id"], book_uuid)
    if not b:
        raise HTTPException(404, "not found")
    return [_book_metadata(b, _book_uuid(b["id"]), prefix, bool(cfg["kepub_enabled"]))]


@router.get("/kobo/{token}/v1/library/{book_uuid}/state")
def kobo_get_reading_state(token: str, book_uuid: str, request: Request):
    cfg = _kobo_auth(token, request)
    with db.conn() as con:
        b = _resolve_book_by_uuid(con, cfg["user_id"], book_uuid)
        if not b:
            raise HTTPException(404, "not found")
        srow = con.execute(
            "SELECT spent_minutes FROM kobo_synced_books WHERE user_id=? AND book_id=?",
            (cfg["user_id"], b["id"]),
        ).fetchone()
    spent = float(srow["spent_minutes"] or 0.0) if srow else 0.0
    return [_reading_state(b, _book_uuid(b["id"]), spent_minutes=spent)]


@router.put("/kobo/{token}/v1/library/{book_uuid}/state")
async def kobo_put_reading_state(
    token: str,
    book_uuid: str,
    request: Request,
    background_tasks: BackgroundTasks = None,
):
    cfg = _kobo_auth(token, request)
    user_id = cfg["user_id"]
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(400, "invalid JSON") from exc

    states = body.get("ReadingStates") if isinstance(body, dict) else body
    if isinstance(states, dict):
        states = [states]
    if not isinstance(states, list) or not states:
        raise HTTPException(400, "ReadingStates required")

    update_results: list[dict] = []
    scrobbles = []
    with db.conn() as con:
        for idx, entry in enumerate(states):
            rs = entry if isinstance(entry, dict) else {}
            target_ref = str(rs.get("EntitlementId") or book_uuid).strip() or book_uuid
            b = _resolve_book_by_uuid(con, user_id, target_ref)
            if not b:
                if idx == 0 and len(states) == 1:
                    raise HTTPException(404, "not found")
                continue
            bid = b["id"]
            buuid = _book_uuid(bid)
            bookmark = rs.get("CurrentBookmark") if isinstance(rs.get("CurrentBookmark"), dict) else {}
            status_info = rs.get("StatusInfo") if isinstance(rs.get("StatusInfo"), dict) else {}
            stats = rs.get("Statistics") if isinstance(rs.get("Statistics"), dict) else {}
            loc = bookmark.get("Location") if isinstance(bookmark.get("Location"), dict) else {}

            raw_pct = bookmark.get("ProgressPercent")
            kobo_status = str(status_info.get("Status") or "")
            status_hint = kobo_status if kobo_status in reading_activity.VALID_STATUS_HINTS else None
            loc_val = str(loc.get("Value") or loc.get("Source") or "").strip()[:512]

            pct_val: float | None = None
            if raw_pct is not None:
                if isinstance(raw_pct, bool):
                    raise HTTPException(400, "invalid ProgressPercent")
                try:
                    pct_val = float(raw_pct)
                    if not math.isfinite(pct_val):
                        raise ValueError("non-finite ProgressPercent")
                except (TypeError, ValueError, OverflowError) as exc:
                    raise HTTPException(400, "invalid ProgressPercent") from exc

            session_mins: float | None = None
            raw_mins = stats.get("SpentReadingMinutes")
            if raw_mins is not None:
                if isinstance(raw_mins, bool):
                    raise HTTPException(400, "invalid SpentReadingMinutes")
                try:
                    incoming_mins = float(raw_mins)
                    if not math.isfinite(incoming_mins) or incoming_mins < 0:
                        raise ValueError("invalid SpentReadingMinutes")
                except (TypeError, ValueError, OverflowError) as exc:
                    raise HTTPException(400, "invalid SpentReadingMinutes") from exc
                srow = con.execute(
                    "SELECT spent_minutes FROM kobo_synced_books WHERE user_id=? AND book_id=?",
                    (user_id, bid),
                ).fetchone()
                prev_spent = float(srow["spent_minutes"] or 0.0) if srow else 0.0
                if incoming_mins > prev_spent:
                    session_mins = min(reading_activity.MAX_SESSION_MINUTES, incoming_mins - prev_spent)
                    con.execute(
                        """INSERT INTO kobo_synced_books(user_id, book_id, synced_at, archived, spent_minutes)
                           VALUES(?, ?, datetime('now'), 0, ?)
                           ON CONFLICT(user_id, book_id) DO UPDATE SET spent_minutes=excluded.spent_minutes""",
                        (user_id, bid, incoming_mins),
                    )
                elif incoming_mins < prev_spent and incoming_mins > 0:
                    session_mins = min(reading_activity.MAX_SESSION_MINUTES, incoming_mins)
                    con.execute(
                        "UPDATE kobo_synced_books SET spent_minutes=? WHERE user_id=? AND book_id=?",
                        (incoming_mins, user_id, bid),
                    )
                else:
                    # Explicit SpentReadingMinutes reported with no delta — suppress %-delta fallback estimation
                    session_mins = 0.0

            result = reading_activity.record_progress(
                user_id,
                bid,
                pct_val,
                cfi=loc_val,
                locator_mode="preserve_epub_cfi",
                status_hint=status_hint,
                session_minutes=session_mins,
                con=con,
            )
            if result.scrobble:
                scrobbles.append(result.scrobble)
            update_results.append({
                "EntitlementId": buuid,
                "CurrentBookmarkResult": {"Result": "Success"},
                "StatisticsResult": {"Result": "Success"},
                "StatusInfoResult": {"Result": "Success"},
            })

    if not update_results:
        raise HTTPException(404, "not found")

    for sc in scrobbles:
        journal_router.schedule_scrobble(background_tasks, sc)

    return {
        "RequestResult": "Success",
        "UpdateResults": update_results,
    }


@router.delete("/kobo/{token}/v1/library/{book_uuid}")
def kobo_delete_book(token: str, book_uuid: str, request: Request):
    cfg = _kobo_auth(token, request)
    user_id = cfg["user_id"]
    with db.conn() as con:
        b = _resolve_book_by_uuid(con, user_id, book_uuid, include_synced=True)
        if not b:
            raise HTTPException(404, "not found")
        con.execute(
            """INSERT INTO kobo_synced_books(user_id, book_id, synced_at, archived)
               VALUES(?, ?, datetime('now'), 1)
               ON CONFLICT(user_id, book_id) DO UPDATE SET archived=1""",
            (user_id, b["id"]),
        )
    return {"ok": True}


def _build_kepub(path: Path, book_dict: dict, cover_file: Path | None) -> bytes:
    embedded = epub_tools.embed_metadata_in_epub(path, book_dict, cover_file)
    return epub_tools.epub_to_kepub_bytes(embedded)


def _build_fb2_derivative(path: Path, book_dict: dict, cover_file: Path | None, kepub: bool) -> bytes:
    epub_bytes = epub_tools.convert_to_epub_bytes(path, "fb2", book_dict, cover_file=cover_file)
    return epub_tools.epub_to_kepub_bytes(epub_bytes) if kepub else epub_bytes


@router.get("/kobo/{token}/download/{book_id}/{fmt}")
async def kobo_download_book(token: str, book_id: int, fmt: str, request: Request):
    cfg = _kobo_auth(token, request)
    norm_fmt = (fmt or "").lower().strip()
    if norm_fmt not in _ALLOWED_DOWNLOAD_FMTS:
        raise HTTPException(400, "unsupported format")
    with db.conn() as con:
        if not services.book_visible(con, cfg["user_id"], book_id):
            raise HTTPException(404, "not found")
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if not b:
        raise HTTPException(404, "not found")
    src_ext = (b["ext"] or "").lower()
    if norm_fmt in ("kepub", "epub") and src_ext not in ("epub", "fb2"):
        raise HTTPException(400, "format mismatch")
    if norm_fmt in ("pdf", "cbz") and src_ext != norm_fmt:
        raise HTTPException(400, "format mismatch")

    path = book_path(b["sha256"], b["ext"], mkdir=False)
    if not path.exists():
        raise HTTPException(404, "file missing")

    safe_title = re.sub(r"[^A-Za-z0-9 _-]+", "_", (b["title"] or "book")).strip(" _") or "book"
    cover_file = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None

    if norm_fmt in ("kepub", "epub"):
        dl_name = f"{safe_title[:120]}.{'kepub.epub' if norm_fmt == 'kepub' else 'epub'}"
        if src_ext == "fb2":
            data = await asyncio.to_thread(
                _build_fb2_derivative,
                path,
                dict(b),
                cover_file,
                norm_fmt == "kepub",
            )
            return Response(
                data,
                media_type="application/epub+zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{dl_name}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
        fn = _build_kepub if norm_fmt == "kepub" else epub_tools.embed_metadata_in_epub
        try:
            data = await asyncio.to_thread(fn, path, dict(b), cover_file)
            return Response(
                data,
                media_type="application/epub+zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{dl_name}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except (zipfile.BadZipFile, ValueError, KeyError):
            return FileResponse(
                path,
                media_type="application/epub+zip",
                filename=dl_name,
                headers={
                    "Content-Disposition": f'attachment; filename="{dl_name}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
    dl_name = f"{safe_title[:120]}.{norm_fmt}"
    return FileResponse(
        path,
        filename=dl_name,
        headers={
            "Content-Disposition": f'attachment; filename="{dl_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _rasterize_svg_cover(cpath: Path, width: str, height: str, is_greyscale: str) -> bytes:
    import pymupdf

    doc = pymupdf.open(cpath)
    try:
        page = doc[0]
        rect = page.rect
        scale = 1.0
        try:
            req_w = int(width)
            req_h = int(height)
            if req_w > 0 and req_h > 0 and rect.width > 0 and rect.height > 0:
                req_w = min(1600, max(64, req_w))
                req_h = min(1600, max(64, req_h))
                scale = min(req_w / rect.width, req_h / rect.height)
        except (TypeError, ValueError):
            scale = 1.0
        grey = str(is_greyscale).lower() in ("true", "1", "yes")
        cs = pymupdf.csGRAY if grey else pymupdf.csRGB
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=cs, alpha=False)
        return pix.tobytes("jpeg")
    finally:
        doc.close()


async def _serve_kobo_cover(
    token: str,
    book_ref: str,
    width: str,
    height: str,
    is_greyscale: str,
    request: Request,
):
    cfg = _kobo_auth(token, request)
    with db.conn() as con:
        b = _resolve_book_by_uuid(con, cfg["user_id"], book_ref)
    if not b or not b.get("cover_ext") or b["cover_ext"].lower() not in _ALLOWED_COVER_EXTS:
        raise HTTPException(404, "no cover")
    cpath = cover_path(b["sha256"], b["cover_ext"], mkdir=False)
    if not cpath.exists():
        raise HTTPException(404, "no cover")
    if b["cover_ext"].lower() == "svg":
        jpg = await asyncio.to_thread(_rasterize_svg_cover, cpath, width, height, is_greyscale)
        return Response(
            jpg,
            media_type="image/jpeg",
            headers={"X-Content-Type-Options": "nosniff"},
        )
    return FileResponse(
        cpath,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/kobo/{token}/cover/{book_id}/{width}/{height}/{is_greyscale}/image.jpg")
async def kobo_cover(
    token: str,
    book_id: str,
    width: str,
    height: str,
    is_greyscale: str,
    request: Request,
):
    return await _serve_kobo_cover(token, book_id, width, height, is_greyscale, request)


@router.get("/kobo/{token}/cover/{book_id}/{width}/{height}/{quality}/{is_greyscale}/image.jpg")
async def kobo_cover_quality(
    token: str,
    book_id: str,
    width: str,
    height: str,
    quality: str,
    is_greyscale: str,
    request: Request,
):
    return await _serve_kobo_cover(token, book_id, width, height, is_greyscale, request)


# ---------- Compatibility stubs ----------

@router.get("/kobo/{token}/v1/user/profile")
def kobo_user_profile(token: str, request: Request):
    cfg = _kobo_auth(token, request)
    return {"UserId": str(cfg["user_id"]), "Email": cfg["username"]}


@router.get("/kobo/{token}/v1/analytics/gettests")
def kobo_analytics_gettests(token: str, request: Request):
    _kobo_auth(token, request)
    return {"Result": "Success", "TestKey": "", "Tests": {}}


@router.post("/kobo/{token}/v1/analytics/event")
def kobo_analytics_event(token: str, request: Request):
    _kobo_auth(token, request)
    return {}


@router.get("/kobo/{token}/v1/deals")
def kobo_deals(token: str, request: Request):
    _kobo_auth(token, request)
    return []


@router.get("/kobo/{token}/v1/user/loyalty/benefits")
def kobo_loyalty_benefits(token: str, request: Request):
    _kobo_auth(token, request)
    return {"Benefits": {}}


@router.get("/kobo/{token}/v1/products/{product_id}/prices")
def kobo_product_prices(token: str, product_id: str, request: Request):
    _kobo_auth(token, request)
    return {"Prices": []}


@router.get("/kobo/{token}/v1/library/{book_uuid}/sync")
def kobo_book_sync(token: str, book_uuid: str, request: Request):
    _kobo_auth(token, request)
    return []
