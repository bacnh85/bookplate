#!/usr/bin/env python3
"""Behavioral tests for the shared Book Source seam and generic quota handling.

Run: .venv/bin/python scripts/test_book_source_seam.py
"""
import asyncio
from datetime import datetime, timedelta, timezone
import os
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DATA = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-seam-test-"))
os.environ["BOOKPLATE_DATA_DIR"] = str(TMP_DATA)

from unittest import mock

from app import db, main, metadata, webfetch  # noqa: E402
import app.sources as sources  # noqa: E402


class TestSourceQuotaExhausted(unittest.TestCase):
    def test_subclass_and_reset_at_normalization(self):
        self.assertIn("SourceQuotaExhausted", sources.__all__)
        err_default = sources.SourceQuotaExhausted()
        self.assertIsInstance(err_default, sources.SourceUnavailable)
        self.assertEqual(str(err_default), "quota exhausted")
        self.assertIsNone(err_default.reset_at)

        err_empty = sources.SourceQuotaExhausted("hit limit", reset_at="")
        self.assertEqual(str(err_empty), "hit limit")
        self.assertIsNone(err_empty.reset_at)

        err_ts = sources.SourceQuotaExhausted("wait", reset_at="2099-01-02 03:04:05")
        self.assertEqual(err_ts.reset_at, "2099-01-02 03:04:05")


class TestParseSize(unittest.TestCase):
    def test_exported_and_valid_units(self):
        self.assertIn("parse_size", sources.__all__)
        self.assertEqual(sources.parse_size("512 B"), 512)
        self.assertEqual(sources.parse_size("10 kB"), 10_000)
        self.assertEqual(sources.parse_size("1.8 MB"), 1_800_000)
        self.assertEqual(sources.parse_size("2 GB"), 2_000_000_000)
        self.assertEqual(sources.parse_size("1.5 TB"), 1_500_000_000_000)

    def test_case_insensitive_and_whitespace(self):
        self.assertEqual(sources.parse_size("  3.5kb "), 3_500)
        self.assertEqual(sources.parse_size("4mb"), 4_000_000)
        self.assertEqual(sources.parse_size("1 gb"), 1_000_000_000)
        self.assertEqual(sources.parse_size("2 tb"), 2_000_000_000_000)
        self.assertEqual(sources.parse_size("42b"), 42)

    def test_empty_none_and_malformed(self):
        for bad in ("", "   ", None, "1.2.3 MB", "unknown", "12 MiB", "MB", ".. kB"):
            self.assertIsNone(sources.parse_size(bad), f"expected None for {bad!r}")


class _FakeQuotaSource(sources.BookSource):
    id = "fake_quota"
    label = "Fake Quota Source"
    badge = "FQ"
    book_source_tag = "fake_quota"
    has_quota = True

    def __init__(self, err: Exception) -> None:
        self._err = err
        self.received_expected_size: list[int | None] = []

    @property
    def enabled(self) -> bool:
        return True

    def validate_id(self, book_id: str) -> str:
        return book_id

    async def search_page(self, q, count=20, page=1, ext="", lang=""):
        return {"results": [], "page": page, "total_pages": 1, "has_more": False}

    async def download(self, book_id, on_progress=None, expected_size=None):
        self.received_expected_size.append(expected_size)
        raise self._err


class TestWorkerQuotaExhausted(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.conn() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO users(id, username, role) VALUES(1, 'seam_user', 'user')"
            )
            _ = cur
        self.addCleanup(lambda: main.registry._sources.pop("fake_quota", None))

    def _insert_job(self, zlib_id: str, size_text: str = "2.5 MB", attempts: int = 1) -> dict:
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO download_jobs"
                "(user_id, zlib_id, title, ext, size_text, source, status, attempts, bytes_done, bytes_total) "
                "VALUES(1, ?, 'Quota Book', 'epub', ?, 'fake_quota', 'downloading', ?, 1234, 5678)",
                (zlib_id, size_text, attempts),
            )
            row = con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def _fetch_job(self, job_id: int) -> dict:
        with db.conn() as con:
            return dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (job_id,)).fetchone())

    def test_future_reset_at_pauses_job_without_incrementing_attempts(self):
        future = "2099-05-06 07:08:09"
        long_msg = "quota exceeded: " + ("x" * 400)
        fake = _FakeQuotaSource(sources.SourceQuotaExhausted(long_msg, reset_at=future))
        main.registry.register(fake)
        job = self._insert_job("bk-future", size_text="2.5 MB", attempts=1)

        asyncio.run(main._run_job(job))

        after = self._fetch_job(job["id"])
        self.assertEqual(fake.received_expected_size, [2_500_000])
        self.assertEqual(after["status"], "waiting_quota")
        self.assertEqual(after["next_attempt_at"], future)
        self.assertEqual(after["attempts"], 1)
        self.assertEqual(after["error"], long_msg[:300])
        self.assertIsNone(after["bytes_done"])
        self.assertIsNone(after["bytes_total"])

    def test_past_reset_at_clamps_to_now(self):
        past = "2000-01-01 00:00:00"
        fake = _FakeQuotaSource(sources.SourceQuotaExhausted("daily cap hit", reset_at=past))
        main.registry.register(fake)
        job = self._insert_job("bk-past", attempts=0)

        before = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        asyncio.run(main._run_job(job))
        after_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        after = self._fetch_job(job["id"])
        self.assertEqual(after["status"], "waiting_quota")
        self.assertGreaterEqual(after["next_attempt_at"], before)
        self.assertLessEqual(after["next_attempt_at"], after_ts)
        self.assertEqual(after["attempts"], 0)
        self.assertEqual(after["error"], "daily cap hit")
        self.assertIsNone(after["bytes_done"])
        self.assertIsNone(after["bytes_total"])

    def test_missing_reset_at_uses_quota_recheck_interval(self):
        fake = _FakeQuotaSource(sources.SourceQuotaExhausted("no reset hint", reset_at=None))
        main.registry.register(fake)
        job = self._insert_job("bk-none", size_text="1.2.3 MB", attempts=2)

        before = (datetime.now(timezone.utc) + timedelta(minutes=main.QUOTA_RECHECK_MIN)).strftime("%Y-%m-%d %H:%M:%S")
        asyncio.run(main._run_job(job))
        after_ts = (datetime.now(timezone.utc) + timedelta(minutes=main.QUOTA_RECHECK_MIN)).strftime("%Y-%m-%d %H:%M:%S")

        after = self._fetch_job(job["id"])
        self.assertEqual(fake.received_expected_size, [None])
        self.assertEqual(after["status"], "waiting_quota")
        self.assertGreaterEqual(after["next_attempt_at"], before)
        self.assertLessEqual(after["next_attempt_at"], after_ts)
        self.assertEqual(after["attempts"], 2)
        self.assertEqual(after["error"], "no reset hint")
        self.assertIsNone(after["bytes_done"])
        self.assertIsNone(after["bytes_total"])


class _FakeCoverSource(sources.BookSource):
    id = "fake_cover"
    label = "Fake Cover Source"
    badge = "FC"
    book_source_tag = "fake_cover"
    has_quota = False

    @property
    def enabled(self) -> bool:
        return True

    def validate_id(self, book_id: str) -> str:
        return book_id

    async def search_page(self, q, count=20, page=1, ext="", lang=""):
        return {"results": [], "page": page, "total_pages": 1, "has_more": False}

    async def download(self, book_id, on_progress=None, expected_size=None):
        raise NotImplementedError


class TestBookSourceFetchCover(unittest.TestCase):
    def test_default_fetch_cover_uses_webfetch_and_public_image_kind(self):
        src = _FakeCoverSource()
        fake_png = b"\x89PNG\r\n\x1a\n" + b"payload"
        with mock.patch.object(webfetch, "fetch_bytes", mock.AsyncMock(return_value=fake_png)) as m_fetch:
            got = asyncio.run(src.fetch_cover("  https://covers.example/book.png  "))
        m_fetch.assert_awaited_once_with(
            "https://covers.example/book.png",
            max_bytes=webfetch.MAX_COVER_BYTES,
        )
        self.assertEqual(got, (fake_png, "png"))
        self.assertEqual(metadata.image_kind(fake_png), "png")

    def test_default_fetch_cover_rejects_empty_url_missing_body_and_non_image(self):
        src = _FakeCoverSource()
        with mock.patch.object(webfetch, "fetch_bytes", mock.AsyncMock()) as m_fetch:
            self.assertIsNone(asyncio.run(src.fetch_cover("   ")))
            m_fetch.assert_not_awaited()

        with mock.patch.object(webfetch, "fetch_bytes", mock.AsyncMock(return_value=None)):
            self.assertIsNone(asyncio.run(src.fetch_cover("https://covers.example/missing.jpg")))

        with mock.patch.object(webfetch, "fetch_bytes", mock.AsyncMock(return_value=b"<html>nope</html>")):
            self.assertIsNone(asyncio.run(src.fetch_cover("https://covers.example/html")))

    def test_libgen_fetch_cover_rotates_mirrors_and_validates_with_image_kind(self):
        from app import settings
        from app.sources.libgen import LibGenSource

        src = LibGenSource()
        fake_jpg = b"\xff\xd8\xff\xe0" + b"jpegdata"
        calls: list[tuple[str, str]] = []

        async def fake_fetch(url, max_bytes=None, headers=None, allowed_hosts=None):
            calls.append((url, (headers or {}).get("Referer", "")))
            if url.startswith("https://m1.example/"):
                return None
            if url.startswith("https://m2.example/"):
                return fake_jpg, {"url": url, "content_disposition": ""}
            return None

        settings.set("libgen.enabled", "1")
        settings.set("libgen.mirrors", "https://m1.example, https://m2.example")
        with mock.patch("app.sources.libgen.fetch_bytes_with_meta", side_effect=fake_fetch):
            got = asyncio.run(src.fetch_cover("https://m1.example/covers/99.jpg"))

        self.assertEqual(got, (fake_jpg, "jpg"))
        self.assertEqual(
            calls,
            [
                ("https://m1.example/covers/99.jpg", "https://m1.example/"),
                ("https://m2.example/covers/99.jpg", "https://m2.example/"),
            ],
        )

    def test_run_job_delegates_cover_fetch_through_adapter_and_validates_format(self):
        fake_jpg = b"\xff\xd8\xff\xe0" + b"jpegdata"
        cover_calls: list[tuple[str, bool]] = []

        class _DownloadingCoverSource(sources.BookSource):
            id = "fake_dl_cover"
            label = "Fake DL Cover Source"
            badge = "FD"
            book_source_tag = "fake_dl_cover"
            has_quota = False

            def __init__(self, payload: bytes, filename: str) -> None:
                self._payload = payload
                self._filename = filename

            @property
            def enabled(self) -> bool:
                return True

            def validate_id(self, book_id: str) -> str:
                return book_id

            async def search_page(self, q, count=20, page=1, ext="", lang=""):
                return {"results": [], "page": page, "total_pages": 1, "has_more": False}

            async def download(self, book_id, on_progress=None, expected_size=None):
                return self._payload, {"_filename": self._filename}

            async def fetch_cover(self, url: str, prefer_full: bool = False):
                cover_calls.append((url, prefer_full))
                return fake_jpg, "jpg"

        db.init()
        with db.conn() as con:
            con.execute("INSERT OR IGNORE INTO users(id, username, role) VALUES(1, 'seam_user', 'user')")
            cur = con.execute(
                "INSERT INTO download_jobs"
                "(user_id, zlib_id, title, authors, ext, cover_url, source, status) "
                "VALUES(1, 'cov-1', 'Cover Book', 'Auth', 'epub', 'https://src.example/c.jpg', 'fake_dl_cover', 'downloading')"
            )
            job_ok = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone())
            cur2 = con.execute(
                "INSERT INTO download_jobs"
                "(user_id, zlib_id, title, authors, ext, source, status) "
                "VALUES(1, 'cov-bad', 'Bad Magic', 'Auth', 'pdf', 'fake_dl_cover', 'downloading')"
            )
            job_bad = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur2.lastrowid,)).fetchone())

        self.addCleanup(lambda: main.registry._sources.pop("fake_dl_cover", None))

        async def _fake_meta(_path, _orig):
            return {
                "title": "Cover Book", "authors": "Auth", "isbn": "", "language": "en",
                "categories": "", "description": "", "year": None, "series": None,
                "series_index": None, "cover": None, "cover_ext": None,
            }

        main.registry.register(_DownloadingCoverSource(b"PK\x03\x04epub-bytes", "CoverBook.epub"))
        with mock.patch.object(metadata, "build_metadata", side_effect=_fake_meta):
            asyncio.run(main._run_job(job_ok))

        with db.conn() as con:
            after_ok = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (job_ok["id"],)).fetchone())
            book = dict(con.execute("SELECT * FROM books WHERE zlib_id='cov-1'").fetchone())
        self.assertEqual(after_ok["status"], "done")
        self.assertEqual(cover_calls, [("https://src.example/c.jpg", True)])
        self.assertEqual(book["cover_ext"], "jpg")
        self.assertEqual(book["source"], "fake_dl_cover")

        # Bad magic bytes preserve readable worker error message
        main.registry.register(_DownloadingCoverSource(b"not a pdf", "Fake.pdf"))
        asyncio.run(main._run_job(job_bad))
        with db.conn() as con:
            after_bad = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (job_bad["id"],)).fetchone())
        self.assertEqual(after_bad["status"], "failed")
        self.assertEqual(after_bad["error"], "downloaded file does not match expected format 'pdf'")

    def test_run_job_libgen_non_mirror_cover_falls_back_but_mirror_does_not(self):
        from app import ingestion, settings

        fake_jpg = b"\xff\xd8\xff\xe0" + b"jpegdata"
        settings.set("libgen.enabled", "1")
        settings.set("libgen.mirrors", "https://m1.example")

        lg = main.registry.get("libgen")
        self.assertIsNotNone(lg)
        db.init()
        with db.conn() as con:
            con.execute("INSERT OR IGNORE INTO users(id, username, role) VALUES(1, 'seam_user', 'user')")
            cur_ext = con.execute(
                "INSERT INTO download_jobs"
                "(user_id, zlib_id, title, authors, ext, cover_url, source, status) "
                "VALUES(1, 'lg-ext-1', 'Ext Cover', 'Auth', 'epub', 'https://covers.openlibrary.org/b/id/1.jpg', 'libgen', 'downloading')"
            )
            job_ext = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur_ext.lastrowid,)).fetchone())
            cur_mir = con.execute(
                "INSERT INTO download_jobs"
                "(user_id, zlib_id, title, authors, ext, cover_url, source, status) "
                "VALUES(1, 'lg-mir-1', 'Mir Cover', 'Auth', 'epub', 'https://m1.example/covers/99.jpg', 'libgen', 'downloading')"
            )
            job_mir = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur_mir.lastrowid,)).fetchone())

        async def _fake_meta(_path, orig):
            return {
                "title": orig, "authors": "Auth", "isbn": "", "language": "en",
                "categories": "", "description": "", "year": None, "series": None,
                "series_index": None, "cover": None, "cover_ext": None,
            }

        # Non-mirror cover URL: LibGen rejects it, worker falls back to default_cover_fetcher
        default_mock = mock.AsyncMock(return_value=(fake_jpg, "jpg"))
        with (
            mock.patch.object(lg, "download", mock.AsyncMock(return_value=(b"PK\x03\x04ext-epub", {"_filename": "Ext.epub"}))),
            mock.patch.object(metadata, "build_metadata", side_effect=_fake_meta),
            mock.patch.object(ingestion, "default_cover_fetcher", default_mock),
        ):
            asyncio.run(main._run_job(job_ext))

        default_mock.assert_awaited_once_with("https://covers.openlibrary.org/b/id/1.jpg")
        with db.conn() as con:
            after_ext = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (job_ext["id"],)).fetchone())
            book_ext = dict(con.execute("SELECT * FROM books WHERE zlib_id='lg-ext-1'").fetchone())
        self.assertEqual(after_ext["status"], "done")
        self.assertEqual(book_ext["cover_ext"], "jpg")

        # Mirror cover URL that fails mirror fetch: must NOT double-fetch via default_cover_fetcher
        default_mock.reset_mock()
        with (
            mock.patch.object(lg, "download", mock.AsyncMock(return_value=(b"PK\x03\x04mir-epub", {"_filename": "Mir.epub"}))),
            mock.patch.object(metadata, "build_metadata", side_effect=_fake_meta),
            mock.patch("app.sources.libgen.fetch_bytes_with_meta", mock.AsyncMock(return_value=None)),
            mock.patch.object(ingestion, "default_cover_fetcher", default_mock),
        ):
            asyncio.run(main._run_job(job_mir))

        default_mock.assert_not_awaited()
        with db.conn() as con:
            after_mir = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (job_mir["id"],)).fetchone())
            book_mir = dict(con.execute("SELECT * FROM books WHERE zlib_id='lg-mir-1'").fetchone())
        self.assertEqual(after_mir["status"], "done")
        self.assertEqual(book_mir["cover_ext"], "svg")

    def test_store_search_matches_uploaded_books_via_shelf_matcher(self):
        from fastapi.testclient import TestClient

        db.init()
        with db.conn() as con:
            uid = con.execute(
                "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
                ("sm_user", "unused", "user", "active"),
            ).lastrowid
            b_isbn = con.execute(
                "INSERT INTO books(sha256, ext, size, title, norm_title, authors, isbn, source, added_by) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("e" * 64, "epub", 100, "Dune", "dune", "Frank Herbert", "9780441172719", "upload", uid),
            ).lastrowid
            b_ta = con.execute(
                "INSERT INTO books(sha256, ext, size, title, norm_title, authors, isbn, source, added_by) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                ("f" * 64, "epub", 100, "The Hobbit (Illustrated)", "the hobbit", "Tolkien, J.R.R.", "", "upload", uid),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?),(?,?)", (uid, b_isbn, uid, b_ta))

        fake_results = [
            {"id": "z-999", "name": "Dune", "authors": "F. Herbert", "isbn": "0441172717", "source": "zlibrary"},
            {"id": "a" * 32, "name": "The Hobbit", "authors": "J.R.R. Tolkien", "isbn": "", "source": "libgen"},
            {"id": "z-000", "name": "Foundation", "authors": "Isaac Asimov", "isbn": "9780553293357", "source": "zlibrary"},
        ]

        main.app.dependency_overrides[main.UserDep.dependency] = lambda: {"id": uid, "username": "sm_user", "role": "user", "status": "active"}
        try:
            with mock.patch.object(
                main.registry,
                "search_all",
                mock.AsyncMock(return_value={"results": fake_results, "page": 1, "total_pages": 1, "has_more": False, "errors": {}, "sources_searched": ["zlibrary", "libgen"]}),
            ):
                client = TestClient(main.app)
                resp = client.get("/api/sources/search?q=test")
                self.assertEqual(resp.status_code, 200)
                rows = resp.json()["results"]
        finally:
            main.app.dependency_overrides.pop(main.UserDep.dependency, None)

        self.assertTrue(rows[0]["in_library"])
        self.assertEqual(rows[0]["book_id"], b_isbn)
        self.assertTrue(rows[1]["in_library"])
        self.assertEqual(rows[1]["book_id"], b_ta)
        self.assertFalse(rows[2].get("in_library"))

    def test_libgen_cover_proxy_forwards_prefer_full_and_queue_bulk_routes(self):
        from fastapi.testclient import TestClient

        db.init()
        with db.conn() as con:
            uid = con.execute(
                "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
                ("q_route_user", "unused", "user", "active"),
            ).lastrowid
        user = {"id": uid, "username": "q_route_user", "role": "user", "status": "active"}
        main.app.dependency_overrides[main.UserDep.dependency] = lambda: user
        try:
            client = TestClient(main.app)
            fake_jpg = b"\xff\xd8\xff\xe0" + b"0" * 16
            fetch_mock = mock.AsyncMock(return_value=(fake_jpg, "jpg"))
            with mock.patch.object(main.libgen_source, "fetch_cover", fetch_mock):
                r = client.get("/api/sources/libgen/cover?url=https://libgen.li/covers/1/a_small.jpg&full=1")
                self.assertEqual(r.status_code, 200)
            fetch_mock.assert_awaited_once_with("https://libgen.li/covers/1/a_small.jpg", prefer_full=True)

            # Enqueue, cancel, retry-failed, clear via HTTP routes
            q1 = client.post("/api/sources/zlibrary/queue", json={"id": "c1", "name": "Cancel Me"}).json()
            c_res = client.post(f"/api/sources/queue/{q1['id']}/cancel")
            self.assertEqual(c_res.status_code, 200)
            self.assertEqual(c_res.json()["status"], "canceled")
            # Clear canceled
            clr = client.delete("/api/sources/queue?status=canceled")
            self.assertEqual(clr.status_code, 200)
            self.assertEqual(clr.json()["deleted"], 1)
            # Retry all failed
            q2 = client.post("/api/sources/zlibrary/queue", json={"id": "f1", "name": "Fail Me"}).json()
            with db.conn() as con:
                con.execute("UPDATE download_jobs SET status='failed', error='boom', attempts=3 WHERE id=?", (q2["id"],))
            rf = client.post("/api/sources/queue/retry-failed")
            self.assertEqual(rf.status_code, 200)
            self.assertEqual(rf.json()["retried"], 1)
        finally:
            main.app.dependency_overrides.pop(main.UserDep.dependency, None)

        # ZlibAccountPatch accepts ord
        patch = main.ZlibAccountPatch(ord=3)
        self.assertEqual(patch.ord, 3)

    def test_canceled_job_skips_ingest_and_keeps_canceled_status(self):
        from app import ingestion

        db.init()
        with db.conn() as con:
            con.execute("INSERT OR IGNORE INTO users(id, username, role) VALUES(1, 'seam_user', 'user')")
            cur = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, ext, source, status) "
                "VALUES(1, 'cancel-run-1', 'Abort Book', 'epub', 'zlibrary', 'downloading')"
            )
            job = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone())

        async def _slow_dl(*_a, **_kw):
            with db.conn() as con:
                con.execute("UPDATE download_jobs SET status='canceled' WHERE id=?", (job["id"],))
            return b"PK\x03\x04epub", {"_filename": "Abort.epub"}

        ingest_mock = mock.AsyncMock()
        with (
            mock.patch.object(main.zlib_source, "download", _slow_dl),
            mock.patch.object(ingestion, "ingest_bytes", ingest_mock),
        ):
            asyncio.run(main._run_job(job))

        ingest_mock.assert_not_awaited()
        with db.conn() as con:
            after = con.execute("SELECT status FROM download_jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(after["status"], "canceled")


if __name__ == "__main__":
    unittest.main()
