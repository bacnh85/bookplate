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

from app import db, main  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
