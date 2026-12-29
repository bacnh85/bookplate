#!/usr/bin/env python3
"""Tests for Native Kobo Sync + On-the-Fly KEPUB Conversion."""
import io
import os
import pathlib
import sys
import tempfile
import unittest
import uuid
import zipfile
from datetime import datetime, timezone
from unittest import mock
from xml.etree import ElementTree as ET

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-kobo-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "kobo_rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402
from pypdf import PdfWriter  # noqa: E402

from app import auth, epub_tools, main, metadata  # noqa: E402
from app.routers import journal as journal_router  # noqa: E402


def _make_epub_bytes(title: str = "Kobo Test Book", body_md: str = "# Chapter 1\n\nHello **world**! Second sentence. *Nice*.\n") -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".md", delete=False) as tf:
        tf.write(body_md.encode("utf-8"))
        p = pathlib.Path(tf.name)
    try:
        return epub_tools.convert_to_epub_bytes(p, "md", {"title": title, "authors": "Ada Lovelace"})
    finally:
        p.unlink(missing_ok=True)


def _make_pdf_bytes(title: str = "Kobo PDF Book") -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Title": title, "/Author": "Grace Hopper"})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _create_user(username: str, role: str = "user") -> tuple[dict, str]:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, auth.hash_password("secret6"), role, "active"),
        )
        u = dict(con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())
    tok = auth.make_token(u["id"], u["token_version"])
    return u, tok


class KoboSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        cls.user, cls.user_tok = _create_user("kobo_user", "user")
        cls.other_user, cls.other_tok = _create_user("kobo_other", "user")
        cls.headers = {"Authorization": f"Bearer {cls.user_tok}"}
        cls.other_headers = {"Authorization": f"Bearer {cls.other_tok}"}

    def _upload_book(self, filename: str, data: bytes, mime: str) -> dict:
        r = self.client.post(
            "/api/books",
            headers=self.headers,
            files={"file": (filename, data, mime)},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["book"]

    def test_01_token_lifecycle_and_auth(self):
        auth.reset_rate_limits()
        r0 = self.client.get("/api/kobo/config", headers=self.headers)
        self.assertEqual(r0.status_code, 200)
        self.assertFalse(r0.json()["configured"])

        r_gen = self.client.post("/api/kobo/token", headers=self.headers)
        self.assertEqual(r_gen.status_code, 200, r_gen.text)
        gen = r_gen.json()
        tok1 = gen["token"]
        self.assertTrue(tok1.startswith("kobo_"))
        self.assertIn(f"/kobo/{tok1}", gen["api_endpoint"])
        self.assertIn("api_endpoint=", gen["conf_snippet"])

        # Valid token works
        r_init = self.client.get(f"/kobo/{tok1}/v1/initialization")
        self.assertEqual(r_init.status_code, 200)
        resources = r_init.json()["Resources"]
        self.assertIn("library_sync", resources)
        self.assertIn(f"/kobo/{tok1}/v1/library/sync", resources["library_sync"])
        self.assertIn("image_url_template", resources)
        self.assertIn("image_url_quality_template", resources)

        # Invalid token -> 401
        self.assertEqual(self.client.get("/kobo/kobo_invalidtoken123456/v1/initialization").status_code, 401)

        # Disable sync -> 401
        r_dis = self.client.put(
            "/api/kobo/config",
            headers=self.headers,
            json={"shelf_type": "all", "kepub_enabled": True, "enabled": False},
        )
        self.assertEqual(r_dis.status_code, 200)
        self.assertFalse(r_dis.json()["enabled"])
        self.assertEqual(self.client.get(f"/kobo/{tok1}/v1/initialization").status_code, 401)

        # Re-enable -> 200
        r_en = self.client.put(
            "/api/kobo/config",
            headers=self.headers,
            json={"shelf_type": "all", "kepub_enabled": True, "enabled": True},
        )
        self.assertEqual(r_en.status_code, 200)
        self.assertEqual(self.client.get(f"/kobo/{tok1}/v1/initialization").status_code, 200)

        # Rotate token -> old rejected immediately, new works
        r_rot = self.client.post("/api/kobo/token", headers=self.headers)
        self.assertEqual(r_rot.status_code, 200)
        tok2 = r_rot.json()["token"]
        self.assertNotEqual(tok1, tok2)
        self.assertEqual(self.client.get(f"/kobo/{tok1}/v1/initialization").status_code, 401)
        self.assertEqual(self.client.get(f"/kobo/{tok2}/v1/initialization").status_code, 200)

        # Revoke token -> rejected immediately, config reset
        r_rev = self.client.delete("/api/kobo/token", headers=self.headers)
        self.assertEqual(r_rev.status_code, 200)
        self.assertEqual(self.client.get(f"/kobo/{tok2}/v1/initialization").status_code, 401)
        self.assertFalse(self.client.get("/api/kobo/config", headers=self.headers).json()["configured"])

    def test_02_sync_kepub_covers_and_bidirectional_state(self):
        auth.reset_rate_limits()
        ep1 = self._upload_book("first.epub", _make_epub_bytes("First Kobo Book"), "application/epub+zip")
        ep2 = self._upload_book("second.epub", _make_epub_bytes("Second Kobo Book", "# Part 1\n\nSecond book text.\n"), "application/epub+zip")
        pdf1 = self._upload_book("manual.pdf", _make_pdf_bytes("Field Manual"), "application/pdf")

        # Insert an incompatible format (mobi) directly to ensure it is filtered out of Kobo sync
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, added_by) VALUES(?,?,?,?,?,?)",
                ("deadbeef" * 8, "mobi", 1234, "Ignored Mobi", "Test", self.user["id"]),
            )
            mobi_id = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.user["id"], mobi_id))
            # Force ep1 to have a generated SVG cover on disk to test SVG -> JPEG rasterization
            svg_bytes = metadata.generated_cover(ep1["title"], ep1["authors"], ep1["sha256"])
            from app import storage
            cpath = storage.cover_path(ep1["sha256"], "svg")
            cpath.write_bytes(svg_bytes)
            con.execute("UPDATE books SET cover_ext='svg' WHERE id=?", (ep1["id"],))

        tok = self.client.post("/api/kobo/token", headers=self.headers).json()["token"]

        # Compatibility stubs
        self.assertEqual(self.client.get(f"/kobo/{tok}/v1/user/profile").status_code, 200)
        self.assertEqual(self.client.get(f"/kobo/{tok}/v1/analytics/gettests").status_code, 200)
        self.assertEqual(self.client.get(f"/kobo/{tok}/v1/deals").status_code, 200)
        self.assertEqual(self.client.get(f"/kobo/{tok}/v1/user/loyalty/benefits").status_code, 200)
        self.assertEqual(self.client.get(f"/kobo/{tok}/v1/products/1/prices").status_code, 200)

        # 1. First sync emits NewEntitlement for ep1, ep2, pdf1 (not mobi)
        r_s1 = self.client.get(f"/kobo/{tok}/v1/library/sync")
        self.assertEqual(r_s1.status_code, 200)
        self.assertEqual(r_s1.headers.get("x-kobo-sync"), "done")
        st1 = r_s1.headers.get("x-kobo-synctoken")
        self.assertTrue(st1)
        items1 = r_s1.json()
        self.assertEqual(len(items1), 3)
        self.assertTrue(all("NewEntitlement" in it for it in items1))
        titles1 = {it["NewEntitlement"]["BookMetadata"]["Title"] for it in items1}
        self.assertEqual(titles1, {"First Kobo Book", "Second Kobo Book", "Field Manual"})

        ep1_ent = next(it["NewEntitlement"] for it in items1 if it["NewEntitlement"]["BookMetadata"]["Title"] == "First Kobo Book")
        ep1_uuid = ep1_ent["BookEntitlement"]["Id"]
        self.assertEqual(ep1_ent["BookMetadata"]["DownloadUrls"][0]["Format"], "KEPUB")
        self.assertIn(f"/download/{ep1['id']}/kepub", ep1_ent["BookMetadata"]["DownloadUrls"][0]["Url"])

        # 2. Second sync with token skips unchanged books
        r_s2 = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": st1})
        self.assertEqual(r_s2.status_code, 200)
        self.assertEqual(r_s2.json(), [])
        st2 = r_s2.headers.get("x-kobo-synctoken")

        # 3. Progress update on ep1 triggers ChangedReadingState
        r_prog = self.client.put(
            f"/api/books/{ep1['id']}/progress",
            headers=self.headers,
            json={"cfi": "epubcfi(/6/4)", "pct": 33},
        )
        self.assertEqual(r_prog.status_code, 200)
        r_s3 = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": st2})
        self.assertEqual(r_s3.status_code, 200)
        items3 = r_s3.json()
        self.assertEqual(len(items3), 1)
        self.assertIn("ChangedReadingState", items3[0])
        rs3 = items3[0]["ChangedReadingState"]["ReadingState"]
        self.assertEqual(rs3["EntitlementId"], ep1_uuid)
        self.assertEqual(rs3["CurrentBookmark"]["ProgressPercent"], 33)
        st3 = r_s3.headers.get("x-kobo-synctoken")

        # 4. Trash ep2 -> sync emits DeletedEntitlement
        self.assertEqual(self.client.delete(f"/api/books/{ep2['id']}?trash=1", headers=self.headers).status_code, 200)
        r_s4 = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": st3})
        self.assertEqual(r_s4.status_code, 200)
        items4 = r_s4.json()
        self.assertEqual(len(items4), 1)
        self.assertIn("DeletedEntitlement", items4[0])
        self.assertTrue(items4[0]["DeletedEntitlement"]["BookEntitlement"]["IsRemoved"])

        # 5. KEPUB download validation
        r_kepub = self.client.get(f"/kobo/{tok}/download/{ep1['id']}/kepub")
        self.assertEqual(r_kepub.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_kepub.content), "r") as zf:
            infos = zf.infolist()
            self.assertEqual(infos[0].filename, "mimetype")
            self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
            self.assertEqual(zf.read("mimetype"), b"application/epub+zip")
            chap = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
            ET.fromstring(chap)
            self.assertIn('class="koboSpan"', chap)
            self.assertIn("kobo-bookplate-style", chap)
            self.assertIn("<strong>", chap)
            self.assertIn("<em>", chap)
            nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
            self.assertNotIn("koboSpan", nav)

        # PDF download
        r_pdf = self.client.get(f"/kobo/{tok}/download/{pdf1['id']}/pdf")
        self.assertEqual(r_pdf.status_code, 200)
        self.assertTrue(r_pdf.content.startswith(b"%PDF-"))

        # Cover download (SVG -> JPEG rasterization)
        r_cov = self.client.get(f"/kobo/{tok}/cover/{ep1['id']}/300/450/false/image.jpg")
        self.assertEqual(r_cov.status_code, 200)
        self.assertEqual(r_cov.headers.get("content-type"), "image/jpeg")
        self.assertTrue(r_cov.content.startswith(b"\xff\xd8\xff"))

        r_cov_q = self.client.get(f"/kobo/{tok}/cover/{ep1_uuid}/300/450/100/true/image.jpg")
        self.assertEqual(r_cov_q.status_code, 200)
        self.assertTrue(r_cov_q.content.startswith(b"\xff\xd8\xff"))

        # Metadata endpoint
        r_meta = self.client.get(f"/kobo/{tok}/v1/library/{ep1_uuid}/metadata")
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(r_meta.json()[0]["Title"], "First Kobo Book")

        # Bidirectional reading state update (preserving rating & tags)
        self.assertEqual(
            self.client.put(f"/api/books/{ep1['id']}/meta", headers=self.headers, json={"rating": 5}).status_code,
            200,
        )
        with db.conn() as con:
            con.execute("UPDATE user_book_meta SET tags='sci-fi' WHERE user_id=? AND book_id=?", (self.user["id"], ep1["id"]))
            con.execute("UPDATE reading_progress SET cfi='' WHERE user_id=? AND book_id=?", (self.user["id"], ep1["id"]))

        r_put_state = self.client.put(
            f"/kobo/{tok}/v1/library/{ep1_uuid}/state",
            json={
                "ReadingStates": [
                    {
                        "EntitlementId": ep1_uuid,
                        "CurrentBookmark": {
                            "ProgressPercent": 72.4,
                            "Location": {"Value": "kobo.4.1", "Type": "KoboSpan", "Source": "OEBPS/chapter_001.xhtml"},
                        },
                        "StatusInfo": {"Status": "Reading"},
                    }
                ]
            },
        )
        self.assertEqual(r_put_state.status_code, 200)
        self.assertEqual(r_put_state.json()["RequestResult"], "Success")

        r_get_state = self.client.get(f"/kobo/{tok}/v1/library/{ep1_uuid}/state")
        self.assertEqual(r_get_state.status_code, 200)
        self.assertEqual(r_get_state.json()[0]["CurrentBookmark"]["ProgressPercent"], 72)
        self.assertEqual(r_get_state.json()[0]["StatusInfo"]["Status"], "Reading")

        with db.conn() as con:
            rp = con.execute("SELECT pct, cfi FROM reading_progress WHERE user_id=? AND book_id=?", (self.user["id"], ep1["id"])).fetchone()
            um = con.execute("SELECT status, rating, tags FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep1["id"])).fetchone()
        self.assertEqual(rp["pct"], 72)
        self.assertEqual(rp["cfi"], "kobo.4.1")
        self.assertEqual(um["status"], "reading")
        self.assertEqual(um["rating"], 5)
        self.assertEqual(um["tags"], "sci-fi")

        # Invalid / non-finite ProgressPercent must return 400 (never 500)
        for bad_pct in ("inf", "-inf", "NaN", "not-a-number"):
            r_bad = self.client.put(
                f"/kobo/{tok}/v1/library/{ep1_uuid}/state",
                json={"ReadingStates": [{"EntitlementId": ep1_uuid, "CurrentBookmark": {"ProgressPercent": bad_pct}}]},
            )
            self.assertEqual(r_bad.status_code, 400)

        # Forwarded headers honored when behind trusted proxy
        prev_trust = os.environ.get("BOOKPLATE_TRUST_PROXY")
        os.environ["BOOKPLATE_TRUST_PROXY"] = "1"
        try:
            r_fwd = self.client.get(
                f"/kobo/{tok}/v1/initialization",
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "books.example.com"},
            )
            self.assertEqual(r_fwd.status_code, 200)
            self.assertTrue(r_fwd.json()["Resources"]["library_sync"].startswith("https://books.example.com/kobo/"))
        finally:
            if prev_trust is None:
                os.environ.pop("BOOKPLATE_TRUST_PROXY", None)
            else:
                os.environ["BOOKPLATE_TRUST_PROXY"] = prev_trust

        # Finished state -> read
        self.assertEqual(
            self.client.put(
                f"/kobo/{tok}/v1/library/{ep1_uuid}/state",
                json={"ReadingStates": [{"EntitlementId": ep1_uuid, "CurrentBookmark": {"ProgressPercent": 100}, "StatusInfo": {"Status": "Finished"}}]},
            ).status_code,
            200,
        )
        with db.conn() as con:
            um2 = con.execute("SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep1["id"])).fetchone()
        self.assertEqual(um2["status"], "read")

        # Archive delete on Kobo
        self.assertEqual(self.client.delete(f"/kobo/{tok}/v1/library/{ep1_uuid}").status_code, 200)
        with db.conn() as con:
            arch = con.execute("SELECT archived FROM kobo_synced_books WHERE user_id=? AND book_id=?", (self.user["id"], ep1["id"])).fetchone()["archived"]
        self.assertEqual(arch, 1)

    def test_03_collection_and_smart_shelf_filtering(self):
        auth.reset_rate_limits()
        ep = self._upload_book("scoped.epub", _make_epub_bytes("Scoped EPUB"), "application/epub+zip")
        self._upload_book("scoped.pdf", _make_pdf_bytes("Scoped PDF"), "application/pdf")

        # Create collection with ep only
        r_col = self.client.post("/api/collections", headers=self.headers, json={"name": "Kobo Col"})
        self.assertEqual(r_col.status_code, 200)
        col_id = r_col.json()["id"]
        self.assertEqual(
            self.client.post(f"/api/collections/{col_id}/books", headers=self.headers, json={"book_id": ep["id"]}).status_code,
            200,
        )

        # Other user's collection must be rejected
        r_other_col = self.client.post("/api/collections", headers=self.other_headers, json={"name": "Other Col"})
        other_col_id = r_other_col.json()["id"]

        tok = self.client.post("/api/kobo/token", headers=self.headers).json()["token"]
        self.assertEqual(
            self.client.put(
                "/api/kobo/config",
                headers=self.headers,
                json={"shelf_type": "collection", "shelf_id": other_col_id, "kepub_enabled": True, "enabled": True},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.put(
                "/api/kobo/config",
                headers=self.headers,
                json={"shelf_type": "invalid", "kepub_enabled": True, "enabled": True},
            ).status_code,
            400,
        )

        # Scope to collection
        r_cfg = self.client.put(
            "/api/kobo/config",
            headers=self.headers,
            json={"shelf_type": "collection", "shelf_id": col_id, "kepub_enabled": False, "enabled": True},
        )
        self.assertEqual(r_cfg.status_code, 200)
        r_sync_col = self.client.get(f"/kobo/{tok}/v1/library/sync")
        self.assertEqual(r_sync_col.status_code, 200)
        col_items = r_sync_col.json()
        self.assertEqual(len(col_items), 1)
        self.assertEqual(col_items[0]["NewEntitlement"]["BookMetadata"]["Title"], "Scoped EPUB")
        # kepub_enabled=False -> raw epub format
        self.assertEqual(col_items[0]["NewEntitlement"]["BookMetadata"]["DownloadUrls"][0]["Format"], "EPUB3")

        # Create smart shelf matching only PDFs
        r_ss = self.client.post(
            "/api/smart-shelves",
            headers=self.headers,
            json={"name": "Only PDFs", "rules": {"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "pdf"}]}},
        )
        self.assertEqual(r_ss.status_code, 200)
        ss_id = r_ss.json()["id"]

        self.assertEqual(
            self.client.put(
                "/api/kobo/config",
                headers=self.headers,
                json={"shelf_type": "smart_shelf", "shelf_id": ss_id, "kepub_enabled": True, "enabled": True},
            ).status_code,
            200,
        )
        # Rotate token for clean sync of smart shelf
        tok_ss = self.client.post("/api/kobo/token", headers=self.headers).json()["token"]
        r_sync_ss = self.client.get(f"/kobo/{tok_ss}/v1/library/sync")
        self.assertEqual(r_sync_ss.status_code, 200)
        ss_titles = {it["NewEntitlement"]["BookMetadata"]["Title"] for it in r_sync_ss.json()}
        self.assertIn("Scoped PDF", ss_titles)
        self.assertNotIn("Scoped EPUB", ss_titles)

    def test_04_corrupt_epub_download_fallback(self):
        auth.reset_rate_limits()
        ep = self._upload_book("corrupt_fallback.epub", _make_epub_bytes("Corrupt Fallback"), "application/epub+zip")
        tok = self.client.post("/api/kobo/token", headers=self.headers).json()["token"]
        corrupt_payload = b"PK\x03\x04corrupt-not-a-valid-epub"
        from app import storage
        storage.book_path(ep["sha256"], "epub", mkdir=False).write_bytes(corrupt_payload)

        for fmt in ("kepub", "epub"):
            r = self.client.get(f"/kobo/{tok}/download/{ep['id']}/{fmt}")
            self.assertEqual(r.status_code, 200, f"{fmt} fallback failed: {r.text}")
            self.assertEqual(r.content, corrupt_payload)

    def test_05_reading_state_preserves_explicit_status(self):
        auth.reset_rate_limits()
        ep_dnf = self._upload_book("state_dnf.epub", _make_epub_bytes("State DNF"), "application/epub+zip")
        ep_fresh = self._upload_book("state_fresh.epub", _make_epub_bytes("State Fresh"), "application/epub+zip")
        tok = self.client.post("/api/kobo/token", headers=self.headers).json()["token"]
        self.assertEqual(
            self.client.put(
                "/api/kobo/config",
                headers=self.headers,
                json={"shelf_type": "all", "kepub_enabled": True, "enabled": True},
            ).status_code,
            200,
        )
        r_sync = self.client.get(f"/kobo/{tok}/v1/library/sync")
        self.assertEqual(r_sync.status_code, 200)
        by_title = {
            it["NewEntitlement"]["BookMetadata"]["Title"]: it["NewEntitlement"]["BookEntitlement"]["Id"]
            for it in r_sync.json()
            if "NewEntitlement" in it
        }
        dnf_uuid = by_title["State DNF"]
        fresh_uuid = by_title["State Fresh"]

        # 1. Explicit 'dnf' preserved across Reading / ReadyToRead / pct=100 / Finished
        self.assertEqual(
            self.client.put(f"/api/books/{ep_dnf['id']}/meta", headers=self.headers, json={"status": "dnf"}).status_code,
            200,
        )
        for payload in (
            {"CurrentBookmark": {"ProgressPercent": 45}, "StatusInfo": {"Status": "Reading"}},
            {"CurrentBookmark": {"ProgressPercent": 0}, "StatusInfo": {"Status": "ReadyToRead"}},
            {"CurrentBookmark": {"ProgressPercent": 100}},
            {"CurrentBookmark": {"ProgressPercent": 100}, "StatusInfo": {"Status": "Finished"}},
        ):
            r = self.client.put(f"/kobo/{tok}/v1/library/{dnf_uuid}/state", json={"ReadingStates": [payload]})
            self.assertEqual(r.status_code, 200)
            with db.conn() as con:
                st = con.execute("SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep_dnf["id"])).fetchone()["status"]
            self.assertEqual(st, "dnf")

        # 2. Explicit 'read' preserved across Reading and ReadyToRead
        self.assertEqual(
            self.client.put(f"/api/books/{ep_dnf['id']}/meta", headers=self.headers, json={"status": "read"}).status_code,
            200,
        )
        for payload in (
            {"CurrentBookmark": {"ProgressPercent": 25}, "StatusInfo": {"Status": "Reading"}},
            {"CurrentBookmark": {"ProgressPercent": 0}, "StatusInfo": {"Status": "ReadyToRead"}},
        ):
            self.assertEqual(
                self.client.put(f"/kobo/{tok}/v1/library/{dnf_uuid}/state", json={"ReadingStates": [payload]}).status_code,
                200,
            )
            with db.conn() as con:
                st = con.execute("SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep_dnf["id"])).fetchone()["status"]
            self.assertEqual(st, "read")

        # 3. Explicit 'want' preserved on Reading/pct progress, transitions on explicit Finished
        self.assertEqual(
            self.client.put(f"/api/books/{ep_dnf['id']}/meta", headers=self.headers, json={"status": "want"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.put(
                f"/kobo/{tok}/v1/library/{dnf_uuid}/state",
                json={"ReadingStates": [{"CurrentBookmark": {"ProgressPercent": 15}, "StatusInfo": {"Status": "Reading"}}]},
            ).status_code,
            200,
        )
        with db.conn() as con:
            self.assertEqual(
                con.execute("SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep_dnf["id"])).fetchone()["status"],
                "want",
            )
        self.assertEqual(
            self.client.put(
                f"/kobo/{tok}/v1/library/{dnf_uuid}/state",
                json={"ReadingStates": [{"CurrentBookmark": {"ProgressPercent": 100}, "StatusInfo": {"Status": "Finished"}}]},
            ).status_code,
            200,
        )
        with db.conn() as con:
            self.assertEqual(
                con.execute("SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep_dnf["id"])).fetchone()["status"],
                "read",
            )

        # 4. NULL status -> ReadyToRead sets 'want'
        self.assertEqual(
            self.client.put(
                f"/kobo/{tok}/v1/library/{fresh_uuid}/state",
                json={"ReadingStates": [{"CurrentBookmark": {"ProgressPercent": 0}, "StatusInfo": {"Status": "ReadyToRead"}}]},
            ).status_code,
            200,
        )
        with db.conn() as con:
            self.assertEqual(
                con.execute("SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?", (self.user["id"], ep_fresh["id"])).fetchone()["status"],
                "want",
            )

    def test_06_reading_state_logs_session_dates_cfi_and_scrobble(self):
        auth.reset_rate_limits()
        ep = self._upload_book("kobo_session.epub", _make_epub_bytes("Kobo Session Book"), "application/epub+zip")
        tok = self.client.post("/api/kobo/token", headers=self.headers).json()["token"]
        self.assertEqual(
            self.client.put(
                "/api/kobo/config",
                headers=self.headers,
                json={"shelf_type": "all", "kepub_enabled": True, "enabled": True},
            ).status_code,
            200,
        )
        r_sync = self.client.get(f"/kobo/{tok}/v1/library/sync")
        self.assertEqual(r_sync.status_code, 200)
        ep_uuid = next(
            it["NewEntitlement"]["BookEntitlement"]["Id"]
            for it in r_sync.json()
            if "NewEntitlement" in it and it["NewEntitlement"]["BookMetadata"]["Title"] == "Kobo Session Book"
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # Seed an existing EPUB CFI and baseline progress 10 minutes ago
        with db.conn() as con:
            con.execute(
                """INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at)
                   VALUES(?,?,?,?,datetime('now', '-10 minutes'))""",
                (self.user["id"], ep["id"], "epubcfi(/6/4!/4/2)", 10),
            )

        calls = []

        def fake_scrobble(user_id, book, meta):
            calls.append((user_id, book, meta))

        with mock.patch.object(journal_router, "scrobble_to_hardcover", fake_scrobble):
            # Forward progress with unknown Kobo status must not 400, must preserve epubcfi,
            # log a reading session, auto-fill started_at, and scrobble None -> reading.
            r1 = self.client.put(
                f"/kobo/{tok}/v1/library/{ep_uuid}/state",
                json={
                    "ReadingStates": [
                        {
                            "CurrentBookmark": {
                                "ProgressPercent": 40,
                                "Location": {"Value": "kobo.9.2", "Type": "KoboSpan"},
                            },
                            "StatusInfo": {"Status": "SomeFutureKoboStatus"},
                        }
                    ]
                },
            )
            self.assertEqual(r1.status_code, 200)

            with db.conn() as con:
                rp = con.execute(
                    "SELECT cfi, pct FROM reading_progress WHERE user_id=? AND book_id=?",
                    (self.user["id"], ep["id"]),
                ).fetchone()
                um = con.execute(
                    "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.user["id"], ep["id"]),
                ).fetchone()
                sess = con.execute(
                    "SELECT pct_from, pct_to, minutes FROM reading_sessions WHERE user_id=? AND book_id=? ORDER BY id DESC LIMIT 1",
                    (self.user["id"], ep["id"]),
                ).fetchone()

            self.assertEqual(rp["pct"], 40)
            self.assertEqual(rp["cfi"], "epubcfi(/6/4!/4/2)")
            self.assertEqual(um["status"], "reading")
            self.assertEqual(um["started_at"], today)
            self.assertIsNone(um["finished_at"])
            self.assertIsNotNone(sess)
            self.assertEqual(sess["pct_from"], 10)
            self.assertEqual(sess["pct_to"], 40)
            self.assertGreater(sess["minutes"], 5.0)
            self.assertLessEqual(sess["minutes"], 30.0)

            # Finish via Kobo Finished hint -> auto-fills finished_at and scrobbles reading -> read
            r2 = self.client.put(
                f"/kobo/{tok}/v1/library/{ep_uuid}/state",
                json={
                    "ReadingStates": [
                        {
                            "CurrentBookmark": {"ProgressPercent": 100},
                            "StatusInfo": {"Status": "Finished"},
                        }
                    ]
                },
            )
            self.assertEqual(r2.status_code, 200)

        with db.conn() as con:
            um2 = con.execute(
                "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.user["id"], ep["id"]),
            ).fetchone()
        self.assertEqual(um2["status"], "read")
        self.assertEqual(um2["started_at"], today)
        self.assertEqual(um2["finished_at"], today)

        # Stats and goals reflect Kobo reading session and streak
        stats = self.client.get("/api/stats", headers=self.headers).json()
        self.assertGreater(stats["minutes_total"], 0)
        self.assertGreaterEqual(stats["streak_days"], 1)
        goals = self.client.get("/api/goals", headers=self.headers).json()
        self.assertGreater(goals["minutes_today"], 0)

        # Scrobble dispatched on both transitions
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2]["status"], "reading")
        self.assertEqual(calls[0][2]["started_at"], today)
        self.assertEqual(calls[1][2]["status"], "read")
        self.assertEqual(calls[1][2]["finished_at"], today)

    def test_07_hardening_pagination_meta_changes_archive_batch_fb2_guard_audit(self):
        from app.routers import kobo as kobo_router

        auth.reset_rate_limits()
        b_user, b_tok = _create_user("kobo_harden_user", "user")
        h = {"Authorization": f"Bearer {b_tok}"}

        def up(name, data, mime):
            r = self.client.post("/api/books", headers=h, files={"file": (name, data, mime)})
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["book"]

        ep1 = up("h1.epub", _make_epub_bytes("Harden One"), "application/epub+zip")
        ep2 = up("h2.epub", _make_epub_bytes("Harden Two"), "application/epub+zip")
        ep3 = up("h3.epub", _make_epub_bytes("Harden Three"), "application/epub+zip")
        pdf1 = up("h4.pdf", _make_pdf_bytes("Harden Four"), "application/pdf")
        fb2_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
            "<description><title-info><author><first-name>Leo</first-name><last-name>Tolstoy</last-name></author>"
            "<book-title>Harden FB2</book-title><lang>en</lang></title-info></description>"
            "<body><section><title><p>Ch 1</p></title><p>Hello FB2 world.</p></section></body>"
            "</FictionBook>"
        ).encode("utf-8")
        fb2_b = up("h5.fb2", fb2_xml, "application/x-fictionbook+xml")

        # 1. Token create/rotate/revoke audit log entries
        tok1 = self.client.post("/api/kobo/token", headers=h).json()["token"]
        tok = self.client.post("/api/kobo/token", headers=h).json()["token"]
        self.assertNotEqual(tok1, tok)
        with db.conn() as con:
            actions = [
                r["action"]
                for r in con.execute(
                    "SELECT action FROM audit_log WHERE actor_id=? ORDER BY id",
                    (b_user["id"],),
                ).fetchall()
            ]
        self.assertIn("kobo.token.create", actions)
        self.assertIn("kobo.token.rotate", actions)

        # 2. Chunked pagination (SYNC_PAGE_SIZE=2 across 5 books including FB2)
        seen_titles = []
        uuid_by_title = {}
        sync_tok = ""
        pages = 0
        with mock.patch.object(kobo_router, "SYNC_PAGE_SIZE", 2):
            while True:
                pages += 1
                self.assertLessEqual(pages, 10, "pagination did not terminate")
                hdrs = {"x-kobo-synctoken": sync_tok} if sync_tok else {}
                r = self.client.get(f"/kobo/{tok}/v1/library/sync", headers=hdrs)
                self.assertEqual(r.status_code, 200)
                items = r.json()
                self.assertLessEqual(len(items), 2)
                for it in items:
                    self.assertIn("NewEntitlement", it)
                    t = it["NewEntitlement"]["BookMetadata"]["Title"]
                    seen_titles.append(t)
                    uuid_by_title[t] = it["NewEntitlement"]["BookEntitlement"]["Id"]
                sync_tok = r.headers.get("x-kobo-synctoken") or ""
                if r.headers.get("x-kobo-sync") == "done":
                    break
                self.assertEqual(r.headers.get("x-kobo-sync"), "continue")
        self.assertGreaterEqual(pages, 3)
        self.assertEqual(
            set(seen_titles),
            {"Harden One", "Harden Two", "Harden Three", "Harden Four", "Harden FB2"},
        )

        # FB2 downloads cleanly as KEPUB
        r_fb2_dl = self.client.get(f"/kobo/{tok}/download/{fb2_b['id']}/kepub")
        self.assertEqual(r_fb2_dl.status_code, 200, r_fb2_dl.text)
        with zipfile.ZipFile(io.BytesIO(r_fb2_dl.content), "r") as zf:
            self.assertEqual(zf.read("mimetype"), b"application/epub+zip")

        # 3. ChangedEntitlement emitted on title / series / cover edits
        r_patch = self.client.patch(
            f"/api/books/{ep1['id']}",
            headers=h,
            json={"title": "Harden One Revised", "series": "HardSeries", "series_index": 1},
        )
        self.assertEqual(r_patch.status_code, 200)
        r_meta_sync = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": sync_tok})
        self.assertEqual(r_meta_sync.status_code, 200)
        meta_items = r_meta_sync.json()
        self.assertEqual(len(meta_items), 1)
        self.assertIn("ChangedEntitlement", meta_items[0])
        self.assertEqual(meta_items[0]["ChangedEntitlement"]["BookMetadata"]["Title"], "Harden One Revised")
        sync_tok = r_meta_sync.headers.get("x-kobo-synctoken") or ""

        # 4. Batched ReadingStates processes ALL entries + SpentReadingMinutes delta logging
        u1 = uuid_by_title["Harden One"]
        u2 = uuid_by_title["Harden Two"]
        r_batch = self.client.put(
            f"/kobo/{tok}/v1/library/{u1}/state",
            json={
                "ReadingStates": [
                    {
                        "EntitlementId": u1,
                        "CurrentBookmark": {"ProgressPercent": 30},
                        "Statistics": {"SpentReadingMinutes": 25},
                        "StatusInfo": {"Status": "Reading"},
                    },
                    {
                        "EntitlementId": u2,
                        "CurrentBookmark": {"ProgressPercent": 50},
                        "Statistics": {"SpentReadingMinutes": 15},
                        "StatusInfo": {"Status": "Reading"},
                    },
                ]
            },
        )
        self.assertEqual(r_batch.status_code, 200)
        self.assertEqual(len(r_batch.json()["UpdateResults"]), 2)
        with db.conn() as con:
            s1 = con.execute(
                "SELECT SUM(minutes) AS m FROM reading_sessions WHERE user_id=? AND book_id=?",
                (b_user["id"], ep1["id"]),
            ).fetchone()["m"]
            s2 = con.execute(
                "SELECT SUM(minutes) AS m FROM reading_sessions WHERE user_id=? AND book_id=?",
                (b_user["id"], ep2["id"]),
            ).fetchone()["m"]
        self.assertAlmostEqual(s1, 25.0, places=2)
        self.assertAlmostEqual(s2, 15.0, places=2)

        # Re-sending identical cumulative SpentReadingMinutes does NOT double-count;
        # sending higher cumulative value logs only the delta.
        self.client.put(
            f"/kobo/{tok}/v1/library/{u1}/state",
            json={"ReadingStates": [{"EntitlementId": u1, "CurrentBookmark": {"ProgressPercent": 31}, "Statistics": {"SpentReadingMinutes": 25}}]},
        )
        self.client.put(
            f"/kobo/{tok}/v1/library/{u1}/state",
            json={"ReadingStates": [{"EntitlementId": u1, "CurrentBookmark": {"ProgressPercent": 40}, "Statistics": {"SpentReadingMinutes": 40}}]},
        )
        with db.conn() as con:
            s1_after = con.execute(
                "SELECT SUM(minutes) AS m FROM reading_sessions WHERE user_id=? AND book_id=?",
                (b_user["id"], ep1["id"]),
            ).fetchone()["m"]
        self.assertAlmostEqual(s1_after, 40.0, places=2)

        # 5. Archive & un-archive API re-emits NewEntitlement on next sync
        self.assertEqual(self.client.delete(f"/kobo/{tok}/v1/library/{u2}").status_code, 200)
        arch = self.client.get("/api/kobo/archived", headers=h)
        self.assertEqual(arch.status_code, 200)
        self.assertEqual([a["book_id"] for a in arch.json()], [ep2["id"]])
        self.assertEqual(self.client.post(f"/api/kobo/archived/{ep2['id']}/restore", headers=h).status_code, 200)
        self.assertEqual(self.client.get("/api/kobo/archived", headers=h).json(), [])
        r_resync = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": sync_tok})
        self.assertTrue(any("NewEntitlement" in it and it["NewEntitlement"]["BookEntitlement"]["Id"] == u2 for it in r_resync.json()))
        sync_tok = r_resync.headers.get("x-kobo-synctoken") or ""

        # 6. Scoped collection deleted -> must NOT wipe device with DeletedEntitlement!
        col_id = self.client.post("/api/collections", headers=h, json={"name": "Temp Kobo Col"}).json()["id"]
        self.client.post(f"/api/collections/{col_id}/books", headers=h, json={"book_id": ep3["id"]})
        self.client.post(f"/api/collections/{col_id}/books", headers=h, json={"book_id": pdf1["id"]})
        self.assertEqual(
            self.client.put(
                "/api/kobo/config",
                headers=h,
                json={"shelf_type": "collection", "shelf_id": col_id, "kepub_enabled": True, "enabled": True},
            ).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/api/collections/{col_id}", headers=h).status_code, 200)
        cfg_warn = self.client.get("/api/kobo/config", headers=h).json()
        self.assertTrue(cfg_warn["scope_missing"])
        r_guard = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": sync_tok})
        self.assertEqual(r_guard.status_code, 200)
        self.assertEqual(r_guard.json(), [])
        self.assertEqual(r_guard.headers.get("x-kobo-sync"), "done")
        # Synced books preserved in DB
        with db.conn() as con:
            cnt = con.execute("SELECT COUNT(*) c FROM kobo_synced_books WHERE user_id=?", (b_user["id"],)).fetchone()["c"]
        self.assertGreaterEqual(cnt, 4)

        # Revoke logs audit entry
        self.assertEqual(self.client.delete("/api/kobo/token", headers=h).status_code, 200)
        with db.conn() as con:
            rev_actions = [
                r["action"]
                for r in con.execute("SELECT action FROM audit_log WHERE actor_id=?", (b_user["id"],)).fetchall()
            ]
        self.assertIn("kobo.token.revoke", rev_actions)

    def test_08_pagination_ts_changed_no_loop_and_split_authors(self):
        u, tok_auth = _create_user("kobo_pag_user", "user")
        h = {"Authorization": f"Bearer {tok_auth}"}
        tok = self.client.post("/api/kobo/token", headers=h).json()["token"]

        # Seed 105 books already synced at an old timestamp, then bump progress_updated_at on all 105
        # plus give one book a "Last, First" author.
        old_ts = "2026-01-01 00:00:00"
        new_ts = "2026-01-02 00:00:00"
        with db.conn() as con:
            con.execute("UPDATE kobo_tokens SET last_sync_at=? WHERE user_id=?", (old_ts, u["id"]))
            for i in range(105):
                authors = "Le Guin, Ursula K." if i == 0 else "Ada Lovelace, Grace Hopper"
                cur = con.execute(
                    """INSERT INTO books(sha256, ext, size, title, norm_title, authors, added_by, created_at)
                       VALUES(?, 'epub', 100, ?, ?, ?, ?, ?)""",
                    (f"{i:064x}", f"Pag Book {i}", f"pag book {i}", authors, u["id"], old_ts),
                )
                bid = cur.lastrowid
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?, ?)", (u["id"], bid))
                con.execute(
                    "INSERT INTO kobo_synced_books(user_id, book_id, synced_at, archived, meta_hash) VALUES(?, ?, ?, 0, '')",
                    (u["id"], bid, old_ts),
                )
                con.execute(
                    "INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at) VALUES(?, ?, 'p1', 10, ?)",
                    (u["id"], bid, new_ts),
                )
            first_bid = con.execute(
                "SELECT id FROM books WHERE title='Pag Book 0' AND added_by=?", (u["id"],)
            ).fetchone()["id"]
            second_bid = con.execute(
                "SELECT id FROM books WHERE title='Pag Book 1' AND added_by=?", (u["id"],)
            ).fetchone()["id"]

        # Verify split_authors on metadata endpoint ("Last, First" preserved, multi-author split)
        first_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookplate:book:{first_bid}"))
        second_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookplate:book:{second_bid}"))
        meta_res = self.client.get(f"/kobo/{tok}/v1/library/{first_uuid}/metadata")
        self.assertEqual(meta_res.status_code, 200)
        self.assertEqual(meta_res.json()[0]["Contributors"], ["Le Guin, Ursula K."])

        meta_res2 = self.client.get(f"/kobo/{tok}/v1/library/{second_uuid}/metadata")
        self.assertEqual(meta_res2.status_code, 200)
        self.assertEqual(meta_res2.json()[0]["Contributors"], ["Ada Lovelace", "Grace Hopper"])

        # Paginate through sync with default page size 100 -> must finish in 2 pages with 105 unique events
        sync_tok = ""
        seen_ids = set()
        pages = 0
        # Prime initial synctoken at old_ts with empty fp so ts_changed triggers on all 105 books
        r_seed = self.client.get(f"/kobo/{tok}/v1/library/sync")
        self.assertEqual(r_seed.status_code, 200)
        # Re-backdate synced_at and last_sync_at to old_ts while keeping token at old_ts
        with db.conn() as con:
            con.execute("UPDATE kobo_tokens SET last_sync_at=? WHERE user_id=?", (old_ts, u["id"]))
            con.execute("UPDATE kobo_synced_books SET synced_at=? WHERE user_id=?", (old_ts, u["id"]))
            con.execute("UPDATE reading_progress SET updated_at=? WHERE user_id=?", (new_ts, u["id"]))
        import base64
        import json as _json
        sync_tok = base64.b64encode(_json.dumps({"ts": old_ts, "fp": {}}).encode()).decode()

        while pages < 5:
            pages += 1
            r = self.client.get(f"/kobo/{tok}/v1/library/sync", headers={"x-kobo-synctoken": sync_tok})
            self.assertEqual(r.status_code, 200)
            for ev in r.json():
                rs = ev.get("ChangedReadingState", {}).get("ReadingState")
                if rs:
                    seen_ids.add(rs["EntitlementId"])
            sync_tok = r.headers.get("x-kobo-synctoken") or ""
            if r.headers.get("x-kobo-sync") == "done":
                break
        self.assertEqual(pages, 2, f"expected 2 sync pages, stopped at {pages} (infinite loop?)")
        self.assertEqual(len(seen_ids), 105)


if __name__ == "__main__":
    unittest.main()
