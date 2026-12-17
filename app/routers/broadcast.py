"""Admin bulk email broadcast endpoints."""
import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import broadcast, db, kindle, services, storage
from ..auth import AdminDep, check_rate_limit, record_attempt

router = APIRouter(prefix="/api/admin")


class BroadcastReq(BaseModel):
    target: str = "email"
    subject: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=4000)


def _validate_target(target: str) -> str:
    t = (target or "email").strip().lower()
    if t not in broadcast.TARGETS:
        raise HTTPException(400, "target must be email, kindle, or both")
    return t


@router.get("/books/{book_id}/broadcast/preview")
def admin_broadcast_preview(book_id: int, target: str = "email", admin=AdminDep):
    t = _validate_target(target)
    with db.conn() as con:
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(404, "not found")
        path = storage.book_path(b["sha256"], b["ext"], mkdir=False)
        if not path.exists():
            raise HTTPException(404, "not found")
        recipients, skipped, kindle_format_ok = broadcast.resolve_recipients(con, t, b["ext"])
        active_users = con.execute(
            "SELECT COUNT(*) c FROM users WHERE status='active'"
        ).fetchone()["c"]
    size = int(b["size"])
    return {
        "book_id": b["id"],
        "title": b["title"],
        "authors": b["authors"],
        "ext": b["ext"],
        "size": size,
        "size_ok": size <= broadcast.MAX_SIZE,
        "size_warn_25mb": size > broadcast.WARN_SIZE,
        "smtp_ready": kindle.smtp_ready(),
        "target": t,
        "kindle_format_ok": kindle_format_ok,
        "recipient_count": len(recipients),
        "skipped_users": len(skipped),
        "active_users": active_users,
        "recipients": recipients,
        "skipped": skipped,
    }


@router.post("/books/{book_id}/broadcast")
def admin_broadcast_start(book_id: int, req: BroadcastReq, admin=AdminDep):
    t = _validate_target(req.target)
    check_rate_limit("admin_broadcast", str(admin["id"]), 10, 300)
    record_attempt("admin_broadcast", str(admin["id"]), 300)

    if not kindle.smtp_ready():
        raise HTTPException(
            400,
            "Email delivery is not configured (set SMTP settings under Admin → App settings)",
        )

    with db.conn() as con:
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b:
            raise HTTPException(404, "not found")
        path = storage.book_path(b["sha256"], b["ext"], mkdir=False)
        if not path.exists():
            raise HTTPException(404, "not found")
        file_size = path.stat().st_size
        if int(b["size"]) > broadcast.MAX_SIZE or file_size > broadcast.MAX_SIZE:
            raise HTTPException(400, "file exceeds 50 MB email attachment limit")

        recipients, skipped, kindle_format_ok = broadcast.resolve_recipients(con, t, b["ext"])
        if t == "kindle" and not kindle_format_ok:
            raise HTTPException(
                400,
                f"Kindle accepts only EPUB, PDF, and FB2 (got {b['ext'].upper()})",
            )
        if not recipients:
            raise HTTPException(400, "No active users have a matching email address")

        subject = re.sub(r"[\r\n]+", " ", req.subject).strip() or b["title"]
        message = req.message.strip() or "Sent from Bookplate."
        cur = con.execute(
            """INSERT INTO email_broadcasts(
                 book_id, book_title, book_ext, actor_id, actor_name,
                 target, subject, message, status, total_count, skipped_users
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                b["id"],
                b["title"],
                b["ext"],
                admin["id"],
                admin["username"],
                t,
                subject[:200],
                message[:4000],
                "queued",
                len(recipients),
                len(skipped),
            ),
        )
        bid = cur.lastrowid
        con.executemany(
            """INSERT INTO email_broadcast_recipients(
                 broadcast_id, user_id, username, email, channel, status
               ) VALUES(?,?,?,?,?,?)""",
            [
                (bid, r["user_id"], r["username"], r["email"], r["channel"], "pending")
                for r in recipients
            ],
        )
        job = dict(
            con.execute("SELECT * FROM email_broadcasts WHERE id=?", (bid,)).fetchone()
        )

    broadcast.notify_broadcast()
    services.log_audit(
        admin,
        "admin.broadcast.start",
        f"book:{book_id}",
        f"id={bid} target={t} recipients={len(recipients)}",
    )
    return JSONResponse(job, status_code=202)


@router.get("/broadcasts")
def admin_broadcast_list(limit: int = 30, admin=AdminDep):
    lim = max(1, min(100, limit))
    with db.conn() as con:
        rows = con.execute(
            "SELECT * FROM email_broadcasts ORDER BY id DESC LIMIT ?", (lim,)
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/broadcasts/{broadcast_id}")
def admin_broadcast_detail(broadcast_id: int, admin=AdminDep):
    with db.conn() as con:
        job = con.execute(
            "SELECT * FROM email_broadcasts WHERE id=?", (broadcast_id,)
        ).fetchone()
        if not job:
            raise HTTPException(404, "not found")
        recs = con.execute(
            """SELECT id, user_id, username, email, channel, status, error, sent_at
               FROM email_broadcast_recipients
               WHERE broadcast_id=? ORDER BY id""",
            (broadcast_id,),
        ).fetchall()
    return {**dict(job), "recipients": [dict(r) for r in recs]}
