#!/usr/bin/env python3
"""Offline tests for Smart Shelves, Author Discovery/Hub, and OPDS Smart Shelves.

Run: .venv/bin/python scripts/test_smart_shelves.py
"""
import os
import pathlib
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from urllib.parse import quote

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-smart-shelves-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, main  # noqa: E402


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
    authors: str = "",
    language: str = "en",
    categories: str = "",
    year: int | None = None,
    series: str | None = None,
    series_index: float | None = None,
    added_days_ago: int = 0,
    status: str | None = None,
    rating: int | None = None,
    tags: str = "",
    pct: int | None = None,
) -> int:
    with db.conn() as con:
        cur = con.execute(
            """INSERT INTO books(sha256, ext, size, title, norm_title, authors, language, categories,
                                 year, series, series_index, added_by, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?, datetime('now', ?))""",
            (
                sha,
                ext,
                1234,
                title,
                title.lower(),
                authors,
                language,
                categories,
                year,
                series,
                series_index,
                user_id,
                f"-{added_days_ago} days",
            ),
        )
        bid = cur.lastrowid
        con.execute(
            "INSERT INTO user_books(user_id, book_id, added_at) VALUES(?, ?, datetime('now', ?))",
            (user_id, bid, f"-{added_days_ago} days"),
        )
        if status is not None or rating is not None or tags:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (user_id, bid, status, rating, tags),
            )
        if pct is not None:
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, cfi, pct) VALUES(?,?,?,?)",
                (user_id, bid, "cfi", pct),
            )
        return bid


class SmartShelfAndAuthorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        cls.u1, cls.u1_tok = _create_user("alice_ss")
        cls.u2, cls.u2_tok = _create_user("bob_ss")
        cls.h1 = {"Authorization": f"Bearer {cls.u1_tok}"}
        cls.h2 = {"Authorization": f"Bearer {cls.u2_tok}"}

    def tearDown(self):
        with db.conn() as con:
            for tbl in (
                "smart_shelves",
                "user_book_meta",
                "reading_progress",
                "shares",
                "user_books",
                "books",
            ):
                con.execute(f"DELETE FROM {tbl}")

    def test_01_db_schema_has_smart_shelves_and_tags(self):
        with db.conn() as con:
            cols = {r["name"] for r in con.execute("PRAGMA table_info(user_book_meta)")}
            self.assertIn("tags", cols)
            ss_cols = {r["name"] for r in con.execute("PRAGMA table_info(smart_shelves)")}
            self.assertTrue({"id", "user_id", "name", "rules_json", "sort_by"}.issubset(ss_cols))

    def test_02_crud_and_user_isolation(self):
        # Empty / too long name rejected
        self.assertEqual(
            self.client.post("/api/smart-shelves", headers=self.h1, json={"name": "   "}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/smart-shelves", headers=self.h1, json={"name": "x" * 81}).status_code,
            400,
        )

        # Create
        r = self.client.post(
            "/api/smart-shelves",
            headers=self.h1,
            json={
                "name": "Unread EPUBs",
                "rules": {"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "epub"}]},
                "sort_by": "title",
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        sid = r.json()["id"]
        self.assertEqual(r.json()["name"], "Unread EPUBs")
        self.assertEqual(r.json()["book_count"], 0)

        # Duplicate name (case-insensitive) -> 409 for same user
        r_dup = self.client.post(
            "/api/smart-shelves",
            headers=self.h1,
            json={"name": "unread epubs", "rules": {"match": "all", "rules": []}},
        )
        self.assertEqual(r_dup.status_code, 409)

        # Same name allowed for another user
        r_u2 = self.client.post(
            "/api/smart-shelves",
            headers=self.h2,
            json={"name": "Unread EPUBs", "rules": {"match": "all", "rules": []}},
        )
        self.assertEqual(r_u2.status_code, 200)

        # List
        lst = self.client.get("/api/smart-shelves", headers=self.h1)
        self.assertEqual(lst.status_code, 200)
        self.assertEqual([x["name"] for x in lst.json()], ["Unread EPUBs"])

        # Per-user isolation: u2 cannot access/update/delete u1's shelf
        self.assertEqual(self.client.get(f"/api/smart-shelves/{sid}/books", headers=self.h2).status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/smart-shelves/{sid}", headers=self.h2, json={"name": "Hack"}).status_code,
            404,
        )
        self.assertEqual(self.client.delete(f"/api/smart-shelves/{sid}", headers=self.h2).status_code, 404)

        # Patch
        rp = self.client.patch(
            f"/api/smart-shelves/{sid}",
            headers=self.h1,
            json={"name": "Top EPUBs", "sort_by": "rating"},
        )
        self.assertEqual(rp.status_code, 200)
        self.assertEqual(rp.json()["name"], "Top EPUBs")
        self.assertEqual(rp.json()["sort_by"], "rating")

        # Delete
        self.assertEqual(self.client.delete(f"/api/smart-shelves/{sid}", headers=self.h1).status_code, 200)
        self.assertEqual(self.client.get(f"/api/smart-shelves/{sid}/books", headers=self.h1).status_code, 404)

    def test_03_all_rule_fields_match_modes_and_sorts(self):
        uid = self.u1["id"]
        b1 = _seed_book(
            uid, "s" * 63 + "1",
            title="Dune", ext="epub", authors="Frank Herbert", language="en",
            categories="Science Fiction, Classic", year=1965, series="Dune Chronicles", series_index=1.0,
            added_days_ago=5, status="read", rating=5, tags="desert, favorite", pct=100,
        )
        b2 = _seed_book(
            uid, "s" * 63 + "2",
            title="Foundation", ext="pdf", authors="Isaac Asimov", language="en-US",
            categories="Science Fiction", year=1951, series="Foundation", series_index=1.0,
            added_days_ago=40, status="reading", rating=4, tags="galactic", pct=55,
        )
        b3 = _seed_book(
            uid, "s" * 63 + "3",
            title="Le Petit Prince", ext="mobi", authors="Antoine de Saint-Exupery", language="fr",
            categories="Fable", year=1943, series=None,
            added_days_ago=2, status=None, rating=None, tags="", pct=0,
        )
        # Book owned by u2, not visible to u1
        b_hidden = _seed_book(
            self.u2["id"], "s" * 63 + "4",
            title="Hidden Book", ext="epub", authors="Frank Herbert", year=2024, status="read", rating=5,
        )
        # Book shared from u2 to u1, MUST be visible to u1
        b_shared = _seed_book(
            self.u2["id"], "s" * 63 + "5",
            title="Shared Gem", ext="cbz", authors="Ursula K. Le Guin", language="en",
            categories="Fantasy", year=1968, series="Earthsea", series_index=1.0, added_days_ago=10,
        )
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (b_shared, self.u2["id"], uid),
            )

        def eval_ids(match, rules, sort_by="recent"):
            r = self.client.post(
                "/api/smart-shelves/preview",
                headers=self.h1,
                json={"match": match, "rules": rules, "sort_by": sort_by},
            )
            self.assertEqual(r.status_code, 200, r.text)
            ids = [b["id"] for b in r.json()["books"]]
            self.assertNotIn(b_hidden, ids)
            return ids, r.json()["count"]

        # status eq/neq + unset
        self.assertEqual(set(eval_ids("all", [{"field": "status", "op": "eq", "value": "unset"}])[0]), {b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "status", "op": "neq", "value": "unset"}])[0]), {b1, b2})
        self.assertEqual(eval_ids("all", [{"field": "status", "op": "eq", "value": "reading"}])[0], [b2])
        self.assertEqual(set(eval_ids("all", [{"field": "status", "op": "neq", "value": "read"}])[0]), {b2, b3, b_shared})

        # rating gte/lte/eq/gt/lt: NULL rating is NOT treated as 0 on <= / <
        self.assertEqual(eval_ids("all", [{"field": "rating", "op": "gte", "value": 5}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "rating", "op": "gt", "value": 3}])[0]), {b1, b2})
        self.assertEqual(set(eval_ids("all", [{"field": "rating", "op": "eq", "value": 0}])[0]), {b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "rating", "op": "eq", "value": 4}])[0], [b2])
        self.assertEqual(eval_ids("all", [{"field": "rating", "op": "lte", "value": 4}])[0], [b2])
        self.assertEqual(eval_ids("all", [{"field": "rating", "op": "lt", "value": 4}])[0], [])
        self.assertEqual(set(eval_ids("all", [{"field": "rating", "op": "is_empty"}])[0]), {b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "rating", "op": "is_set"}])[0]), {b1, b2})

        # ext eq & in (list and comma string)
        self.assertEqual(eval_ids("all", [{"field": "ext", "op": "eq", "value": "PDF"}])[0], [b2])
        self.assertEqual(set(eval_ids("all", [{"field": "ext", "op": "in", "value": ["epub", "cbz"]}])[0]), {b1, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "ext", "op": "in", "value": "mobi, pdf"}])[0]), {b2, b3})

        # language eq & contains
        self.assertEqual(eval_ids("all", [{"field": "language", "op": "eq", "value": "FR"}])[0], [b3])
        self.assertEqual(set(eval_ids("all", [{"field": "language", "op": "contains", "value": "en"}])[0]), {b1, b2, b_shared})

        # authors & categories contains
        self.assertEqual(eval_ids("all", [{"field": "authors", "op": "contains", "value": "herbert"}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "categories", "op": "contains", "value": "science"}])[0]), {b1, b2})

        # series contains / is_set / is_empty
        self.assertEqual(eval_ids("all", [{"field": "series", "op": "contains", "value": "earth"}])[0], [b_shared])
        self.assertEqual(set(eval_ids("all", [{"field": "series", "op": "is_set"}])[0]), {b1, b2, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "series", "op": "is_empty"}])[0], [b3])

        # year gte/lte/eq
        self.assertEqual(eval_ids("all", [{"field": "year", "op": "eq", "value": 1951}])[0], [b2])
        self.assertEqual(set(eval_ids("all", [{"field": "year", "op": "gte", "value": 1965}])[0]), {b1, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "year", "op": "lte", "value": 1951}])[0]), {b2, b3})

        # pct gte/lte/eq
        self.assertEqual(eval_ids("all", [{"field": "pct", "op": "gte", "value": 50}])[0], [b1, b2])
        self.assertEqual(eval_ids("all", [{"field": "pct", "op": "eq", "value": 55}])[0], [b2])
        self.assertEqual(set(eval_ids("all", [{"field": "pct", "op": "lte", "value": 0}])[0]), {b3, b_shared})

        # added_days lte/gte
        self.assertEqual(set(eval_ids("all", [{"field": "added_days", "op": "lte", "value": 15}])[0]), {b1, b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "added_days", "op": "gte", "value": 30}])[0], [b2])

        # tags contains / not_contains / exact eq & neq / is_empty / is_set
        self.assertEqual(eval_ids("all", [{"field": "tags", "op": "contains", "value": "FAVORITE"}])[0], [b1])
        self.assertEqual(eval_ids("all", [{"field": "tags", "op": "eq", "value": "favorite"}])[0], [b1])
        self.assertEqual(eval_ids("all", [{"field": "tags", "op": "eq", "value": "fav"}])[0], [])
        self.assertEqual(set(eval_ids("all", [{"field": "tags", "op": "neq", "value": "favorite"}])[0]), {b2, b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "tags", "op": "not_contains", "value": "fav"}])[0]), {b2, b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "tags", "op": "is_empty"}])[0]), {b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "tags", "op": "is_set"}])[0]), {b1, b2})

        # title, authors/categories/series/language not_contains & is_empty
        self.assertEqual(eval_ids("all", [{"field": "title", "op": "contains", "value": "petit"}])[0], [b3])
        self.assertEqual(set(eval_ids("all", [{"field": "title", "op": "not_contains", "value": "dune"}])[0]), {b2, b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "title", "op": "eq", "value": "dune"}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "authors", "op": "not_contains", "value": "herbert"}])[0]), {b2, b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "categories", "op": "not_contains", "value": "science"}])[0]), {b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "series", "op": "not_contains", "value": "dune"}])[0]), {b2, b3, b_shared})
        self.assertEqual(set(eval_ids("all", [{"field": "language", "op": "neq", "value": "en"}])[0]), {b2, b3})
        self.assertEqual(eval_ids("all", [{"field": "language", "op": "not_contains", "value": "en"}])[0], [b3])

        # ownership, in_collection, has_highlights, reread_count, started_at, finished_at
        with db.conn() as con:
            cid = con.execute("INSERT INTO collections(user_id, name) VALUES(?,?)", (uid, "SciFi Picks")).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, b1))
            con.execute(
                "INSERT INTO annotations(user_id, book_id, cfi, text) VALUES(?,?,?,?)",
                (uid, b1, "epubcfi(/6/2)", "Fear is the mind-killer."),
            )
            con.execute(
                "UPDATE user_book_meta SET reread_count=2, started_at='2026-01-10', finished_at='2026-01-20' WHERE user_id=? AND book_id=?",
                (uid, b1),
            )
            con.execute(
                "UPDATE user_book_meta SET started_at='2026-02-01' WHERE user_id=? AND book_id=?",
                (uid, b2),
            )
        self.assertEqual(set(eval_ids("all", [{"field": "ownership", "op": "eq", "value": "owned"}])[0]), {b1, b2, b3})
        self.assertEqual(eval_ids("all", [{"field": "ownership", "op": "eq", "value": "shared"}])[0], [b_shared])
        self.assertEqual(eval_ids("all", [{"field": "ownership", "op": "neq", "value": "owned"}])[0], [b_shared])
        self.assertEqual(eval_ids("all", [{"field": "in_collection", "op": "is_set"}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "in_collection", "op": "is_empty"}])[0]), {b2, b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "in_collection", "op": "eq", "value": str(cid)}])[0], [b1])
        self.assertEqual(eval_ids("all", [{"field": "in_collection", "op": "eq", "value": "scifi picks"}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "in_collection", "op": "neq", "value": str(cid)}])[0]), {b2, b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "has_highlights", "op": "eq", "value": True}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "has_highlights", "op": "eq", "value": False}])[0]), {b2, b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "reread_count", "op": "gte", "value": 1}])[0], [b1])
        self.assertEqual(set(eval_ids("all", [{"field": "reread_count", "op": "eq", "value": 0}])[0]), {b2, b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "started_at", "op": "gte", "value": "2026-02-01"}])[0], [b2])
        self.assertEqual(set(eval_ids("all", [{"field": "started_at", "op": "is_set"}])[0]), {b1, b2})
        self.assertEqual(set(eval_ids("all", [{"field": "started_at", "op": "is_empty"}])[0]), {b3, b_shared})
        self.assertEqual(eval_ids("all", [{"field": "finished_at", "op": "eq", "value": "2026-01-20"}])[0], [b1])
        self.assertEqual(eval_ids("all", [{"field": "finished_at", "op": "is_set"}])[0], [b1])

        # match "any" vs "all"
        self.assertEqual(
            eval_ids("all", [
                {"field": "ext", "op": "eq", "value": "epub"},
                {"field": "ext", "op": "eq", "value": "pdf"},
            ])[0],
            [],
        )
        self.assertEqual(
            set(eval_ids("any", [
                {"field": "ext", "op": "eq", "value": "epub"},
                {"field": "ext", "op": "eq", "value": "pdf"},
            ])[0]),
            {b1, b2},
        )

        # sort_by checks
        by_title, _ = eval_ids("all", [], sort_by="title")
        self.assertEqual(by_title, [b1, b2, b3, b_shared])
        by_rating, _ = eval_ids("all", [], sort_by="rating")
        self.assertEqual(by_rating[:2], [b1, b2])
        by_progress, _ = eval_ids("all", [], sort_by="progress")
        self.assertEqual(by_progress[:2], [b1, b2])

    def test_04_validation_and_sql_injection_safety(self):
        uid = self.u1["id"]
        b1 = _seed_book(uid, "i" * 63 + "1", title="100% Safe_Book", authors="O'Connor")

        bad_payloads = [
            {"match": "xor", "rules": []},
            {"match": "all", "rules": [{"field": "unknown", "op": "eq", "value": "x"}]},
            {"match": "all", "rules": [{"field": "status", "op": "contains", "value": "read"}]},
            {"match": "all", "rules": [{"field": "status", "op": "eq", "value": "invalid"}]},
            {"match": "all", "rules": [{"field": "rating", "op": "gte", "value": 9}]},
            {"match": "all", "rules": [{"field": "rating", "op": "gte", "value": True}]},
            {"match": "all", "rules": [{"field": "pct", "op": "eq", "value": 101}]},
            {"match": "all", "rules": [{"field": "added_days", "op": "lte", "value": -1}]},
            {"match": "all", "rules": [{"field": "added_days", "op": "lte", "value": 9999999999}]},
            {"match": "all", "rules": [{"field": "ext", "op": "in", "value": []}]},
            {"match": "all", "rules": [{"field": "ext", "op": "in", "value": [f"e{i}" for i in range(21)]}]},
            {"match": "all", "rules": [{"field": "authors", "op": "contains", "value": "x"}] * 21},
            {"match": "all", "rules": [], "sort_by": "DROP TABLE books"},
        ]
        for payload in bad_payloads:
            r = self.client.post("/api/smart-shelves/preview", headers=self.h1, json=payload)
            self.assertEqual(r.status_code, 400, f"expected 400 for {payload}, got {r.status_code}")

        # SQL injection & wildcard strings treated strictly as literals
        for sqli in ("'; DROP TABLE books; --", "%", "_"):
            r = self.client.post(
                "/api/smart-shelves/preview",
                headers=self.h1,
                json={"match": "all", "rules": [{"field": "authors", "op": "contains", "value": sqli}]},
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["count"], 0)

        # Books table still intact and literal match works
        r_ok = self.client.post(
            "/api/smart-shelves/preview",
            headers=self.h1,
            json={"match": "all", "rules": [{"field": "authors", "op": "contains", "value": "O'Connor"}]},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual([b["id"] for b in r_ok.json()["books"]], [b1])

        # Preview caps returned books at 12 while count reflects total
        for k in range(15):
            _seed_book(uid, f"p{k:063d}", title=f"Book {k}", ext="epub")
        r_cap = self.client.post(
            "/api/smart-shelves/preview",
            headers=self.h1,
            json={"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "epub"}]},
        )
        self.assertEqual(r_cap.status_code, 200)
        self.assertGreaterEqual(r_cap.json()["count"], 15)
        self.assertEqual(len(r_cap.json()["books"]), 12)

    def test_06_added_days_uses_share_timestamps_for_shared_books(self):
        # Owner created books 60 days ago, but shared directly 3 days ago and via collection 5 days ago
        b_direct = _seed_book(self.u2["id"], "d" * 63 + "1", title="Direct Share Recent", added_days_ago=60)
        b_col = _seed_book(self.u2["id"], "d" * 63 + "2", title="Collection Share Recent", added_days_ago=60)
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user, created_at) VALUES(?,?,?,datetime('now', '-3 days'))",
                (b_direct, self.u2["id"], self.u1["id"]),
            )
            cid = con.execute("INSERT INTO collections(user_id, name) VALUES(?,?)", (self.u2["id"], "Shared Col")).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, b_col))
            con.execute(
                "INSERT INTO collection_shares(collection_id, to_user, created_at) VALUES(?,?,datetime('now', '-5 days'))",
                (cid, self.u1["id"]),
            )
        r = self.client.post(
            "/api/smart-shelves/preview",
            headers=self.h1,
            json={"match": "all", "rules": [{"field": "added_days", "op": "lte", "value": 7}]},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual({b["id"] for b in r.json()["books"]}, {b_direct, b_col})

    def test_05_opds_smart_shelves(self):
        uid = self.u1["id"]
        _seed_book(uid, "o" * 63 + "1", title="OPDS Match", ext="epub", status="reading")
        _seed_book(uid, "o" * 63 + "2", title="OPDS Skip", ext="pdf", status="read")
        r = self.client.post(
            "/api/smart-shelves",
            headers=self.h1,
            json={
                "name": "Active EPUBs",
                "rules": {"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "epub"}]},
                "sort_by": "title",
            },
        )
        sid = r.json()["id"]

        nav = self.client.get("/opds/nav", headers=self.h1)
        self.assertEqual(nav.status_code, 200)
        self.assertIn("/opds/smart-shelves", nav.text)

        feed = self.client.get("/opds/smart-shelves", headers=self.h1)
        self.assertEqual(feed.status_code, 200)
        self.assertIn("Active EPUBs", feed.text)
        self.assertIn("1 book(s)", feed.text)

        cat = self.client.get(f"/opds/smart-shelves/{sid}", headers=self.h1)
        self.assertEqual(cat.status_code, 200)
        self.assertIn("OPDS Match", cat.text)
        self.assertNotIn("OPDS Skip", cat.text)

        # Isolation: u2 gets 404
        self.assertEqual(self.client.get(f"/opds/smart-shelves/{sid}", headers=self.h2).status_code, 404)

        # XML escaping for special characters in smart shelf name
        special_name = 'Sci-Fi & "Fantasy" <2026>'
        rs = self.client.post(
            "/api/smart-shelves",
            headers=self.h1,
            json={"name": special_name, "rules": {"match": "all", "rules": []}},
        )
        self.assertEqual(rs.status_code, 200, rs.text)
        sid_special = rs.json()["id"]
        feed_special = self.client.get("/opds/smart-shelves", headers=self.h1)
        self.assertEqual(feed_special.status_code, 200)
        ET.fromstring(feed_special.text)  # must be valid XML
        self.assertIn("Sci-Fi &amp;", feed_special.text)
        cat_special = self.client.get(f"/opds/smart-shelves/{sid_special}", headers=self.h1)
        self.assertEqual(cat_special.status_code, 200)
        ET.fromstring(cat_special.text)

    def test_06_authors_directory_and_hub(self):
        uid = self.u1["id"]
        b1 = _seed_book(
            uid, "a" * 63 + "1",
            title="Good Omens", authors="Neil Gaiman, Terry Pratchett",
            series=None, year=1990, status="read", rating=5,
        )
        b2 = _seed_book(
            uid, "a" * 63 + "2",
            title="The Colour of Magic", authors="terry pratchett",
            series="Discworld", series_index=1.0, year=1983, status="read", rating=4,
        )
        b3 = _seed_book(
            uid, "a" * 63 + "3",
            title="The Light Fantastic", authors="Terry Pratchett",
            series="Discworld", series_index=2.0, year=1986, status="reading", rating=None,
        )
        _seed_book(
            self.u2["id"], "a" * 63 + "4",
            title="Private Book", authors="Terry Pratchett", status="read", rating=1,
        )

        lst = self.client.get("/api/authors", headers=self.h1)
        self.assertEqual(lst.status_code, 200, lst.text)
        authors = lst.json()
        self.assertEqual(len(authors), 2)
        # Sorted by book_count DESC: Terry Pratchett (3) before Neil Gaiman (1)
        self.assertEqual(authors[0]["name"], "Terry Pratchett")
        self.assertEqual(authors[0]["book_count"], 3)
        self.assertEqual(authors[0]["series_count"], 1)
        self.assertEqual(authors[0]["read_count"], 2)
        self.assertEqual(authors[1]["name"], "Neil Gaiman")
        self.assertEqual(authors[1]["book_count"], 1)

        hub = self.client.get(f"/api/authors/{quote('terry pratchett')}", headers=self.h1)
        self.assertEqual(hub.status_code, 200, hub.text)
        data = hub.json()
        self.assertEqual(data["name"], "Terry Pratchett")
        self.assertEqual(data["stats"], {"total": 3, "read": 2, "reading": 1, "avg_rating": 4.5})
        self.assertEqual(len(data["series"]), 1)
        self.assertEqual(data["series"][0]["name"], "Discworld")
        self.assertEqual([b["id"] for b in data["series"][0]["books"]], [b2, b3])
        self.assertEqual([b["id"] for b in data["standalone"]], [b1])

        self.assertEqual(self.client.get("/api/authors/Nobody%20Here", headers=self.h1).status_code, 404)

        # Author name containing '/' (%2F) via {author_name:path}
        b_slash = _seed_book(uid, "s" * 63 + "f", title="Slash Song", authors="AC/DC", status="read", rating=5)
        hub_slash = self.client.get(f"/api/authors/{quote('AC/DC', safe='')}", headers=self.h1)
        self.assertEqual(hub_slash.status_code, 200, hub_slash.text)
        self.assertEqual(hub_slash.json()["name"], "AC/DC")
        self.assertEqual([b["id"] for b in hub_slash.json()["standalone"]], [b_slash])

    def test_07_list_smart_shelves_skips_evaluation_unless_include_counts(self):
        from unittest.mock import patch
        from app import collections

        uid = self.u1["id"]
        _seed_book(uid, "c" * 63 + "1", title="Counted", ext="epub")
        self.client.post(
            "/api/smart-shelves",
            headers=self.h1,
            json={"name": "All EPUBs", "rules": {"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "epub"}]}},
        )
        with patch.object(collections, "evaluate_smart_shelf", wraps=collections.evaluate_smart_shelf) as spy:
            r_fast = self.client.get("/api/smart-shelves", headers=self.h1)
            self.assertEqual(r_fast.status_code, 200)
            self.assertEqual(spy.call_count, 0)
            self.assertIsNone(r_fast.json()[0]["book_count"])

            r_cnt = self.client.get("/api/smart-shelves?include_counts=1", headers=self.h1)
            self.assertEqual(r_cnt.status_code, 200)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(r_cnt.json()[0]["book_count"], 1)

    def test_08_smart_shelf_projection_includes_direct_shared(self):
        b_shared = _seed_book(self.u1["id"], "d" * 63 + "1", title="Directly Shared", ext="epub")
        self.client.post(
            f"/api/books/{b_shared}/share",
            headers=self.h1,
            json={"username": self.u2["username"]},
        )
        sid = self.client.post(
            "/api/smart-shelves",
            headers=self.h2,
            json={"name": "Shared Shelf", "rules": {"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "epub"}]}},
        ).json()["id"]
        rows = self.client.get(f"/api/smart-shelves/{sid}/books", headers=self.h2).json()["books"]
        target = next(r for r in rows if r["id"] == b_shared)
        self.assertIn("direct_shared", target)
        self.assertEqual(target["direct_shared"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
