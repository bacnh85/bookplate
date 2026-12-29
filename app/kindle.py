"""Email / Send to Kindle: email book files via the admin-configured SMTP gateway.

Amazon's email gateway converts/delivers EPUB+PDF attachments sent from an
approved sender to the account's @kindle.com address — the same mechanism
Calibre uses. SMTP transport (host/port/from) is admin-configured; the
destination addresses are per-user kindle_devices rows or user profile emails.
"""
from contextlib import contextmanager
import re
import smtplib
import sqlite3
import ssl
import unicodedata
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
import zipfile

from . import db, epub_tools, errors, services, settings
from .storage import book_path, cover_path

MAX_SIZE = 50 * 1024 * 1024  # Amazon's send-to-kindle attachment cap
SENDEXTS = {"epub", "pdf"}
CONVERTIBLE_TO_EPUB = {"fb2"}
_PORTS = {"starttls": 587, "ssl": 465, "none": 25}
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MIME_TYPES: dict[str, tuple[str, str]] = {
    "epub": ("application", "epub+zip"),
    "pdf": ("application", "pdf"),
    "mobi": ("application", "x-mobipocket-ebook"),
    "azw": ("application", "vnd.amazon.ebook"),
    "azw3": ("application", "vnd.amazon.ebook"),
    "prc": ("application", "vnd.amazon.ebook"),
    "fb2": ("application", "x-fictionbook+xml"),
    "cbz": ("application", "vnd.comicbook+zip"),
}


class KindleError(Exception):
    """User-facing failure (config or SMTP); surfaced verbatim via HTTP 502."""


def smtp_ready() -> bool:
    return bool(settings.get("kindle.smtp_host"))


def sender_address() -> str:
    """Return the configured sender email (without exposing SMTP credentials)."""
    return (settings.get("kindle.from") or settings.get("kindle.smtp_user") or "").strip()


def normalize_email(raw: str) -> str:
    """Validate and normalize an optional email address; empty string clears."""
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) > 254 or "\r" in s or "\n" in s or not EMAIL_RE.match(s):
        raise ValueError("enter a valid email address")
    return s.lower()


def _ascii_name(title: str, authors: str, ext: str) -> str:
    """Attachment filename: Kindle titles a PDF by filename, so a raw sha256
    would look terrible. Non-Latin chars are dropped (EPUB titles come from
    embedded metadata; only PDF display names are affected)."""
    s = unicodedata.normalize("NFKD", " - ".join(x for x in (authors, title) if x))
    s = re.sub(r"[^A-Za-z0-9() ._-]+", " ", s.encode("ascii", "ignore").decode())
    return (re.sub(r"\s+", " ", s).strip().strip("-") or "book") + f".{ext}"


def _smtp_config() -> tuple[str, int, str, str, str, str]:
    """Load and validate server SMTP settings."""
    host = settings.get("kindle.smtp_host")
    if not host:
        raise KindleError("Kindle delivery is not configured (ask the admin to set up SMTP)")
    sec = settings.get("kindle.smtp_security") or "starttls"
    port_raw = settings.get("kindle.smtp_port")
    try:
        port = int(port_raw) if port_raw else _PORTS[sec]
    except (ValueError, KeyError):
        raise KindleError(f"bad SMTP port/security: {port_raw!r}/{sec!r}")
    frm = settings.get("kindle.from") or settings.get("kindle.smtp_user") or "bookplate@localhost"
    user, pw = settings.get("kindle.smtp_user"), settings.get("kindle.smtp_password")
    return host, port, sec, frm, user, pw


@contextmanager
def open_smtp(cfg: tuple[str, int, str, str, str, str] | None = None):
    """Open and authenticate a reusable SMTP connection."""
    import sys

    host, port, sec, _frm, user, pw = cfg or _smtp_config()
    try:
        ctx = ssl.create_default_context()
        cm = (smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) if sec == "ssl"
              else smtplib.SMTP(host, port, timeout=20))
        s = cm.__enter__()
    except (smtplib.SMTPException, OSError) as e:
        raise KindleError(f"SMTP: {e}")
    exc_info = (None, None, None)
    try:
        try:
            if sec == "starttls":
                s.starttls(context=ctx)
            if user and pw:
                s.login(user, pw)
        except (smtplib.SMTPException, OSError) as e:
            raise KindleError(f"SMTP: {e}")
        try:
            yield s
        except BaseException:
            exc_info = sys.exc_info()
            raise
    finally:
        try:
            cm.__exit__(*exc_info)
        except (smtplib.SMTPException, OSError):
            pass


def build_book_message(
    data: bytes,
    filename: str,
    ext: str,
    frm: str,
    to: str,
    subject: str,
    body: str = "Sent from Bookplate.",
) -> EmailMessage:
    """Construct a single-recipient EmailMessage with a book attachment."""
    # header values must not carry newlines (email.policy raises ValueError ->
    # unhandled 500); titles come verbatim from EPUB metadata / filenames
    clean_frm, clean_to, clean_subj = (re.sub(r"[\r\n]+", " ", v) for v in (frm, to, subject))
    maintype, subtype = MIME_TYPES.get(ext.lower().lstrip("."), ("application", "octet-stream"))
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = clean_frm, clean_to, clean_subj or "Bookplate"
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg.set_content(body or "Sent from Bookplate.")
    msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    return msg


def prepare_kindle_payload(
    path: Path,
    book: dict | None = None,
    cover_file: Path | None = None,
) -> tuple[bytes, str]:
    """Return (payload_bytes, target_ext) ready for Kindle/email delivery.
    EPUBs are repaired (and metadata-embedded when book is provided); FB2 files
    are converted to EPUB 3."""
    ext = path.suffix.lstrip(".").lower()
    if ext == "epub":
        try:
            if book is not None:
                return epub_tools.embed_metadata_in_epub(path, book, cover_file), "epub"
            return epub_tools.fix_epub_bytes(path), "epub"
        except zipfile.BadZipFile:
            return path.read_bytes(), "epub"
    if ext in CONVERTIBLE_TO_EPUB:
        return epub_tools.convert_to_epub_bytes(path, ext, book or {}, cover_file=cover_file), "epub"
    if ext in SENDEXTS:
        return path.read_bytes(), ext
    raise KindleError(
        f"Kindle accepts only EPUB, PDF, and FB2 (got {ext.upper()}) — "
        "download another format instead"
    )


def send(
    path: Path,
    title: str,
    authors: str,
    to: str,
    book: dict | None = None,
    cover_file: Path | None = None,
) -> None:
    # guard here (not just at device-add) so devices saved before the
    # @kindle.com rule can't relay through the admin's SMTP either
    to = to.strip()
    if not re.fullmatch(r"[^@\s,;<>]+@kindle\.com", to, re.I):
        raise KindleError("device address must end in @kindle.com — re-add it under Settings → Kindle devices")
    cfg = _smtp_config()
    ext = path.suffix.lstrip(".").lower()
    if ext not in SENDEXTS and ext not in CONVERTIBLE_TO_EPUB:
        raise KindleError(f"Kindle accepts only EPUB, PDF, and FB2 (got {ext.upper()}) — "
                          "download another format instead")
    if path.stat().st_size > MAX_SIZE:
        raise KindleError("file exceeds Amazon's 50 MB email attachment limit")
    fallback_book = book if book is not None else ({"title": title, "authors": authors} if ext in CONVERTIBLE_TO_EPUB else None)
    try:
        data, send_ext = prepare_kindle_payload(path, fallback_book, cover_file)
    except KindleError:
        raise
    except Exception as e:
        raise KindleError(f"Failed to prepare {ext.upper()} for Kindle: {e}") from e
    if len(data) > MAX_SIZE:
        raise KindleError("prepared file exceeds Amazon's 50 MB email attachment limit")
    msg = build_book_message(
        data,
        _ascii_name(title, authors, send_ext),
        send_ext,
        cfg[3],
        to,
        title,
    )
    with open_smtp(cfg) as s:
        try:
            s.send_message(msg)
        except (smtplib.SMTPException, OSError) as e:
            raise KindleError(f"SMTP: {e}")


def test_smtp(to: str, *, smtp_opener=None) -> dict:
    """Send a plain-text test email through the configured SMTP gateway."""
    try:
        clean_to = normalize_email(to)
    except ValueError as exc:
        raise errors.ValidationError(str(exc)) from exc
    if not clean_to:
        raise errors.ValidationError("enter a recipient email address for the SMTP test")
    cfg = _smtp_config()
    msg = EmailMessage()
    msg["From"] = re.sub(r"[\r\n]+", " ", cfg[3])
    msg["To"] = clean_to
    msg["Subject"] = "Bookplate SMTP test"
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg.set_content(
        "This is a test email from Bookplate confirming your SMTP gateway is configured correctly."
    )
    opener = smtp_opener or open_smtp
    with opener(cfg) as s:
        try:
            s.send_message(msg)
        except (smtplib.SMTPException, OSError) as e:
            raise KindleError(f"SMTP: {e}")
    return {"ok": True, "to": clean_to}


def list_devices(user_id: int) -> list[dict]:
    with db.conn() as con:
        rows = con.execute(
            """SELECT id, label, email, is_default
               FROM kindle_devices
               WHERE user_id=?
               ORDER BY is_default DESC, id ASC""",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def add_device(
    user_id: int,
    email: str,
    label: str = "",
    *,
    is_default: bool = False,
) -> list[dict]:
    clean_email = (email or "").strip()
    if not EMAIL_RE.match(clean_email) or not clean_email.lower().endswith("@kindle.com"):
        raise errors.ValidationError("enter your Kindle address (ends in @kindle.com)")
    clean_label = (label or "").strip() or clean_email
    with db.conn() as con:
        has_any = bool(
            con.execute("SELECT 1 FROM kindle_devices WHERE user_id=? LIMIT 1", (user_id,)).fetchone()
        )
        make_default = bool(is_default or not has_any)
        if make_default and has_any:
            con.execute("UPDATE kindle_devices SET is_default=0 WHERE user_id=?", (user_id,))
        try:
            con.execute(
                "INSERT INTO kindle_devices(user_id, label, email, is_default) VALUES(?,?,?,?)",
                (user_id, clean_label, clean_email, int(make_default)),
            )
        except sqlite3.IntegrityError:
            if make_default and has_any:
                con.rollback()
            raise errors.ConflictError(f"{clean_email} is already in your device list")
    return list_devices(user_id)


def update_device(
    user_id: int,
    device_id: int,
    *,
    label: str | None = None,
    is_default: bool | None = None,
) -> list[dict]:
    with db.conn() as con:
        row = con.execute(
            "SELECT id, label, email, is_default FROM kindle_devices WHERE id=? AND user_id=?",
            (device_id, user_id),
        ).fetchone()
        if not row:
            raise errors.NotFoundError("no such device")
        new_label = row["label"]
        if label is not None:
            new_label = label.strip() or row["email"]
            if len(new_label) > 120:
                raise errors.ValidationError("label must be at most 120 characters")
        if is_default is True:
            con.execute("UPDATE kindle_devices SET is_default=0 WHERE user_id=?", (user_id,))
            con.execute(
                "UPDATE kindle_devices SET label=?, is_default=1 WHERE id=? AND user_id=?",
                (new_label, device_id, user_id),
            )
        elif label is not None:
            con.execute(
                "UPDATE kindle_devices SET label=? WHERE id=? AND user_id=?",
                (new_label, device_id, user_id),
            )
    return list_devices(user_id)


def delete_device(user_id: int, device_id: int) -> dict:
    with db.conn() as con:
        row = con.execute(
            "SELECT is_default FROM kindle_devices WHERE id=? AND user_id=?",
            (device_id, user_id),
        ).fetchone()
        if not row:
            raise errors.NotFoundError("no such device")
        was_default = bool(row["is_default"])
        con.execute(
            "DELETE FROM kindle_devices WHERE id=? AND user_id=?",
            (device_id, user_id),
        )
        if was_default:
            nxt = con.execute(
                "SELECT id FROM kindle_devices WHERE user_id=? ORDER BY id ASC LIMIT 1",
                (user_id,),
            ).fetchone()
            if nxt:
                con.execute("UPDATE kindle_devices SET is_default=1 WHERE id=?", (nxt["id"],))
    return {"ok": True}


def send_book_to_device(
    user_id: int,
    book_id: int,
    device_id: int,
    *,
    sender=None,
) -> dict:
    with db.conn() as con:
        if not services.book_visible(con, user_id, book_id):
            raise errors.NotFoundError("not found")
        b = con.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        d = con.execute(
            "SELECT email FROM kindle_devices WHERE id=? AND user_id=?",
            (device_id, user_id),
        ).fetchone()
    if not b or not d:
        raise errors.NotFoundError("not found")
    path = book_path(b["sha256"], b["ext"])
    if not path.exists():
        raise errors.NotFoundError("not found")
    cover_file = cover_path(b["sha256"], b["cover_ext"], mkdir=False) if b["cover_ext"] else None
    (sender or send)(path, b["title"], b["authors"], d["email"], book=dict(b), cover_file=cover_file)
    return {"ok": True}
