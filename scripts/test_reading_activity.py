#!/usr/bin/env python3
"""Behavioral tests for app.reading_activity against an isolated SQLite DB.

Verifies transport purity (zero FastAPI / app.services imports), progress
recording, locator merge policies, forward-only capped reading sessions,
status transitions and Kobo hints, UTC date auto-fill, metadata updates,
importer merges, read-log reread invariants, scrobble payload emission,
and unified stats/goals calculations.

Run: .venv/bin/python scripts/test_reading_activity.py
"""
import pathlib
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-reading-activity-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
db.init()

from app import reading_activity as ra  # noqa: E402


def mk_user(username: str) -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, "hashed", "user", "active"),
        )
        return cur.lastrowid


def mk_book(
    title: str,
    owner_id: int,
    sha: str,
    *,
    authors: str = "Ada Lovelace",
    isbn: str = "9780140449136",
) -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO books(sha256, ext, size, title, authors, isbn, added_by) VALUES(?,?,?,?,?,?,?)",
            (sha, "epub", 1000, title, authors, isbn, owner_id),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


def utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def backdate_progress(user_id: int, book_id: int, minutes_ago: int, pct: int, cfi: str = "epubcfi(/6/2)") -> None:
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")
    with db.conn() as con:
        con.execute(
            "INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at) VALUES(?,?,?,?,?)",
            (user_id, book_id, cfi, pct, ts),
        )


class ReadingActivityTests(unittest.TestCase):
    def setUp(self):
        self.u1 = mk_user("alice")
        self.u2 = mk_user("bob")
        self.b1 = mk_book("Analytical Engine", self.u1, f"sha-{self.u1}-1")
        self.b2 = mk_book("Notes on the Engine", self.u1, f"sha-{self.u1}-2")

    def tearDown(self):
        with db.conn() as con:
            for table in (
                "reading_log",
                "reading_sessions",
                "reading_progress",
                "reading_goals",
                "user_book_meta",
                "collection_shares",
                "collection_books",
                "collections",
                "shares",
                "user_books",
                "books",
                "users",
            ):
                con.execute(f"DELETE FROM {table}")

    def test_zero_fastapi_or_services_dependency(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, app.reading_activity; "
                "assert 'fastapi' not in sys.modules, 'fastapi imported'; "
                "assert 'app.services' not in sys.modules, 'app.services imported'",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_record_progress_invisible_book_raises_domain_error(self):
        with self.assertRaises(ra.BookNotVisibleError):
            ra.record_progress(self.u2, self.b1, 25, cfi="epubcfi(/6/4)")

    def test_first_progress_clamps_pct_no_session_autofills_started_and_scrobbles(self):
        res = ra.record_progress(self.u1, self.b1, 25, cfi="epubcfi(/6/4)")
        self.assertEqual(res.pct, 25)
        self.assertEqual(res.cfi, "epubcfi(/6/4)")
        self.assertFalse(res.session_logged)
        self.assertEqual(res.status, "reading")
        self.assertTrue(res.updated_at)
        self.assertIsNotNone(res.scrobble)
        self.assertEqual(res.scrobble.user_id, self.u1)
        self.assertEqual(res.scrobble.book["title"], "Analytical Engine")
        self.assertEqual(res.scrobble.meta["status"], "reading")
        self.assertEqual(res.scrobble.meta["started_at"], utc_today())
        self.assertIsNone(res.scrobble.meta["finished_at"])

        with db.conn() as con:
            sessions = con.execute("SELECT COUNT(*) c FROM reading_sessions").fetchone()["c"]
        self.assertEqual(sessions, 0)

        # Clamping bounds
        lo = ra.record_progress(self.u1, self.b2, -10, cfi="c0")
        self.assertEqual(lo.pct, 0)
        self.assertIsNone(lo.status)
        self.assertIsNone(lo.scrobble)

        hi = ra.record_progress(self.u1, self.b2, 140, cfi="c100")
        self.assertEqual(hi.pct, 100)
        self.assertEqual(hi.status, "read")
        self.assertIsNotNone(hi.scrobble)
        self.assertEqual(hi.scrobble.meta["finished_at"], utc_today())

    def test_locator_merge_modes(self):
        # replace overwrites even with empty string
        ra.record_progress(self.u1, self.b1, 10, cfi="epubcfi(/6/2)", locator_mode="replace")
        r_rep = ra.record_progress(self.u1, self.b1, 20, cfi="", locator_mode="replace")
        self.assertEqual(r_rep.cfi, "")

        # preserve_epub_cfi keeps existing epubcfi(...) when new value arrives,
        # replaces non-epubcfi or empty when new value is non-empty,
        # and keeps existing when new value is empty
        ra.record_progress(self.u1, self.b1, 25, cfi="kobo.1.1", locator_mode="preserve_epub_cfi")
        self.assertEqual(self._progress_cfi(self.u1, self.b1), "kobo.1.1")
        ra.record_progress(self.u1, self.b1, 26, cfi="", locator_mode="preserve_epub_cfi")
        self.assertEqual(self._progress_cfi(self.u1, self.b1), "kobo.1.1")
        ra.record_progress(self.u1, self.b1, 27, cfi="epubcfi(/6/8)", locator_mode="preserve_epub_cfi")
        self.assertEqual(self._progress_cfi(self.u1, self.b1), "epubcfi(/6/8)")
        ra.record_progress(self.u1, self.b1, 30, cfi="kobo.2.3", locator_mode="preserve_epub_cfi")
        self.assertEqual(self._progress_cfi(self.u1, self.b1), "epubcfi(/6/8)")

        # keep_existing writes empty string on fresh insert, never overwrites existing locator
        r_ko_new = ra.record_progress(self.u1, self.b2, 15, cfi="should-ignore", locator_mode="keep_existing")
        self.assertEqual(r_ko_new.cfi, "")
        ra.record_progress(self.u1, self.b2, 20, cfi="epubcfi(/6/10)", locator_mode="replace")
        r_ko_upd = ra.record_progress(self.u1, self.b2, 35, cfi="other-loc", locator_mode="keep_existing")
        self.assertEqual(r_ko_upd.cfi, "epubcfi(/6/10)")

    def test_sessions_forward_capped_explicit_and_backward(self):
        backdate_progress(self.u1, self.b1, minutes_ago=12, pct=10)
        r_fwd = ra.record_progress(self.u1, self.b1, 25, cfi="c")
        self.assertTrue(r_fwd.session_logged)
        with db.conn() as con:
            s = con.execute("SELECT pct_from, pct_to, minutes FROM reading_sessions").fetchone()
        self.assertEqual((s["pct_from"], s["pct_to"]), (10, 25))
        self.assertAlmostEqual(s["minutes"], 12.0, delta=0.5)

        # Backward and equal progress do not log sessions
        self.assertFalse(ra.record_progress(self.u1, self.b1, 20, cfi="c").session_logged)
        self.assertFalse(ra.record_progress(self.u1, self.b1, 20, cfi="c").session_logged)
        with db.conn() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) c FROM reading_sessions").fetchone()["c"], 1)

        # Idle cap at 30 minutes
        with db.conn() as con:
            con.execute("DELETE FROM reading_progress WHERE user_id=? AND book_id=?", (self.u1, self.b1))
        backdate_progress(self.u1, self.b1, minutes_ago=180, pct=20)
        self.assertTrue(ra.record_progress(self.u1, self.b1, 30, cfi="c").session_logged)
        with db.conn() as con:
            mins = con.execute(
                "SELECT minutes FROM reading_sessions ORDER BY id DESC LIMIT 1"
            ).fetchone()["minutes"]
        self.assertEqual(mins, 30.0)

        # Explicit session_minutes overrides elapsed calculation
        r_exp = ra.record_progress(self.u1, self.b1, 45, cfi="c", session_minutes=17.25)
        self.assertTrue(r_exp.session_logged)
        with db.conn() as con:
            mins_exp = con.execute(
                "SELECT minutes FROM reading_sessions ORDER BY id DESC LIMIT 1"
            ).fetchone()["minutes"]
        self.assertEqual(mins_exp, 17.25)

    def test_offline_client_ts_newest_wins_and_always_logs_session_minutes(self):
        from app import errors
        # First progress with explicit offline session_minutes still logs a session
        r1 = ra.record_progress(
            self.u1,
            self.b1,
            30,
            cfi="epubcfi(/6/6)",
            client_ts="2026-04-01T12:00:00.000Z",
            session_minutes=14.5,
        )
        self.assertTrue(r1.session_logged)
        self.assertEqual(r1.pct, 30)
        self.assertEqual(r1.cfi, "epubcfi(/6/6)")

        # Older client_ts does NOT overwrite newer position, yet DOES record offline session minutes
        r_stale = ra.record_progress(
            self.u1,
            self.b1,
            15,
            cfi="epubcfi(/6/2)",
            client_ts="2026-04-01T11:30:00.000Z",
            session_minutes=8.0,
        )
        self.assertTrue(r_stale.session_logged)
        self.assertEqual(r_stale.pct, 30)
        self.assertEqual(r_stale.cfi, "epubcfi(/6/6)")

        # Equal pct with explicit offline session_minutes still logs a session
        r_same = ra.record_progress(
            self.u1,
            self.b1,
            30,
            cfi="epubcfi(/6/6)",
            client_ts="2026-04-01T12:15:00.000Z",
            session_minutes=6.25,
        )
        self.assertTrue(r_same.session_logged)
        with db.conn() as con:
            total = con.execute(
                "SELECT ROUND(SUM(minutes), 2) m, COUNT(*) c FROM reading_sessions WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()
        self.assertEqual(total["c"], 3)
        self.assertAlmostEqual(total["m"], 28.75, places=2)

        # Validation bounds enforced on client_ts and session_minutes
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 30, client_ts="not-a-timestamp")
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 30, client_ts="x" * 65)
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 30, session_minutes=1441)

    def test_duration_sec_explicit_heartbeat_and_idle_cap(self):
        from app import errors

        # First progress with explicit duration_sec logs a session (even with no prior progress)
        r1 = ra.record_progress(self.u1, self.b1, 0, cfi="c0", duration_sec=90)
        self.assertTrue(r1.session_logged)
        self.assertEqual(r1.pct, 0)

        # Unchanged integer pct with explicit duration_sec still logs active heartbeat
        r2 = ra.record_progress(self.u1, self.b1, 0, cfi="c0", duration_sec=120)
        self.assertTrue(r2.session_logged)

        # Oversized duration_sec is idle-capped at IDLE_SESSION_CAP_MINUTES (30 min)
        r3 = ra.record_progress(self.u1, self.b1, 5, cfi="c5", duration_sec=7200)
        self.assertTrue(r3.session_logged)

        # Explicit duration_sec=0 does NOT log a 0-min row and does NOT fall back to %-delta
        r4 = ra.record_progress(self.u1, self.b1, 20, cfi="c20", duration_sec=0)
        self.assertFalse(r4.session_logged)

        with db.conn() as con:
            rows = con.execute(
                "SELECT pct_from, pct_to, minutes FROM reading_sessions WHERE user_id=? AND book_id=? ORDER BY id",
                (self.u1, self.b1),
            ).fetchall()
        self.assertEqual([(r["pct_from"], r["pct_to"], r["minutes"]) for r in rows], [
            (0, 0, 1.5),
            (0, 0, 2.0),
            (0, 5, 30.0),
        ])

        # Bounds enforced on duration_sec
        for bad in (-1, 86401, float("nan"), float("inf"), True, False):
            with self.assertRaises(errors.ValidationError):
                ra.record_progress(self.u1, self.b1, 10, duration_sec=bad)

    def test_record_progress_validates_numeric_inputs_and_none_pct(self):
        from app import errors
        for bad in (float("inf"), float("-inf"), float("nan"), True, False):
            with self.assertRaises(errors.ValidationError):
                ra.record_progress(self.u1, self.b1, bad)
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 10, cfi="x" * 513)
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 10, locator_mode="bogus")
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 10, status_hint="Unknown")
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 10, session_minutes=-1)
        with self.assertRaises(errors.ValidationError):
            ra.record_progress(self.u1, self.b1, 10, session_minutes=float("nan"))
        for bad_sm in (True, False):
            with self.assertRaises(errors.ValidationError):
                ra.record_progress(self.u1, self.b1, 10, session_minutes=bad_sm)

        # cfi=None is coerced to empty string (never IntegrityError)
        r_none_cfi = ra.record_progress(self.u1, self.b1, 5, cfi=None)
        self.assertEqual(r_none_cfi.cfi, "")
        self.assertEqual(self._progress_cfi(self.u1, self.b1), "")

        # pct=None keeps existing pct (or 0 if new); becomes 100 when status_hint='Finished'
        self.assertEqual(ra.record_progress(self.u1, self.b2, None).pct, 0)
        ra.record_progress(self.u1, self.b1, 42)
        self.assertEqual(ra.record_progress(self.u1, self.b1, None, cfi="kobo.3").pct, 42)
        self.assertEqual(
            ra.record_progress(self.u1, self.b1, None, status_hint="Finished").pct,
            100,
        )

    def test_status_transitions_and_kobo_hints_preserve_explicit_choices_and_updated_at(self):
        # ReadyToRead marks unset -> want, does not fill dates, emits scrobble
        r_want = ra.record_progress(self.u1, self.b1, 0, status_hint="ReadyToRead")
        self.assertEqual(r_want.status, "want")
        self.assertIsNotNone(r_want.scrobble)
        self.assertIsNone(r_want.scrobble.meta["started_at"])
        self.assertIsNone(r_want.scrobble.meta["finished_at"])

        # Progress without Finished hint does NOT override 'want' and does NOT bump updated_at
        old_ts = "2024-01-02 03:04:05"
        with db.conn() as con:
            con.execute(
                "UPDATE user_book_meta SET updated_at=? WHERE user_id=? AND book_id=?",
                (old_ts, self.u1, self.b1),
            )
        r_keep_want = ra.record_progress(self.u1, self.b1, 100)
        self.assertEqual(r_keep_want.status, "want")
        self.assertIsNone(r_keep_want.scrobble)
        with db.conn() as con:
            ts = con.execute(
                "SELECT updated_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()["updated_at"]
        self.assertEqual(ts, old_ts)

        # Explicit Finished transitions 'want' -> 'read', fills finished_at, scrobbles
        r_fin = ra.record_progress(self.u1, self.b1, 100, status_hint="Finished")
        self.assertEqual(r_fin.status, "read")
        self.assertIsNotNone(r_fin.scrobble)
        self.assertEqual(r_fin.scrobble.meta["finished_at"], utc_today())

        # Subsequent progress on already 'read' book does not scrobble or bump updated_at
        with db.conn() as con:
            con.execute(
                "UPDATE user_book_meta SET updated_at=? WHERE user_id=? AND book_id=?",
                (old_ts, self.u1, self.b1),
            )
        r_again = ra.record_progress(self.u1, self.b1, 100, status_hint="Reading")
        self.assertEqual(r_again.status, "read")
        self.assertIsNone(r_again.scrobble)
        with db.conn() as con:
            ts2 = con.execute(
                "SELECT updated_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()["updated_at"]
        self.assertEqual(ts2, old_ts)

        # 'dnf' is never overridden even by Finished hint
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, updated_at) VALUES(?,?,?,?)",
                (self.u1, self.b2, "dnf", old_ts),
            )
        r_dnf = ra.record_progress(self.u1, self.b2, 100, status_hint="Finished")
        self.assertEqual(r_dnf.status, "dnf")
        self.assertIsNone(r_dnf.scrobble)
        with db.conn() as con:
            ts3 = con.execute(
                "SELECT updated_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b2),
            ).fetchone()["updated_at"]
        self.assertEqual(ts3, old_ts)

        # Reading hint at pct=0 transitions unset -> reading and fills started_at
        b3 = mk_book("Third Book", self.u1, f"sha-{self.u1}-3")
        r_hint_read = ra.record_progress(self.u1, b3, 0, status_hint="Reading")
        self.assertEqual(r_hint_read.status, "reading")
        self.assertIsNotNone(r_hint_read.scrobble)
        self.assertEqual(r_hint_read.scrobble.meta["started_at"], utc_today())

        # ReadyToRead never overrides existing 'reading'
        r_ready = ra.record_progress(self.u1, b3, 0, status_hint="ReadyToRead")
        self.assertEqual(r_ready.status, "reading")
        self.assertIsNone(r_ready.scrobble)

    def test_update_book_meta_validation_autofill_clearing_and_scrobble(self):
        from app import errors
        with self.assertRaises(ra.EmptyUpdateError):
            ra.update_book_meta(self.u1, self.b1)
        with self.assertRaises(ra.BookNotVisibleError):
            ra.update_book_meta(self.u2, self.b1, status="reading")
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, status="paused")
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, rating=4.3)
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, started_at="2025/01/01")
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, review="r" * 8001)
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, tags="t" * 1001)
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, reread_count=-1)
        with self.assertRaises(errors.ValidationError):
            ra.update_book_meta(self.u1, self.b1, reread_count=501)
        for bad_rc in (True, False, 1.5, 2.0):
            with self.assertRaises(errors.ValidationError):
                ra.update_book_meta(self.u1, self.b1, reread_count=bad_rc)
            with self.assertRaises(errors.ValidationError):
                ra.merge_imported_meta(self.u1, self.b1, reread_count=bad_rc)

        # Setting reading + half-star rating + messy tags auto-fills started_at and scrobbles
        r1 = ra.update_book_meta(
            self.u1,
            self.b1,
            status="reading",
            rating=4.0,
            tags="Sci-Fi, sci-fi ,  space   opera ",
        )
        self.assertTrue(r1.changed)
        self.assertEqual(r1.meta["status"], "reading")
        self.assertEqual(r1.meta["rating"], 4)
        self.assertIs(type(r1.meta["rating"]), int)
        self.assertEqual(r1.meta["started_at"], utc_today())
        self.assertIsNone(r1.meta["finished_at"])
        self.assertEqual(r1.meta["tags"], "Sci-Fi, space opera")
        self.assertIsNotNone(r1.scrobble)

        # Editing only review/tags updates meta but does NOT emit scrobble
        r_rev = ra.update_book_meta(self.u1, self.b1, review="Remarkable")
        self.assertTrue(r_rev.changed)
        self.assertEqual(r_rev.meta["review"], "Remarkable")
        self.assertIsNone(r_rev.scrobble)

        # No-op update does not bump updated_at or scrobble
        old_ts = "2024-02-03 04:05:06"
        with db.conn() as con:
            con.execute(
                "UPDATE user_book_meta SET updated_at=? WHERE user_id=? AND book_id=?",
                (old_ts, self.u1, self.b1),
            )
        r_noop = ra.update_book_meta(self.u1, self.b1, review="Remarkable")
        self.assertFalse(r_noop.changed)
        self.assertIsNone(r_noop.scrobble)
        with db.conn() as con:
            ts = con.execute(
                "SELECT updated_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()["updated_at"]
        self.assertEqual(ts, old_ts)

        # Transition to read with explicit finished_at=None preserves explicit None (no auto-fill)
        r_read_explicit = ra.update_book_meta(
            self.u1, self.b1, status="read", finished_at=None
        )
        self.assertEqual(r_read_explicit.meta["status"], "read")
        self.assertIsNone(r_read_explicit.meta["finished_at"])
        self.assertIsNotNone(r_read_explicit.scrobble)

        # Clearing status=None and rating=0 clears both to None and scrobbles
        r_clear = ra.update_book_meta(self.u1, self.b1, status=None, rating=0)
        self.assertIsNone(r_clear.meta["status"])
        self.assertIsNone(r_clear.meta["rating"])
        self.assertIsNotNone(r_clear.scrobble)

        # Transition to read without passing finished_at auto-fills UTC today
        r_read_auto = ra.update_book_meta(self.u1, self.b1, status="read", rating=4.5)
        self.assertEqual(r_read_auto.meta["finished_at"], utc_today())
        self.assertEqual(r_read_auto.meta["rating"], 4.5)
        self.assertIsNotNone(r_read_auto.scrobble)

    def test_services_reexports_reading_activity_helpers(self):
        from app import services

        self.assertIs(services.book_visible, ra.book_visible)
        self.assertIs(services.normalize_tags, ra.normalize_tags)
        self.assertIs(services.normalize_rating, ra.normalize_rating)
        self.assertIs(services.validate_half_star, ra.validate_half_star)
        self.assertIs(services.validate_iso_date, ra.validate_iso_date)

    def test_merge_imported_meta_semantics_no_autofill_and_no_noop_bump(self):
        # Historical read import without Date Read MUST NOT auto-fill today's UTC finished_at
        with db.conn() as con:
            changed = ra.merge_imported_meta(
                self.u1,
                self.b1,
                status="read",
                rating=4.5,
                review="  " + ("x" * 9000) + "  ",
                tags="History, computing",
                reread_count=2,
                con=con,
            )
        self.assertTrue(changed)
        with db.conn() as con:
            row = con.execute(
                "SELECT * FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()
        self.assertEqual(row["status"], "read")
        self.assertEqual(row["rating"], 4.5)
        self.assertIsNone(row["started_at"])
        self.assertIsNone(row["finished_at"])
        self.assertEqual(len(row["review"]), 8000)
        self.assertEqual(row["tags"], "History, computing")
        self.assertEqual(row["reread_count"], 2)

        # Identical/no-op merge returns False and does not bump updated_at
        old_ts = "2023-06-01 00:00:00"
        with db.conn() as con:
            con.execute(
                "UPDATE user_book_meta SET updated_at=? WHERE user_id=? AND book_id=?",
                (old_ts, self.u1, self.b1),
            )
            changed_noop = ra.merge_imported_meta(
                self.u1,
                self.b1,
                status=None,
                rating=None,
                review="   ",
                tags="computing, history",
                reread_count=1,
                con=con,
            )
        self.assertFalse(changed_noop)
        with db.conn() as con:
            row2 = con.execute(
                "SELECT tags, reread_count, updated_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()
        self.assertEqual(row2["tags"], "History, computing")
        self.assertEqual(row2["reread_count"], 2)
        self.assertEqual(row2["updated_at"], old_ts)

        # Incoming non-None scalar overwrites, tags append/dedup, max reread_count wins
        changed_upd = ra.merge_imported_meta(
            self.u1,
            self.b1,
            rating=5,
            finished_at="2020-05-10",
            tags="Computing, Favorites",
            reread_count=3,
        )
        self.assertTrue(changed_upd)
        with db.conn() as con:
            row3 = con.execute(
                "SELECT status, rating, finished_at, tags, reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()
        self.assertEqual(row3["status"], "read")
        self.assertEqual(row3["rating"], 5)
        self.assertEqual(row3["finished_at"], "2020-05-10")
        self.assertEqual(row3["tags"], "History, computing, Favorites")
        self.assertEqual(row3["reread_count"], 3)

    def test_read_log_crud_and_reread_count_invariants(self):
        with self.assertRaises(ra.BookNotVisibleError):
            ra.list_read_logs(self.u2, self.b1)
        with self.assertRaises(ra.BookNotVisibleError):
            ra.create_read_log(self.u2, self.b1, finished_at="2025-01-10")
        with self.assertRaises(ra.ReadLogNotFoundError):
            ra.delete_read_log(self.u1, self.b1, 99999)

        # First log on a book with NO meta row leaves reread_count=0 and does NOT create a meta row
        log1 = ra.create_read_log(
            self.u1,
            self.b1,
            started_at="2024-01-01",
            finished_at="2024-01-15",
            rating=4.0,
            notes="  first pass  ",
        )
        self.assertEqual(log1["reread_count"], 0)
        self.assertEqual(log1["rating"], 4)
        self.assertIs(type(log1["rating"]), int)
        self.assertEqual(log1["notes"], "first pass")
        with db.conn() as con:
            meta_row = con.execute(
                "SELECT status, started_at, finished_at, reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()
        self.assertIsNotNone(meta_row)
        self.assertEqual(meta_row["status"], "read")
        self.assertEqual(meta_row["started_at"], "2024-01-01")
        self.assertEqual(meta_row["finished_at"], "2024-01-15")
        self.assertEqual(meta_row["reread_count"], 0)

        # Second log increments reread_count to 1
        log2 = ra.create_read_log(
            self.u1,
            self.b1,
            started_at="2025-02-01",
            finished_at="2025-02-10",
            rating=4.5,
            notes="second pass",
        )
        self.assertEqual(log2["reread_count"], 1)

        # List ordered by COALESCE(finished_at, started_at, created_at) DESC, id DESC
        logs = ra.list_read_logs(self.u1, self.b1)
        self.assertEqual([x["id"] for x in logs], [log2["id"], log1["id"]])
        self.assertEqual(logs[0]["rating"], 4.5)
        self.assertEqual(logs[1]["rating"], 4)

        # Wrong user cannot delete another user's log
        with self.assertRaises(ra.ReadLogNotFoundError):
            ra.delete_read_log(self.u2, self.b1, log2["id"])

        # Deleting log2 leaves 1 remaining -> decrements reread_count 1 -> 0
        ra.delete_read_log(self.u1, self.b1, log2["id"])
        with db.conn() as con:
            rc = con.execute(
                "SELECT reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b1),
            ).fetchone()["reread_count"]
        self.assertEqual(rc, 0)

        # First log on a book already marked status='read' increments reread_count 0 -> 1
        ra.update_book_meta(self.u1, self.b2, status="read")
        b2_log = ra.create_read_log(self.u1, self.b2, finished_at="2025-03-01")
        self.assertEqual(b2_log["reread_count"], 1)
        # Deleting that log on a status='read' book decrements reread_count 1 -> 0
        ra.delete_read_log(self.u1, self.b2, b2_log["id"])
        with db.conn() as con:
            rc2 = con.execute(
                "SELECT reread_count FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b2),
            ).fetchone()["reread_count"]
        self.assertEqual(rc2, 0)

    def test_unified_finished_year_stats_and_goals(self):
        b3 = mk_book("Manual Read This Year", self.u1, f"sha-{self.u1}-3")
        b4 = mk_book("Old Read Last Year", self.u1, f"sha-{self.u1}-4")
        this_year = utc_today()
        last_year = f"{datetime.now(timezone.utc).year - 1}-06-15"

        # b1: both 100% progress this year AND status='read' finished_at this year -> counted ONCE
        ra.record_progress(self.u1, self.b1, 100)
        # b2: 100% progress this year only (status='want' prevents status='read') -> counted
        ra.update_book_meta(self.u1, self.b2, status="want")
        ra.record_progress(self.u1, self.b2, 100)
        # b3: manual status='read' with finished_at this year only (no progress row) -> counted
        ra.update_book_meta(self.u1, b3, status="read", finished_at=this_year)
        # b4: status='read' with finished_at last year -> NOT counted
        ra.update_book_meta(self.u1, b4, status="read", finished_at=last_year)

        # Reading sessions: today (15m), yesterday (10m), 4 days ago (20m) -> streak=2, month/total check
        with db.conn() as con:
            con.execute(
                "INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes, ts) "
                "VALUES(?,?,?,?,?,datetime('now'))",
                (self.u1, self.b1, 0, 20, 15.0),
            )
            con.execute(
                "INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes, ts) "
                "VALUES(?,?,?,?,?,datetime('now', '-1 day'))",
                (self.u1, self.b2, 0, 30, 10.0),
            )
            con.execute(
                "INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes, ts) "
                "VALUES(?,?,?,?,?,datetime('now', '-4 days'))",
                (self.u1, self.b1, 20, 50, 20.0),
            )

        stats = ra.get_reading_stats(self.u1)
        self.assertEqual(
            set(stats.keys()),
            {"minutes_month", "minutes_total", "streak_days", "finished_year", "days", "top_books"},
        )
        self.assertEqual(stats["finished_year"], 3)
        self.assertEqual(stats["streak_days"], 2)
        self.assertEqual(stats["minutes_total"], 45)
        self.assertEqual(len(stats["days"]), 30)
        self.assertEqual(stats["days"][-1]["date"], this_year)
        self.assertEqual(stats["days"][-1]["minutes"], 15.0)
        self.assertEqual(stats["top_books"][0]["id"], self.b1)
        self.assertEqual(stats["top_books"][0]["minutes"], 35.0)

        # Goals share exact unified finished_year and compute percentages capped at 100
        g0 = ra.get_reading_goals(self.u1)
        self.assertEqual(
            set(g0.keys()),
            {"yearly_books", "daily_minutes", "finished_year", "minutes_today", "yearly_pct", "daily_pct"},
        )
        self.assertEqual(g0["yearly_books"], 0)
        self.assertEqual(g0["finished_year"], 3)
        self.assertEqual(g0["minutes_today"], 15)
        self.assertEqual(g0["yearly_pct"], 0)
        self.assertEqual(g0["daily_pct"], 0)

        g1 = ra.set_reading_goals(self.u1, 6, 10)
        self.assertEqual(g1["yearly_books"], 6)
        self.assertEqual(g1["daily_minutes"], 10)
        self.assertEqual(g1["finished_year"], 3)
        self.assertEqual(g1["yearly_pct"], 50)
        self.assertEqual(g1["daily_pct"], 100)

        from app import errors
        with self.assertRaises(errors.ValidationError):
            ra.set_reading_goals(self.u1, -1, 10)
        with self.assertRaises(errors.ValidationError):
            ra.set_reading_goals(self.u1, 1001, 10)
        with self.assertRaises(errors.ValidationError):
            ra.set_reading_goals(self.u1, 10, 1441)
        with self.assertRaises(errors.ValidationError):
            ra.set_reading_goals(self.u1, True, 10)
        with self.assertRaises(errors.ValidationError):
            ra.create_read_log(self.u1, self.b1, notes="n" * 4001)

    def test_caller_transaction_and_shared_book_visibility(self):
        # Caller-managed transaction rolls back cleanly on exception
        with self.assertRaises(RuntimeError):
            with db.conn() as con:
                ra.record_progress(self.u1, self.b1, 55, cfi="c55", con=con)
                raise RuntimeError("abort")
        with db.conn() as con:
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM reading_progress WHERE user_id=? AND book_id=?",
                    (self.u1, self.b1),
                ).fetchone()
            )
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.u1, self.b1),
                ).fetchone()
            )

        # Direct share and collection share grant visibility to u2
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (self.b1, self.u1, self.u2),
            )
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.u1, "Shared Shelf"),
            ).lastrowid
            con.execute(
                "INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)",
                (cid, self.b2),
            )
            con.execute(
                "INSERT INTO collection_shares(collection_id, to_user) VALUES(?,?)",
                (cid, self.u2),
            )
        self.assertEqual(ra.record_progress(self.u2, self.b1, 10).status, "reading")
        self.assertEqual(ra.update_book_meta(self.u2, self.b2, status="want").meta["status"], "want")

    def test_book_visible_checks_shelf_shares_and_soft_delete(self):
        b3 = mk_book("Trashed Book", self.u1, f"sha-{self.u1}-trashed")
        with db.conn() as con:
            # Active shelf visible to owner, hidden from other user
            self.assertTrue(ra.book_visible(con, self.u1, self.b1))
            self.assertFalse(ra.book_visible(con, self.u2, self.b1))

            # Direct share grants visibility
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (self.b1, self.u1, self.u2),
            )
            self.assertTrue(ra.book_visible(con, self.u2, self.b1))

            # Collection share grants visibility
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.u1, "Col"),
            ).lastrowid
            con.execute(
                "INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)",
                (cid, self.b2),
            )
            con.execute(
                "INSERT INTO collection_shares(collection_id, to_user) VALUES(?,?)",
                (cid, self.u2),
            )
            self.assertTrue(ra.book_visible(con, self.u2, self.b2))

            # Soft-deleted book is excluded from visibility
            con.execute(
                "UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                (self.u1, b3),
            )
            self.assertFalse(ra.book_visible(con, self.u1, b3))

    def _progress_cfi(self, user_id: int, book_id: int) -> str:
        with db.conn() as con:
            return con.execute(
                "SELECT cfi FROM reading_progress WHERE user_id=? AND book_id=?",
                (user_id, book_id),
            ).fetchone()["cfi"]


class WorkGroupJournalAndReadLogSyncTests(unittest.TestCase):
    def setUp(self):
        self.u1 = mk_user("wg_alice")
        self.u2 = mk_user("wg_bob")
        self.b_epub = mk_book("Dune", self.u1, f"sha-wg-{self.u1}-epub")
        self.b_pdf = mk_book("Dune", self.u1, f"sha-wg-{self.u1}-pdf")
        with db.conn() as con:
            con.execute("UPDATE books SET ext='pdf' WHERE id=?", (self.b_pdf,))
            con.execute("UPDATE books SET work_group_id='wg-dune' WHERE id IN (?,?)", (self.b_epub, self.b_pdf))

    def tearDown(self):
        with db.conn() as con:
            for table in (
                "reading_log",
                "reading_sessions",
                "reading_progress",
                "reading_goals",
                "user_book_meta",
                "collection_shares",
                "collection_books",
                "collections",
                "shares",
                "user_books",
                "books",
                "users",
            ):
                con.execute(f"DELETE FROM {table}")

    def test_update_book_meta_and_progress_fan_out_keep_progress_per_file(self):
        res = ra.update_book_meta(
            self.u1,
            self.b_epub,
            status="reading",
            rating=4.5,
            review="Great",
            tags="sci-fi, desert",
        )
        self.assertIsNotNone(res.scrobble)
        self.assertEqual(res.scrobble.book["id"], self.b_epub)
        with db.conn() as con:
            m_pdf = con.execute(
                "SELECT status, rating, review, tags FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b_pdf),
            ).fetchone()
        self.assertEqual(m_pdf["status"], "reading")
        self.assertEqual(m_pdf["rating"], 4.5)
        self.assertEqual(m_pdf["review"], "Great")
        self.assertEqual(m_pdf["tags"], "sci-fi, desert")

        # Reading progress stays strictly per-file while status='read' fans out
        ra.record_progress(self.u1, self.b_epub, 100, cfi="epubcfi(/6/99)")
        ra.record_progress(self.u1, self.b_pdf, 20, cfi="page:20")
        with db.conn() as con:
            rp_epub = con.execute(
                "SELECT pct, cfi FROM reading_progress WHERE user_id=? AND book_id=?",
                (self.u1, self.b_epub),
            ).fetchone()
            rp_pdf = con.execute(
                "SELECT pct, cfi FROM reading_progress WHERE user_id=? AND book_id=?",
                (self.u1, self.b_pdf),
            ).fetchone()
            m_pdf2 = con.execute(
                "SELECT status, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b_pdf),
            ).fetchone()
        self.assertEqual((rp_epub["pct"], rp_epub["cfi"]), (100, "epubcfi(/6/99)"))
        self.assertEqual((rp_pdf["pct"], rp_pdf["cfi"]), (20, "page:20"))
        self.assertEqual(m_pdf2["status"], "read")
        self.assertEqual(m_pdf2["finished_at"], utc_today())

    def test_read_log_create_update_delete_fan_out_and_validation(self):
        from app import errors

        # Validation enforced before DB access
        with self.assertRaises(errors.ValidationError):
            ra.update_read_log(self.u1, self.b_epub, 1, rating=4.3)
        with self.assertRaises(errors.ValidationError):
            ra.update_read_log(self.u1, self.b_epub, 1, started_at="bad-date")
        with self.assertRaises(errors.ValidationError):
            ra.update_read_log(self.u1, self.b_epub, 1, notes="x" * 4001)
        with self.assertRaises(ra.EmptyUpdateError):
            ra.update_read_log(self.u1, self.b_epub, 1)

        ra.update_book_meta(self.u1, self.b_epub, status="reading", started_at="2026-01-01")
        created = ra.create_read_log(
            self.u1,
            self.b_epub,
            started_at="2026-01-01",
            finished_at="2026-01-10",
            rating=4.0,
            notes="First read",
        )
        pdf_logs = ra.list_read_logs(self.u1, self.b_pdf)
        self.assertEqual(len(pdf_logs), 1)
        self.assertEqual(pdf_logs[0]["notes"], "First read")

        # Summary fields synced (status -> read, finished_at -> 2026-01-10)
        with db.conn() as con:
            m = con.execute(
                "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b_pdf),
            ).fetchone()
        self.assertEqual(m["status"], "read")
        self.assertEqual(m["started_at"], "2026-01-01")
        self.assertEqual(m["finished_at"], "2026-01-10")

        # Edit read log updates sibling AND syncs summary finished_at
        edited = ra.update_read_log(
            self.u1,
            self.b_epub,
            created["id"],
            finished_at="2026-01-12",
            rating=4.5,
            notes="Edited note",
        )
        self.assertEqual(edited["finished_at"], "2026-01-12")
        self.assertEqual(edited["rating"], 4.5)
        self.assertEqual(edited["notes"], "Edited note")

        pdf_logs_after = ra.list_read_logs(self.u1, self.b_pdf)
        self.assertEqual(len(pdf_logs_after), 1)
        self.assertEqual(pdf_logs_after[0]["finished_at"], "2026-01-12")
        self.assertEqual(pdf_logs_after[0]["rating"], 4.5)
        self.assertEqual(pdf_logs_after[0]["notes"], "Edited note")

        with db.conn() as con:
            m2 = con.execute(
                "SELECT finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, self.b_epub),
            ).fetchone()
        self.assertEqual(m2["finished_at"], "2026-01-12")

        # Deleting removes from sibling too
        ra.delete_read_log(self.u1, self.b_epub, created["id"])
        self.assertEqual(ra.list_read_logs(self.u1, self.b_pdf), [])

    def test_merge_work_group_journals_and_finished_year_rereads(self):
        # Clear group first so we test linking merge
        with db.conn() as con:
            con.execute("UPDATE books SET work_group_id=NULL WHERE id IN (?,?)", (self.b_epub, self.b_pdf))
        ra.update_book_meta(
            self.u1,
            self.b_epub,
            status="want",
            rating=4.0,
            tags="sci-fi, classic",
            review="",
        )
        cur_yr = datetime.now(timezone.utc).year
        prev_yr = cur_yr - 1
        ra.update_book_meta(
            self.u1,
            self.b_pdf,
            status="read",
            started_at=f"{prev_yr}-05-01",
            finished_at=f"{prev_yr}-05-10",
            tags="Classic, hugo",
            review="Brilliant",
        )
        ra.create_read_log(self.u1, self.b_epub, started_at=f"{prev_yr}-05-01", finished_at=f"{prev_yr}-05-10", rating=4.0, notes="A")
        ra.create_read_log(self.u1, self.b_pdf, started_at=f"{cur_yr}-02-01", finished_at=f"{cur_yr}-02-08", rating=5.0, notes="Reread")

        with db.conn() as con:
            con.execute("UPDATE books SET work_group_id='wg-merged' WHERE id IN (?,?)", (self.b_epub, self.b_pdf))
            ra.merge_work_group_journals(con, self.u1, [self.b_epub, self.b_pdf])

        with db.conn() as con:
            for bid in (self.b_epub, self.b_pdf):
                m = con.execute(
                    "SELECT status, rating, started_at, finished_at, review, tags, reread_count "
                    "FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.u1, bid),
                ).fetchone()
                self.assertEqual(m["status"], "read")
                self.assertEqual(m["rating"], 4.0)
                self.assertEqual(m["started_at"], f"{prev_yr}-05-01")
                self.assertEqual(m["finished_at"], f"{prev_yr}-05-10")
                self.assertEqual(m["review"], "Brilliant")
                self.assertEqual(
                    {t.strip().lower() for t in m["tags"].split(",") if t.strip()},
                    {"sci-fi", "classic", "hugo"},
                )
                self.assertEqual(m["reread_count"], 1)
        self.assertEqual(len(ra.list_read_logs(self.u1, self.b_epub)), 2)
        self.assertEqual(len(ra.list_read_logs(self.u1, self.b_pdf)), 2)

        # Re-merging already-synced group does not double read logs
        with db.conn() as con:
            ra.merge_work_group_journals(con, self.u1, [self.b_epub, self.b_pdf])
        self.assertEqual(len(ra.list_read_logs(self.u1, self.b_epub)), 2)

        # Re-read logged in current year counts ONCE for the Work Group (not doubled for 2 editions)
        stats = ra.get_reading_stats(self.u1)
        goals = ra.get_reading_goals(self.u1)
        self.assertEqual(stats["finished_year"], 1)
        self.assertEqual(goals["finished_year"], 1)

        # Second reread in current year counts as 2 total finishes
        ra.create_read_log(
            self.u1,
            self.b_epub,
            started_at=f"{cur_yr}-07-01",
            finished_at=f"{cur_yr}-07-10",
            rating=5.0,
            notes="3rd pass",
        )
        self.assertEqual(ra.get_reading_stats(self.u1)["finished_year"], 2)

    def test_first_read_log_syncs_meta_and_finished_year_counts_distinct_meta_with_multiple_logs(self):
        b_fresh = mk_book("Fresh Log Book", self.u1, f"sha-fresh-log-{self.u1}")
        cur_yr = datetime.now(timezone.utc).year
        # No prior user_book_meta row exists; creating a finished read log syncs status='read' + dates
        log = ra.create_read_log(
            self.u1,
            b_fresh,
            started_at=f"{cur_yr}-01-02",
            finished_at=f"{cur_yr}-01-10",
            rating=4.5,
            notes="First read",
        )
        with db.conn() as con:
            m = con.execute(
                "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, b_fresh),
            ).fetchone()
        self.assertIsNotNone(m, "create_read_log must create user_book_meta summary row")
        self.assertEqual(m["status"], "read")
        self.assertEqual(m["started_at"], f"{cur_yr}-01-02")
        self.assertEqual(m["finished_at"], f"{cur_yr}-01-10")

        # Updating a read log when no user_book_meta exists also creates & syncs summary
        with db.conn() as con:
            con.execute("DELETE FROM user_book_meta WHERE user_id=? AND book_id=?", (self.u1, b_fresh))
        ra.update_read_log(self.u1, b_fresh, log["id"], finished_at=f"{cur_yr}-01-15")
        with db.conn() as con:
            m2 = con.execute(
                "SELECT status, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1, b_fresh),
            ).fetchone()
        self.assertIsNotNone(m2, "update_read_log must create user_book_meta summary row")
        self.assertEqual(m2["status"], "read")
        self.assertEqual(m2["finished_at"], f"{cur_yr}-01-15")

        # Book with meta.finished_at distinct from 2 read-log dates in current year counts 1 + 2 = 3
        b_multi = mk_book("Multi Reread Book", self.u1, f"sha-multi-reread-{self.u1}")
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, finished_at) VALUES(?, ?, 'read', ?)",
                (self.u1, b_multi, f"{cur_yr}-01-05"),
            )
            con.execute(
                "INSERT INTO reading_log(user_id, book_id, finished_at, notes) VALUES(?, ?, ?, 'r2')",
                (self.u1, b_multi, f"{cur_yr}-03-05"),
            )
            con.execute(
                "INSERT INTO reading_log(user_id, book_id, finished_at, notes) VALUES(?, ?, ?, 'r3')",
                (self.u1, b_multi, f"{cur_yr}-06-05"),
            )
        # b_fresh contributes 1, b_multi contributes 3 -> total 4
        self.assertEqual(ra.get_reading_stats(self.u1)["finished_year"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
