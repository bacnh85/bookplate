"""Bulk email broadcast service and background delivery worker."""
import asyncio
from contextlib import ExitStack
import re
import smtplib
import sqlite3

from . import db, errors, kindle, services, storage

TARGETS = ("email", "kindle", "both")
MAX_SIZE = kindle.MAX_SIZE  # 50 MB
WARN_SIZE = 25 * 1024 * 1024  # 25 MB (common provider limit)

_KINDLE_ADDR_RE = re.compile(r"[^@\s,;<>]+@kindle\.com", re.I)
_LOOP: asyncio.AbstractEventLoop | None = None
_WAKE_EVENT: asyncio.Event | None = None


def resolve_recipients(
    con: sqlite3.Connection,
    target: str,
    book_ext: str,
    *,
    user_ids: list[int] | None = None,
) -> tuple[list[dict], list[dict], bool]:
    """Resolve active-user recipients and skipped active users for a target mode."""
    ext = (book_ext or "").lower().lstrip(".")
    kindle_format_ok = ext in kindle.SENDEXTS or ext in kindle.CONVERTIBLE_TO_EPUB
    if user_ids is not None:
        id_set = sorted({int(uid) for uid in user_ids})
        if not id_set:
            return [], [], kindle_format_ok
        ph = ",".join("?" for _ in id_set)
        users = con.execute(
            f"SELECT id, username, email, COALESCE(broadcast_kindle_opt_out, 0) AS broadcast_kindle_opt_out "
            f"FROM users WHERE status='active' AND id IN ({ph}) ORDER BY id",
            id_set,
        ).fetchall()
    else:
        users = con.execute(
            "SELECT id, username, email, COALESCE(broadcast_kindle_opt_out, 0) AS broadcast_kindle_opt_out "
            "FROM users WHERE status='active' ORDER BY id"
        ).fetchall()

    devices_by_uid: dict[int, list[str]] = {}
    if target in ("kindle", "both") and kindle_format_ok:
        drows = con.execute(
            """SELECT kd.user_id, kd.email
               FROM kindle_devices kd
               JOIN users u ON u.id = kd.user_id
               WHERE u.status = 'active'
               ORDER BY kd.id"""
        ).fetchall()
        for d in drows:
            addr = (d["email"] or "").strip()
            if _KINDLE_ADDR_RE.fullmatch(addr):
                devices_by_uid.setdefault(d["user_id"], []).append(addr.lower())

    recipients: list[dict] = []
    seen_emails: set[str] = set()
    covered_uids: set[int] = set()
    opted_out_uids: set[int] = set()

    if target in ("kindle", "both") and kindle_format_ok:
        for u in users:
            devs = devices_by_uid.get(u["id"], [])
            if devs and bool(u["broadcast_kindle_opt_out"]):
                opted_out_uids.add(u["id"])
                continue
            for addr in devs:
                covered_uids.add(u["id"])
                key = addr.lower()
                if key not in seen_emails:
                    seen_emails.add(key)
                    recipients.append(
                        {
                            "user_id": u["id"],
                            "username": u["username"],
                            "email": addr,
                            "channel": "kindle",
                        }
                    )

    if target in ("email", "both"):
        for u in users:
            try:
                addr = kindle.normalize_email(u["email"] or "")
            except ValueError:
                addr = ""
            if addr:
                covered_uids.add(u["id"])
                key = addr.lower()
                if key not in seen_emails:
                    seen_emails.add(key)
                    recipients.append(
                        {
                            "user_id": u["id"],
                            "username": u["username"],
                            "email": addr,
                            "channel": "email",
                        }
                    )

    skipped = [
        {
            "user_id": u["id"],
            "username": u["username"],
            "reason": "kindle_opt_out" if (target in ("kindle", "both") and u["id"] in opted_out_uids) else "no_address",
        }
        for u in users
        if u["id"] not in covered_uids
    ]
    return recipients, skipped, kindle_format_ok


def book_is_broadcastable(con: sqlite3.Connection, book_id: int):
    """Return book row if it exists and has at least one active (non-trashed) owner copy."""
    b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if not b:
        return None
    live = con.execute(
        "SELECT 1 FROM user_books WHERE book_id=? AND deleted_at IS NULL LIMIT 1",
        (book_id,),
    ).fetchone()
    if not live:
        return None
    return b


def retry_failed_recipients(broadcast_id: int) -> dict:
    """Re-queue all failed recipients of a completed/partial/failed broadcast."""
    with db.conn() as con:
        job = con.execute(
            "SELECT * FROM email_broadcasts WHERE id=?", (broadcast_id,)
        ).fetchone()
        if not job:
            raise errors.NotFoundError("not found")
        if job["status"] in ("queued", "sending"):
            raise errors.ConflictError("broadcast is already queued or sending")
        if job["book_id"] is None or not book_is_broadcastable(con, int(job["book_id"])):
            raise errors.NotFoundError("book is unavailable or in trash")
        failed = con.execute(
            "SELECT COUNT(*) c FROM email_broadcast_recipients WHERE broadcast_id=? AND status='failed'",
            (broadcast_id,),
        ).fetchone()["c"]
        if failed == 0:
            raise errors.ValidationError("no failed recipients to retry")
        con.execute(
            """UPDATE email_broadcast_recipients
               SET status='pending', error=''
               WHERE broadcast_id=? AND status='failed'""",
            (broadcast_id,),
        )
        con.execute(
            """UPDATE email_broadcasts
               SET status='queued', failed_count=0, error='', finished_at=NULL
               WHERE id=?""",
            (broadcast_id,),
        )
        updated = dict(
            con.execute("SELECT * FROM email_broadcasts WHERE id=?", (broadcast_id,)).fetchone()
        )
    notify_broadcast()
    return updated


def notify_broadcast() -> None:
    """Wake the background broadcast worker if running."""
    if _LOOP is None or _WAKE_EVENT is None or _LOOP.is_closed():
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is _LOOP:
        _WAKE_EVENT.set()
    else:
        _LOOP.call_soon_threadsafe(_WAKE_EVENT.set)


def recover_interrupted_broadcasts() -> None:
    """Reset any in-flight broadcasts from a crashed process back to queued."""
    with db.conn() as con:
        con.execute("UPDATE email_broadcasts SET status='queued' WHERE status='sending'")


def _record_recipient(broadcast_id: int, recipient_id: int, status: str, error: str = "") -> None:
    err_txt = (error or "")[:300]
    with db.conn() as con:
        if status == "sent":
            con.execute(
                "UPDATE email_broadcast_recipients SET status='sent', error='', sent_at=datetime('now') WHERE id=?",
                (recipient_id,),
            )
        else:
            con.execute(
                "UPDATE email_broadcast_recipients SET status='failed', error=? WHERE id=?",
                (err_txt, recipient_id),
            )
        counts = con.execute(
            """SELECT
               COALESCE(SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END), 0) AS sent_c,
               COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS fail_c
               FROM email_broadcast_recipients WHERE broadcast_id=?""",
            (broadcast_id,),
        ).fetchone()
        con.execute(
            "UPDATE email_broadcasts SET sent_count=?, failed_count=? WHERE id=?",
            (int(counts["sent_c"]), int(counts["fail_c"]), broadcast_id),
        )


def _fail_pending_recipients(
    broadcast_id: int, recipient_ids: list[int], error: str
) -> None:
    err_txt = (error or "")[:300]
    with db.conn() as con:
        for rid in recipient_ids:
            con.execute(
                "UPDATE email_broadcast_recipients SET status='failed', error=? WHERE id=? AND status='pending'",
                (err_txt, rid),
            )


def _finalize_job(job: dict, job_err: str = "") -> None:
    bid = job["id"]
    with db.conn() as con:
        counts = con.execute(
            """SELECT
               COALESCE(SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END), 0) AS sent_c,
               COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS fail_c
               FROM email_broadcast_recipients WHERE broadcast_id=?""",
            (bid,),
        ).fetchone()
        sent_c, fail_c = int(counts["sent_c"]), int(counts["fail_c"])
        if fail_c == 0 and sent_c > 0:
            final_status = "done"
        elif sent_c == 0:
            final_status = "failed"
        else:
            final_status = "partial"
        con.execute(
            """UPDATE email_broadcasts
               SET status=?, sent_count=?, failed_count=?, error=?, finished_at=datetime('now')
               WHERE id=?""",
            (final_status, sent_c, fail_c, (job_err or "")[:300], bid),
        )
    services.log_audit(
        {"id": job["actor_id"], "username": job["actor_name"]},
        "admin.broadcast.complete",
        f"book:{job['book_id']}" if job["book_id"] is not None else "book:deleted",
        f"id={bid} target={job['target']} status={final_status} sent={sent_c}/{job['total_count']} failed={fail_c}",
    )


def process_one_broadcast(job_id: int | None = None) -> bool:
    """Claim and process a single queued broadcast job. Returns True if a job ran."""
    with db.conn() as con:
        if job_id is not None:
            row = con.execute(
                "SELECT * FROM email_broadcasts WHERE id=? AND status='queued'",
                (job_id,),
            ).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM email_broadcasts WHERE status='queued' ORDER BY id LIMIT 1"
            ).fetchone()
        if not row:
            return False
        cur = con.execute(
            "UPDATE email_broadcasts SET status='sending', error='' WHERE id=? AND status='queued'",
            (row["id"],),
        )
        if cur.rowcount == 0:
            return False
        job = dict(row)
        book = (
            con.execute("SELECT * FROM books WHERE id=?", (job["book_id"],)).fetchone()
            if job["book_id"] is not None
            else None
        )
        pending = [
            dict(r)
            for r in con.execute(
                "SELECT * FROM email_broadcast_recipients WHERE broadcast_id=? AND status='pending' ORDER BY id",
                (job["id"],),
            ).fetchall()
        ]

    bid = job["id"]
    if not pending:
        _finalize_job(job)
        return True

    if not book:
        _fail_pending_recipients(bid, [r["id"] for r in pending], "book no longer exists")
        _finalize_job(job, "book no longer exists")
        return True

    path = storage.book_path(book["sha256"], book["ext"], mkdir=False)
    if not path.exists():
        _fail_pending_recipients(bid, [r["id"] for r in pending], "book file missing on disk")
        _finalize_job(job, "book file missing on disk")
        return True

    try:
        cfg = kindle._smtp_config()
    except kindle.KindleError as e:
        _fail_pending_recipients(bid, [r["id"] for r in pending], str(e))
        _finalize_job(job, str(e))
        return True

    book_dict = dict(book)
    ext = (book_dict.get("ext") or "").lower().lstrip(".")
    cover_file = (
        storage.cover_path(book_dict["sha256"], book_dict["cover_ext"], mkdir=False)
        if book_dict.get("cover_ext")
        else None
    )
    has_kindle = any(r.get("channel") == "kindle" for r in pending)
    has_email = any(r.get("channel") != "kindle" for r in pending)

    email_payload: tuple[bytes, str, str] | None = None
    kindle_payload: tuple[bytes, str, str] | None = None
    try:
        if ext == "epub":
            epub_bytes, out_ext = kindle.prepare_kindle_payload(path, book_dict, cover_file)
            fname = kindle._ascii_name(book_dict["title"], book_dict["authors"], out_ext)
            email_payload = (epub_bytes, fname, out_ext)
            kindle_payload = email_payload
        else:
            if has_email:
                raw_bytes = path.read_bytes()
                raw_name = kindle._ascii_name(book_dict["title"], book_dict["authors"], ext)
                email_payload = (raw_bytes, raw_name, ext)
            if has_kindle:
                k_bytes, k_ext = kindle.prepare_kindle_payload(path, book_dict, cover_file)
                k_name = kindle._ascii_name(book_dict["title"], book_dict["authors"], k_ext)
                kindle_payload = (k_bytes, k_name, k_ext)
        for payload in (email_payload, kindle_payload):
            if payload is not None and len(payload[0]) > kindle.MAX_SIZE:
                raise kindle.KindleError("prepared file exceeds Amazon's 50 MB email attachment limit")
    except Exception as e:
        err_msg = f"Failed to prepare book attachment: {e}"
        _fail_pending_recipients(bid, [r["id"] for r in pending], err_msg)
        _finalize_job(job, err_msg)
        return True

    subject = job["subject"] or book_dict["title"]
    body = job["message"] or "Sent from Bookplate."

    stack = ExitStack()
    job_err = ""
    try:
        try:
            smtp = stack.enter_context(kindle.open_smtp(cfg))
        except kindle.KindleError as e:
            _fail_pending_recipients(bid, [r["id"] for r in pending], str(e))
            _finalize_job(job, str(e))
            return True

        for idx, rec in enumerate(pending):
            payload = kindle_payload if rec.get("channel") == "kindle" else email_payload
            data, filename, send_ext = payload
            msg = kindle.build_book_message(
                data, filename, send_ext, cfg[3], rec["email"], subject, body
            )
            try:
                if smtp is None:
                    smtp = stack.enter_context(kindle.open_smtp(cfg))
                smtp.send_message(msg)
                _record_recipient(bid, rec["id"], "sent")
            except smtplib.SMTPServerDisconnected:
                stack.close()
                stack = ExitStack()
                smtp = None
                try:
                    smtp = stack.enter_context(kindle.open_smtp(cfg))
                    smtp.send_message(msg)
                    _record_recipient(bid, rec["id"], "sent")
                except kindle.KindleError as e2:
                    job_err = str(e2)
                    _fail_pending_recipients(
                        bid, [r["id"] for r in pending[idx:]], job_err
                    )
                    break
                except (smtplib.SMTPException, OSError) as e2:
                    _record_recipient(bid, rec["id"], "failed", str(e2))
                    if isinstance(e2, smtplib.SMTPServerDisconnected):
                        stack.close()
                        stack = ExitStack()
                        smtp = None
            except (smtplib.SMTPException, OSError, kindle.KindleError) as e:
                _record_recipient(bid, rec["id"], "failed", str(e))
    finally:
        stack.close()

    _finalize_job(job, job_err)
    return True


async def broadcast_worker() -> None:
    """Background worker delivering queued admin email broadcasts."""
    global _LOOP, _WAKE_EVENT
    _LOOP = asyncio.get_running_loop()
    _WAKE_EVENT = asyncio.Event()
    while True:
        try:
            _WAKE_EVENT.clear()
            ran = await asyncio.to_thread(process_one_broadcast)
            if ran:
                continue
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — keep worker alive across transient errors
            print(f"broadcast_worker: {e!r}", flush=True)
        try:
            await asyncio.wait_for(_WAKE_EVENT.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
