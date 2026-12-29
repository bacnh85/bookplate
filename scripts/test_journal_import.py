#!/usr/bin/env python3
"""Offline tests for Feature 4: Reading Journal, Tags, Wishlist, Multi-Format
Grouping, Goodreads/StoryGraph/Calibre Imports, and Hardcover Scrobbling.

Run: .venv/bin/python scripts/test_journal_import.py
"""
import asyncio
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-journal-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, main, services  # noqa: E402
from app.routers import journal as journal_router  # noqa: E402


def _create_user(username: str, role: str = "user") -> tuple[dict, str]:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, auth.hash_password("secret6"), role, "active"),
        )
        u = dict(con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())
    tok = auth.make_token(u["id"], u["token_version"])
    return u, tok


def _seed_book(
    user_id: int,
    sha: str,
    *,
    title: str,
    ext: str = "epub",
    size: int = 2048,
    authors: str = "",
    isbn: str = "",
    series: str | None = None,
    series_index: float | None = None,
    locked_fields: str = "",
) -> int:
    with db.conn() as con:
        cur = con.execute(
            """INSERT INTO books(sha256, ext, size, title, norm_title, authors, isbn,
                                 series, series_index, locked_fields, added_by)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                sha,
                ext,
                size,
                title,
                services.norm_title(title),
                authors,
                isbn,
                series,
                series_index,
                locked_fields,
                user_id,
            ),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (user_id, bid))
    return bid


class JournalAndImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)

    def setUp(self):
        self.u1, self.t1 = _create_user("alice")
        self.u2, self.t2 = _create_user("bob")
        self.h1 = {"Authorization": f"Bearer {self.t1}"}
        self.h2 = {"Authorization": f"Bearer {self.t2}"}

    def tearDown(self):
        with db.conn() as con:
            for t in (
                "user_integrations",
                "wishlist",
                "reading_log",
                "user_book_meta",
                "reading_sessions",
                "reading_progress",
                "shares",
                "user_books",
                "books",
                "users",
            ):
                con.execute(f"DELETE FROM {t}")

    def test_legacy_integer_rating_column_accepts_half_star_after_migration(self):
        legacy_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-legacy-db-"))
        legacy_db = legacy_dir / "legacy.db"
        old_dir, old_path = db.DATA_DIR, db.DB_PATH
        try:
            db.DATA_DIR, db.DB_PATH = legacy_dir, legacy_db
            db.init()
            with db.conn() as con:
                con.execute("INSERT INTO users(id, username, password_hash) VALUES(2, 'legacy', 'x')")
                con.execute("INSERT INTO books(id, sha256, ext, size, title) VALUES(1, 'abc', 'epub', 100, 'Dune')")
                con.execute("DROP TABLE user_book_meta")
                con.execute(
                    """CREATE TABLE user_book_meta(
                         user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                         book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                         status TEXT CHECK(status IN ('want','reading','read','dnf')),
                         rating INTEGER CHECK(rating BETWEEN 0 AND 5),
                         updated_at TEXT DEFAULT (datetime('now')),
                         PRIMARY KEY(user_id, book_id)
                       )"""
                )
            db.init()
            with db.conn() as c2:
                c2.execute(
                    "INSERT INTO user_book_meta(user_id, book_id, status, rating) VALUES(2, 1, 'read', 4.5)"
                )
                row = c2.execute("SELECT rating FROM user_book_meta WHERE user_id=2 AND book_id=1").fetchone()
                self.assertEqual(row["rating"], 4.5)
                cols = {r["name"] for r in c2.execute("PRAGMA table_info(user_book_meta)")}
                self.assertTrue({"started_at", "finished_at", "review", "tags", "reread_count"}.issubset(cols))
        finally:
            db.DATA_DIR, db.DB_PATH = old_dir, old_path

    def test_half_star_dates_tags_review_and_reread_log(self):
        bid = _seed_book(self.u1["id"], "sha-j-1", title="Dune", authors="Frank Herbert")

        # Reject non-0.5 increments and bad date
        r_bad = self.client.put(f"/api/books/{bid}/meta", headers=self.h1, json={"rating": 4.3})
        self.assertEqual(r_bad.status_code, 422)
        r_bad_date = self.client.put(f"/api/books/{bid}/meta", headers=self.h1, json={"started_at": "2025-13-99"})
        self.assertEqual(r_bad_date.status_code, 422)

        # Half-star rating + reading auto-populates started_at
        r1 = self.client.put(f"/api/books/{bid}/meta", headers=self.h1, json={"status": "reading", "rating": 4.5})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json(), {"status": "reading", "rating": 4.5})

        g1 = self.client.get(f"/api/books/{bid}", headers=self.h1)
        self.assertEqual(g1.status_code, 200)
        self.assertRegex(g1.json()["started_at"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIsNone(g1.json()["finished_at"])

        # Whole-number float normalizes to int; finished_at auto-populates on 'read'
        r2 = self.client.put(f"/api/books/{bid}/meta", headers=self.h1, json={"status": "read", "rating": 4.0})
        self.assertEqual(r2.json(), {"status": "read", "rating": 4})
        self.assertIs(type(r2.json()["rating"]), int)

        # Tags normalization + review + reread_count
        r3 = self.client.put(
            f"/api/books/{bid}/meta",
            headers=self.h1,
            json={
                "tags": "  Sci-Fi ,  desert   planet , sci-fi , Hugo ",
                "review": "Masterpiece.",
                "finished_at": "2025-02-14",
            },
        )
        self.assertEqual(r3.status_code, 200)
        j3 = r3.json()
        self.assertEqual(j3["tags"], "Sci-Fi, desert planet, Hugo")
        self.assertEqual(j3["review"], "Masterpiece.")
        self.assertEqual(j3["finished_at"], "2025-02-14")

        # /api/tags aggregation
        tags_resp = self.client.get("/api/tags", headers=self.h1)
        self.assertEqual(tags_resp.status_code, 200)
        tag_map = {t["tag"]: t["count"] for t in tags_resp.json()}
        self.assertEqual(tag_map, {"Sci-Fi": 1, "desert planet": 1, "Hugo": 1})

        # Reading log CRUD (book is already 'read', so adding a log increments reread_count)
        rl_post = self.client.post(
            f"/api/books/{bid}/reads",
            headers=self.h1,
            json={"started_at": "2026-01-01", "finished_at": "2026-01-10", "rating": 5.0, "notes": "2nd pass"},
        )
        self.assertEqual(rl_post.status_code, 201)
        log_id = rl_post.json()["id"]
        self.assertEqual(rl_post.json()["rating"], 5)
        self.assertEqual(rl_post.json()["reread_count"], 1)

        # PATCH updates read log entry and validates bounds
        rl_bad = self.client.patch(f"/api/books/{bid}/reads/{log_id}", headers=self.h1, json={"rating": 4.2})
        self.assertEqual(rl_bad.status_code, 422)
        rl_patch = self.client.patch(
            f"/api/books/{bid}/reads/{log_id}",
            headers=self.h1,
            json={"finished_at": "2026-01-14", "rating": 4.5, "notes": "2nd pass edited"},
        )
        self.assertEqual(rl_patch.status_code, 200)
        self.assertEqual(rl_patch.json()["finished_at"], "2026-01-14")
        self.assertEqual(rl_patch.json()["rating"], 4.5)
        self.assertEqual(rl_patch.json()["notes"], "2nd pass edited")
        self.assertEqual(
            self.client.patch(f"/api/books/{bid}/reads/{log_id}", headers=self.h2, json={"notes": "nope"}).status_code,
            404,
        )

        rl_list = self.client.get(f"/api/books/{bid}/reads", headers=self.h1)
        self.assertEqual(rl_list.status_code, 200)
        self.assertEqual(len(rl_list.json()), 1)
        self.assertEqual(rl_list.json()[0]["notes"], "2nd pass edited")

        # Non-visible user gets 404 on list and create
        self.assertEqual(self.client.get(f"/api/books/{bid}/reads", headers=self.h2).status_code, 404)
        self.assertEqual(
            self.client.post(f"/api/books/{bid}/reads", headers=self.h2, json={"notes": "nope"}).status_code,
            404,
        )

        # Delete log decrements reread_count back to 0; deleting again returns 404
        self.assertEqual(self.client.delete(f"/api/books/{bid}/reads/{log_id}", headers=self.h1).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/books/{bid}/reads/{log_id}", headers=self.h1).status_code, 404)
        self.assertEqual(self.client.get(f"/api/books/{bid}", headers=self.h1).json()["reread_count"], 0)

    def test_multi_format_grouping_and_list_collapse(self):
        b_pdf = _seed_book(self.u1["id"], "sha-grp-pdf", title="Hyperion", ext="pdf", size=5000, authors="Dan Simmons")
        b_epub = _seed_book(self.u1["id"], "sha-grp-epub", title="Hyperion", ext="epub", size=1200, authors="Dan Simmons")
        _seed_book(self.u1["id"], "sha-other", title="Solaris", ext="epub", size=900, authors="Stanislaw Lem")

        # Self-group rejected
        self.assertEqual(
            self.client.post(f"/api/books/{b_pdf}/group", headers=self.h1, json={"other_book_id": b_pdf}).status_code,
            400,
        )
        # Other user's book rejected 404
        b_bob = _seed_book(self.u2["id"], "sha-bob", title="Other", ext="epub")
        self.assertEqual(
            self.client.post(f"/api/books/{b_pdf}/group", headers=self.h1, json={"other_book_id": b_bob}).status_code,
            404,
        )

        # Link PDF and EPUB
        grp = self.client.post(f"/api/books/{b_pdf}/group", headers=self.h1, json={"other_book_id": b_epub})
        self.assertEqual(grp.status_code, 200)
        gid = grp.json()["work_group_id"]
        self.assertTrue(gid)
        self.assertEqual({f["id"] for f in grp.json()["formats"]}, {b_pdf, b_epub})

        # Detail includes alt_formats excluding self
        det = self.client.get(f"/api/books/{b_epub}", headers=self.h1).json()
        self.assertEqual([f["id"] for f in det["alt_formats"]], [b_pdf])

        # list_books without group_editions keeps all 3
        ungrouped = self.client.get("/api/books", headers=self.h1).json()
        self.assertEqual(len(ungrouped), 3)

        # list_books?group_editions=1&limit=1 collapses to 2 total, picks EPUB over PDF, accurate X-Total-Count
        r_col = self.client.get("/api/books?group_editions=1&limit=1&offset=0", headers=self.h1)
        self.assertEqual(r_col.status_code, 200)
        self.assertEqual(r_col.headers.get("X-Total-Count"), "2")
        self.assertEqual(len(r_col.json()), 1)

        r_all_col = self.client.get("/api/books?group_editions=1", headers=self.h1).json()
        self.assertEqual(len(r_all_col), 2)
        hyp = next(x for x in r_all_col if x["title"] == "Hyperion")
        self.assertEqual(hyp["id"], b_epub)  # epub preferred over pdf
        self.assertEqual([f["id"] for f in hyp["alt_formats"]], [b_pdf])

        # Ungrouping clears singleton group on both
        self.assertEqual(self.client.delete(f"/api/books/{b_pdf}/group", headers=self.h1).status_code, 200)
        det_epub = self.client.get(f"/api/books/{b_epub}", headers=self.h1).json()
        self.assertEqual(det_epub["alt_formats"], [])
        self.assertIsNone(det_epub["work_group_id"])

        # Non-uploader / non-admin (even when book is shared to them) gets 403 on POST/DELETE /group
        b_u2_own = _seed_book(self.u2["id"], "sha-u2-own", title="Bob Book", ext="epub")
        with db.conn() as con:
            con.execute("INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)", (b_pdf, self.u1["id"], self.u2["id"]))
        self.assertEqual(
            self.client.post(f"/api/books/{b_pdf}/group", headers=self.h2, json={"other_book_id": b_u2_own}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/books/{b_u2_own}/group", headers=self.h2, json={"other_book_id": b_pdf}).status_code,
            403,
        )
        self.assertEqual(self.client.delete(f"/api/books/{b_pdf}/group", headers=self.h2).status_code, 403)

        # Merging two groups never alters an unowned book sharing the secondary group ID
        with db.conn() as con:
            con.execute("UPDATE books SET work_group_id='g1' WHERE id=?", (b_pdf,))
            con.execute("UPDATE books SET work_group_id='g2' WHERE id IN (?,?)", (b_epub, b_bob))
        r_merge = self.client.post(f"/api/books/{b_pdf}/group", headers=self.h1, json={"other_book_id": b_epub})
        self.assertEqual(r_merge.status_code, 200)
        with db.conn() as con:
            self.assertEqual(con.execute("SELECT work_group_id FROM books WHERE id=?", (b_epub,)).fetchone()["work_group_id"], "g1")
            self.assertEqual(con.execute("SELECT work_group_id FROM books WHERE id=?", (b_bob,)).fetchone()["work_group_id"], "g2")

    def test_wishlist_crud_and_isolation(self):
        # Bad cover_url rejected
        bad = self.client.post(
            "/api/wishlist",
            headers=self.h1,
            json={"title": "Book", "cover_url": "javascript:alert(1)"},
        )
        self.assertEqual(bad.status_code, 422)

        r = self.client.post(
            "/api/wishlist",
            headers=self.h1,
            json={"title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": "9780441478125", "notes": "Next up"},
        )
        self.assertEqual(r.status_code, 201)
        wid = r.json()["id"]

        self.assertEqual(len(self.client.get("/api/wishlist", headers=self.h1).json()), 1)
        self.assertEqual(len(self.client.get("/api/wishlist", headers=self.h2).json()), 0)
        # PATCH /api/wishlist/{id}
        p_other = self.client.patch(f"/api/wishlist/{wid}", headers=self.h2, json={"notes": "nope"})
        self.assertEqual(p_other.status_code, 404)
        p_ok = self.client.patch(
            f"/api/wishlist/{wid}",
            headers=self.h1,
            json={"series": "Hainish Cycle", "series_index": 4, "notes": "Updated note"},
        )
        self.assertEqual(p_ok.status_code, 200)
        self.assertEqual(p_ok.json()["series"], "Hainish Cycle")
        self.assertEqual(p_ok.json()["series_index"], 4.0)
        self.assertEqual(p_ok.json()["notes"], "Updated note")
        self.assertEqual(self.client.delete(f"/api/wishlist/{wid}", headers=self.h2).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/wishlist/{wid}", headers=self.h1).status_code, 200)
        self.assertEqual(len(self.client.get("/api/wishlist", headers=self.h1).json()), 0)

    def test_goodreads_and_storygraph_csv_imports(self):
        b1 = _seed_book(self.u1["id"], "sha-gr-1", title="Dune", authors="Frank Herbert", isbn="9780441172719")
        b1_pdf = _seed_book(self.u1["id"], "sha-gr-1-pdf", title="Dune", ext="pdf", authors="Frank Herbert")
        with db.conn() as con:
            con.execute("UPDATE books SET work_group_id='wg-gr-dune' WHERE id IN (?,?)", (b1, b1_pdf))
        b2 = _seed_book(self.u1["id"], "sha-sg-2", title="Neuromancer", authors="William Gibson")

        gr_csv = (
            'Book Id,Title,Author,Additional Authors,ISBN,ISBN13,My Rating,Date Read,Date Started,Bookshelves,Exclusive Shelf,My Review,Read Count\n'
            '1,Dune,Frank Herbert,,="0441172719",="9780441172719",5,2024/05/10,2024/05/01,"sci-fi, favorites",read,"Incredible worldbuilding",2\n'
            '2,The Dispossessed,Ursula K. Le Guin,,,="9780061054884",0,,,,"to-read",,0\n'
        ).encode("utf-8")

        res_gr = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("goodreads.csv", gr_csv, "text/csv")},
            data={"add_unmatched_to_wishlist": "true"},
        )
        self.assertEqual(res_gr.status_code, 200)
        j_gr = res_gr.json()
        self.assertEqual(j_gr["format_detected"], "goodreads")
        self.assertEqual(j_gr["matched"], 1)
        self.assertEqual(j_gr["updated"], 1)
        self.assertEqual(j_gr["wishlisted"], 1)

        d1 = self.client.get(f"/api/books/{b1}", headers=self.h1).json()
        self.assertEqual(d1["status"], "read")
        self.assertEqual(d1["rating"], 5)
        self.assertEqual(d1["started_at"], "2024-05-01")
        self.assertEqual(d1["finished_at"], "2024-05-10")
        self.assertEqual(d1["tags"], "sci-fi, favorites")
        self.assertEqual(d1["review"], "Incredible worldbuilding")
        self.assertEqual(d1["reread_count"], 1)
        # Linked Edition in Work Group receives imported journal via fan-out
        d1_pdf = self.client.get(f"/api/books/{b1_pdf}", headers=self.h1).json()
        self.assertEqual(d1_pdf["status"], "read")
        self.assertEqual(d1_pdf["rating"], 5)
        self.assertEqual(d1_pdf["tags"], "sci-fi, favorites")
        self.assertEqual(d1_pdf["reread_count"], 1)

        wl = self.client.get("/api/wishlist", headers=self.h1).json()
        self.assertEqual(len(wl), 1)
        self.assertEqual(wl[0]["title"], "The Dispossessed")
        self.assertEqual(wl[0]["source"], "goodreads")

        # StoryGraph CSV with multiple Read Dates ranges (implies 1 re-read)
        sg_csv = (
            "Title,Authors,ISBN/UID,Read Status,Read Dates,Last Date Read,Star Rating,Review,Tags\n"
            'Neuromancer,William Gibson,,read,"2023-04-01 - 2023-04-10, 2025-01-02 - 2025-01-12",2025-01-12,4.5,"Classic cyberpunk","cyberpunk, classic"\n'
        ).encode("utf-8")
        res_sg = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("storygraph.csv", sg_csv, "text/csv")},
            data={"add_unmatched_to_wishlist": "false"},
        )
        self.assertEqual(res_sg.status_code, 200)
        self.assertEqual(res_sg.json()["format_detected"], "storygraph")
        self.assertEqual(res_sg.json()["matched"], 1)

        d2 = self.client.get(f"/api/books/{b2}", headers=self.h1).json()
        self.assertEqual(d2["status"], "read")
        self.assertEqual(d2["rating"], 4.5)
        self.assertEqual(d2["started_at"], "2025-01-02")
        self.assertEqual(d2["finished_at"], "2025-01-12")
        self.assertEqual(d2["tags"], "cyberpunk, classic")
        self.assertEqual(d2["reread_count"], 1)

        # Malformed / unrecognized CSV rejected 400
        bad_csv = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("bad.csv", b"foo,bar\n1,2\n", "text/csv")},
        )
        self.assertEqual(bad_csv.status_code, 400)

        # CSV with NUL byte returns clean 400 (not 500)
        nul_csv = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("nul.csv", b"Title,Exclusive Shelf\nDune\x00,read\n", "text/csv")},
        )
        self.assertEqual(nul_csv.status_code, 400)

        # CSV with 'nan' rating skips rating cleanly without 500
        nan_csv = (
            "Title,Author,My Rating,Exclusive Shelf\n"
            "Neuromancer,William Gibson,nan,read\n"
        ).encode("utf-8")
        r_nan = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("nan.csv", nan_csv, "text/csv")},
        )
        self.assertEqual(r_nan.status_code, 200)
        self.assertEqual(self.client.get(f"/api/books/{b2}", headers=self.h1).json()["rating"], 4.5)

        # Historical 'read' row missing Date Read does NOT auto-fill today's finished_at,
        # and a no-op re-import leaves updated_at untouched (updated == 0).
        b3 = _seed_book(self.u1["id"], "sha-gr-hist", title="Snow Crash", authors="Neal Stephenson")
        hist_csv = (
            "Title,Author,My Rating,Date Read,Exclusive Shelf\n"
            "Snow Crash,Neal Stephenson,4,,read\n"
        ).encode("utf-8")
        r_hist = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("hist.csv", hist_csv, "text/csv")},
        )
        self.assertEqual(r_hist.status_code, 200)
        self.assertEqual(r_hist.json()["updated"], 1)
        d3 = self.client.get(f"/api/books/{b3}", headers=self.h1).json()
        self.assertEqual(d3["status"], "read")
        self.assertIsNone(d3["finished_at"])

        with db.conn() as con:
            con.execute(
                "UPDATE user_book_meta SET updated_at='2020-01-01 00:00:00' WHERE user_id=? AND book_id=?",
                (self.u1["id"], b3),
            )
        r_hist_again = self.client.post(
            "/api/import/goodreads",
            headers=self.h1,
            files={"file": ("hist.csv", hist_csv, "text/csv")},
        )
        self.assertEqual(r_hist_again.status_code, 200)
        self.assertEqual(r_hist_again.json()["updated"], 0)
        with db.conn() as con:
            ts = con.execute(
                "SELECT updated_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                (self.u1["id"], b3),
            ).fetchone()["updated_at"]
        self.assertEqual(ts, "2020-01-01 00:00:00")

    def test_calibre_db_import_and_rejection(self):
        b_match = _seed_book(
            self.u1["id"],
            "sha-cal-1",
            title="Foundation",
            authors="Isaac Asimov",
            locked_fields='["isbn"]',  # isbn locked; series should still populate
        )

        # Build synthetic Calibre metadata.db
        cal_path = _TMP / "calibre_meta.db"
        c = sqlite3.connect(cal_path)
        c.executescript(
            """
            CREATE TABLE books(id INTEGER PRIMARY KEY, title TEXT, series_index REAL DEFAULT 1.0, isbn TEXT DEFAULT '', pubdate TEXT DEFAULT '');
            CREATE TABLE authors(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link(id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link(id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link(id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings(id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link(id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages(id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link(id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE identifiers(id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);
            CREATE TABLE comments(id INTEGER PRIMARY KEY, book INTEGER, text TEXT);
            """
        )
        c.execute("INSERT INTO books(id, title, series_index, pubdate) VALUES(1, 'Foundation', 1.0, '1951-06-01 00:00:00+00:00')")
        c.execute("INSERT INTO books(id, title, series_index, pubdate) VALUES(2, 'Second Foundation', 3.0, '0101-01-01 00:00:00+00:00')")
        c.execute("INSERT INTO authors(id, name) VALUES(1, 'Isaac Asimov')")
        c.execute("INSERT INTO books_authors_link(id, book, author) VALUES(1, 1, 1), (2, 2, 1)")
        c.execute("INSERT INTO series(id, name) VALUES(1, 'Foundation Series')")
        c.execute("INSERT INTO books_series_link(id, book, series) VALUES(1, 1, 1), (2, 2, 1)")
        c.execute("INSERT INTO tags(id, name) VALUES(1, 'Sci-Fi'), (2, 'Galactic Empire')")
        c.execute("INSERT INTO books_tags_link(id, book, tag) VALUES(1, 1, 1), (2, 1, 2)")
        c.execute("INSERT INTO ratings(id, rating) VALUES(1, 9)")  # 9/2 = 4.5 stars
        c.execute("INSERT INTO books_ratings_link(id, book, rating) VALUES(1, 1, 1)")
        c.execute("INSERT INTO languages(id, lang_code) VALUES(1, 'eng')")
        c.execute("INSERT INTO books_languages_link(id, book, lang_code) VALUES(1, 1, 1)")
        c.execute("INSERT INTO identifiers(id, book, type, val) VALUES(1, 1, 'isbn', '9780553293357')")
        c.execute("INSERT INTO comments(id, book, text) VALUES(1, 1, '<p>Psychohistory saga.</p>')")
        c.commit()
        c.close()

        cal_bytes = cal_path.read_bytes()
        r = self.client.post(
            "/api/import/calibre",
            headers=self.h1,
            files={"file": ("metadata.db", cal_bytes, "application/x-sqlite3")},
            data={"add_unmatched_to_wishlist": "true"},
        )
        self.assertEqual(r.status_code, 200)
        j = r.json()
        self.assertEqual(j["total_books"], 2)
        self.assertEqual(j["matched"], 1)
        self.assertEqual(j["updated"], 1)
        self.assertEqual(j["wishlisted"], 1)

        d = self.client.get(f"/api/books/{b_match}", headers=self.h1).json()
        self.assertEqual(d["rating"], 4.5)
        self.assertEqual(d["tags"], "Sci-Fi, Galactic Empire")
        self.assertEqual(d["series"], "Foundation Series")
        self.assertEqual(d["series_index"], 1.0)
        self.assertEqual(d["isbn"], "")  # locked field preserved!
        self.assertEqual(d["description"], "Psychohistory saga.")
        self.assertEqual(d["review"], "")
        self.assertEqual(d["year"], 1951)
        self.assertEqual(d["language"], "eng")

        wl = self.client.get("/api/wishlist", headers=self.h1).json()
        self.assertEqual(len(wl), 1)
        self.assertEqual(wl[0]["title"], "Second Foundation")
        self.assertEqual(wl[0]["source"], "calibre")

        # Non-SQLite file rejected 400
        bad = self.client.post(
            "/api/import/calibre",
            headers=self.h1,
            files={"file": ("metadata.db", b"not a sqlite file at all", "application/octet-stream")},
        )
        self.assertEqual(bad.status_code, 400)

        # Non-numeric Calibre rating / series_index skips cleanly without 500
        cal_bad_num_path = _TMP / "calibre_bad_num.db"
        c2 = sqlite3.connect(cal_bad_num_path)
        c2.executescript(
            """
            CREATE TABLE books(id INTEGER PRIMARY KEY, title TEXT, series_index TEXT, isbn TEXT DEFAULT '');
            CREATE TABLE authors(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link(id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE series(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link(id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings(id INTEGER PRIMARY KEY, rating TEXT);
            CREATE TABLE books_ratings_link(id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            """
        )
        c2.execute("INSERT INTO books(id, title, series_index) VALUES(1, 'Foundation', 'not-a-float')")
        c2.execute("INSERT INTO authors(id, name) VALUES(1, 'Isaac Asimov')")
        c2.execute("INSERT INTO books_authors_link(id, book, author) VALUES(1, 1, 1)")
        c2.execute("INSERT INTO series(id, name) VALUES(1, 'Foundation Series')")
        c2.execute("INSERT INTO books_series_link(id, book, series) VALUES(1, 1, 1)")
        c2.execute("INSERT INTO ratings(id, rating) VALUES(1, 'not-a-number')")
        c2.execute("INSERT INTO books_ratings_link(id, book, rating) VALUES(1, 1, 1)")
        c2.commit()
        c2.close()
        r_bad_num = self.client.post(
            "/api/import/calibre",
            headers=self.h1,
            files={"file": ("metadata.db", cal_bad_num_path.read_bytes(), "application/x-sqlite3")},
        )
        self.assertEqual(r_bad_num.status_code, 200)
        self.assertEqual(r_bad_num.json()["matched"], 1)

    def test_hardcover_integration_masking_and_scrobble(self):
        # Initially unconfigured
        g0 = self.client.get("/api/integrations/hardcover", headers=self.h1).json()
        self.assertFalse(g0["configured"])
        self.assertEqual(g0["token_hint"], "")

        # Save token (with Bearer prefix stripped & masked)
        p1 = self.client.put(
            "/api/integrations/hardcover",
            headers=self.h1,
            json={"token": "Bearer secret-hc-token-9876", "enabled": True},
        )
        self.assertEqual(p1.status_code, 200)
        self.assertTrue(p1.json()["configured"])
        self.assertTrue(p1.json()["enabled"])
        self.assertEqual(p1.json()["token_hint"], "…9876")
        self.assertNotIn("secret-hc-token-9876", str(p1.json()))

        # Toggle enabled=False with blank token preserves existing token
        p2 = self.client.put(
            "/api/integrations/hardcover",
            headers=self.h1,
            json={"token": "", "enabled": False},
        )
        self.assertTrue(p2.json()["configured"])
        self.assertFalse(p2.json()["enabled"])
        self.assertEqual(p2.json()["token_hint"], "…9876")

        # Re-enable and test mocked scrobble_to_hardcover
        self.client.put(
            "/api/integrations/hardcover",
            headers=self.h1,
            json={"token": "", "enabled": True},
        )

        class FakeResp:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        calls = []

        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                calls.append((url, headers, json))
                if "SearchBooks" in json["query"]:
                    return FakeResp({
                        "data": {
                            "search": {
                                "results": {
                                    "hits": [{
                                        "document": {
                                            "id": 4242,
                                            "title": "Dune",
                                            "author_names": ["Frank Herbert"],
                                            "isbns": ["9780441172719"],
                                        }
                                    }]
                                }
                            }
                        }
                    })
                if "InsertUserBookRead" in json["query"]:
                    return FakeResp({"data": {"insert_user_book_read": {"id": 77}}})
                return FakeResp({"data": {"insert_user_book": {"id": 99}}})

        with patch.object(journal_router.httpx, "AsyncClient", FakeClient):
            ok = asyncio.run(
                journal_router.scrobble_to_hardcover(
                    self.u1["id"],
                    {"title": "Dune", "authors": "Frank Herbert", "isbn": "9780441172719"},
                    {
                        "status": "read",
                        "rating": 4.5,
                        "started_at": "2025-01-01",
                        "finished_at": "2025-01-10",
                        "review": "Masterpiece.",
                    },
                )
            )
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["Authorization"], "Bearer secret-hc-token-9876")
        mut_vars = calls[1][2]["variables"]["object"]
        self.assertEqual(mut_vars["book_id"], 4242)
        self.assertEqual(mut_vars["status_id"], 3)
        self.assertEqual(mut_vars["rating"], 4.5)
        self.assertEqual(mut_vars["review_raw"], "Masterpiece.")

        g_after = self.client.get("/api/integrations/hardcover", headers=self.h1).json()
        self.assertIsNotNone(g_after["last_sync_at"])
        self.assertEqual(g_after["last_error"], "")
        self.assertIsNone(g_after["last_error_at"])

        # Real HTTP PUT /api/books/{id}/meta triggers scrobble_to_hardcover via BackgroundTasks
        bid = _seed_book(self.u1["id"], "sha-hc-http", title="Dune", authors="Frank Herbert", isbn="9780441172719")
        calls.clear()
        with patch.object(journal_router.httpx, "AsyncClient", FakeClient):
            r_meta = self.client.put(
                f"/api/books/{bid}/meta",
                headers=self.h1,
                json={"status": "reading", "rating": 4.5},
            )
        self.assertEqual(r_meta.status_code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][2]["variables"]["object"]["status_id"], 2)
        self.assertEqual(calls[1][2]["variables"]["object"]["rating"], 4.5)

        # Short token (<=4 chars) masks cleanly without leaking characters
        p_short = self.client.put(
            "/api/integrations/hardcover",
            headers=self.h1,
            json={"token": "abcd", "enabled": True},
        )
        self.assertEqual(p_short.status_code, 200)
        self.assertEqual(p_short.json()["token_hint"], "••••")
        self.assertNotIn("abcd", str(p_short.json()))

        # Delete integration
        self.assertEqual(self.client.delete("/api/integrations/hardcover", headers=self.h1).status_code, 200)
        self.assertFalse(self.client.get("/api/integrations/hardcover", headers=self.h1).json()["configured"])

    def test_hardcover_matching_errors_rereads_and_test_endpoints(self):
        self.client.put(
            "/api/integrations/hardcover",
            headers=self.h1,
            json={"token": "hc-user-tok-1234", "enabled": True},
        )
        bid = _seed_book(
            self.u1["id"],
            "sha-hc-harden",
            title="The Left Hand of Darkness",
            authors="Ursula K. Le Guin",
            isbn="9780441478125",
        )
        with db.conn() as con:
            con.execute(
                "INSERT INTO reading_log(user_id, book_id, started_at, finished_at, rating, notes) "
                "VALUES(?,?,?,?,?,?)",
                (self.u1["id"], bid, "2024-02-01", "2024-02-14", 5.0, "Re-read"),
            )

        class FakeResp:
            def __init__(self, payload, status_code=200):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        # 1. Blind docs[0] mismatch is rejected and surfaces last_error / last_error_at
        class MismatchClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                return FakeResp({
                    "data": {
                        "search": {
                            "results": {
                                "hits": [{
                                    "document": {
                                        "id": 999,
                                        "title": "Totally Different Book",
                                        "author_names": ["Someone Else"],
                                        "isbns": ["9780000000001"],
                                    }
                                }]
                            }
                        }
                    }
                })

        with patch.object(journal_router.httpx, "AsyncClient", MismatchClient):
            ok = asyncio.run(
                journal_router.scrobble_to_hardcover(
                    self.u1["id"],
                    {"id": bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": "9780441478125"},
                    {"status": "read", "rating": 5.0, "review": "Brilliant."},
                )
            )
        self.assertFalse(ok)
        cfg_err = self.client.get("/api/integrations/hardcover", headers=self.h1).json()
        self.assertIn("match", cfg_err["last_error"].lower())
        self.assertIsNotNone(cfg_err["last_error_at"])

        # 2. Match in hits[1] by title+author (even with no ISBN overlap), sync review & read logs, clear last_error
        calls = []

        class MatchSecondAndReadsClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                calls.append((url, headers, json))
                q = json["query"]
                if "SearchBooks" in q:
                    return FakeResp({
                        "data": {
                            "search": {
                                "results": {
                                    "hits": [
                                        {"document": {"id": 111, "title": "Wrong Book", "author_names": ["Other"]}},
                                        {"document": {"id": 222, "title": "The Left Hand of Darkness", "author_names": ["Ursula K. Le Guin"]}},
                                    ]
                                }
                            }
                        }
                    })
                if "InsertUserBookRead" in q:
                    return FakeResp({"data": {"insert_user_book_read": {"id": 88}}})
                return FakeResp({"data": {"insert_user_book": {"id": 55}}})

        with patch.object(journal_router.httpx, "AsyncClient", MatchSecondAndReadsClient):
            ok2 = asyncio.run(
                journal_router.scrobble_to_hardcover(
                    self.u1["id"],
                    {"id": bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": ""},
                    {"status": "read", "rating": 5.0, "review": "Unforgettable."},
                )
            )
        self.assertTrue(ok2)
        self.assertEqual(calls[1][2]["variables"]["object"]["book_id"], 222)
        self.assertEqual(calls[1][2]["variables"]["object"]["review_raw"], "Unforgettable.")
        self.assertTrue(any("InsertUserBookRead" in c[2]["query"] for c in calls))
        read_call = next(c for c in calls if "InsertUserBookRead" in c[2]["query"])
        self.assertEqual(read_call[2]["variables"]["user_book_id"], 55)
        self.assertEqual(read_call[2]["variables"]["user_book_read"]["started_at"], "2024-02-01")
        self.assertEqual(read_call[2]["variables"]["user_book_read"]["finished_at"], "2024-02-14")

        cfg_ok = self.client.get("/api/integrations/hardcover", headers=self.h1).json()
        self.assertEqual(cfg_ok["last_error"], "")
        self.assertIsNone(cfg_ok["last_error_at"])

        # 2b. Re-scrobbling the same book must NOT duplicate already-synced reading_log entries
        calls.clear()
        with patch.object(journal_router.httpx, "AsyncClient", MatchSecondAndReadsClient):
            ok_repeat = asyncio.run(
                journal_router.scrobble_to_hardcover(
                    self.u1["id"],
                    {"id": bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": ""},
                    {"status": "read", "rating": 5.0, "review": "Still unforgettable."},
                )
            )
        self.assertTrue(ok_repeat)
        self.assertFalse(
            any("InsertUserBookRead" in c[2]["query"] for c in calls),
            "already-synced reading_log rows must not be re-inserted on repeated scrobble",
        )

        # 2c. Concurrent overlapping scrobbles serialize and send InsertUserBookRead only once
        with db.conn() as con:
            con.execute(
                "INSERT INTO reading_log(user_id, book_id, started_at, finished_at, rating, notes) "
                "VALUES(?, ?, '2025-01-01', '2025-01-10', 4.5, 'concurrent')",
                (self.u1["id"], bid),
            )
        conc_calls = []

        class SlowReadClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                conc_calls.append(json["query"])
                await asyncio.sleep(0)
                q = json["query"]
                if "SearchBooks" in q:
                    return FakeResp({
                        "data": {
                            "search": {
                                "results": {
                                    "hits": [
                                        {"document": {"id": 222, "title": "The Left Hand of Darkness", "author_names": ["Ursula K. Le Guin"]}},
                                    ]
                                }
                            }
                        }
                    })
                if "InsertUserBookRead" in q:
                    return FakeResp({"data": {"insert_user_book_read": {"id": 99}}})
                return FakeResp({"data": {"insert_user_book": {"id": 55}}})

        from app import hardcover
        async def run_concurrent_scrobbles():
            return await asyncio.gather(
                hardcover.scrobble_to_hardcover(
                    self.u1["id"],
                    {"id": bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": ""},
                    {"status": "read", "rating": 4.5},
                    client_factory=SlowReadClient,
                ),
                hardcover.scrobble_to_hardcover(
                    self.u1["id"],
                    {"id": bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": ""},
                    {"status": "read", "rating": 4.5},
                    client_factory=SlowReadClient,
                ),
            )

        res_conc = asyncio.run(run_concurrent_scrobbles())
        self.assertEqual(res_conc, [True, True])
        self.assertEqual(
            sum(1 for q in conc_calls if "InsertUserBookRead" in q),
            1,
            "overlapping scrobbles must serialize and emit InsertUserBookRead only once",
        )

        # 2d. Work Group sibling editions share hardcover_synced_at so scrobbling edition B skips mirrored entry
        wg_id = "wg-lhod-hc"
        with db.conn() as con:
            con.execute("UPDATE books SET work_group_id=? WHERE id=?", (wg_id, bid))
            cur_sib = con.execute(
                """INSERT INTO books(sha256, ext, size, title, norm_title, authors, work_group_id, added_by)
                   VALUES(?, 'epub', 100, 'The Left Hand of Darkness', 'the left hand of darkness',
                          'Ursula K. Le Guin', ?, ?)""",
                ("a1" * 32, wg_id, self.u1["id"]),
            )
            sib_bid = cur_sib.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?, ?)", (self.u1["id"], sib_bid))
        from app import reading_activity
        reading_activity.create_read_log(
            self.u1["id"], bid, started_at="2025-06-01", finished_at="2025-06-09", notes="sibling reread"
        )
        wg_calls = []

        class WgReadClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                wg_calls.append(json["query"])
                q = json["query"]
                if "SearchBooks" in q:
                    return FakeResp({
                        "data": {
                            "search": {
                                "results": {
                                    "hits": [
                                        {"document": {"id": 222, "title": "The Left Hand of Darkness", "author_names": ["Ursula K. Le Guin"]}},
                                    ]
                                }
                            }
                        }
                    })
                if "InsertUserBookRead" in q:
                    return FakeResp({"data": {"insert_user_book_read": {"id": 101}}})
                return FakeResp({"data": {"insert_user_book": {"id": 55}}})

        ok_a = asyncio.run(
            hardcover.scrobble_to_hardcover(
                self.u1["id"],
                {"id": bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": ""},
                {"status": "read"},
                client_factory=WgReadClient,
            )
        )
        ok_b = asyncio.run(
            hardcover.scrobble_to_hardcover(
                self.u1["id"],
                {"id": sib_bid, "title": "The Left Hand of Darkness", "authors": "Ursula K. Le Guin", "isbn": ""},
                {"status": "read"},
                client_factory=WgReadClient,
            )
        )
        self.assertTrue(ok_a and ok_b)
        self.assertEqual(
            sum(1 for q in wg_calls if "InsertUserBookRead" in q),
            1,
            "sibling edition scrobble must not re-insert mirrored Work Group Read Entry",
        )

        # 3. User & admin test connection endpoints
        class MeClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None, json=None):
                tok = (headers or {}).get("Authorization", "")
                if "bad" in tok:
                    return FakeResp({"error": "unauthorized"}, status_code=401)
                return FakeResp({"data": {"me": [{"id": 7, "username": "alice"}]}})

        from app import hardcover, settings
        with patch.object(hardcover.httpx, "AsyncClient", MeClient):
            rt = self.client.post("/api/integrations/hardcover/test", headers=self.h1, json={})
            self.assertEqual(rt.status_code, 200)
            self.assertTrue(rt.json()["ok"])
            self.assertEqual(rt.json()["username"], "alice")

            settings.set("hardcover.api_key", "hc-admin-key-5678")
            admin_u, admin_tok = _create_user("hcadmin", role="admin")
            ah = {"Authorization": f"Bearer {admin_tok}"}
            ra = self.client.post("/api/admin/hardcover/test", headers=ah, json={})
            self.assertEqual(ra.status_code, 200)
            self.assertTrue(ra.json()["ok"])
            self.assertEqual(ra.json()["username"], "alice")

            r_bad = self.client.post("/api/admin/hardcover/test", headers=ah, json={"api_key": "bad-key"})
            self.assertEqual(r_bad.status_code, 503)

            # Non-admin blocked from admin test endpoint
            self.assertEqual(self.client.post("/api/admin/hardcover/test", headers=self.h1, json={}).status_code, 403)

    def test_user_integrations_migration_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="bookplate-ui-mig-") as tmp:
            old_data, old_db = db.DATA_DIR, db.DB_PATH
            db.DATA_DIR = pathlib.Path(tmp)
            db.DB_PATH = pathlib.Path(tmp) / "ebook.db"
            try:
                con = sqlite3.connect(db.DB_PATH)
                con.execute("""CREATE TABLE user_integrations(
                    user_id INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    token TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_sync_at TEXT,
                    PRIMARY KEY(user_id, provider)
                )""")
                con.commit()
                con.close()
                db.init()
                db.init()  # idempotent second pass
                with db.conn() as c:
                    cols = {r["name"] for r in c.execute("PRAGMA table_info(user_integrations)")}
                self.assertIn("last_error", cols)
                self.assertIn("last_error_at", cols)
            finally:
                db.DATA_DIR, db.DB_PATH = old_data, old_db


if __name__ == "__main__":
    unittest.main(verbosity=2)
