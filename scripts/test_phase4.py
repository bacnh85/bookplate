#!/usr/bin/env python3
"""Offline tests for Phase 4 architecture, ops, trash, OPDS, KOReader, goals, and ingest watcher."""
import asyncio
import hashlib
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-phase4-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402
from pypdf import PdfWriter  # noqa: E402

from app import auth, ingest_watch, main, storage  # noqa: E402
from app.routers import journal as journal_router  # noqa: E402


def _make_pdf_bytes(title: str = "Phase 4 Test Book") -> bytes:
    import io
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Title": title, "/Author": "Ada Lovelace"})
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


class Phase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        cls.admin, cls.admin_tok = _create_user("p4_admin", "admin")
        cls.user, cls.user_tok = _create_user("p4_user", "user")
        cls.admin_headers = {"Authorization": f"Bearer {cls.admin_tok}"}
        cls.user_headers = {"Authorization": f"Bearer {cls.user_tok}"}

    def _upload_pdf(self, headers: dict, name: str, pdf_bytes: bytes) -> dict:
        r = self.client.post(
            "/api/books",
            headers=headers,
            files={"file": (name, pdf_bytes, "application/pdf")},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["book"]

    def test_01_healthcheck(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "ok", "db": "ok"})

    def test_02_audit_backup_and_gc(self):
        # Non-admin denied
        self.assertEqual(self.client.get("/api/admin/audit", headers=self.user_headers).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/backup", headers=self.user_headers).status_code, 403)
        self.assertEqual(self.client.post("/api/admin/gc?dry_run=true", headers=self.user_headers).status_code, 403)

        # Admin action generates audit entries without secrets
        r_set = self.client.put(
            "/api/admin/settings",
            headers=self.admin_headers,
            json={"values": {"ai.api_key": "super-secret-value-123"}},
        )
        self.assertEqual(r_set.status_code, 200)

        r_audit = self.client.get("/api/admin/audit?limit=20", headers=self.admin_headers)
        self.assertEqual(r_audit.status_code, 200)
        events = r_audit.json()
        self.assertTrue(any(e["action"] == "admin.settings.update" for e in events))
        self.assertFalse(any("super-secret-value-123" in (e.get("detail") or "") for e in events))

        # Online backup via VACUUM INTO
        r_bak = self.client.get("/api/admin/backup", headers=self.admin_headers)
        self.assertEqual(r_bak.status_code, 200)
        self.assertTrue(r_bak.content.startswith(b"SQLite format 3\x00"))
        self.assertIn("no-store", r_bak.headers.get("cache-control", ""))

        # Orphan GC dry_run & clean (fresh files protected by grace window; aged orphans removed)
        orphan = storage.COVERS_DIR / "ff" / "ee" / ("a" * 64 + ".jpg")
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan-cover-data")
        r_fresh = self.client.post("/api/admin/gc?dry_run=false", headers=self.admin_headers)
        self.assertEqual(r_fresh.status_code, 200)
        self.assertTrue(orphan.exists(), "fresh file within grace window must not be GCed")

        old_ts = 1_600_000_000
        os.utime(orphan, (old_ts, old_ts))
        r_dry = self.client.post("/api/admin/gc?dry_run=true", headers=self.admin_headers)
        self.assertEqual(r_dry.status_code, 200)
        self.assertGreaterEqual(r_dry.json()["orphan_count"], 1)
        self.assertTrue(orphan.exists())

        r_clean = self.client.post("/api/admin/gc?dry_run=false", headers=self.admin_headers)
        self.assertEqual(r_clean.status_code, 200)
        self.assertFalse(orphan.exists())

    def test_03_trash_lifecycle_and_reupload_restore(self):
        pdf = _make_pdf_bytes("Trashable Volume")
        b = self._upload_pdf(self.user_headers, "trashable.pdf", pdf)
        bid = b["id"]
        self.assertEqual(b["md5"], hashlib.md5(pdf).hexdigest())

        # Add series and collection membership to verify visibility filters & collection cleanup
        self.assertEqual(
            self.client.patch(f"/api/books/{bid}", headers=self.user_headers, json={"series": "TrashSaga"}).status_code,
            200,
        )
        c = self.client.post("/api/collections", headers=self.user_headers, json={"name": "TrashColl"}).json()
        self.assertEqual(
            self.client.post(f"/api/collections/{c['id']}/books", headers=self.user_headers, json={"book_id": bid}).status_code,
            200,
        )

        # Soft-delete to trash
        self.assertEqual(self.client.delete(f"/api/books/{bid}?trash=1", headers=self.user_headers).status_code, 200)
        self.assertFalse(any(x["id"] == bid for x in self.client.get("/api/books", headers=self.user_headers).json()))
        self.assertEqual(self.client.get(f"/api/books/{bid}", headers=self.user_headers).status_code, 404)
        self.assertFalse(any(g["series"] == "TrashSaga" for g in self.client.get("/api/series", headers=self.user_headers).json()))

        # Present in trash list; physical file preserved
        trash_rows = self.client.get("/api/trash", headers=self.user_headers).json()
        self.assertTrue(any(r["id"] == bid for r in trash_rows))
        bpath = storage.book_path(b["sha256"], "pdf", mkdir=False)
        self.assertTrue(bpath.exists())

        # Restore
        self.assertEqual(self.client.post(f"/api/trash/{bid}/restore", headers=self.user_headers).status_code, 200)
        self.assertTrue(any(x["id"] == bid for x in self.client.get("/api/books", headers=self.user_headers).json()))

        # Re-trash then purge forever
        self.assertEqual(self.client.delete(f"/api/books/{bid}?trash=1", headers=self.user_headers).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/trash/{bid}", headers=self.user_headers).status_code, 200)
        self.assertFalse(bpath.exists())

        # Re-upload -> soft-trash -> re-upload restores deleted_at=NULL cleanly
        b2 = self._upload_pdf(self.user_headers, "trashable2.pdf", pdf)
        self.assertEqual(self.client.delete(f"/api/books/{b2['id']}?trash=1", headers=self.user_headers).status_code, 200)
        b3 = self._upload_pdf(self.user_headers, "trashable3.pdf", pdf)
        self.assertEqual(b3["id"], b2["id"])
        self.assertTrue(any(x["id"] == b3["id"] for x in self.client.get("/api/books", headers=self.user_headers).json()))

        # Empty trash cleans up
        self.assertEqual(self.client.delete(f"/api/books/{b3['id']}?trash=1", headers=self.user_headers).status_code, 200)
        r_empty = self.client.post("/api/trash/empty", headers=self.user_headers)
        self.assertEqual(r_empty.status_code, 200)
        self.assertGreaterEqual(r_empty.json()["purged"], 1)
        self.assertEqual(self.client.get("/api/trash", headers=self.user_headers).json(), [])

    def test_04_opds_1_and_2(self):
        b1 = self._upload_pdf(self.user_headers, "alpha.pdf", _make_pdf_bytes("Alpha Opus"))
        b2 = self._upload_pdf(self.user_headers, "beta.pdf", _make_pdf_bytes("Beta Opus"))
        self.client.patch(f"/api/books/{b1['id']}", headers=self.user_headers, json={"series": "Foundations", "series_index": 1})
        self.client.delete(f"/api/books/{b2['id']}?trash=1", headers=self.user_headers)

        r_os = self.client.get("/opds/opensearch.xml", headers=self.user_headers)
        self.assertEqual(r_os.status_code, 200)
        self.assertIn("OpenSearchDescription", r_os.text)

        r_nav = self.client.get("/opds/nav", headers=self.user_headers)
        self.assertEqual(r_nav.status_code, 200)
        self.assertIn("/opds/series", r_nav.text)

        r_feed = self.client.get("/opds?page=1&size=10", headers=self.user_headers)
        self.assertEqual(r_feed.status_code, 200)
        self.assertIn("Alpha Opus", r_feed.text)
        self.assertNotIn("Beta Opus", r_feed.text)

        r_series = self.client.get("/opds/series", headers=self.user_headers)
        self.assertEqual(r_series.status_code, 200)
        self.assertIn("Foundations", r_series.text)

        r_authors = self.client.get("/opds/authors", headers=self.user_headers)
        self.assertEqual(r_authors.status_code, 200)
        self.assertIn("Ada Lovelace", r_authors.text)

        r_v2 = self.client.get("/opds/v2", headers=self.user_headers)
        self.assertEqual(r_v2.status_code, 200)
        v2 = r_v2.json()
        self.assertIn("publications", v2)
        titles = [p["metadata"]["title"] for p in v2["publications"]]
        self.assertIn("Alpha Opus", titles)
        self.assertNotIn("Beta Opus", titles)

        # Quote/XML-attribute escaping in OPDS series self link
        r_inj = self.client.get('/opds/series/foo%22%20bad=%221', headers=self.user_headers)
        self.assertEqual(r_inj.status_code, 200)
        self.assertNotIn('" bad="1"', r_inj.text)
        import xml.etree.ElementTree as ET
        ET.fromstring(r_inj.text)

    def test_04b_opds_timestamps_pagination_authors_v2_and_kindle_http(self):
        from urllib.parse import quote
        from app import kindle, settings

        u, tok = _create_user("opds_polish_user", "user")
        hdrs = {"Authorization": f"Bearer {tok}"}

        b1 = self._upload_pdf(hdrs, "opds1.pdf", _make_pdf_bytes("OPDS Book 1"))
        b2 = self._upload_pdf(hdrs, "opds2.pdf", _make_pdf_bytes("OPDS Book 2"))
        # Multi-author and "Last, First" single author
        self.client.patch(
            f"/api/books/{b1['id']}",
            headers=hdrs,
            json={"authors": "Ada Lovelace, Grace Hopper", "series": "Compute", "series_index": 1},
        )
        self.client.patch(
            f"/api/books/{b2['id']}",
            headers=hdrs,
            json={"authors": "Le Guin, Ursula K.", "series": "Compute", "series_index": 2},
        )
        col_id = self.client.post("/api/collections", headers=hdrs, json={"name": "OPDS Col"}).json()["id"]
        self.client.post(f"/api/collections/{col_id}/books", headers=hdrs, json={"book_id": b1["id"]})
        self.client.post(f"/api/collections/{col_id}/books", headers=hdrs, json={"book_id": b2["id"]})
        ss_id = self.client.post(
            "/api/smart-shelves",
            headers=hdrs,
            json={"name": "All PDFs", "rules": {"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "pdf"}]}},
        ).json()["id"]

        # 1. Dynamic timestamps (never hardcoded 2026-01-01T00:00:00Z)
        for path in ("/opds/nav", "/opds", f"/opds/collections/{col_id}"):
            r = self.client.get(path, headers=hdrs)
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("2026-01-01T00:00:00Z", r.text)

        # 2. Sub-feed pagination on collections, smart shelves, series, authors
        for path in (
            f"/opds/collections/{col_id}",
            f"/opds/smart-shelves/{ss_id}",
            "/opds/series/Compute",
        ):
            r_p1 = self.client.get(f"{path}?page=1&size=1", headers=hdrs)
            self.assertEqual(r_p1.status_code, 200)
            self.assertIn('rel="next"', r_p1.text)
            r_p2 = self.client.get(f"{path}?page=2&size=1", headers=hdrs)
            self.assertEqual(r_p2.status_code, 200)
            self.assertIn('rel="previous"', r_p2.text)

        # 3. Multi-author split matches library.split_authors ("Last, First" preserved)
        r_auths = self.client.get("/opds/authors", headers=hdrs)
        self.assertEqual(r_auths.status_code, 200)
        self.assertIn("<title>Ada Lovelace</title>", r_auths.text)
        self.assertIn("<title>Grace Hopper</title>", r_auths.text)
        self.assertIn("<title>Le Guin, Ursula K.</title>", r_auths.text)
        self.assertNotIn("<title>Ada Lovelace, Grace Hopper</title>", r_auths.text)
        r_gh = self.client.get(f"/opds/authors/{quote('Grace Hopper', safe='')}", headers=hdrs)
        self.assertEqual(r_gh.status_code, 200)
        self.assertIn("OPDS Book 1", r_gh.text)
        self.assertNotIn("OPDS Book 2", r_gh.text)

        # 4. OPDS 2.0 native JSON navigation including Smart Shelves
        v2 = self.client.get("/opds/v2", headers=hdrs).json()
        nav = v2["navigation"]
        nav_by_title = {it["title"]: it for it in nav}
        self.assertIn("Smart Shelves", nav_by_title)
        for it in nav:
            self.assertEqual(it["type"], "application/opds+json")
            self.assertTrue(it["href"].startswith("/opds/v2"))
        r_v2_ss = self.client.get("/opds/v2/smart-shelves", headers=hdrs)
        self.assertEqual(r_v2_ss.status_code, 200)
        self.assertIn("All PDFs", str(r_v2_ss.json()["navigation"]))
        r_v2_ss_b = self.client.get(f"/opds/v2/smart-shelves/{ss_id}?page=1&size=1", headers=hdrs)
        self.assertEqual(r_v2_ss_b.status_code, 200)
        self.assertEqual(len(r_v2_ss_b.json()["publications"]), 1)

        # 5. Kindle HTTP edge: GET /api/me exposes kindle_from to non-admins; PATCH device; admin SMTP test
        settings.set("kindle.from", "library-sender@example.com")
        me_res = self.client.get("/api/me", headers=hdrs).json()
        self.assertEqual(me_res["kindle_from"], "library-sender@example.com")

        devs = self.client.post(
            "/api/kindle/devices",
            headers=hdrs,
            json={"label": "Old PW", "email": "opds_pw@kindle.com"},
        ).json()
        did = devs[0]["id"]
        patched = self.client.patch(
            f"/api/kindle/devices/{did}",
            headers=hdrs,
            json={"label": "New PW", "is_default": True},
        )
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()[0]["label"], "New PW")
        self.assertEqual(patched.json()[0]["is_default"], 1)

        # Non-admin denied on SMTP test
        self.assertEqual(
            self.client.post("/api/admin/kindle/test", headers=hdrs, json={"to": "a@example.com"}).status_code,
            403,
        )
        # Admin gets 502 on KindleError and 200 on success
        with mock.patch.object(kindle, "test_smtp", side_effect=kindle.KindleError("smtp down")):
            self.assertEqual(
                self.client.post("/api/admin/kindle/test", headers=self.admin_headers, json={"to": "a@example.com"}).status_code,
                502,
            )
        with mock.patch.object(kindle, "test_smtp", return_value={"ok": True, "to": "a@example.com"}):
            r_ok = self.client.post("/api/admin/kindle/test", headers=self.admin_headers, json={"to": "a@example.com"})
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json(), {"ok": True, "to": "a@example.com"})

    def test_05_koreader_sync(self):
        self.assertEqual(self.client.get("/api/koreader/healthcheck").json(), {"state": "OK"})
        self.assertEqual(self.client.get("/api/koreader/users/auth").status_code, 401)

        tok_res = self.client.post("/api/tokens", headers=self.user_headers, json={"label": "KOReader"}).json()
        raw_key = tok_res["token"]
        ko_headers = {"x-auth-user": self.user["username"], "x-auth-key": raw_key}
        self.assertEqual(self.client.get("/api/koreader/users/auth", headers=ko_headers).json(), {"authorized": "OK"})

        pdf = _make_pdf_bytes("KoReader Novel")
        b = self._upload_pdf(self.user_headers, "ko.pdf", pdf)
        md5_hex = b["md5"]

        r_put = self.client.put(
            "/api/koreader/syncs/progress",
            headers=ko_headers,
            json={
                "document": md5_hex,
                "progress": "/body/DocFragment[3]/p[2]",
                "percentage": 0.42,
                "device": "Kobo Clara",
                "device_id": "kobo-1",
            },
        )
        self.assertEqual(r_put.status_code, 200)
        self.assertIsInstance(r_put.json()["timestamp"], int)

        r_get = self.client.get(f"/api/koreader/syncs/progress/{md5_hex}", headers=ko_headers)
        self.assertEqual(r_get.status_code, 200)
        data = r_get.json()
        self.assertEqual(data["percentage"], 0.42)
        self.assertIsInstance(data["timestamp"], int)

        # Shelf progress synced automatically by md5 match
        book_detail = self.client.get(f"/api/books/{b['id']}", headers=self.user_headers).json()
        self.assertEqual(book_detail["progress_pct"], 42)

    def test_05b_koreader_sync_logs_session_dates_status_cfi_and_scrobble(self):
        tok_res = self.client.post("/api/tokens", headers=self.user_headers, json={"label": "KOReader2"}).json()
        ko_headers = {"x-auth-user": self.user["username"], "x-auth-key": tok_res["token"]}
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        b = self._upload_pdf(self.user_headers, "ko_sess.pdf", _make_pdf_bytes("KoReader Session Novel"))
        sha_upper = b["sha256"].upper()
        b_dnf = self._upload_pdf(self.user_headers, "ko_dnf.pdf", _make_pdf_bytes("KoReader DNF Novel"))
        self.assertEqual(
            self.client.put(f"/api/books/{b_dnf['id']}/meta", headers=self.user_headers, json={"status": "dnf"}).status_code,
            200,
        )

        # Seed existing CFI and baseline progress 12 minutes ago
        with db.conn() as con:
            con.execute(
                """INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at)
                   VALUES(?,?,?,?,datetime('now', '-12 minutes'))""",
                (self.user["id"], b["id"], "epubcfi(/6/8!/4/2)", 15),
            )

        calls = []

        def fake_scrobble(user_id, book, meta):
            calls.append((user_id, book, meta))

        with mock.patch.object(journal_router, "scrobble_to_hardcover", fake_scrobble):
            # Forward progress matched by uppercase sha256: preserves CFI, logs session,
            # transitions None -> reading, auto-fills started_at, scrobbles.
            r1 = self.client.put(
                "/api/koreader/syncs/progress",
                headers=ko_headers,
                json={
                    "document": sha_upper,
                    "progress": "/body/DocFragment[5]/p[1]",
                    "percentage": 0.55,
                    "device": "PocketBook",
                    "device_id": "pb-1",
                },
            )
            self.assertEqual(r1.status_code, 200)

            with db.conn() as con:
                rp = con.execute(
                    "SELECT cfi, pct FROM reading_progress WHERE user_id=? AND book_id=?",
                    (self.user["id"], b["id"]),
                ).fetchone()
                um = con.execute(
                    "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.user["id"], b["id"]),
                ).fetchone()
                sess = con.execute(
                    "SELECT pct_from, pct_to, minutes FROM reading_sessions WHERE user_id=? AND book_id=? ORDER BY id DESC LIMIT 1",
                    (self.user["id"], b["id"]),
                ).fetchone()

            self.assertEqual(rp["pct"], 55)
            self.assertEqual(rp["cfi"], "epubcfi(/6/8!/4/2)")
            self.assertEqual(um["status"], "reading")
            self.assertEqual(um["started_at"], today)
            self.assertIsNone(um["finished_at"])
            self.assertIsNotNone(sess)
            self.assertEqual(sess["pct_from"], 15)
            self.assertEqual(sess["pct_to"], 55)
            self.assertGreater(sess["minutes"], 5.0)
            self.assertLessEqual(sess["minutes"], 30.0)

            # Complete book -> transitions reading -> read, fills finished_at, scrobbles
            r2 = self.client.put(
                "/api/koreader/syncs/progress",
                headers=ko_headers,
                json={
                    "document": b["md5"],
                    "progress": "/body/DocFragment[9]/p[1]",
                    "percentage": 1.0,
                    "device": "PocketBook",
                    "device_id": "pb-1",
                },
            )
            self.assertEqual(r2.status_code, 200)

            # Explicit 'dnf' must not be overwritten by KOReader completion
            r3 = self.client.put(
                "/api/koreader/syncs/progress",
                headers=ko_headers,
                json={
                    "document": b_dnf["md5"],
                    "progress": "",
                    "percentage": 1.0,
                    "device": "PocketBook",
                    "device_id": "pb-1",
                },
            )
            self.assertEqual(r3.status_code, 200)

        with db.conn() as con:
            um_done = con.execute(
                "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.user["id"], b["id"]),
            ).fetchone()
            um_dnf = con.execute(
                "SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.user["id"], b_dnf["id"]),
            ).fetchone()
        self.assertEqual(um_done["status"], "read")
        self.assertEqual(um_done["started_at"], today)
        self.assertEqual(um_done["finished_at"], today)
        self.assertEqual(um_dnf["status"], "dnf")

        stats = self.client.get("/api/stats", headers=self.user_headers).json()
        self.assertGreater(stats["minutes_total"], 0)
        self.assertGreaterEqual(stats["streak_days"], 1)
        goals = self.client.get("/api/goals", headers=self.user_headers).json()
        self.assertGreater(goals["minutes_today"], 0)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2]["status"], "reading")
        self.assertEqual(calls[0][2]["started_at"], today)
        self.assertEqual(calls[1][2]["status"], "read")
        self.assertEqual(calls[1][2]["finished_at"], today)

    def test_05c_koreader_partial_md5_and_backfill(self):
        # Build a valid PDF > 20 KiB so offsets 0, 1024, 4096, 16384 are all sampled
        base_pdf = _make_pdf_bytes("Partial MD5 Book")
        big_pdf = base_pdf + b"\n%" + (b"0123456789abcdef" * 1600)
        expected_md5 = hashlib.md5()
        for off in (0, 1024, 4096, 16384):
            expected_md5.update(big_pdf[off : off + 1024])
        expected_hex = expected_md5.hexdigest()

        tmp_file = _TMP / "partial_md5_sample.pdf"
        tmp_file.write_bytes(big_pdf)
        self.assertEqual(storage.koreader_partial_md5(tmp_file), expected_hex)

        b = self._upload_pdf(self.user_headers, "partial.pdf", big_pdf)
        self.assertEqual(b["koreader_md5"], expected_hex)
        self.assertNotEqual(b["koreader_md5"], b["md5"])

        # Clear koreader_md5 to simulate a pre-migration book, then confirm KOReader sync
        # lazily backfills and matches the book via partial MD5.
        with db.conn() as con:
            con.execute("UPDATE books SET koreader_md5=NULL WHERE id=?", (b["id"],))
        tok_res = self.client.post("/api/tokens", headers=self.user_headers, json={"label": "KO-PMD5"}).json()
        ko_headers = {"x-auth-user": self.user["username"], "x-auth-key": tok_res["token"]}
        r_put = self.client.put(
            "/api/koreader/syncs/progress",
            headers=ko_headers,
            json={"document": expected_hex, "progress": "/body/p[1]", "percentage": 0.61},
        )
        self.assertEqual(r_put.status_code, 200)
        detail = self.client.get(f"/api/books/{b['id']}", headers=self.user_headers).json()
        self.assertEqual(detail["progress_pct"], 61)
        self.assertEqual(detail["koreader_md5"], expected_hex)

    def test_05d_koreader_sync_key_create_guard_conflict_and_bidirectional(self):
        auth.reset_rate_limits()
        # 1. Config initially unconfigured
        cfg0 = self.client.get("/api/koreader/config", headers=self.user_headers)
        self.assertEqual(cfg0.status_code, 200)
        self.assertFalse(cfg0.json()["configured"])
        self.assertEqual(cfg0.json()["username"], self.user["username"])
        self.assertIn("/api/koreader", cfg0.json()["sync_url"])

        # Reject too-short sync key
        self.assertEqual(
            self.client.put("/api/koreader/config", headers=self.user_headers, json={"sync_key": "123"}).status_code,
            422,
        )

        # Save dedicated KOReader sync key (stored strictly as kosync MD5 hash)
        sync_key = "my-dedicated-ko-key"
        expected_ko_md5 = hashlib.md5(sync_key.encode("utf-8")).hexdigest()
        r_save = self.client.put(
            "/api/koreader/config",
            headers=self.user_headers,
            json={"sync_key": sync_key},
        )
        self.assertEqual(r_save.status_code, 200)
        self.assertTrue(r_save.json()["configured"])
        with db.conn() as con:
            urow = con.execute(
                "SELECT koreader_auth_key, password_hash FROM users WHERE id=?",
                (self.user["id"],),
            ).fetchone()
        self.assertEqual(urow["koreader_auth_key"], expected_ko_md5)
        self.assertNotIn(sync_key, urow["koreader_auth_key"])
        self.assertNotEqual(urow["koreader_auth_key"], hashlib.md5(b"secret6").hexdigest())

        # Login password MD5 must NOT authenticate KOReader
        bad_hdrs = {
            "x-auth-user": self.user["username"],
            "x-auth-key": hashlib.md5(b"secret6").hexdigest(),
        }
        self.assertEqual(self.client.get("/api/koreader/users/auth", headers=bad_hdrs).status_code, 401)

        # Dedicated sync key MD5 authenticates (case-insensitive username & hex key)
        auth.reset_rate_limits()
        ko_hdrs = {
            "x-auth-user": self.user["username"].upper(),
            "x-auth-key": expected_ko_md5.upper(),
        }
        self.assertEqual(self.client.get("/api/koreader/users/auth", headers=ko_hdrs).json(), {"authorized": "OK"})

        # POST /users/create rejected cleanly (403) without creating a user
        r_create = self.client.post(
            "/api/koreader/users/create",
            json={"username": "anon_ko_user", "password": "a" * 32},
        )
        self.assertEqual(r_create.status_code, 403)
        with db.conn() as con:
            self.assertIsNone(
                con.execute("SELECT 1 FROM users WHERE username='anon_ko_user'").fetchone()
            )

        # Upload a book and test bidirectional fallback + conflict check
        pdf_bytes = _make_pdf_bytes("Bidirectional KOReader Book")
        b = self._upload_pdf(self.user_headers, "bidir.pdf", pdf_bytes)
        doc_hash = b["koreader_md5"]

        # Web reader sets progress first (no koreader_progress row yet)
        self.assertEqual(
            self.client.put(
                f"/api/books/{b['id']}/progress",
                headers=self.user_headers,
                json={"cfi": "epubcfi(/6/2)", "pct": 37},
            ).status_code,
            200,
        )
        g1 = self.client.get(f"/api/koreader/syncs/progress/{doc_hash}", headers=ko_hdrs).json()
        self.assertAlmostEqual(g1["percentage"], 0.37, places=2)
        self.assertEqual(g1["progress"], "epubcfi(/6/2)")

        # KOReader pushes newer progress with explicit timestamp
        now_ts = int(datetime.now(timezone.utc).timestamp())
        r_newer = self.client.put(
            "/api/koreader/syncs/progress",
            headers=ko_hdrs,
            json={
                "document": doc_hash,
                "progress": "/body/DocFragment[4]/p[1]",
                "percentage": 0.65,
                "device": "Kobo Libra",
                "device_id": "libra-1",
                "timestamp": now_ts + 60,
            },
        )
        self.assertEqual(r_newer.status_code, 200)

        # Stale KOReader push with older timestamp must NOT overwrite newer progress
        r_stale = self.client.put(
            "/api/koreader/syncs/progress",
            headers=ko_hdrs,
            json={
                "document": doc_hash,
                "progress": "/body/DocFragment[1]/p[1]",
                "percentage": 0.12,
                "device": "Old Device",
                "device_id": "old-1",
                "timestamp": now_ts - 3600,
            },
        )
        self.assertEqual(r_stale.status_code, 200)
        g2 = self.client.get(f"/api/koreader/syncs/progress/{doc_hash}", headers=ko_hdrs).json()
        self.assertAlmostEqual(g2["percentage"], 0.65, places=2)
        self.assertEqual(g2["progress"], "/body/DocFragment[4]/p[1]")

        # Newer web progress overrides older koreader_progress on GET
        with db.conn() as con:
            con.execute(
                "UPDATE koreader_progress SET updated_at=datetime('now', '-30 minutes') WHERE user_id=? AND document=?",
                (self.user["id"], doc_hash),
            )
            con.execute(
                "UPDATE reading_progress SET pct=82, cfi='epubcfi(/6/10)', updated_at=datetime('now', '+5 minutes') WHERE user_id=? AND book_id=?",
                (self.user["id"], b["id"]),
            )
        g3 = self.client.get(f"/api/koreader/syncs/progress/{doc_hash}", headers=ko_hdrs).json()
        self.assertAlmostEqual(g3["percentage"], 0.82, places=2)
        self.assertEqual(g3["progress"], "epubcfi(/6/10)")

        # Clearing sync key revokes MD5 access immediately
        self.assertEqual(self.client.delete("/api/koreader/config", headers=self.user_headers).status_code, 200)
        auth.reset_rate_limits()
        self.assertEqual(self.client.get("/api/koreader/users/auth", headers=ko_hdrs).status_code, 401)
        self.assertFalse(self.client.get("/api/koreader/config", headers=self.user_headers).json()["configured"])

    def test_06_reading_goals(self):
        r0 = self.client.get("/api/goals", headers=self.user_headers)
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(r0.json()["yearly_books"], 0)

        r1 = self.client.put(
            "/api/goals",
            headers=self.user_headers,
            json={"yearly_books": 12, "daily_minutes": 30},
        )
        self.assertEqual(r1.status_code, 200)
        g = r1.json()
        self.assertEqual(g["yearly_books"], 12)
        self.assertEqual(g["daily_minutes"], 30)

        r_bad = self.client.put(
            "/api/goals",
            headers=self.user_headers,
            json={"yearly_books": 5, "daily_minutes": 5000},
        )
        self.assertEqual(r_bad.status_code, 422)

        # Stats and goals agree on finished_year: includes manual read this year & deduplicates 100% progress
        from datetime import datetime, timezone
        base_finished = g["finished_year"]
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        b_both = self._upload_pdf(self.user_headers, "goals_both.pdf", _make_pdf_bytes("Goals Both"))
        b_manual = self._upload_pdf(self.user_headers, "goals_manual.pdf", _make_pdf_bytes("Goals Manual"))
        b_old = self._upload_pdf(self.user_headers, "goals_old.pdf", _make_pdf_bytes("Goals Old"))
        self.client.put(f"/api/books/{b_both['id']}/progress", headers=self.user_headers, json={"cfi": "c", "pct": 100})
        self.client.put(
            f"/api/books/{b_both['id']}/meta",
            headers=self.user_headers,
            json={"status": "read", "finished_at": today},
        )
        self.client.put(
            f"/api/books/{b_manual['id']}/meta",
            headers=self.user_headers,
            json={"status": "read", "finished_at": today},
        )
        self.client.put(
            f"/api/books/{b_old['id']}/meta",
            headers=self.user_headers,
            json={"status": "read", "finished_at": "2020-01-15"},
        )
        goals_after = self.client.get("/api/goals", headers=self.user_headers).json()
        stats_after = self.client.get("/api/stats", headers=self.user_headers).json()
        self.assertEqual(goals_after["finished_year"], base_finished + 2)
        self.assertEqual(stats_after["finished_year"], goals_after["finished_year"])
        self.assertEqual(
            goals_after["yearly_pct"],
            min(100, round((goals_after["finished_year"] / 12) * 100)),
        )

    def test_07_ingest_watch_once(self):
        watch_dir = _TMP / "watch-test"
        watch_dir.mkdir(parents=True, exist_ok=True)
        valid_pdf = watch_dir / "dropped.pdf"
        bad_pdf = watch_dir / "spoofed.pdf"
        hidden = watch_dir / ".DS_Store"
        valid_pdf.write_bytes(_make_pdf_bytes("Watched Import"))
        bad_pdf.write_bytes(b"NOT A REAL PDF FILE")
        hidden.write_bytes(b"ignored")

        counts = asyncio.run(ingest_watch.scan_ingest_once(watch_dir, self.user["id"], min_age_sec=0))
        self.assertEqual(counts, {"imported": 1, "duplicates": 0, "failed": 1})
        self.assertFalse(valid_pdf.exists())
        self.assertFalse(bad_pdf.exists())
        self.assertTrue((watch_dir / "_failed" / "spoofed.pdf").exists())
        self.assertTrue(hidden.exists())

        books = self.client.get("/api/books", headers=self.user_headers).json()
        self.assertTrue(any(x["title"] == "Watched Import" for x in books))

    def test_08_replace_book_endpoint_migrates_and_trashes(self):
        pdf1 = _make_pdf_bytes("Replace Original v1")
        pdf2 = _make_pdf_bytes("Replace Revised v2")
        up = self.client.post(
            "/api/books",
            headers=self.user_headers,
            files={"file": ("v1.pdf", pdf1, "application/pdf")},
        )
        self.assertEqual(up.status_code, 200)
        bid1 = up.json()["book"]["id"]

        col = self.client.post(
            "/api/collections",
            headers=self.user_headers,
            json={"name": "Replace Col"},
        ).json()
        self.client.post(
            f"/api/collections/{col['id']}/books",
            headers=self.user_headers,
            json={"book_id": bid1},
        )
        self.client.put(
            f"/api/books/{bid1}/meta",
            headers=self.user_headers,
            json={"status": "reading", "rating": 4.5, "review": "keep me"},
        )
        self.client.post(
            f"/api/books/{bid1}/reads",
            headers=self.user_headers,
            json={"started_at": "2026-01-01", "notes": "first pass"},
        )

        # Identical file replacement is a no-op
        same = self.client.post(
            f"/api/books/{bid1}/replace",
            headers=self.user_headers,
            files={"file": ("v1.pdf", pdf1, "application/pdf")},
        )
        self.assertEqual(same.status_code, 200)
        self.assertIsNone(same.json()["replaced_book_id"])

        # Bad magic bytes rejected cleanly
        bad = self.client.post(
            f"/api/books/{bid1}/replace",
            headers=self.user_headers,
            files={"file": ("bad.pdf", b"NOT A PDF", "application/pdf")},
        )
        self.assertEqual(bad.status_code, 400)

        # Stranger cannot replace user's book
        stranger, stranger_tok = _create_user("repstranger")
        stranger_hdrs = {"Authorization": f"Bearer {stranger_tok}"}
        forbid = self.client.post(
            f"/api/books/{bid1}/replace",
            headers=stranger_hdrs,
            files={"file": ("v2.pdf", pdf2, "application/pdf")},
        )
        self.assertEqual(forbid.status_code, 404)

        # Valid replacement migrates collection, journal meta, and reading log, then trashes bid1
        rep = self.client.post(
            f"/api/books/{bid1}/replace",
            headers=self.user_headers,
            files={"file": ("v2.pdf", pdf2, "application/pdf")},
        )
        self.assertEqual(rep.status_code, 200)
        rdata = rep.json()
        bid2 = rdata["book"]["id"]
        self.assertEqual(rdata["replaced_book_id"], bid1)
        self.assertNotEqual(bid2, bid1)

        b2 = self.client.get(f"/api/books/{bid2}", headers=self.user_headers).json()
        self.assertEqual(b2["status"], "reading")
        self.assertEqual(b2["rating"], 4.5)
        self.assertEqual(b2["review"], "keep me")
        reads = self.client.get(f"/api/books/{bid2}/reads", headers=self.user_headers).json()
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["notes"], "first pass")
        col_books = self.client.get(f"/api/collections/{col['id']}", headers=self.user_headers).json()["books"]
        self.assertEqual([x["id"] for x in col_books], [bid2])
        trash = self.client.get("/api/trash", headers=self.user_headers).json()
        self.assertTrue(any(x["id"] == bid1 for x in trash))

        # Cannot replace an already-trashed book (404) or unsupported ext (400)
        self.assertEqual(
            self.client.post(
                f"/api/books/{bid1}/replace",
                headers=self.user_headers,
                files={"file": ("v3.pdf", pdf2, "application/pdf")},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/books/{bid2}/replace",
                headers=self.user_headers,
                files={"file": ("notes.txt", b"hello", "text/plain")},
            ).status_code,
            400,
        )

        # Even admin cannot replace a shared-only book they do not own in user_books
        self.client.post(
            f"/api/books/{bid2}/share",
            headers=self.user_headers,
            json={"username": self.admin["username"]},
        )
        self.assertEqual(
            self.client.post(
                f"/api/books/{bid2}/replace",
                headers=self.admin_headers,
                files={"file": ("adm.pdf", pdf1, "application/pdf")},
            ).status_code,
            404,
        )

        # Replace onto a book that already has partial user_book_meta: merges missing fields & reread_count
        pdf3 = _make_pdf_bytes("Replace Target Three")
        up3 = self.client.post(
            "/api/books",
            headers=self.user_headers,
            files={"file": ("v3.pdf", pdf3, "application/pdf")},
        )
        bid3 = up3.json()["book"]["id"]
        self.client.put(
            f"/api/books/{bid3}/meta",
            headers=self.user_headers,
            json={"status": "want", "reread_count": 2},
        )
        rep3 = self.client.post(
            f"/api/books/{bid2}/replace",
            headers=self.user_headers,
            files={"file": ("v3.pdf", pdf3, "application/pdf")},
        )
        self.assertEqual(rep3.status_code, 200)
        b3 = self.client.get(f"/api/books/{bid3}", headers=self.user_headers).json()
        self.assertEqual(b3["status"], "want")  # preserved existing status
        self.assertEqual(b3["rating"], 4.5)  # merged missing rating from bid2
        self.assertEqual(b3["review"], "keep me")  # merged missing review from bid2
        self.assertEqual(b3["reread_count"], 2)  # preserved/summed reread_count
        self.assertEqual(len(self.client.get(f"/api/books/{bid3}/reads", headers=self.user_headers).json()), 1)

    def test_12_review_fixes_koreader_and_ops(self):
        import os
        import time
        from datetime import datetime, timezone
        from app import ingest_watch, services

        # KOReader converts explicit non-UTC offset timestamps in reading_progress to UTC
        b_ko = self._upload_pdf(self.user_headers, "ko-tz.pdf", _make_pdf_bytes("KO TZ"))
        with db.conn() as con:
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at) VALUES(?, ?, 'p1', 42, '2026-05-01T12:00:00+02:00')",
                (self.user["id"], b_ko["id"]),
            )
        expected_ts = int(datetime(2026, 5, 1, 10, 0, 0, tzinfo=timezone.utc).timestamp())
        tok_ko = self.client.post("/api/tokens", headers=self.user_headers, json={"label": "KO-TZ"}).json()["token"]
        r_ko_get = self.client.get(
            f"/api/koreader/syncs/progress/{b_ko['md5']}",
            headers={"x-auth-user": self.user["username"], "x-auth-key": tok_ko},
        )
        self.assertEqual(r_ko_get.status_code, 200)
        self.assertEqual(r_ko_get.json()["timestamp"], expected_ts)

        # KOReader rejects whitespace-only sync_key
        r_ws = self.client.put("/api/koreader/config", headers=self.user_headers, json={"sync_key": "      "})
        self.assertEqual(r_ws.status_code, 422)

        # Ops diagnostics counts waiting_quota and processing jobs
        with db.conn() as con:
            con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, source, status) VALUES(?, 'wq1', 'WQ', 'zlibrary', 'waiting_quota')",
                (self.user["id"],),
            )
            con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, source, status) VALUES(?, 'pr1', 'PR', 'zlibrary', 'processing')",
                (self.user["id"],),
            )
        diag = self.client.get("/api/admin/diagnostics", headers=self.admin_headers)
        self.assertEqual(diag.status_code, 200)
        self.assertGreaterEqual(diag.json()["workers"]["download_queued"], 2)

        # Audit log escapes SQL LIKE wildcards
        services.log_audit(self.admin, "test.wildcard", "t_100%", "literal percent")
        services.log_audit(self.admin, "test.other", "tx100z", "no wildcard")
        r_aud = self.client.get("/api/admin/audit?q=t_100%25", headers=self.admin_headers)
        self.assertEqual(r_aud.status_code, 200)
        targets = [x["target"] for x in r_aud.json()]
        self.assertIn("t_100%", targets)
        self.assertNotIn("tx100z", targets)

        # GC does not delete recently quarantined ingest/_failed/ files (5 min grace is too short)
        # and keeps book + .err.json sidecar paired together.
        failed_dir = ingest_watch.ingest_dir_path() / "_failed"
        failed_dir.mkdir(parents=True, exist_ok=True)
        book_f = failed_dir / "pair.epub"
        err_f = failed_dir / "pair.epub.err.json"
        book_f.write_bytes(b"broken")
        err_f.write_text('{"error":"bad"}', encoding="utf-8")
        # Make book 10 days old, sidecar 1 hour old -> pair must stay together!
        old_t = time.time() - 10 * 86400
        fresh_t = time.time() - 3600
        os.utime(book_f, (old_t, old_t))
        os.utime(err_f, (fresh_t, fresh_t))
        gc_res = self.client.post("/api/admin/gc?dry_run=false", headers=self.admin_headers)
        self.assertEqual(gc_res.status_code, 200)
        self.assertTrue(book_f.exists(), "quarantined file paired with recent .err.json must not be deleted")
        self.assertTrue(err_f.exists(), "quarantined .err.json must remain")
        # Now age both past 7 days -> both deleted together
        os.utime(err_f, (old_t, old_t))
        gc_res2 = self.client.post("/api/admin/gc?dry_run=false", headers=self.admin_headers)
        self.assertEqual(gc_res2.status_code, 200)
        self.assertFalse(book_f.exists())
        self.assertFalse(err_f.exists())


if __name__ == "__main__":
    unittest.main()
