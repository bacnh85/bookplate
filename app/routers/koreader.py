"""KOReader sync API compatible endpoints (/api/koreader/...)."""
import hashlib
import time
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import auth, db, reading_activity, services
from . import journal as journal_router

router = APIRouter(prefix="/api/koreader")


def _koreader_user(request: Request):
    """Authenticate KOReader via Authorization (Bearer bp_/Basic) OR
    KOReader's x-auth-user + x-auth-key (where x-auth-key is a `bp_` API token)."""
    if request.headers.get("Authorization"):
        return auth.current_user(request)
    ip = auth.client_ip(request)
    auth.check_rate_limit("koreader_auth", ip, 10, 300)
    raw_user = (request.headers.get("x-auth-user") or "").strip().lower()
    raw_key = (request.headers.get("x-auth-key") or "").strip()
    if raw_key.startswith("bp_"):
        h = hashlib.sha256(raw_key.encode()).hexdigest()
        with db.conn() as con:
            row = con.execute(
                "SELECT u.* FROM api_tokens t JOIN users u ON u.id=t.user_id WHERE t.token_hash=?",
                (h,),
            ).fetchone()
        if row and row["status"] == "active" and (not raw_user or row["username"].lower() == raw_user):
            auth.clear_attempts("koreader_auth", ip)
            return dict(row)
    auth.record_attempt("koreader_auth", ip, 300)
    raise HTTPException(401, "unauthorized")


KoUserDep = Depends(_koreader_user)


class KoProgressReq(BaseModel):
    document: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    progress: str = Field(default="", max_length=512)
    percentage: float = Field(ge=0.0, le=1.0)
    device: str = Field(default="", max_length=120)
    device_id: str = Field(default="", max_length=120)


@router.get("/healthcheck")
def ko_healthcheck():
    return {"state": "OK"}


@router.get("/users/auth")
def ko_users_auth(user=KoUserDep):
    return {"authorized": "OK"}


@router.put("/syncs/progress")
def ko_put_progress(
    req: KoProgressReq,
    user=KoUserDep,
    background_tasks: BackgroundTasks = None,
):
    ts = int(time.time())
    scrobble = None
    with db.conn() as con:
        con.execute(
            """INSERT INTO koreader_progress(user_id, document, progress, percentage, device, device_id, updated_at)
               VALUES(?,?,?,?,?,?,datetime('now'))
               ON CONFLICT(user_id, document) DO UPDATE SET
                 progress=excluded.progress, percentage=excluded.percentage,
                 device=excluded.device, device_id=excluded.device_id,
                 updated_at=datetime('now')""",
            (user["id"], req.document, req.progress, req.percentage, req.device, req.device_id),
        )
        # If the document hash matches a visible book's md5 or sha256, sync shelf progress too
        book = con.execute(
            f"""SELECT id FROM books WHERE (LOWER(md5)=LOWER(?) OR LOWER(sha256)=LOWER(?))
               AND id IN ({services.visible_book_ids_sql('?')})
               LIMIT 1""",
            (req.document, req.document, user["id"], user["id"], user["id"]),
        ).fetchone()
        if book:
            pct = round(req.percentage * 100)
            try:
                result = reading_activity.record_progress(
                    user["id"],
                    book["id"],
                    pct,
                    cfi="",
                    locator_mode="keep_existing",
                    con=con,
                )
            except reading_activity.BookNotVisibleError as exc:
                raise HTTPException(404, "not found") from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            scrobble = result.scrobble
    journal_router.schedule_scrobble(background_tasks, scrobble)
    return {"document": req.document, "timestamp": ts}


@router.get("/syncs/progress/{document}")
def ko_get_progress(document: str, user=KoUserDep):
    with db.conn() as con:
        row = con.execute(
            "SELECT * FROM koreader_progress WHERE user_id=? AND document=?",
            (user["id"], document),
        ).fetchone()
    if not row:
        return {}
    try:
        ts = int(datetime.fromisoformat(row["updated_at"]).replace(tzinfo=timezone.utc).timestamp())
    except Exception:
        ts = int(time.time())
    return {
        "document": row["document"],
        "progress": row["progress"],
        "percentage": row["percentage"],
        "device": row["device"],
        "device_id": row["device_id"],
        "timestamp": ts,
    }
