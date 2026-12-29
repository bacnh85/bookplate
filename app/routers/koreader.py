"""KOReader sync API compatible endpoints (/api/koreader/...)."""
import hashlib
import hmac
import re
import time
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from .. import auth, db, ingestion, reading_activity, services, settings
from ..auth import UserDep
from . import journal as journal_router

router = APIRouter(prefix="/api/koreader")

_MD5_HEX_RE = re.compile(r"^[0-9a-f]{32}$", re.I)


def _sync_base_url(request: Request) -> str:
    pub = settings.get("oidc.public_url", "").strip().rstrip("/")
    base = pub or str(request.base_url).rstrip("/")
    return f"{base}/api/koreader"


def _parse_db_ts(raw: str | None) -> int:
    if not raw:
        return int(time.time())
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return int(time.time())


def _koreader_user(request: Request):
    """Authenticate KOReader via Authorization (Bearer bp_/Basic) OR
    KOReader's x-auth-user + x-auth-key (standard kosync MD5 of dedicated sync key
    or backward-compatible `bp_` API token)."""
    if request.headers.get("Authorization"):
        return auth.current_user(request)
    ip = auth.client_ip(request)
    auth.check_rate_limit("koreader_auth", ip, 10, 300)
    raw_user = (request.headers.get("x-auth-user") or "").strip().lower()
    raw_key = (request.headers.get("x-auth-key") or "").strip()
    if raw_key.startswith("bp_"):
        row = auth.resolve_api_token(raw_key, active_only=True)
        if row and (not raw_user or row["username"].lower() == raw_user):
            auth.clear_attempts("koreader_auth", ip)
            return dict(row)
    elif raw_user and _MD5_HEX_RE.match(raw_key):
        with db.conn() as con:
            row = con.execute(
                "SELECT * FROM users WHERE username=? AND status='active'",
                (raw_user,),
            ).fetchone()
        stored = (row["koreader_auth_key"] if row and "koreader_auth_key" in row.keys() else "") or ""
        if row and stored and hmac.compare_digest(stored.lower(), raw_key.lower()):
            auth.clear_attempts("koreader_auth", ip)
            return dict(row)
    auth.record_attempt("koreader_auth", ip, 300)
    raise HTTPException(401, "unauthorized")


KoUserDep = Depends(_koreader_user)


class KoConfigReq(BaseModel):
    sync_key: str = Field(min_length=6, max_length=128)

    @field_validator("sync_key")
    @classmethod
    def _non_blank_sync_key(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 6:
            raise ValueError("sync_key must contain at least 6 non-whitespace characters")
        return stripped


class KoProgressReq(BaseModel):
    document: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    progress: str = Field(default="", max_length=512)
    percentage: float = Field(ge=0.0, le=1.0)
    device: str = Field(default="", max_length=120)
    device_id: str = Field(default="", max_length=120)
    timestamp: int | None = Field(default=None, ge=0)


def _find_matching_book(con, user_id: int, document: str):
    sql = (
        f"""SELECT id FROM books
            WHERE (LOWER(koreader_md5)=LOWER(?) OR LOWER(md5)=LOWER(?) OR LOWER(sha256)=LOWER(?))
              AND id IN ({services.visible_book_ids_sql('?')})
            LIMIT 1"""
    )
    params = (document, document, document, user_id, user_id, user_id)
    row = con.execute(sql, params).fetchone()
    if row is not None:
        return row
    if ingestion.backfill_koreader_md5(con=con, limit=200) > 0:
        return con.execute(sql, params).fetchone()
    return None


@router.get("/config")
def ko_get_config(request: Request, user=UserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT username, koreader_auth_key FROM users WHERE id=?",
            (user["id"],),
        ).fetchone()
    configured = bool(row and row["koreader_auth_key"])
    return {
        "configured": configured,
        "username": row["username"] if row else user["username"],
        "sync_url": _sync_base_url(request),
    }


@router.put("/config")
def ko_put_config(req: KoConfigReq, request: Request, user=UserDep):
    key_md5 = hashlib.md5(req.sync_key.encode("utf-8"), usedforsecurity=False).hexdigest()
    with db.conn() as con:
        con.execute(
            "UPDATE users SET koreader_auth_key=? WHERE id=?",
            (key_md5, user["id"]),
        )
    services.log_audit(user, "koreader.key.update", f"user:{user['id']}", "")
    return {
        "configured": True,
        "username": user["username"],
        "sync_url": _sync_base_url(request),
    }


@router.delete("/config")
def ko_delete_config(user=UserDep):
    with db.conn() as con:
        con.execute("UPDATE users SET koreader_auth_key='' WHERE id=?", (user["id"],))
    services.log_audit(user, "koreader.key.delete", f"user:{user['id']}", "")
    return {"ok": True, "configured": False}


@router.get("/healthcheck")
def ko_healthcheck():
    return {"state": "OK"}


@router.post("/users/create")
def ko_users_create():
    raise HTTPException(
        403,
        "Registration via KOReader is disabled. Configure a dedicated KOReader sync key under Settings -> Devices & Sync in Bookplate.",
    )


@router.get("/users/auth")
def ko_users_auth(user=KoUserDep):
    return {"authorized": "OK"}


@router.put("/syncs/progress")
def ko_put_progress(
    req: KoProgressReq,
    user=KoUserDep,
    background_tasks: BackgroundTasks = None,
):
    now_ts = int(time.time())
    incoming_ts = req.timestamp if req.timestamp and req.timestamp > 0 else None
    effective_ts = incoming_ts if incoming_ts is not None else now_ts
    effective_dt = datetime.fromtimestamp(effective_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    scrobble = None
    with db.conn() as con:
        existing = con.execute(
            "SELECT updated_at FROM koreader_progress WHERE user_id=? AND document=?",
            (user["id"], req.document),
        ).fetchone()
        if existing and incoming_ts is not None:
            existing_ts = _parse_db_ts(existing["updated_at"])
            if incoming_ts < existing_ts:
                return {"document": req.document, "timestamp": existing_ts}

        con.execute(
            """INSERT INTO koreader_progress(user_id, document, progress, percentage, device, device_id, updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(user_id, document) DO UPDATE SET
                 progress=excluded.progress, percentage=excluded.percentage,
                 device=excluded.device, device_id=excluded.device_id,
                 updated_at=excluded.updated_at""",
            (user["id"], req.document, req.progress, req.percentage, req.device, req.device_id, effective_dt),
        )
        # If the document hash matches a visible book's koreader_md5, md5, or sha256, sync shelf progress too
        book = _find_matching_book(con, user["id"], req.document)
        if book:
            pct = round(req.percentage * 100)
            result = reading_activity.record_progress(
                user["id"],
                book["id"],
                pct,
                cfi="",
                locator_mode="keep_existing",
                client_ts=effective_dt if incoming_ts is not None else None,
                con=con,
            )
            scrobble = result.scrobble
    journal_router.schedule_scrobble(background_tasks, scrobble)
    return {"document": req.document, "timestamp": effective_ts}


@router.get("/syncs/progress/{document}")
def ko_get_progress(document: str, user=KoUserDep):
    with db.conn() as con:
        ko_row = con.execute(
            "SELECT * FROM koreader_progress WHERE user_id=? AND document=?",
            (user["id"], document),
        ).fetchone()
        book = _find_matching_book(con, user["id"], document)
        rp_row = None
        if book:
            rp_row = con.execute(
                "SELECT cfi, pct, updated_at FROM reading_progress WHERE user_id=? AND book_id=?",
                (user["id"], book["id"]),
            ).fetchone()

    if not ko_row and not rp_row:
        return {}

    if ko_row:
        ko_ts = _parse_db_ts(ko_row["updated_at"])
        ko_payload = {
            "document": ko_row["document"],
            "progress": ko_row["progress"],
            "percentage": ko_row["percentage"],
            "device": ko_row["device"],
            "device_id": ko_row["device_id"],
            "timestamp": ko_ts,
        }
    else:
        ko_ts = -1
        ko_payload = None

    if rp_row:
        rp_ts = _parse_db_ts(rp_row["updated_at"])
        rp_payload = {
            "document": document,
            "progress": rp_row["cfi"] or "",
            "percentage": round(float(rp_row["pct"] or 0) / 100.0, 4),
            "device": "Bookplate",
            "device_id": "bookplate",
            "timestamp": rp_ts,
        }
        if ko_payload is None or rp_ts > ko_ts:
            return rp_payload

    return ko_payload
