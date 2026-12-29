#!/usr/bin/env python3
"""Direct domain-layer tests for app.download_queue and app.kindle (zero FastAPI dependency).

Run: .venv/bin/python scripts/test_queue_and_kindle_domain.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-queue-kindle-domain-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"
db.init()

from app import errors, services  # noqa: E402
from app.storage import book_path, cover_path  # noqa: E402


def _reset():
    with db.conn() as con:
        for tbl in (
            "download_jobs",
            "kindle_devices",
            "user_books",
            "books",
            "users",
        ):
            con.execute(f"DELETE FROM {tbl}")


def _mk_user(username: str) -> dict:
    with db.conn() as con:
        uid = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, services.hash_password("secret6"), "user", "active"),
        ).lastrowid
    return {"id": uid, "username": username, "role": "user", "status": "active"}


class DownloadQueueDomainImportTest(unittest.TestCase):
    def test_no_fastapi_imported_by_download_queue(self):
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        code = (
            "import sys; "
            f"sys.path.insert(0, {repo!r}); "
            "import app.download_queue; "
            "assert 'fastapi' not in sys.modules, 'fastapi was imported!'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class DownloadQueueDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")

    def tearDown(self):
        _reset()

    def test_check_queue_ext_and_pack_job_meta(self):
        from app import download_queue

        self.assertEqual(download_queue.check_queue_ext(""), "")
        self.assertEqual(download_queue.check_queue_ext("  EPUB "), "epub")
        with self.assertRaises(errors.ValidationError):
            download_queue.check_queue_ext("exe")

        self.assertEqual(download_queue.pack_job_meta(), "")
        packed = download_queue.pack_job_meta(
            isbn=" 9780441172719 ",
            year="1965",
            language="English",
            publisher="Ace",
            description="x" * 1200,
        )
        meta = json.loads(packed)
        self.assertEqual(meta["isbn"], "9780441172719")
        self.assertEqual(meta["year"], "1965")
        self.assertEqual(meta["language"], "English")
        self.assertEqual(meta["publisher"], "Ace")
        self.assertEqual(len(meta["description"]), 1000)

    def test_enqueue_list_retry_remove_and_isolation(self):
        from app import download_queue

        # Unknown source -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            download_queue.enqueue_for_source(self.alice["id"], "nope", book_id="123")

        # Invalid id / ext -> ValidationError
        with self.assertRaises(errors.ValidationError):
            download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="not-md5")
        with self.assertRaises(errors.ValidationError):
            download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="-flag")
        md5 = "ab" * 16
        with self.assertRaises(errors.ValidationError):
            download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id=md5, extension="djvu")

        # Enqueue persists job and meta_json
        job = download_queue.enqueue_for_source(
            self.alice["id"],
            "libgen",
            book_id=md5,
            name="Dune",
            authors="Frank Herbert",
            extension="EPUB",
            isbn="9780441172719",
            year="1965",
        )
        self.assertEqual(job["source"], "libgen")
        self.assertEqual(job["ext"], "epub")
        self.assertEqual(json.loads(job["meta_json"])["isbn"], "9780441172719")

        # Duplicate enqueue returns existing job without overwriting active job
        dup = download_queue.enqueue_for_source(
            self.alice["id"], "libgen", book_id=md5, name="Changed"
        )
        self.assertEqual(dup["id"], job["id"])
        self.assertEqual(dup["title"], "Dune")

        # Enqueueing same id with a different registered source updates non-active job
        requeued = download_queue.enqueue_for_source(
            self.alice["id"], "zlibrary", book_id="42", name="ZBook"
        )
        self.assertEqual(requeued["source"], "zlibrary")

        # Force-mark libgen job as from an unknown retired source and re-enqueue -> resets to queued
        with db.conn() as con:
            con.execute(
                "UPDATE download_jobs SET source='annas', status='failed', error='boom', attempts=3 WHERE id=?",
                (job["id"],),
            )
        repaired = download_queue.enqueue_for_source(
            self.alice["id"], "libgen", book_id=md5, name="Dune Fixed", extension="epub"
        )
        self.assertEqual(repaired["source"], "libgen")
        self.assertEqual(repaired["status"], "queued")
        self.assertEqual(repaired["attempts"], 0)
        self.assertEqual(repaired["title"], "Dune Fixed")

        # in_library cross-check by md5 (only visible non-trashed books)
        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, md5, added_by) VALUES(?,?,?,?,?,?)",
                ("s" * 64, "epub", 100, "Dune", md5, self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], bid))

        alice_jobs = download_queue.list_queue(self.alice["id"])
        self.assertEqual(len(alice_jobs), 2)
        libgen_row = next(j for j in alice_jobs if j["id"] == job["id"])
        self.assertEqual(libgen_row["in_library"], 1)
        self.assertEqual(libgen_row["book_id"], bid)
        self.assertEqual(download_queue.list_queue(self.bob["id"]), [])

        # Retry rules: only failed jobs can be retried; user isolation enforced
        with self.assertRaises(errors.ValidationError):
            download_queue.retry_queue_job(self.alice["id"], job["id"])
        with self.assertRaises(errors.NotFoundError):
            download_queue.retry_queue_job(self.bob["id"], job["id"])

        with db.conn() as con:
            con.execute(
                "UPDATE download_jobs SET status='failed', error='timeout', attempts=3 WHERE id=?",
                (job["id"],),
            )
        self.assertEqual(download_queue.retry_queue_job(self.alice["id"], job["id"]), {"ok": True})
        after_retry = next(j for j in download_queue.list_queue(self.alice["id"]) if j["id"] == job["id"])
        self.assertEqual(after_retry["status"], "queued")
        self.assertEqual(after_retry["attempts"], 0)
        self.assertEqual(after_retry["error"], "")

        # Remove rules: cannot remove downloading/processing; user isolation enforced
        with db.conn() as con:
            con.execute("UPDATE download_jobs SET status='downloading' WHERE id=?", (job["id"],))
        with self.assertRaises(errors.ConflictError) as cm:
            download_queue.remove_queue_job(self.alice["id"], job["id"])
        self.assertEqual(cm.exception.detail, "download in progress")
        with self.assertRaises(errors.NotFoundError):
            download_queue.remove_queue_job(self.bob["id"], job["id"])

        with db.conn() as con:
            con.execute("UPDATE download_jobs SET status='queued' WHERE id=?", (job["id"],))
        self.assertEqual(download_queue.remove_queue_job(self.alice["id"], job["id"]), {"ok": True})
        with self.assertRaises(errors.NotFoundError):
            download_queue.remove_queue_job(self.alice["id"], job["id"])

    def test_download_jobs_unique_source_migration_is_idempotent(self):
        import sqlite3
        from app import download_queue

        # Same user + same zlib_id across zlibrary and libgen coexist
        md5 = "cd" * 16
        j_lib = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id=md5, name="Shared LibGen")
        j_z = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id=md5, name="Shared ZLib")
        self.assertNotEqual(j_lib["id"], j_z["id"])
        self.assertEqual(j_lib["source"], "libgen")
        self.assertEqual(j_z["source"], "zlibrary")

        # Upgrade an old DB with UNIQUE(user_id, zlib_id)
        old_data, old_db = db.DATA_DIR, db.DB_PATH
        mig_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-mig-dq-"))
        try:
            db.DATA_DIR = mig_dir
            db.DB_PATH = mig_dir / "ebook.db"
            c = sqlite3.connect(db.DB_PATH)
            c.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
            INSERT INTO users(id, username, password_hash) VALUES(1, 'u1', 'h');
            CREATE TABLE download_jobs(
              id INTEGER PRIMARY KEY,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              zlib_id TEXT NOT NULL,
              title TEXT NOT NULL DEFAULT '',
              authors TEXT NOT NULL DEFAULT '',
              cover_url TEXT NOT NULL DEFAULT '',
              ext TEXT NOT NULL DEFAULT '',
              size_text TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'queued',
              error TEXT NOT NULL DEFAULT '',
              attempts INTEGER NOT NULL DEFAULT 0,
              bytes_done INTEGER,
              bytes_total INTEGER,
              next_attempt_at TEXT,
              source TEXT NOT NULL DEFAULT 'zlibrary',
              meta_json TEXT NOT NULL DEFAULT '',
              created_at TEXT DEFAULT (datetime('now')),
              updated_at TEXT DEFAULT (datetime('now')),
              UNIQUE(user_id, zlib_id)
            );
            INSERT INTO download_jobs(user_id, zlib_id, title, source, status)
            VALUES(1, '11111111111111111111111111111111', 'Legacy Job', 'zlibrary', 'done');
            """)
            c.close()
            db.init()
            db.init()  # idempotent second run
            with db.conn() as con:
                con.execute(
                    "INSERT INTO download_jobs(user_id, zlib_id, title, source, status) "
                    "VALUES(1, '11111111111111111111111111111111', 'LibGen Same ID', 'libgen', 'queued')"
                )
                rows = con.execute("SELECT source, title FROM download_jobs ORDER BY id").fetchall()
                self.assertEqual(
                    [(r["source"], r["title"]) for r in rows],
                    [("zlibrary", "Legacy Job"), ("libgen", "LibGen Same ID")],
                )
        finally:
            db.DATA_DIR, db.DB_PATH = old_data, old_db

    def test_requeue_stale_done_and_canceled_jobs(self):
        from app import download_queue

        job = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="9001", name="Requeue Me")
        # Mark done without any book on shelf (simulates downloaded then deleted/trashed)
        with db.conn() as con:
            con.execute(
                "UPDATE download_jobs SET status='done', attempts=1, error='old' WHERE id=?",
                (job["id"],),
            )
        requeued = download_queue.enqueue_for_source(
            self.alice["id"], "zlibrary", book_id="9001", name="Requeue Me v2"
        )
        self.assertEqual(requeued["id"], job["id"])
        self.assertEqual(requeued["status"], "queued")
        self.assertEqual(requeued["attempts"], 0)
        self.assertEqual(requeued["error"], "")
        self.assertEqual(requeued["title"], "Requeue Me v2")

        # When book IS on the active shelf, done row stays done
        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, zlib_id, added_by) VALUES(?,?,?,?,?,?)",
                ("d" * 64, "epub", 100, "Requeue Me v2", "9001", self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], bid))
            con.execute("UPDATE download_jobs SET status='done' WHERE id=?", (job["id"],))
        kept = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="9001", name="Ignored")
        self.assertEqual(kept["status"], "done")

        # When book is soft-deleted (trashed), done row resets to queued
        with db.conn() as con:
            con.execute("UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                        (self.alice["id"], bid))
        resurrected = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="9001", name="Back")
        self.assertEqual(resurrected["status"], "queued")

    def test_claim_next_job_per_source_and_round_robin(self):
        from app import download_queue

        carol = _mk_user("carol")
        download_queue.reset_round_robin()

        # Enqueue 3 jobs for Alice, 1 for Bob, 1 for Carol on zlibrary, plus 1 on libgen
        a1 = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="a1", name="A1")
        a2 = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="a2", name="A2")
        a3 = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="a3", name="A3")
        b1 = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="11" * 16, name="LG1")
        b_z = download_queue.enqueue_for_source(self.bob["id"], "zlibrary", book_id="b1", name="B1")
        c_z = download_queue.enqueue_for_source(carol["id"], "zlibrary", book_id="c1", name="C1")

        # LibGen worker claims ONLY the libgen job
        claimed_lg = download_queue.claim_next_job("libgen", round_robin=False)
        self.assertIsNotNone(claimed_lg)
        self.assertEqual(claimed_lg["id"], b1["id"])
        self.assertIsNone(download_queue.claim_next_job("libgen", round_robin=False))

        # Z-Library round-robin visits Alice, Bob, Carol before Alice's 2nd job
        order = []
        for _ in range(5):
            j = download_queue.claim_next_job("zlibrary", round_robin=True)
            self.assertIsNotNone(j)
            order.append((j["user_id"], j["id"]))
        self.assertEqual(
            order,
            [
                (self.alice["id"], a1["id"]),
                (self.bob["id"], b_z["id"]),
                (carol["id"], c_z["id"]),
                (self.alice["id"], a2["id"]),
                (self.alice["id"], a3["id"]),
            ],
        )

    def test_cancel_clear_and_retry_all_failed(self):
        from app import download_queue

        j1 = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="101", name="J1")
        j2 = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="102", name="J2")
        j3 = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="22" * 16, name="J3")
        with db.conn() as con:
            con.execute("UPDATE download_jobs SET status='downloading' WHERE id=?", (j1["id"],))
            con.execute("UPDATE download_jobs SET status='failed', error='e1', attempts=3 WHERE id=?", (j2["id"],))
            con.execute("UPDATE download_jobs SET status='done' WHERE id=?", (j3["id"],))
            # Retired annas failure should NOT be retried by retry_all_failed
            con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, source, status, error, attempts) "
                "VALUES(?, ?, 'Old', 'annas', 'failed', 'retired', 1)",
                (self.alice["id"], "33" * 16),
            )

        # Cancel in-flight downloading job
        res = download_queue.cancel_queue_job(self.alice["id"], j1["id"])
        self.assertEqual(res, {"ok": True, "status": "canceled"})
        self.assertTrue(download_queue.is_job_canceled(j1["id"]))
        # Re-enqueueing canceled resets it to queued
        re = download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="101", name="J1 Retry")
        self.assertEqual(re["status"], "queued")
        self.assertFalse(download_queue.is_job_canceled(j1["id"]))

        # Retry all failed skips retired 'annas'
        ret = download_queue.retry_all_failed(self.alice["id"])
        self.assertEqual(ret["retried"], 1)
        by_id = {j["id"]: j for j in download_queue.list_queue(self.alice["id"])}
        self.assertEqual(by_id[j2["id"]]["status"], "queued")

        # Clear completed removes only done rows for alice
        cleared = download_queue.clear_queue_jobs(self.alice["id"], "completed")
        self.assertEqual(cleared["deleted"], 1)
        self.assertNotIn(j3["id"], {j["id"] for j in download_queue.list_queue(self.alice["id"])})

        # Clear failed removes failed rows (the retired annas job)
        cleared_f = download_queue.clear_queue_jobs(self.alice["id"], "failed")
        self.assertEqual(cleared_f["deleted"], 1)

    def test_claim_next_job_skips_job_when_concurrent_update_wins(self):
        from app import download_queue

        j1 = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="a1" * 16, name="Race1")
        j2 = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="a2" * 16, name="Race2")

        real_conn = db.conn

        class _RacingConn:
            def __init__(self, inner):
                self._inner = inner
                self._raced = False

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def execute(self, sql, params=()):
                if not self._raced and sql.lstrip().upper().startswith("UPDATE DOWNLOAD_JOBS"):
                    self._raced = True
                    # Simulate a concurrent worker claiming j1 right before our UPDATE
                    with real_conn() as other:
                        other.execute("UPDATE download_jobs SET status='downloading' WHERE id=?", (j1["id"],))
                return self._inner.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with mock.patch("app.download_queue.db.conn", side_effect=lambda: _RacingConn(real_conn())):
            claimed = download_queue.claim_next_job("libgen")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], j2["id"])

    def test_claim_next_job_skips_job_moved_to_future_waiting_quota(self):
        from app import download_queue

        j1 = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="b1" * 16, name="QuotaRace1")
        j2 = download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="b2" * 16, name="QuotaRace2")
        future_ts = download_queue.now_str(30)

        real_conn = db.conn

        class _QuotaRacingConn:
            def __init__(self, inner):
                self._inner = inner
                self._raced = False

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def execute(self, sql, params=()):
                if not self._raced and sql.lstrip().upper().startswith("UPDATE DOWNLOAD_JOBS"):
                    self._raced = True
                    with real_conn() as other:
                        other.execute(
                            "UPDATE download_jobs SET status='waiting_quota', next_attempt_at=? WHERE id=?",
                            (future_ts, j1["id"]),
                        )
                return self._inner.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with mock.patch("app.download_queue.db.conn", side_effect=lambda: _QuotaRacingConn(real_conn())):
            claimed = download_queue.claim_next_job("libgen")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], j2["id"])

    def test_queue_cancel_threadsafe_and_worker_shutdown_cancels_active_job(self):
        import asyncio
        from app import download_queue, main
        import app.sources as sources
        from app.sources import registry

        class _BlockingSource(sources.BookSource):
            id = "test_blocking"
            label = "Test Blocking"
            badge = "TB"
            book_source_tag = "test_blocking"
            has_quota = False

            def __init__(self):
                self.started = None
                self.cancelled = None

            @property
            def enabled(self) -> bool:
                return True

            def validate_id(self, book_id):
                return str(book_id)

            async def search_page(self, q, count=20, page=1, ext="", lang=""):
                return {"results": [], "page": page, "total_pages": 1, "has_more": False}

            async def download(self, *_args, **_kwargs):
                self.started.set()
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    self.cancelled.set()
                    raise

        fake = _BlockingSource()
        registry.register(fake)
        try:
            async def run_shutdown_case():
                j = download_queue.enqueue_for_source(
                    self.alice["id"], "test_blocking", book_id="shut-1", name="ShutdownJob", extension="epub"
                )
                fake.started = asyncio.Event()
                fake.cancelled = asyncio.Event()
                worker = asyncio.create_task(main.download_worker("test_blocking"))
                try:
                    await asyncio.wait_for(fake.started.wait(), timeout=2)
                    worker.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await worker
                    self.assertTrue(fake.cancelled.is_set(), "shutdown must cancel and await active job task")
                finally:
                    if not worker.done():
                        worker.cancel()
                        try:
                            await worker
                        except asyncio.CancelledError:
                            pass
                    download_queue.cancel_queue_job(self.alice["id"], j["id"])
                    download_queue.remove_queue_job(self.alice["id"], j["id"])

            async def run_threadsafe_cancel_case():
                j = download_queue.enqueue_for_source(
                    self.alice["id"], "test_blocking", book_id="cancel-1", name="CancelJob", extension="epub"
                )
                fake.started = asyncio.Event()
                fake.cancelled = asyncio.Event()
                worker = asyncio.create_task(main.download_worker("test_blocking"))
                try:
                    await asyncio.wait_for(fake.started.wait(), timeout=2)
                    # Call sync route from a separate thread, matching FastAPI's threadpool
                    res = await asyncio.to_thread(main.sources_queue_cancel, j["id"], user=self.alice)
                    self.assertEqual(res["status"], "canceled")
                    await asyncio.wait_for(fake.cancelled.wait(), timeout=2)
                finally:
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass

            asyncio.run(run_shutdown_case())
            asyncio.run(run_threadsafe_cancel_case())
        finally:
            registry.unregister("test_blocking")


class KindleDomainImportTest(unittest.TestCase):
    def test_no_fastapi_imported_by_kindle(self):
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        code = (
            "import sys; "
            f"sys.path.insert(0, {repo!r}); "
            "import app.kindle; "
            "assert 'fastapi' not in sys.modules, 'fastapi was imported!'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class KindleDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")

    def tearDown(self):
        _reset()

    def test_device_crud_validation_conflicts_and_isolation(self):
        from app import kindle

        self.assertEqual(kindle.list_devices(self.alice["id"]), [])

        # Reject non-@kindle.com and malformed addresses
        with self.assertRaises(errors.ValidationError):
            kindle.add_device(self.alice["id"], "reader@gmail.com")
        with self.assertRaises(errors.ValidationError):
            kindle.add_device(self.alice["id"], "not-an-email@kindle.com@bad")

        # Label defaults to stripped email
        devs = kindle.add_device(self.alice["id"], "  alice@kindle.com  ")
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0]["email"], "alice@kindle.com")
        self.assertEqual(devs[0]["label"], "alice@kindle.com")
        dev_id = devs[0]["id"]

        # Duplicate for same user -> ConflictError
        with self.assertRaises(errors.ConflictError):
            kindle.add_device(self.alice["id"], "alice@kindle.com", label="Dup")

        # Same email allowed for another user; cross-user delete -> NotFoundError
        bob_devs = kindle.add_device(self.bob["id"], "alice@kindle.com", label="Bob's")
        self.assertEqual(len(bob_devs), 1)
        self.assertEqual(bob_devs[0]["label"], "Bob's")

        with self.assertRaises(errors.NotFoundError) as cm:
            kindle.delete_device(self.bob["id"], dev_id)
        self.assertEqual(cm.exception.detail, "no such device")

        self.assertEqual(kindle.delete_device(self.alice["id"], dev_id), {"ok": True})
        self.assertEqual(kindle.list_devices(self.alice["id"]), [])
        with self.assertRaises(errors.NotFoundError):
            kindle.delete_device(self.alice["id"], dev_id)

    def test_send_book_to_device_checks_visibility_and_uses_injected_sender(self):
        from app import kindle

        devs = kindle.add_device(self.alice["id"], "alice@kindle.com", label="PW")
        dev_id = devs[0]["id"]
        bob_devs = kindle.add_device(self.bob["id"], "bob@kindle.com", label="Bob PW")
        bob_dev_id = bob_devs[0]["id"]

        sha = "c" * 64
        bp = book_path(sha, "epub")
        bp.write_bytes(b"PK\x03\x04test-epub")
        cp = cover_path(sha, "jpg")
        cp.write_bytes(b"\xff\xd8\xff\xe0cover")

        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, cover_ext, added_by) "
                "VALUES(?,?,?,?,?,?,?)",
                (sha, "epub", 16, "Send Me", "Author A", "jpg", self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], bid))

            missing_sha = "d" * 64
            missing_bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, added_by) VALUES(?,?,?,?,?,?)",
                (missing_sha, "epub", 16, "No File", "Author B", self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], missing_bid))

        sent = []

        def fake_sender(path, title, authors, to, *, book=None, cover_file=None):
            sent.append((path, title, authors, to, book, cover_file))

        # Bob cannot see Alice's book or use Alice's device
        with self.assertRaises(errors.NotFoundError):
            kindle.send_book_to_device(self.bob["id"], bid, bob_dev_id, sender=fake_sender)
        with self.assertRaises(errors.NotFoundError):
            kindle.send_book_to_device(self.alice["id"], bid, bob_dev_id, sender=fake_sender)
        # Missing file on disk -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            kindle.send_book_to_device(self.alice["id"], missing_bid, dev_id, sender=fake_sender)

        # Happy path calls injected sender with book dict and cover_file
        res = kindle.send_book_to_device(self.alice["id"], bid, dev_id, sender=fake_sender)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(sent), 1)
        path, title, authors, to, book, cover_file = sent[0]
        self.assertEqual(path, bp)
        self.assertEqual(title, "Send Me")
        self.assertEqual(authors, "Author A")
        self.assertEqual(to, "alice@kindle.com")
        self.assertEqual(book["id"], bid)
        self.assertEqual(cover_file, cp)

        # KindleError propagates cleanly (HTTP translates to 502)
        def failing_sender(*_args, **_kwargs):
            raise kindle.KindleError("smtp down")

        with self.assertRaises(kindle.KindleError):
            kindle.send_book_to_device(self.alice["id"], bid, dev_id, sender=failing_sender)

    def test_device_rename_default_sender_address_and_smtp_test(self):
        from contextlib import contextmanager
        from app import kindle, settings

        # sender_address prefers kindle.from, falls back to kindle.smtp_user
        with db.conn() as con:
            con.execute("DELETE FROM settings WHERE key IN ('kindle.from', 'kindle.smtp_user', 'kindle.smtp_host')")
        self.assertEqual(kindle.sender_address(), "")
        settings.set("kindle.smtp_user", "relay@example.com")
        self.assertEqual(kindle.sender_address(), "relay@example.com")
        settings.set("kindle.from", "books@example.com")
        self.assertEqual(kindle.sender_address(), "books@example.com")

        # First device automatically becomes default; second does not unless requested
        d1 = kindle.add_device(self.alice["id"], "one@kindle.com", label="First")[0]
        self.assertEqual(d1["is_default"], 1)
        devs = kindle.add_device(self.alice["id"], "two@kindle.com", label="Second")
        by_email = {d["email"]: d for d in devs}
        self.assertEqual(by_email["one@kindle.com"]["is_default"], 1)
        self.assertEqual(by_email["two@kindle.com"]["is_default"], 0)
        d2_id = by_email["two@kindle.com"]["id"]

        # Rename & promote second device as default (now first in list)
        updated = kindle.update_device(self.alice["id"], d2_id, label="Paperwhite SE", is_default=True)
        self.assertEqual(updated[0]["id"], d2_id)
        self.assertEqual(updated[0]["label"], "Paperwhite SE")
        self.assertEqual(updated[0]["is_default"], 1)
        self.assertEqual(updated[1]["is_default"], 0)

        # Cross-user update denied
        with self.assertRaises(errors.NotFoundError):
            kindle.update_device(self.bob["id"], d2_id, label="Hacked")

        # Deleting default promotes remaining device
        kindle.delete_device(self.alice["id"], d2_id)
        rem = kindle.list_devices(self.alice["id"])
        self.assertEqual(len(rem), 1)
        self.assertEqual(rem[0]["is_default"], 1)

        # test_smtp validates recipient and sends message via smtp_opener
        with self.assertRaises(errors.ValidationError):
            kindle.test_smtp("not-an-email")

        settings.set("kindle.smtp_host", "smtp.example.com")

        sent_msgs = []

        class _FakeSMTP:
            def send_message(self, msg):
                sent_msgs.append(msg)

        @contextmanager
        def _fake_open(_cfg):
            yield _FakeSMTP()

        res = kindle.test_smtp("Admin@Example.com", smtp_opener=_fake_open)
        self.assertEqual(res, {"ok": True, "to": "admin@example.com"})
        self.assertEqual(len(sent_msgs), 1)
        self.assertEqual(sent_msgs[0]["From"], "books@example.com")
        self.assertEqual(sent_msgs[0]["To"], "admin@example.com")
        self.assertIn("Bookplate", sent_msgs[0]["Subject"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
