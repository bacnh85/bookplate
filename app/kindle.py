"""Send to Kindle: email the book file to a Kindle address via SMTP.

Amazon's email gateway converts/delivers EPUB+PDF attachments sent from an
approved sender to the account's @kindle.com address — the same mechanism
Calibre uses. SMTP transport (host/port/from) is admin-configured; the
destination addresses are per-user kindle_devices rows.
"""
import re
import smtplib
import ssl
import unicodedata
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from . import settings

MAX_SIZE = 50 * 1024 * 1024  # Amazon's send-to-kindle attachment cap
SENDEXTS = {"epub", "pdf"}
_PORTS = {"starttls": 587, "ssl": 465, "none": 25}


class KindleError(Exception):
    """User-facing failure (config or SMTP); surfaced verbatim via HTTP 502."""


def smtp_ready() -> bool:
    return bool(settings.get("kindle.smtp_host"))


def _ascii_name(title: str, authors: str, ext: str) -> str:
    """Attachment filename: Kindle titles a PDF by filename, so a raw sha256
    would look terrible. Non-Latin chars are dropped (EPUB titles come from
    embedded metadata; only PDF display names are affected)."""
    s = unicodedata.normalize("NFKD", " - ".join(x for x in (authors, title) if x))
    s = re.sub(r"[^A-Za-z0-9() ._-]+", " ", s.encode("ascii", "ignore").decode())
    return (re.sub(r"\s+", " ", s).strip().strip("-") or "book") + f".{ext}"


def send(path: Path, title: str, authors: str, to: str) -> None:
    # guard here (not just at device-add) so devices saved before the
    # @kindle.com rule can't relay through the admin's SMTP either
    to = to.strip()
    if not re.fullmatch(r"[^@\s,;<>]+@kindle\.com", to, re.I):
        raise KindleError("device address must end in @kindle.com — re-add it under Settings → Kindle devices")
    host = settings.get("kindle.smtp_host")
    if not host:
        raise KindleError("Kindle delivery is not configured (ask the admin to set up SMTP)")
    ext = path.suffix.lstrip(".").lower()
    if ext not in SENDEXTS:
        raise KindleError(f"Kindle accepts only EPUB and PDF (got {ext.upper()}) — "
                          "download the EPUB version instead")
    if path.stat().st_size > MAX_SIZE:
        raise KindleError("file exceeds Amazon's 50 MB email attachment limit")
    sec = settings.get("kindle.smtp_security") or "starttls"
    port_raw = settings.get("kindle.smtp_port")
    try:
        port = int(port_raw) if port_raw else _PORTS[sec]
    except (ValueError, KeyError):
        raise KindleError(f"bad SMTP port/security: {port_raw!r}/{sec!r}")
    frm = settings.get("kindle.from") or settings.get("kindle.smtp_user") or "bookplate@localhost"
    # header values must not carry newlines (email.policy raises ValueError ->
    # unhandled 500); titles come verbatim from EPUB metadata / filenames
    title, frm, to = (re.sub(r"[\r\n]+", " ", v) for v in (title, frm, to))

    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = frm, to, title
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg.set_content("Sent from Bookplate.")
    msg.add_attachment(path.read_bytes(), maintype="application",
                       subtype="epub+zip" if ext == "epub" else "pdf",
                       filename=_ascii_name(title, authors, ext))
    user, pw = settings.get("kindle.smtp_user"), settings.get("kindle.smtp_password")
    try:
        # ponytail: synchronous SMTP send; promote to a download_jobs-style
        # queue only if real-world sends get slow.
        ctx = ssl.create_default_context()
        with (smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) if sec == "ssl"
              else smtplib.SMTP(host, port, timeout=20)) as s:
            if sec == "starttls":
                s.starttls(context=ctx)
            if user and pw:
                s.login(user, pw)
            s.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        raise KindleError(f"SMTP: {e}")
