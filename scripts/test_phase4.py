#!/usr/bin/env python3
"""Offline tests for Phase 4 architecture, ops, trash, OPDS, KOReader, goals, and ingest watcher."""
import asyncio
import hashlib
import os
import pathlib
import sys
import tempfile
import unittest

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

    def test_07_ingest_watch_once(self):
        watch_dir = _TMP / "watch-test"
        watch_dir.mkdir(parents=True, exist_ok=True)
        valid_pdf = watch_dir / "dropped.pdf"
        bad_pdf = watch_dir / "spoofed.pdf"
        hidden = watch_dir / ".DS_Store"
        valid_pdf.write_bytes(_make_pdf_bytes("Watched Import"))
        bad_pdf.write_bytes(b"NOT A REAL PDF FILE")
        hidden.write_bytes(b"ignored")

        counts = asyncio.run(ingest_watch.scan_ingest_once(watch_dir, self.user["id"], main._ingest, min_age_sec=0))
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


if __name__ == "__main__":
    unittest.main()
