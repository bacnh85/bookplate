#!/usr/bin/env python3
"""Offline security regression tests for Phase 1 hardening controls."""
import asyncio
import base64
import hashlib
import io
import os
import pathlib
import re
import smtplib
import ssl
import stat
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

import httpx
from ebooklib import epub
from pypdf import PdfWriter
from starlette.requests import Request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-sec-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from app import auth, kindle, main, metadata, oidc, settings  # noqa: E402
from app.sources import SourceConfigError  # noqa: E402
from app.sources.zlibrary import AccountContext, ZLibrarySource  # noqa: E402

JPEG_1PX = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////"
    "////////////////////////////////////////////////////wAALCAABAAEB"
    "AREA/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIE"
    "BAQDBQcDBQAAARECAwQFEQYhEjFBE1FhBxQicYGRMqGx8AjB0eEjQlLxFTOColJi"
    "/9oADAMBAAIQAxAAAAH/xAAfEAACAgIDAQAAAAAAAAAAAAABAgADBBEFEiEx/9oA"
    "CAEBAAEFAq7FrOKjTWVsM1WvJ0xRSyZc49j9OFakX//EABQRAQAAAAAAAAAAAAAA"
    "AAAAAP/aAAgBAwEBPxEf/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEBPxEf"
    "/8QAHhABAAICAwADAAAAAAAAAAAAAQARITFBUWFx/9oACAEBAAY/AnCoAAAA"
    "AA=="
)


def _make_pdf_bytes(title: str) -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Title": title, "/Author": "Test Author"})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _reset_state():
    auth.reset_rate_limits()
    oidc.clear_cache()
    oidc._states.clear()
    with db.conn() as con:
        for tbl in ("collection_books", "collections", "shares", "user_books",
                    "books", "annotations", "reading_progress", "reading_sessions",
                    "user_book_meta", "api_tokens", "oidc_identities", "users", "settings"):
            con.execute(f"DELETE FROM {tbl}")


def _mk_user(username: str, password: str = "hunter22", role: str = "user", status: str = "active") -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, auth.hash_password(password), role, status),
        )
        return cur.lastrowid


class SecurityHttpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_state()
        self.alice_id = _mk_user("alice", "hunter22", role="user")
        self.bob_id = _mk_user("bob", "hunter22", role="user")
        self.admin_id = _mk_user("admin", "hunter22", role="admin")

    def tearDown(self):
        _reset_state()

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://testserver",
        )

    async def test_db_permissions_0600(self):
        mode = stat.S_IMODE(os.stat(db.DB_PATH).st_mode)
        self.assertEqual(mode, 0o600)

    async def test_upload_size_limit_and_magic_bytes(self):
        tok = auth.make_token(self.alice_id)
        hdrs = {"Authorization": f"Bearer {tok}"}
        async with self._client() as cx:
            with mock.patch.object(main, "MAX_UPLOAD_BYTES", 64):
                r = await cx.post("/api/books", headers=hdrs,
                                  files={"file": ("big.pdf", b"%PDF-" + b"x" * 100)})
                self.assertEqual(r.status_code, 413)

            for fname, data in [
                ("evil.pdf", b"<script>alert(1)</script>"),
                ("evil.epub", b"<html>not a zip</html>"),
                ("evil.cbz", b"<html>not a zip</html>"),
                ("evil.mobi", b"<html>not a mobi</html>" * 5),
                ("evil.fb2", b"not xml at all"),
            ]:
                r = await cx.post("/api/books", headers=hdrs, files={"file": (fname, data)})
                self.assertEqual(r.status_code, 400, f"{fname} should be rejected")

    async def test_logical_duplicate_scoped_to_visible_books(self):
        tok_a = auth.make_token(self.alice_id)
        tok_b = auth.make_token(self.bob_id)
        pdf1 = _make_pdf_bytes("Private Secret Title")
        pdf2 = _make_pdf_bytes("Private Secret Title") + b"\n% second copy"
        pdf3 = _make_pdf_bytes("Private Secret Title") + b"\n% third copy"

        async with self._client() as cx:
            with mock.patch.object(metadata, "enrich", mock.AsyncMock(return_value=None)):
                r1 = await cx.post("/api/books", headers={"Authorization": f"Bearer {tok_a}"},
                                   files={"file": ("a.pdf", pdf1)})
                self.assertEqual(r1.status_code, 200)

                r2 = await cx.post("/api/books", headers={"Authorization": f"Bearer {tok_b}"},
                                   files={"file": ("b.pdf", pdf2)})
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.json()["similar"], [])

                r3 = await cx.post("/api/books", headers={"Authorization": f"Bearer {tok_a}"},
                                   files={"file": ("a2.pdf", pdf3)})
                self.assertEqual(r3.status_code, 200)
                self.assertTrue(any(s["id"] == r1.json()["book"]["id"] for s in r3.json()["similar"]))

    async def test_cover_and_file_security_headers_and_ext_allowlist(self):
        tok = auth.make_token(self.alice_id)
        hdrs = {"Authorization": f"Bearer {tok}"}
        async with self._client() as cx:
            with mock.patch.object(metadata, "enrich", mock.AsyncMock(return_value=None)):
                r = await cx.post("/api/books", headers=hdrs,
                                  files={"file": ("c.pdf", _make_pdf_bytes("Headers Book"))})
            bid = r.json()["book"]["id"]
            rc = await cx.get(f"/api/books/{bid}/cover", headers=hdrs)
            self.assertEqual(rc.status_code, 200)
            self.assertEqual(rc.headers.get("x-content-type-options"), "nosniff")
            self.assertIn("sandbox", rc.headers.get("content-security-policy", ""))

            rf = await cx.get(f"/api/books/{bid}/file", headers=hdrs)
            self.assertEqual(rf.status_code, 200)
            self.assertEqual(rf.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(rf.headers.get("content-security-policy"), "sandbox; default-src 'none'")

            with db.conn() as con:
                con.execute("UPDATE books SET cover_ext='html' WHERE id=?", (bid,))
            r_bad = await cx.get(f"/api/books/{bid}/cover", headers=hdrs)
            self.assertEqual(r_bad.status_code, 404)

    async def test_token_version_revocation_and_session_endpoint(self):
        async with self._client() as cx:
            r_login = await cx.post("/api/auth/login", json={"username": "alice", "password": "hunter22"})
            self.assertEqual(r_login.status_code, 200)
            tok1 = r_login.json()["token"]

            r_sess = await cx.post("/api/auth/session", headers={"X-Requested-With": "fetch"})
            self.assertEqual(r_sess.status_code, 200)
            self.assertEqual(r_sess.json(), {"authenticated": True})
            self.assertNotIn("token", r_sess.json())

            r_out_all = await cx.post("/api/auth/logout-all", headers={"X-Requested-With": "fetch"})
            self.assertEqual(r_out_all.status_code, 200)

            r_me = await cx.get("/api/me", headers={"Authorization": f"Bearer {tok1}"})
            self.assertEqual(r_me.status_code, 401)

            r_sess2 = await cx.post("/api/auth/session", headers={"X-Requested-With": "fetch"})
            self.assertEqual(r_sess2.json(), {"authenticated": False})

            # Admin password reset revokes existing tokens
            tok2 = auth.make_token(self.alice_id)
            adm_tok = auth.make_token(self.admin_id)
            r_rst = await cx.post(f"/api/admin/users/{self.alice_id}/reset-password",
                                  headers={"Authorization": f"Bearer {adm_tok}"},
                                  json={"password": "newpass123"})
            self.assertEqual(r_rst.status_code, 200)
            self.assertEqual((await cx.get("/api/me", headers={"Authorization": f"Bearer {tok2}"})).status_code, 401)

            # Disabling user bumps token_version
            tok3 = auth.make_token(self.alice_id)
            r_dis = await cx.post(f"/api/admin/users/{self.alice_id}/disable",
                                  headers={"Authorization": f"Bearer {adm_tok}"})
            self.assertEqual(r_dis.status_code, 200)
            self.assertIn(
                (await cx.get("/api/me", headers={"Authorization": f"Bearer {tok3}"})).status_code,
                (401, 403),
            )

    async def test_csrf_middleware_blocks_cross_site_cookie_mutations(self):
        async with self._client() as cx:
            r_login = await cx.post("/api/auth/login", json={"username": "alice", "password": "hunter22"})
            self.assertEqual(r_login.status_code, 200)
            tok = r_login.json()["token"]

            # Cookie auth without X-Requested-With / Origin / Sec-Fetch-Site -> 403
            r_blocked = await cx.post("/api/collections", json={"name": "Evil"})
            self.assertEqual(r_blocked.status_code, 403)

            # Cookie auth with hostile Origin & Sec-Fetch-Site -> 403
            r_cross = await cx.post(
                "/api/collections",
                json={"name": "Evil2"},
                headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(r_cross.status_code, 403)

            # Cookie auth with X-Requested-With: fetch -> 200
            r_ok = await cx.post("/api/collections", json={"name": "Safe"},
                                 headers={"X-Requested-With": "fetch"})
            self.assertEqual(r_ok.status_code, 200)

            # Bearer token auth works without X-Requested-With
            r_bearer = await cx.post("/api/collections", json={"name": "Cli"},
                                     headers={"Authorization": f"Bearer {tok}"})
            self.assertEqual(r_bearer.status_code, 200)

        # Unauthenticated /api/me: direct HTTP/OPDS keeps WWW-Authenticate: Basic,
        # while SPA fetch (X-Requested-With) omits it so browsers never stall on a Basic prompt.
        async with self._client() as cx:
            r_direct = await cx.get("/api/me")
            self.assertEqual(r_direct.status_code, 401)
            self.assertEqual(r_direct.headers.get("www-authenticate"), "Basic")
            r_fetch = await cx.get("/api/me", headers={"X-Requested-With": "fetch"})
            self.assertEqual(r_fetch.status_code, 401)
            self.assertIsNone(r_fetch.headers.get("www-authenticate"))

    async def test_auth_rate_limiting(self):
        async with self._client() as cx:
            for _ in range(10):
                r = await cx.post("/api/auth/login", json={"username": "alice", "password": "wrong"})
                self.assertEqual(r.status_code, 401)
            r_429 = await cx.post("/api/auth/login", json={"username": "alice", "password": "wrong"})
            self.assertEqual(r_429.status_code, 429)

            # Different user from same IP still works until IP limit (30)
            r_bob = await cx.post("/api/auth/login", json={"username": "bob", "password": "hunter22"})
            self.assertEqual(r_bob.status_code, 200)

            # Register rate limit (5 / 15 min per IP)
            for i in range(5):
                r = await cx.post("/api/auth/register", json={"username": f"u{i}", "password": "hunter22"})
                self.assertEqual(r.status_code, 200)
            r_reg_429 = await cx.post("/api/auth/register", json={"username": "u6", "password": "hunter22"})
            self.assertEqual(r_reg_429.status_code, 429)

        # 1b. Kindle device add rejects comma-injected address
        tok = auth.make_token(self.alice_id)
        async with self._client() as cx:
            r_k = await cx.post("/api/kindle/devices",
                                headers={"Authorization": f"Bearer {tok}"},
                                json={"label": "Bad", "email": "evil@example.com,good@kindle.com"})
            self.assertEqual(r_k.status_code, 400)

        # Basic auth rate limit (10 fails / 5 min)
        bad_basic = base64.b64encode(b"alice:wrong").decode()
        req = Request(scope={
            "type": "http",
            "client": ("198.51.100.5", 1234),
            "headers": [(b"authorization", b"Basic " + bad_basic.encode())],
        })
        for _ in range(10):
            self.assertIsNone(auth._user_from_basic(req))
        with self.assertRaises(Exception) as cm:
            auth._user_from_basic(req)
        self.assertEqual(getattr(cm.exception, "status_code", None), 429)

    async def test_security_headers_and_csp(self):
        async with self._client() as cx:
            r_idx = await cx.get("/")
            self.assertEqual(r_idx.status_code, 200)
            self.assertEqual(r_idx.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(r_idx.headers.get("referrer-policy"), "no-referrer")
            self.assertEqual(r_idx.headers.get("x-frame-options"), "SAMEORIGIN")
            csp = r_idx.headers.get("content-security-policy", "")
            self.assertNotIn("'unsafe-inline'", csp.split("script-src")[1].split(";")[0])

            # Check every inline <script> hash in index.html is present in CSP
            html = (main.WEB_DIR / "index.html").read_text(encoding="utf-8")
            for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I):
                h = base64.b64encode(hashlib.sha256(m.group(1).encode("utf-8")).digest()).decode("ascii")
                self.assertIn(f"'sha256-{h}'", csp)

            r_rdr = await cx.get("/reader.html")
            self.assertEqual(r_rdr.status_code, 200)
            rcsp = r_rdr.headers.get("content-security-policy", "")
            self.assertIn("script-src 'self'", rcsp)
            self.assertNotIn("'unsafe-inline'", rcsp.split("script-src")[1].split(";")[0])

    async def test_zlib_enqueue_rejects_option_like_ids(self):
        tok = auth.make_token(self.alice_id)
        async with self._client() as cx:
            for bad in ("--help", "-x", "123 456", ""):
                r = await cx.post("/api/zlib/queue", headers={"Authorization": f"Bearer {tok}"},
                                  json={"id": bad, "name": "x"})
                self.assertEqual(r.status_code, 400)


class SecurityUnitTests(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def tearDown(self):
        _reset_state()

    def test_cbz_zip_bomb_and_svg_cover_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "bomb.cbz"
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("ComicInfo.xml", "<ComicInfo><Title>" + ("A" * 200) + "</Title></ComicInfo>")
                z.writestr("01.svg", "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")
            meta = metadata.blank()
            with mock.patch.object(metadata, "MAX_XML_ENTRY_BYTES", 50):
                metadata.from_cbz(p, meta)
            self.assertEqual(meta["title"], "")
            self.assertIsNone(meta["cover"])

            p2 = pathlib.Path(td) / "bigimg.cbz"
            with zipfile.ZipFile(p2, "w") as z:
                z.writestr("01.jpg", JPEG_1PX + b"\x00" * 500)
            meta2 = metadata.blank()
            with mock.patch.object(metadata, "MAX_ZIP_ENTRY_BYTES", 100):
                metadata.from_cbz(p2, meta2)
            self.assertIsNone(meta2["cover"])

    def test_epub_svg_cover_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "svgcover.epub"
            b = epub.EpubBook()
            b.set_identifier("svg1")
            b.set_title("SVG Cover")
            b.add_author("Tester")
            b.set_cover("cover.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>")
            c = epub.EpubHtml(title="Ch", file_name="c.xhtml", content="<p>hi</p>")
            b.add_item(c)
            b.add_item(epub.EpubNcx())
            b.add_item(epub.EpubNav())
            b.spine = ["nav", c]
            epub.write_epub(str(p), b)

            meta = metadata.blank()
            metadata.from_epub(p, meta)
            self.assertIsNone(meta["cover"])
            self.assertIsNone(meta["cover_ext"])

    def test_enrich_cover_uses_fetch_bytes_and_magic_ext(self):
        meta = metadata.blank()
        meta["title"] = "Dune"
        meta["authors"] = "Frank Herbert"
        google_url = "https://books.google.com/books/content?id=abc&printsec=frontcover&img=1&zoom=1"
        with mock.patch.object(metadata, "_google", mock.AsyncMock(return_value={"cover_url": google_url})), \
                mock.patch.object(metadata, "_openlibrary", mock.AsyncMock(return_value=None)), \
                mock.patch.object(metadata, "_fetch_bytes", mock.AsyncMock(return_value=JPEG_1PX)) as fb:
            asyncio.run(metadata.enrich(meta))
        fb.assert_awaited_once_with(google_url)
        self.assertEqual(meta["cover_ext"], "jpg")
        self.assertEqual(meta["cover"], JPEG_1PX)

    def test_kindle_tls_context_and_recipient_validation(self):
        settings.set("kindle.smtp_host", "smtp.example.com")
        settings.set("kindle.from", "books@example.com")
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "b.epub"
            p.write_bytes(b"PK\x03\x04dummy")

            with self.assertRaises(kindle.KindleError):
                kindle.send(p, "T", "A", "evil@example.com,good@kindle.com")

            captured = {}

            class FakeSMTP:
                def __init__(self, host, port, timeout=20, context=None):
                    captured["ssl_ctx"] = context

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def starttls(self, context=None):
                    captured["starttls_ctx"] = context

                def send_message(self, msg):
                    captured["sent"] = True

            settings.set("kindle.smtp_security", "starttls")
            with mock.patch.object(smtplib, "SMTP", FakeSMTP):
                kindle.send(p, "T", "A", "user@kindle.com")
            self.assertIsInstance(captured["starttls_ctx"], ssl.SSLContext)
            self.assertEqual(captured["starttls_ctx"].verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(captured["starttls_ctx"].check_hostname)

            captured.clear()
            settings.set("kindle.smtp_security", "ssl")
            with mock.patch.object(smtplib, "SMTP_SSL", FakeSMTP):
                kindle.send(p, "T", "A", "user@kindle.com")
            self.assertIsInstance(captured["ssl_ctx"], ssl.SSLContext)
            self.assertEqual(captured["ssl_ctx"].verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(captured["ssl_ctx"].check_hostname)

    def test_oidc_hardening_checks(self):
        # 1. Untrusted non-loopback client (both public and RFC5737/LAN) cannot spoof X-Forwarded-*
        for client_host in ("93.184.216.34", "198.51.100.5", "192.168.1.50"):
            req = Request(scope={
                "type": "http",
                "scheme": "http",
                "server": ("books.local", 8480),
                "client": (client_host, 5555),
                "path": "/",
                "headers": [
                    (b"host", b"books.local:8480"),
                    (b"x-forwarded-host", b"evil.attacker"),
                    (b"x-forwarded-proto", b"https"),
                    (b"x-forwarded-for", b"1.2.3.4"),
                ],
            })
            self.assertEqual(oidc.build_redirect_uri(req), "http://books.local:8480/api/auth/oidc/callback")
            self.assertFalse(oidc.is_https(req))
            self.assertEqual(auth.client_ip(req), client_host)

        # Loopback proxy parses X-Forwarded-For from right to left and rejects junk
        proxy_req = Request(scope={
            "type": "http",
            "client": ("127.0.0.1", 5555),
            "headers": [(b"x-forwarded-for", b"1.2.3.4, 93.184.216.34")],
        })
        self.assertEqual(auth.client_ip(proxy_req), "93.184.216.34")
        junk_proxy_req = Request(scope={
            "type": "http",
            "client": ("127.0.0.1", 5555),
            "headers": [(b"x-forwarded-for", b"not-an-ip")],
        })
        self.assertEqual(auth.client_ip(junk_proxy_req), "127.0.0.1")

        # 2. Discovery issuer mismatch rejected
        bad_doc = {
            "issuer": "https://other.evil",
            "authorization_endpoint": "https://id.example.test/auth",
            "token_endpoint": "https://id.example.test/token",
            "jwks_uri": "https://id.example.test/jwks",
        }
        fake_r = mock.Mock(status_code=200)
        fake_r.json.return_value = bad_doc

        class FakeCx:
            def __init__(self, *a, **kw):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def get(self, url, **kw):
                return fake_r

        with mock.patch.object(oidc.httpx, "AsyncClient", FakeCx):
            with self.assertRaises(oidc.OidcError):
                asyncio.run(oidc.fetch_discovery("https://id.example.test", force=True))

        # 3. auto_link=username ignores unverified email when preferred_username missing
        _mk_user("victim@example.com")
        settings.set("oidc.auto_link", "username")
        with db.conn() as con:
            with self.assertRaises(oidc.OidcError):
                oidc.resolve_user(con, "https://id.example.test", {
                    "sub": "attacker-sub",
                    "email": "victim@example.com",
                    "email_verified": False,
                })

    def test_zlib_cli_option_terminator_and_id_check(self):
        calls = []

        class FakeTransport:
            def is_available(self) -> bool:
                return True

            async def run(self, account: AccountContext, *args: str, timeout: float = 90):
                calls.append(args)
                if args[0] == "login":
                    return 0, "", ""
                return 0, '{"books": []}', ""

            async def download(self, account: AccountContext, book_id: str, out_dir, on_progress=None, expected_size=None, timeout: float = 600):
                return 0, "", ""

            async def http_get(self, url: str, *, params=None, cookies=None, headers=None, timeout: float = 20.0):
                return 404, '{"success": 0}'

        sess_root = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-sec-zsess-"))
        src = ZLibrarySource(transport=FakeTransport(), session_root=sess_root)
        acc = src.create_account("Sec", "sec@example.com", "pw", "https://m.test")
        try:
            asyncio.run(src.search_page("--evil"))
            search_calls = [c for c in calls if c[0] == "search"]
            self.assertEqual(search_calls[0][-2:], ("--", "--evil"))

            with self.assertRaises(SourceConfigError):
                asyncio.run(src.download("-flag"))
        finally:
            import shutil

            src.delete_account(acc["id"])
            shutil.rmtree(sess_root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
