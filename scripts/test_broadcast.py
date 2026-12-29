#!/usr/bin/env python3
"""Offline tests for Issue #2: user emails & admin bulk email broadcast."""
import io
import os
import pathlib
import smtplib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-broadcast-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402
from pypdf import PdfWriter  # noqa: E402

from app import auth, broadcast, kindle, main, oidc, settings, storage  # noqa: E402


def _make_pdf_bytes(title: str = "Broadcast Book") -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Title": title, "/Author": "Ada Lovelace"})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _make_cbz_bytes() -> bytes:
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("001.png", b"\x89PNG\r\n\x1a\n")
    return buf.getvalue()


def _create_user(username: str, role: str = "user", status: str = "active", email: str = "") -> tuple[dict, str]:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, email, password_hash, role, status) VALUES(?,?,?,?,?)",
            (username, email, auth.hash_password("secret6"), role, status),
        )
        u = dict(con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())
    tok = auth.make_token(u["id"], u["token_version"])
    return u, tok


def _configure_smtp():
    settings.set("kindle.smtp_host", "smtp.example.test")
    settings.set("kindle.smtp_port", "587")
    settings.set("kindle.smtp_security", "starttls")
    settings.set("kindle.from", "books@example.test")
    settings.set("kindle.smtp_user", "mailer")
    settings.set("kindle.smtp_password", "super-secret-smtp-pw")


def _clear_smtp():
    for k in (
        "kindle.smtp_host",
        "kindle.smtp_port",
        "kindle.smtp_security",
        "kindle.from",
        "kindle.smtp_user",
        "kindle.smtp_password",
    ):
        settings.set(k, "")


class BroadcastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)

    def setUp(self):
        auth.reset_rate_limits()
        with db.conn() as con:
            con.execute("DELETE FROM email_broadcast_recipients")
            con.execute("DELETE FROM email_broadcasts")
            con.execute("DELETE FROM kindle_devices")
            con.execute("DELETE FROM oidc_identities")
            con.execute("DELETE FROM audit_log")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users")
            con.execute("DELETE FROM settings")
        self.admin, self.admin_tok = _create_user("bc_admin", "admin", "active", "Admin@Example.com".lower())
        self.user, self.user_tok = _create_user("bc_user", "user", "active", "")
        self.admin_headers = {"Authorization": f"Bearer {self.admin_tok}"}
        self.user_headers = {"Authorization": f"Bearer {self.user_tok}"}

    def _upload(self, filename: str, data: bytes, mime: str) -> dict:
        r = self.client.post(
            "/api/books",
            headers=self.admin_headers,
            files={"file": (filename, data, mime)},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["book"]

    def test_01_legacy_migration_renames_email_then_adds_email_col(self):
        with db.conn() as con:
            con.executescript(
                """
                DROP TABLE users;
                CREATE TABLE users(
                  id INTEGER PRIMARY KEY,
                  email TEXT UNIQUE NOT NULL,
                  password_hash TEXT NOT NULL,
                  created_at TEXT DEFAULT (datetime('now'))
                );
                INSERT INTO users(email, password_hash) VALUES ('legacy_admin', 'h');
                """
            )
        db.init()
        with db.conn() as con:
            cols = {r["name"] for r in con.execute("PRAGMA table_info(users)")}
            row = con.execute("SELECT username, email, role FROM users").fetchone()
        self.assertIn("username", cols)
        self.assertIn("email", cols)
        self.assertEqual((row["username"], row["email"], row["role"]), ("legacy_admin", "", "admin"))

    def test_02_user_admin_and_oidc_email_management(self):
        # Register with valid, blank, and invalid email
        r_bad = self.client.post(
            "/api/auth/register",
            json={"username": "regbad", "password": "password6", "email": "not-an-email"},
        )
        self.assertEqual(r_bad.status_code, 400)

        r_ok = self.client.post(
            "/api/auth/register",
            json={"username": "regok", "password": "password6", "email": " RegOK@Example.COM "},
        )
        self.assertEqual(r_ok.status_code, 200)
        with db.conn() as con:
            row = con.execute("SELECT email, status FROM users WHERE username='regok'").fetchone()
        self.assertEqual(row["email"], "regok@example.com")
        self.assertEqual(row["status"], "pending")

        # Self-service /api/me and PUT /api/me/email
        r_me = self.client.get("/api/me", headers=self.user_headers)
        self.assertEqual(r_me.status_code, 200)
        self.assertEqual(r_me.json()["email"], "")
        self.assertFalse(r_me.json()["smtp_ready"])

        self.assertEqual(
            self.client.put("/api/me/email", headers=self.user_headers, json={"email": "bad\n@x.com"}).status_code,
            400,
        )
        r_set = self.client.put("/api/me/email", headers=self.user_headers, json={"email": "Reader@Example.org"})
        self.assertEqual(r_set.status_code, 200)
        self.assertEqual(r_set.json()["email"], "reader@example.org")
        self.assertEqual(self.client.get("/api/me", headers=self.user_headers).json()["email"], "reader@example.org")

        # Clear email
        r_clr = self.client.put("/api/me/email", headers=self.user_headers, json={"email": ""})
        self.assertEqual(r_clr.status_code, 200)
        self.assertEqual(r_clr.json()["email"], "")

        # Admin create + edit email + list includes email & kindle_count
        r_cu = self.client.post(
            "/api/admin/users",
            headers=self.admin_headers,
            json={"username": "carol", "password": "password6", "role": "user", "email": "Carol@Example.com"},
        )
        self.assertEqual(r_cu.status_code, 200)
        cid = r_cu.json()["id"]
        self.assertEqual(r_cu.json()["email"], "carol@example.com")

        with db.conn() as con:
            con.execute(
                "INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)",
                (cid, "Paperwhite", "carol@kindle.com"),
            )
        r_edit = self.client.put(
            f"/api/admin/users/{cid}/email",
            headers=self.admin_headers,
            json={"email": "carol.new@example.com"},
        )
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.json()["email"], "carol.new@example.com")
        self.assertEqual(
            self.client.put("/api/admin/users/99999/email", headers=self.admin_headers, json={"email": "a@b.com"}).status_code,
            404,
        )

        users = self.client.get("/api/admin/users", headers=self.admin_headers).json()
        carol_row = next(u for u in users if u["id"] == cid)
        self.assertEqual(carol_row["email"], "carol.new@example.com")
        self.assertEqual(carol_row["kindle_count"], 1)

        # OIDC provisions email on new user, never overwrites existing non-empty email
        with db.conn() as con:
            u_sso = oidc.resolve_user(
                con,
                "https://id.example.test",
                {"sub": "sub-1", "preferred_username": "dave", "email": "Dave@SSO.test", "email_verified": True},
            )
            self.assertEqual(u_sso["email"], "dave@sso.test")
            con.execute("UPDATE users SET email='custom@dave.test' WHERE id=?", (u_sso["id"],))
            u_sso2 = oidc.resolve_user(
                con,
                "https://id.example.test",
                {"sub": "sub-1", "preferred_username": "dave", "email": "other@sso.test", "email_verified": True},
            )
            self.assertEqual(u_sso2["email"], "custom@dave.test")

    def test_03_authz_and_validation(self):
        book = self._upload("comic.cbz", _make_cbz_bytes(), "application/vnd.comicbook+zip")
        bid = book["id"]

        # Non-admin denied on all broadcast endpoints; unauthenticated gets 401
        self.assertEqual(self.client.get(f"/api/admin/books/{bid}/broadcast/preview").status_code, 401)
        self.assertEqual(self.client.get(f"/api/admin/books/{bid}/broadcast/preview", headers=self.user_headers).status_code, 403)
        self.assertEqual(
            self.client.post(f"/api/admin/books/{bid}/broadcast", headers=self.user_headers, json={"target": "email"}).status_code,
            403,
        )
        self.assertEqual(self.client.get("/api/admin/broadcasts", headers=self.user_headers).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/broadcasts/1", headers=self.user_headers).status_code, 403)

        # Unconfigured SMTP -> 400
        _clear_smtp()
        r_nosmtp = self.client.post(
            f"/api/admin/books/{bid}/broadcast",
            headers=self.admin_headers,
            json={"target": "email"},
        )
        self.assertEqual(r_nosmtp.status_code, 400)

        _configure_smtp()
        # Invalid target -> 400
        self.assertEqual(
            self.client.get(f"/api/admin/books/{bid}/broadcast/preview?target=sms", headers=self.admin_headers).status_code,
            400,
        )

        # Kindle target rejected for CBZ -> 400
        self.assertEqual(
            self.client.post(
                f"/api/admin/books/{bid}/broadcast",
                headers=self.admin_headers,
                json={"target": "kindle"},
            ).status_code,
            400,
        )

        # Zero eligible recipients -> 400
        with db.conn() as con:
            con.execute("UPDATE users SET email=''")
        self.assertEqual(
            self.client.post(
                f"/api/admin/books/{bid}/broadcast",
                headers=self.admin_headers,
                json={"target": "email"},
            ).status_code,
            400,
        )

        # >50 MB rejected -> 400
        with db.conn() as con:
            con.execute("UPDATE users SET email='a@example.com' WHERE id=?", (self.admin["id"],))
            con.execute("UPDATE books SET size=? WHERE id=?", (broadcast.MAX_SIZE + 1, bid))
        r_big = self.client.post(
            f"/api/admin/books/{bid}/broadcast",
            headers=self.admin_headers,
            json={"target": "email"},
        )
        self.assertEqual(r_big.status_code, 400)

    def test_04_recipient_filtering_dedup_and_preview(self):
        _configure_smtp()
        book = self._upload("sample.pdf", _make_pdf_bytes("Sample"), "application/pdf")
        bid = book["id"]

        u_active, _ = _create_user("alice", "user", "active", "Alice@Example.com")
        u_dup, _ = _create_user("alice2", "user", "active", "alice@example.com")
        u_blank, _ = _create_user("bob", "user", "active", "")
        u_pend, _ = _create_user("pendy", "user", "pending", "pendy@example.com")
        u_dis, _ = _create_user("disy", "user", "disabled", "disy@example.com")

        with db.conn() as con:
            # Shared address between alice's kindle device and alice's profile email (if @kindle.com)
            con.execute(
                "INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)",
                (u_active["id"], "K1", "AliceKindle@kindle.com"),
            )
            con.execute(
                "INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)",
                (u_blank["id"], "BobK", "bob@kindle.com"),
            )
            con.execute(
                "INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)",
                (u_pend["id"], "PendK", "pendy@kindle.com"),
            )
            con.execute(
                "INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)",
                (u_dis["id"], "DisK", "disy@kindle.com"),
            )
            # User whose profile email equals a kindle device email -> both must dedup & prefer kindle
            con.execute("UPDATE users SET email='alicekindle@kindle.com' WHERE id=?", (u_dup["id"],))

        # target=email: admin + alice (alice2 shares alicekindle@kindle.com), skipped: bc_user + bob
        p_email = self.client.get(
            f"/api/admin/books/{bid}/broadcast/preview?target=email", headers=self.admin_headers
        ).json()
        emails_only = [r["email"] for r in p_email["recipients"]]
        self.assertEqual(emails_only, ["admin@example.com", "alice@example.com", "alicekindle@kindle.com"])
        self.assertNotIn("pendy@example.com", emails_only)
        self.assertNotIn("disy@example.com", emails_only)
        self.assertEqual([s["username"] for s in p_email["skipped"]], ["bc_user", "bob"])

        # target=kindle: only active users' kindle devices
        p_kindle = self.client.get(
            f"/api/admin/books/{bid}/broadcast/preview?target=kindle", headers=self.admin_headers
        ).json()
        self.assertEqual([r["email"] for r in p_kindle["recipients"]], ["alicekindle@kindle.com", "bob@kindle.com"])

        # target=both: deduped case-insensitively, preferring kindle for alicekindle@kindle.com
        p_both = self.client.get(
            f"/api/admin/books/{bid}/broadcast/preview?target=both", headers=self.admin_headers
        ).json()
        by_email = {r["email"]: r["channel"] for r in p_both["recipients"]}
        self.assertEqual(
            by_email,
            {
                "alicekindle@kindle.com": "kindle",
                "bob@kindle.com": "kindle",
                "admin@example.com": "email",
                "alice@example.com": "email",
            },
        )
        self.assertEqual([s["username"] for s in p_both["skipped"]], ["bc_user"])

    def test_05_worker_single_conn_headers_cbz_and_partial_failure(self):
        _configure_smtp()
        cbz = self._upload("Issue #1.cbz", _make_cbz_bytes(), "application/vnd.comicbook+zip")
        _create_user("u1", "user", "active", "u1@example.com")
        _create_user("u2", "user", "active", "u2@example.com")

        r = self.client.post(
            f"/api/admin/books/{cbz['id']}/broadcast",
            headers=self.admin_headers,
            json={
                "target": "email",
                "subject": "Weekly\r\nBcc: evil@attacker.test",
                "message": "Enjoy!",
            },
        )
        self.assertEqual(r.status_code, 202, r.text)
        bid = r.json()["id"]

        sent_msgs = []

        class FakeSMTP:
            def __init__(self, host, port, timeout=20):
                self.host = host
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def starttls(self, context=None):
                pass

            def login(self, user, pw):
                pass

            def send_message(self, msg):
                if msg["To"] == "u1@example.com":
                    raise smtplib.SMTPRecipientsRefused({"u1@example.com": (550, b"Mailbox unavailable")})
                sent_msgs.append(msg)

        with mock.patch("smtplib.SMTP", side_effect=FakeSMTP) as smtp_cls:
            ran = broadcast.process_one_broadcast(bid)
        self.assertTrue(ran)
        self.assertEqual(smtp_cls.call_count, 1, "should reuse a single SMTP connection for the batch")
        self.assertEqual(len(sent_msgs), 2)
        for m in sent_msgs:
            self.assertNotIn("\r", m["Subject"])
            self.assertNotIn("\n", m["Subject"])
            self.assertNotIn(",", m["To"])
            att = next(m.iter_attachments())
            self.assertEqual(att.get_content_type(), "application/vnd.comicbook+zip")

        detail = self.client.get(f"/api/admin/broadcasts/{bid}", headers=self.admin_headers).json()
        self.assertEqual(detail["status"], "partial")
        self.assertEqual(detail["sent_count"], 2)
        self.assertEqual(detail["failed_count"], 1)
        u1_rec = next(x for x in detail["recipients"] if x["email"] == "u1@example.com")
        self.assertEqual(u1_rec["status"], "failed")
        self.assertIn("550", u1_rec["error"])

        # Audit log contains start & complete events and never leaks SMTP password
        audits = self.client.get("/api/admin/audit?limit=30", headers=self.admin_headers).json()
        actions = [a["action"] for a in audits]
        self.assertIn("admin.broadcast.start", actions)
        self.assertIn("admin.broadcast.complete", actions)
        self.assertFalse(any("super-secret-smtp-pw" in (a.get("detail") or "") for a in audits))

    def test_06_reconnect_and_crash_recovery_no_duplicate_sends(self):
        _configure_smtp()
        pdf = self._upload("Guide.pdf", _make_pdf_bytes("Guide"), "application/pdf")
        _create_user("r1", "user", "active", "r1@example.com")
        _create_user("r2", "user", "active", "r2@example.com")

        # 1. Simulate SMTPServerDisconnected on second recipient -> reconnects once and succeeds
        r = self.client.post(
            f"/api/admin/books/{pdf['id']}/broadcast",
            headers=self.admin_headers,
            json={"target": "email"},
        )
        self.assertEqual(r.status_code, 202)
        bid1 = r.json()["id"]

        attempts = []
        state = {"conn": 0, "dropped": False}

        class DropOnceSMTP:
            def __init__(self, *a, **kw):
                state["conn"] += 1

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self, context=None):
                pass

            def login(self, user, pw):
                pass

            def send_message(self, msg):
                if msg["To"] == "r1@example.com" and not state["dropped"]:
                    state["dropped"] = True
                    raise smtplib.SMTPServerDisconnected("connection reset")
                attempts.append(msg["To"])

        with mock.patch("smtplib.SMTP", side_effect=DropOnceSMTP):
            self.assertTrue(broadcast.process_one_broadcast(bid1))
        self.assertEqual(state["conn"], 2)
        self.assertEqual(attempts, ["admin@example.com", "r1@example.com", "r2@example.com"])
        d1 = self.client.get(f"/api/admin/broadcasts/{bid1}", headers=self.admin_headers).json()
        self.assertEqual(d1["status"], "done")
        self.assertEqual(d1["sent_count"], 3)

        # 2. Simulate crash mid-flight: status='sending', one recipient already 'sent', two 'pending'
        r2 = self.client.post(
            f"/api/admin/books/{pdf['id']}/broadcast",
            headers=self.admin_headers,
            json={"target": "email"},
        )
        bid2 = r2.json()["id"]
        with db.conn() as con:
            first_rec = con.execute(
                "SELECT id FROM email_broadcast_recipients WHERE broadcast_id=? ORDER BY id LIMIT 1",
                (bid2,),
            ).fetchone()["id"]
            con.execute(
                "UPDATE email_broadcast_recipients SET status='sent', sent_at=datetime('now') WHERE id=?",
                (first_rec,),
            )
            con.execute("UPDATE email_broadcasts SET status='sending', sent_count=1 WHERE id=?", (bid2,))

        broadcast.recover_interrupted_broadcasts()
        resent = []

        class RecoverySMTP:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def starttls(self, context=None):
                pass

            def login(self, user, pw):
                pass

            def send_message(self, msg):
                resent.append(msg["To"])

        with mock.patch("smtplib.SMTP", side_effect=RecoverySMTP):
            self.assertTrue(broadcast.process_one_broadcast(bid2))
        self.assertEqual(resent, ["r1@example.com", "r2@example.com"])
        d2 = self.client.get(f"/api/admin/broadcasts/{bid2}", headers=self.admin_headers).json()
        self.assertEqual(d2["status"], "done")
        self.assertEqual(d2["sent_count"], 3)

    def test_07_existing_kindle_send_guard_unchanged(self):
        _configure_smtp()
        cbz = self._upload("C.cbz", _make_cbz_bytes(), "application/vnd.comicbook+zip")
        path = storage.book_path(cbz["sha256"], cbz["ext"], mkdir=False)
        with self.assertRaises(kindle.KindleError):
            kindle.send(path, "C", "", "user@example.com")
        with self.assertRaises(kindle.KindleError):
            kindle.send(path, "C", "", "user@kindle.com")

    def test_08_recipient_scoping_kindle_opt_out_trash_guard_and_retry(self):
        _configure_smtp()
        u1_row, u1_tok = _create_user("alice_b", "user", "active", "a@example.com")
        u2_row, _ = _create_user("bob_b", "user", "active", "b@example.com")
        u1, u2 = u1_row["id"], u2_row["id"]
        u1_hdrs = {"Authorization": f"Bearer {u1_tok}"}
        with db.conn() as con:
            con.execute("INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)", (u1, "K1", "a@kindle.com"))
            con.execute("INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)", (u2, "K2", "b@kindle.com"))

        pdf = self._upload("Scoped.pdf", _make_pdf_bytes("Scoped"), "application/pdf")

        # User u1 opts out of Kindle broadcasts via self-service preference
        r_pref = self.client.put("/api/me/broadcast-preferences", headers=u1_hdrs, json={"kindle_opt_out": True})
        self.assertEqual(r_pref.status_code, 200)
        self.assertTrue(self.client.get("/api/me", headers=u1_hdrs).json()["broadcast_kindle_opt_out"])

        # Preview for kindle skips u1 due to opt-out
        prev_k = self.client.get(
            f"/api/admin/books/{pdf['id']}/broadcast/preview?target=kindle",
            headers=self.admin_headers,
        )
        self.assertEqual(prev_k.status_code, 200)
        pk = prev_k.json()
        self.assertEqual([r["email"] for r in pk["recipients"]], ["b@kindle.com"])
        self.assertTrue(any(s["username"] == "alice_b" and s.get("reason") == "kindle_opt_out" for s in pk["skipped"]))

        # When target=both and a user has no email + opted out of kindle, reason is kindle_opt_out
        u3_row, u3_tok = _create_user("carol_noemail", "user", "active", "")
        with db.conn() as con:
            con.execute("INSERT INTO kindle_devices(user_id, label, email) VALUES(?,?,?)", (u3_row["id"], "K3", "c@kindle.com"))
        self.client.put(
            "/api/me/broadcast-preferences",
            headers={"Authorization": f"Bearer {u3_tok}"},
            json={"kindle_opt_out": True},
        )
        prev_both = self.client.get(
            f"/api/admin/books/{pdf['id']}/broadcast/preview?target=both&user_ids={u3_row['id']}",
            headers=self.admin_headers,
        ).json()
        self.assertEqual(prev_both["recipients"], [])
        self.assertEqual(prev_both["skipped"][0]["reason"], "kindle_opt_out")

        # Preview scoped to user_ids=[u1] with target=email selects only u1
        prev_scoped = self.client.get(
            f"/api/admin/books/{pdf['id']}/broadcast/preview?target=email&user_ids={u1}",
            headers=self.admin_headers,
        )
        self.assertEqual(prev_scoped.status_code, 200)
        self.assertEqual([r["email"] for r in prev_scoped.json()["recipients"]], ["a@example.com"])

        # Start broadcast scoped to both u1 & u2 (email); fail u2, succeed u1, then retry failed
        r_start = self.client.post(
            f"/api/admin/books/{pdf['id']}/broadcast",
            headers=self.admin_headers,
            json={"target": "email", "user_ids": [u1, u2]},
        )
        self.assertEqual(r_start.status_code, 202)
        bid = r_start.json()["id"]
        self.assertEqual(r_start.json()["total_count"], 2)

        class PartialSMTP:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def starttls(self, context=None):
                pass
            def login(self, user, pw):
                pass
            def send_message(self, msg):
                if msg["To"] == "b@example.com":
                    raise smtplib.SMTPRecipientsRefused({"b@example.com": (550, b"temp fail")})

        with mock.patch("smtplib.SMTP", side_effect=PartialSMTP):
            self.assertTrue(broadcast.process_one_broadcast(bid))
        d_partial = self.client.get(f"/api/admin/broadcasts/{bid}", headers=self.admin_headers).json()
        self.assertEqual(d_partial["status"], "partial")
        self.assertEqual(d_partial["failed_count"], 1)

        # Retry failed recipients
        r_retry = self.client.post(f"/api/admin/broadcasts/{bid}/retry", headers=self.admin_headers)
        self.assertEqual(r_retry.status_code, 202)
        self.assertEqual(r_retry.json()["status"], "queued")

        resent = []
        class RetryOKSMTP:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def starttls(self, context=None):
                pass
            def login(self, user, pw):
                pass
            def send_message(self, msg):
                resent.append(msg["To"])

        with mock.patch("smtplib.SMTP", side_effect=RetryOKSMTP):
            self.assertTrue(broadcast.process_one_broadcast(bid))
        self.assertEqual(resent, ["b@example.com"])
        d_done = self.client.get(f"/api/admin/broadcasts/{bid}", headers=self.admin_headers).json()
        self.assertEqual(d_done["status"], "done")
        self.assertEqual(d_done["sent_count"], 2)
        self.assertEqual(d_done["failed_count"], 0)

        # Trash guard: moving the sole owner's copy to Trash blocks preview & start
        r_del = self.client.delete(f"/api/books/{pdf['id']}?trash=1", headers=self.admin_headers)
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/admin/books/{pdf['id']}/broadcast/preview?target=email", headers=self.admin_headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/admin/books/{pdf['id']}/broadcast", headers=self.admin_headers, json={"target": "email"}).status_code,
            404,
        )


if __name__ == "__main__":
    unittest.main()
