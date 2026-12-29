#!/usr/bin/env python3
"""Offline regression suite for Phase 2 fixes (bugs, concurrency, DB indexes, async I/O)."""
import asyncio
import datetime as dt
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-phase2-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from app import download_queue, ingestion, main, metadata, storage  # noqa: E402
from app.sources.zlibrary import AccountContext, CliZlibTransport, ZLibrarySource  # noqa: E402
from app.auth import hash_password  # noqa: E402


def mk_user(username: str) -> dict:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, hash_password("secret6"), "user", "active"))
        return dict(con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())


class Phase2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.u1 = mk_user("p2_owner")
        cls.u2 = mk_user("p2_reader")

    def test_db_indexes_pragmas_and_fts_migration(self):
        with db.conn() as con:
            sync_mode = con.execute("PRAGMA synchronous").fetchone()[0]
            self.assertEqual(sync_mode, 1)  # NORMAL
            bcols = {r["name"] for r in con.execute("PRAGMA table_info(books)")}
            self.assertIn("cover_mtime", bcols)
            idx_names = {
                r["name"] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'")
            }
            for expected in (
                "idx_books_created", "idx_books_norm_title", "idx_books_series",
                "idx_books_zlib_id", "idx_user_books_book", "idx_shares_to_user",
                "idx_shares_book", "idx_collection_books_book", "idx_annotations_user_book",
                "idx_annotations_book_user", "idx_reading_sessions_user_ts",
                "idx_reading_progress_user_updated", "idx_download_jobs_status_next",
            ):
                self.assertIn(expected, idx_names)

        # Simulate pre-Phase-2 4-column books_fts on a fresh temp DB and verify db.init() upgrades & rebuilds
        old_data, old_db = db.DATA_DIR, db.DB_PATH
        mig_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-mig-fts-"))
        try:
            db.DATA_DIR = mig_dir
            db.DB_PATH = mig_dir / "ebook.db"
            c = sqlite3.connect(db.DB_PATH)
            c.executescript("""
            CREATE TABLE books(
              id INTEGER PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL,
              title TEXT NOT NULL, norm_title TEXT DEFAULT '', authors TEXT DEFAULT '', isbn TEXT DEFAULT '',
              language TEXT DEFAULT '', categories TEXT DEFAULT '', description TEXT DEFAULT '', year INTEGER,
              series TEXT, series_index REAL, cover_ext TEXT, cover_color TEXT,
              source TEXT DEFAULT 'upload', added_by INTEGER, created_at TEXT DEFAULT ''
            );
            CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL);
            CREATE TABLE download_jobs(
              id INTEGER PRIMARY KEY, user_id INTEGER, zlib_id TEXT, status TEXT DEFAULT 'queued',
              next_attempt_at TEXT, updated_at TEXT
            );
            CREATE TABLE zlib_accounts(id INTEGER PRIMARY KEY, label TEXT, email TEXT, password TEXT, domain TEXT);
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE VIRTUAL TABLE books_fts USING fts5(title, authors, categories, isbn, content='books', content_rowid='id');
            INSERT INTO books(sha256, ext, size, title, series, description)
            VALUES('abc', 'epub', 100, 'Old Book', 'Chronicles of Testing', 'Unique NebulaPlotPhrase');
            """)
            c.close()
            db.init()
            with db.conn() as con:
                fts_cols = {r["name"] for r in con.execute("PRAGMA table_info(books_fts)")}
                self.assertTrue({"series", "description"}.issubset(fts_cols))
                hits = con.execute("SELECT rowid FROM books_fts WHERE books_fts MATCH 'NebulaPlotPhrase'").fetchall()
                self.assertEqual(len(hits), 1)
        finally:
            db.DATA_DIR, db.DB_PATH = old_data, old_db

    def test_series_full_tiles_and_meta_clear(self):
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, series, series_index, cover_ext, cover_mtime, added_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("s" * 64, "epub", 1234, "Foundation", "Isaac Asimov", "Foundation Saga", 1.0, "svg", 1700000123, self.u1["id"]))
            bid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))

        # Status & rating independent updates and clears
        out = main.put_book_meta(bid, main.BookMetaReq(status="reading", rating=5), self.u1)
        self.assertEqual(out, {"status": "reading", "rating": 5})
        out = main.put_book_meta(bid, main.BookMetaReq(status=None), self.u1)
        self.assertEqual(out, {"status": None, "rating": 5})
        out = main.put_book_meta(bid, main.BookMetaReq(rating=0), self.u1)
        self.assertEqual(out, {"status": None, "rating": None})

        # Set rating again so /api/series includes full tile metadata
        main.put_book_meta(bid, main.BookMetaReq(status="read", rating=4), self.u1)
        groups = main.list_series(user=self.u1)
        g = next(x for x in groups if x["series"] == "Foundation Saga")
        b = g["books"][0]
        self.assertEqual(b["authors"], "Isaac Asimov")
        self.assertEqual(b["ext"], "epub")
        self.assertEqual(b["cover_v"], 1700000123)
        self.assertEqual(b["rating"], 4)
        self.assertEqual(b["status"], "read")
        self.assertEqual(b["own"], 1)

    def test_remove_book_recipient_and_file_unlink(self):
        sha = "r" * 64
        bpath = storage.book_path(sha, "epub")
        cpath = storage.cover_path(sha, "svg")
        bpath.write_bytes(b"EPUBDATA")
        cpath.write_bytes(b"<svg/>")
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, cover_ext, added_by) VALUES(?,?,?,?,?,?)",
                (sha, "epub", 8, "Shared Tome", "svg", self.u1["id"]))
            bid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
            con.execute("INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                        (bid, self.u1["id"], self.u2["id"]))

        # Recipient removes shared copy from their shelf
        main.remove_book(bid, user=self.u2)
        self.assertTrue(bpath.exists())
        with db.conn() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM shares WHERE book_id=? AND to_user=?", (bid, self.u2["id"])).fetchone())
            self.assertIsNotNone(con.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone())

        # Owner removes sole copy -> files unlinked after commit
        main.remove_book(bid, user=self.u1)
        self.assertFalse(bpath.exists())
        self.assertFalse(cpath.exists())

    def test_stats_utc_and_long_streak(self):
        today = dt.datetime.now(dt.timezone.utc).date()
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                ("t" * 64, "epub", 500, "Streak Book", self.u1["id"]))
            bid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
            for i in range(35):
                ts = (today - dt.timedelta(days=i)).isoformat() + " 12:00:00"
                con.execute(
                    "INSERT INTO reading_sessions(user_id, book_id, ts, pct_from, pct_to, minutes) VALUES(?,?,?,?,?,?)",
                    (self.u1["id"], bid, ts, 0, 10, 15.0))
        stats = main.get_stats(user=self.u1)
        self.assertGreaterEqual(stats["streak_days"], 35)
        self.assertEqual(len(stats["days"]), 30)
        self.assertEqual(stats["days"][-1]["date"], today.isoformat())

    def test_fts_phrases_series_and_description(self):
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, series, description, added_by) VALUES(?,?,?,?,?,?,?)",
                ("f" * 64, "epub", 100, "Ordinary Title", "Expanse Saga", "An exact phrase QuasarMoonlight inside blurb.", self.u1["id"]))
            bid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
        self.assertEqual([b["id"] for b in main.list_books(q="Expanse", user=self.u1)], [bid])
        self.assertEqual([b["id"] for b in main.list_books(q='"exact phrase"', user=self.u1)], [bid])
        self.assertEqual([b["id"] for b in main.list_books(q='"phrase exact"', user=self.u1)], [])
        # Unmatched quotes should not raise sqlite3.OperationalError
        self.assertIsInstance(main.list_books(q='"unmatched QuasarMoonlight', user=self.u1), list)

    def test_zlib_account_context_isolation_and_cancel(self):
        import pathlib

        ctx1 = AccountContext(id=1, dir=pathlib.Path("/tmp/z1"), domain="https://one.example", email="a", password="1")
        ctx2 = AccountContext(id=2, dir=pathlib.Path("/tmp/z2"), domain="https://two.example", email="b", password="2")
        transport = CliZlibTransport()

        async def run():
            async def probe(ctx):
                await asyncio.sleep(0.02)
                env = transport._env(ctx)
                return env["XDG_CONFIG_HOME"], env["ZLIB_DOMAIN"], (ctx.email, ctx.password)
            r1, r2 = await asyncio.gather(probe(ctx1), probe(ctx2))
            self.assertEqual(r1, ("/tmp/z1/.config", "https://one.example", ("a", "1")))
            self.assertEqual(r2, ("/tmp/z2/.config", "https://two.example", ("b", "2")))

        asyncio.run(run())

        # Cancellation kills & waits for subprocess
        proc = mock.MagicMock()
        proc.kill = mock.MagicMock()
        proc.wait = mock.AsyncMock(return_value=-9)

        async def never_finishes():
            await asyncio.sleep(10)
            return b"", b""
        proc.communicate = never_finishes

        async def test_cancel():
            with mock.patch("app.sources.zlibrary.asyncio.create_subprocess_exec", new=mock.AsyncMock(return_value=proc)):
                task = asyncio.create_task(transport.run(ctx1, "search", "q"))
                await asyncio.sleep(0.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(test_cancel())
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()

    def test_zlib_accounts_month_and_year_rollover(self):
        src_jan = ZLibrarySource(utc_now_fn=lambda: dt.datetime(2026, 1, 31, 23, 30, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(src_jan.reset_at(""), "2026-02-01 00:00:00")
        self.assertEqual(src_jan.reset_at("01:15"), "2026-02-01 01:15:00")

        src_dec = ZLibrarySource(utc_now_fn=lambda: dt.datetime(2026, 12, 31, 23, 30, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(src_dec.reset_at(""), "2027-01-01 00:00:00")
        self.assertEqual(src_dec.reset_at("00:30"), "2027-01-01 00:30:00")

    def test_storage_mkdir_false_and_lin_locks_bound(self):
        missing_sha = "z" * 64
        p1 = storage.book_path(missing_sha, "epub", mkdir=False)
        p2 = storage.cover_path(missing_sha, "jpg", mkdir=False)
        p3 = storage.linearized_path(missing_sha, mkdir=False)
        self.assertFalse(p1.parent.exists())
        self.assertFalse(p2.parent.exists())
        self.assertFalse(p3.parent.exists())

        storage._LIN_LOCKS.clear()
        for i in range(300):
            storage._get_lin_lock(f"sha_{i}")
        self.assertLessEqual(len(storage._LIN_LOCKS), storage._MAX_LIN_LOCKS)

    def test_claim_next_job_reclaims_stale_processing(self):
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, status, updated_at) VALUES(?,?,?,?,?)",
                (self.u1["id"], "stale-job-1", "Stuck Book", "processing", "2020-01-01 00:00:00"))
            jid = cur.lastrowid
        claimed = download_queue.claim_next_job("zlibrary", round_robin=True)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], jid)
        with db.conn() as con:
            row = con.execute("SELECT status FROM download_jobs WHERE id=?", (jid,)).fetchone()
            self.assertEqual(row["status"], "downloading")

    def test_ingest_concurrent_dedup_and_dl_filename(self):
        content = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
        t1 = _TMP / "a.pdf"
        t2 = _TMP / "b.pdf"
        t1.write_bytes(content)
        t2.write_bytes(content)

        async def slow_meta(path, orig):
            await asyncio.sleep(0.05)
            return {
                "title": 'Evil\r\n"../../Title', "authors": "Tester", "isbn": "", "language": "en",
                "categories": "", "description": "", "year": None, "series": None,
                "series_index": None, "cover": None, "cover_ext": None,
            }

        async def run():
            with mock.patch.object(metadata, "build_metadata", side_effect=slow_meta):
                return await asyncio.gather(
                    ingestion.ingest_path(t1, "a.pdf", "upload", self.u1["id"]),
                    ingestion.ingest_path(t2, "b.pdf", "upload", self.u2["id"]),
                )

        (b1, d1), (b2, d2) = asyncio.run(run())
        self.assertEqual(b1["id"], b2["id"])
        self.assertEqual({d1, d2}, {False, True})

        resp = asyncio.run(main.book_file(b1["id"], dl=1, reader=0, user=self.u1))
        cd = resp.headers["Content-Disposition"]
        self.assertTrue(cd.startswith('attachment; filename="'))
        self.assertNotIn("\r", cd)
        self.assertNotIn("\n", cd)
        self.assertNotIn("..", cd)
        self.assertNotIn("/", cd)

    def test_collection_includes_status_and_rating(self):
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                ("c" * 64, "epub", 100, "Collected Book", self.u1["id"]))
            bid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
            cid = con.execute("INSERT INTO collections(user_id, name) VALUES(?,?)", (self.u1["id"], "SciFi")).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bid))
        main.put_book_meta(bid, main.BookMetaReq(status="reading", rating=5), self.u1)
        col = main.get_collection(cid, user=self.u1)
        self.assertEqual(col["books"][0]["status"], "reading")
        self.assertEqual(col["books"][0]["rating"], 5)

    def test_zlib_pool_autoheal_and_download_cleanup(self):
        import pathlib
        import shutil

        class FakeHealTransport:
            def is_available(self) -> bool:
                return True

            async def run(self, account: AccountContext, *args: str, timeout: float = 90):
                if args[0] == "doctor":
                    return 0, '[{"status":"healthy","domain":"https://good.example"}]', ""
                if "--domain" in args and args[args.index("--domain") + 1] == "https://dead.example":
                    return 1, "", "bad mirror"
                return 0, '{"daily_allowed": 10, "daily_remaining": 5}', ""

            async def download(self, account: AccountContext, book_id: str, out_dir, on_progress=None, expected_size=None, timeout: float = 600):
                return 0, "", ""

            async def http_get(self, url: str, *, params=None, cookies=None, headers=None, timeout: float = 20.0):
                return 404, '{"success": 0}'

        prev_transport = main.zlib_source.set_transport(FakeHealTransport())
        try:
            acc = main.zlib_source.create_account("Pool1", "pool1@example.com", "pw", "https://dead.example")

            async def test_heal():
                await main.zlib_source.account_limits(acc["id"])
                self.assertEqual(main.zlib_source.get_account(acc["id"])["domain"], "https://good.example")

            asyncio.run(test_heal())

            # If on_progress raises inside CliZlibTransport.download, subprocess must be killed & waited
            proc = mock.MagicMock()
            proc.returncode = None
            proc.kill = mock.MagicMock(side_effect=lambda: setattr(proc, "returncode", -9))
            proc.wait = mock.AsyncMock(return_value=-9)

            async def slow_comm():
                await asyncio.sleep(5)
                return b"", b""
            proc.communicate = slow_comm

            ctx = main.zlib_source.account_context(main.zlib_source.get_account(acc["id"]))
            out_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-p2-dl-"))
            try:
                async def test_dl_cleanup():
                    with mock.patch("app.sources.zlibrary.asyncio.create_subprocess_exec", new=mock.AsyncMock(return_value=proc)):
                        with self.assertRaises(RuntimeError):
                            await CliZlibTransport().download(
                                ctx, "123", out_dir,
                                on_progress=lambda d, t: (_ for _ in ()).throw(RuntimeError("boom")),
                            )

                asyncio.run(test_dl_cleanup())
            finally:
                shutil.rmtree(out_dir, ignore_errors=True)
            proc.kill.assert_called_once()
            proc.wait.assert_awaited_once()

            # Duplicate email patch raises ConflictError (mapped to 409 at HTTP edge)
            from app import errors
            acc2 = main.zlib_source.create_account("Pool2", "pool2@example.com", "pw", "https://good.example")
            with self.assertRaises(errors.ConflictError):
                asyncio.run(main.admin_zlib_account_patch(
                    acc2["id"], main.ZlibAccountPatch(email="pool1@example.com"), admin={"role": "admin"}))
        finally:
            main.zlib_source.set_transport(prev_transport)


if __name__ == "__main__":
    unittest.main()
