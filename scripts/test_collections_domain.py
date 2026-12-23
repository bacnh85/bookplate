#!/usr/bin/env python3
"""Direct domain tests for app.collections against an isolated SQLite DB.

Verifies zero FastAPI imports (direct or transitive), collection CRUD and
permissions, orphan pruning/file cleanup, and smart-shelf rule compilation,
evaluation, and CRUD without booting FastAPI.

Run: .venv/bin/python scripts/test_collections_domain.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-collections-domain-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

db.init()

from app import collections, services  # noqa: E402
from app.errors import ConflictError, ForbiddenError, NotFoundError, ValidationError  # noqa: E402
from app.storage import book_path  # noqa: E402


def mk_user(username: str, role: str = "user") -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, services.hash_password("secret6"), role, "active"),
        )
        return cur.lastrowid


def mk_book(
    title: str,
    owner_id: int,
    sha: str,
    *,
    ext: str = "epub",
    authors: str = "",
    categories: str = "",
    language: str = "en",
    year: int | None = None,
    series: str | None = None,
    series_index: float | None = None,
    create_file: bool = False,
) -> int:
    with db.conn() as con:
        cur = con.execute(
            """INSERT INTO books(sha256, ext, size, title, authors, categories, language, year, series, series_index, added_by)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (sha, ext, 1000, title, authors, categories, language, year, series, series_index, owner_id),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
    if create_file:
        p = book_path(sha, ext)
        p.write_bytes(b"fake book bytes")
    return bid


class CollectionsDomainTests(unittest.TestCase):
    def setUp(self):
        self.u1 = mk_user("alice")
        self.u2 = mk_user("bob")

    def tearDown(self):
        with db.conn() as con:
            con.execute("DELETE FROM smart_shelves")
            con.execute("DELETE FROM collection_shares")
            con.execute("DELETE FROM collection_books")
            con.execute("DELETE FROM collections")
            con.execute("DELETE FROM shares")
            con.execute("DELETE FROM user_book_meta")
            con.execute("DELETE FROM reading_progress")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users WHERE username != 'rootadmin'")

    def test_zero_fastapi_imports_in_fresh_process(self):
        env = os.environ.copy()
        env["BOOKPLATE_DATA_DIR"] = str(_TMP)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, app.collections; "
                "assert not any(m == 'fastapi' or m.startswith('fastapi.') for m in sys.modules), "
                "[m for m in sys.modules if m == 'fastapi' or m.startswith('fastapi.')]",
            ],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}")

    def test_collection_crud_atomic_create_and_errors(self):
        b1 = mk_book("Dune", self.u1, "a" * 64)
        b_other = mk_book("Foreign", self.u2, "b" * 64)

        with self.assertRaises(ValidationError):
            collections.create_collection(self.u1, "   ")

        # Atomic: invisible book prevents collection creation
        with self.assertRaises(NotFoundError):
            collections.create_collection(self.u1, "ShouldNotExist", [b1, b_other])
        self.assertEqual(collections.list_collections(self.u1), [])

        created = collections.create_collection(self.u1, "Sci-fi", [b1, b1])
        self.assertEqual(created["name"], "Sci-fi")
        self.assertEqual(created["book_count"], 1)
        self.assertEqual(created["own"], 1)
        self.assertEqual(created["can_edit"], 1)

        with self.assertRaises(ConflictError):
            collections.create_collection(self.u1, " sci-fi ")

        # Same name allowed for another user
        c_bob = collections.create_collection(self.u2, "Sci-fi")
        self.assertEqual(c_bob["book_count"], 0)

        # Rename & validation
        with self.assertRaises(ValidationError):
            collections.rename_collection(self.u1, created["id"], "  ")
        with self.assertRaises(NotFoundError):
            collections.rename_collection(self.u2, created["id"], "Steal")
        collections.create_collection(self.u1, "Fantasy")
        with self.assertRaises(ConflictError):
            collections.rename_collection(self.u1, created["id"], "fantasy")
        self.assertEqual(collections.rename_collection(self.u1, created["id"], "Space"), {"ok": True})

        listed = collections.list_collections(self.u1, book_id=b1)
        by_name = {c["name"]: c for c in listed}
        self.assertEqual(by_name["Space"]["member"], 1)
        self.assertEqual(by_name["Fantasy"]["member"], 0)

        # Delete
        with self.assertRaises(NotFoundError):
            collections.delete_collection(self.u2, created["id"])
        self.assertEqual(collections.delete_collection(self.u1, created["id"]), {"ok": True})
        with self.assertRaises(NotFoundError):
            collections.delete_collection(self.u1, created["id"])

    def test_membership_permissions_and_cleanup(self):
        b_alice = mk_book("Alice Book", self.u1, "c" * 64, create_file=True)
        b_bob_only = mk_book("Bob Private", self.u2, "d" * 64)
        c_alice = collections.create_collection(self.u1, "Shared Col")

        # Share read-only with Bob
        with db.conn() as con:
            con.execute(
                "INSERT INTO collection_shares(collection_id, to_user, can_edit) VALUES(?,?,0)",
                (c_alice["id"], self.u2),
            )
            with self.assertRaises(ForbiddenError) as ctx:
                collections.editable_collection(con, c_alice["id"], self.u2)
            self.assertEqual(ctx.exception.detail, "collection is read-only")
            with self.assertRaises(NotFoundError):
                collections.editable_collection(con, 99999, self.u2)

        # Bob can see read-only collection but not in editable_only listing
        self.assertEqual(len(collections.list_collections(self.u2, editable_only=False)), 1)
        self.assertEqual(collections.list_collections(self.u2, editable_only=True), [])
        got_ro = collections.get_collection(self.u2, c_alice["id"])
        self.assertEqual(got_ro["own"], 0)
        self.assertEqual(got_ro["shared_by"], "alice")
        self.assertEqual(got_ro["can_edit"], 0)

        with self.assertRaises(ForbiddenError):
            collections.add_book_to_collection(self.u2, c_alice["id"], b_bob_only)

        # Upgrade Bob to collaborative editor
        with db.conn() as con:
            con.execute(
                "UPDATE collection_shares SET can_edit=1 WHERE collection_id=? AND to_user=?",
                (c_alice["id"], self.u2),
            )
        self.assertEqual(len(collections.list_collections(self.u2, editable_only=True)), 1)

        # Bob cannot add a book not accessible to Alice (owner)
        with self.assertRaises(ForbiddenError) as ctx:
            collections.add_books_to_collection(self.u2, c_alice["id"], [b_bob_only])
        self.assertEqual(ctx.exception.detail, "only books accessible to the collection owner can be added")

        # Alice adds her book; Bob sees it inside the shared collection
        self.assertEqual(
            collections.add_book_to_collection(self.u1, c_alice["id"], b_alice),
            {"ok": True},
        )
        self.assertEqual(
            collections.add_books_to_collection(self.u1, c_alice["id"], [b_alice, b_alice]),
            {"ok": True, "added": 1},
        )
        got = collections.get_collection(self.u2, c_alice["id"])
        self.assertEqual([b["id"] for b in got["books"]], [b_alice])

        # Invisible book rejected
        with self.assertRaises(NotFoundError):
            collections.add_books_to_collection(self.u1, c_alice["id"], [b_alice, b_bob_only])

        # Batch remove validates EVERY book_id before mutating
        with self.assertRaises(NotFoundError):
            collections.remove_books_from_collection(self.u1, c_alice["id"], [b_alice, b_bob_only])
        self.assertEqual([b["id"] for b in collections.get_collection(self.u1, c_alice["id"])["books"]], [b_alice])

        # Orphan downstream collection + unreferenced file unlink after commit
        c_bob = collections.create_collection(self.u2, "Bob Downstream", [b_alice])
        self.assertEqual(c_bob["book_count"], 1)
        stored_path = book_path("c" * 64, "epub", mkdir=False)
        self.assertTrue(stored_path.exists())
        with db.conn() as con:
            con.execute("DELETE FROM user_books WHERE book_id=?", (b_alice,))
        self.assertEqual(
            collections.remove_book_from_collection(self.u1, c_alice["id"], b_alice),
            {"ok": True},
        )
        self.assertFalse(stored_path.exists())
        with db.conn() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (b_alice,)).fetchone())
            self.assertEqual(
                con.execute("SELECT COUNT(*) n FROM collection_books WHERE book_id=?", (b_alice,)).fetchone()["n"],
                0,
            )

    def test_smart_shelf_validation_and_evaluation(self):
        self.assertEqual(collections.MAX_RULES, 20)
        self.assertIn("recent", collections.SORT_MAP)

        b1 = mk_book("Dune", self.u1, "1" * 64, ext="epub", authors="Frank Herbert", categories="Sci-Fi", year=1965, series="Dune")
        b2 = mk_book("Foundation", self.u1, "2" * 64, ext="pdf", authors="Isaac Asimov", categories="Sci-Fi", year=1951)
        b3 = mk_book("100% Wildcard_Book", self.u1, "3" * 64, ext="epub", authors="Test Author", year=2020)
        mk_book("Bob Secret", self.u2, "4" * 64, ext="epub", authors="Frank Herbert", categories="Sci-Fi", year=1965)

        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (self.u1, b1, "read", 5.0, "classic, 100%_desert"),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (self.u1, b2, "reading", 4.0, "classic"),
            )
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, pct) VALUES(?,?,?)",
                (self.u1, b2, 42),
            )

            # Validation errors raise ValidationError
            for bad_rules, bad_sort in [
                ("not-a-dict", "recent"),
                ({"match": "xor", "rules": []}, "recent"),
                ({"match": "all", "rules": [{"field": "unknown", "op": "eq", "value": "x"}]}, "recent"),
                ({"match": "all", "rules": [{"field": "rating", "op": "gte", "value": 9}]}, "recent"),
                ({"match": "all", "rules": [{"field": "status", "op": "eq", "value": "bogus"}]}, "recent"),
                ({"match": "all", "rules": [{"field": "status", "op": "eq", "value": "read"}] * 21}, "recent"),
                ({"match": "all", "rules": []}, "bogus_sort"),
            ]:
                with self.assertRaises(ValidationError):
                    collections.validate_and_compile(bad_rules, bad_sort)

            # match=all with status/rating/series/ext
            got = collections.evaluate_smart_shelf(
                con,
                self.u1,
                {
                    "match": "all",
                    "rules": [
                        {"field": "status", "op": "eq", "value": "read"},
                        {"field": "rating", "op": "gte", "value": 4.5},
                        {"field": "series", "op": "is_set"},
                        {"field": "ext", "op": "in", "value": ["epub", "mobi"]},
                    ],
                },
                sort_by="title",
            )
            self.assertEqual([r["id"] for r in got], [b1])

            # match=any with limit & year sorting
            got_any = collections.evaluate_smart_shelf(
                con,
                self.u1,
                {
                    "match": "any",
                    "rules": [
                        {"field": "status", "op": "eq", "value": "unset"},
                        {"field": "pct", "op": "gte", "value": 40},
                    ],
                },
                sort_by="year",
                limit=1,
            )
            self.assertEqual([r["id"] for r in got_any], [b3])

            # LIKE metacharacters in tags are escaped literally
            got_like = collections.evaluate_smart_shelf(
                con,
                self.u1,
                {"match": "all", "rules": [{"field": "tags", "op": "contains", "value": "100%_"}]},
            )
            self.assertEqual([r["id"] for r in got_like], [b1])

            # Never leaks another user's book
            got_herbert = collections.evaluate_smart_shelf(
                con,
                self.u1,
                {"match": "all", "rules": [{"field": "authors", "op": "contains", "value": "Herbert"}]},
            )
            self.assertEqual([r["id"] for r in got_herbert], [b1])

    def test_smart_shelf_crud_and_isolation(self):
        b1 = mk_book("Dune", self.u1, "5" * 64, ext="epub", authors="Frank Herbert", year=1965)
        mk_book("Hyperion", self.u1, "6" * 64, ext="pdf", authors="Dan Simmons", year=1989)

        with self.assertRaises(ValidationError):
            collections.create_smart_shelf(self.u1, name="   ", rules={"match": "all", "rules": []})
        with self.assertRaises(ValidationError):
            collections.create_smart_shelf(self.u1, name="x" * 81, rules={"match": "all", "rules": []})

        preview = collections.preview_smart_shelf(
            self.u1,
            match="all",
            rules=[{"field": "ext", "op": "eq", "value": "epub"}],
            sort_by="title",
        )
        self.assertEqual(preview["count"], 1)
        self.assertEqual([b["id"] for b in preview["books"]], [b1])

        shelf = collections.create_smart_shelf(
            self.u1,
            name="EPUBs",
            rules={"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "epub"}]},
            sort_by="title",
        )
        self.assertEqual(shelf["book_count"], 1)

        with self.assertRaises(ConflictError):
            collections.create_smart_shelf(
                self.u1,
                name="epubs",
                rules={"match": "all", "rules": []},
            )

        self.assertEqual(len(collections.list_smart_shelves(self.u1)), 1)
        self.assertEqual(collections.list_smart_shelves(self.u2), [])

        with self.assertRaises(NotFoundError):
            collections.get_smart_shelf_books(self.u2, shelf["id"])
        got_books = collections.get_smart_shelf_books(self.u1, shelf["id"])
        self.assertEqual([b["id"] for b in got_books["books"]], [b1])

        # Update
        with self.assertRaises(NotFoundError):
            collections.update_smart_shelf(self.u2, shelf["id"], name="Nope")
        other = collections.create_smart_shelf(
            self.u1,
            name="PDFs",
            rules={"match": "all", "rules": [{"field": "ext", "op": "eq", "value": "pdf"}]},
        )
        with self.assertRaises(ConflictError):
            collections.update_smart_shelf(self.u1, shelf["id"], name="pdfs")

        updated = collections.update_smart_shelf(
            self.u1,
            shelf["id"],
            name="All Books",
            rules={"match": "all", "rules": []},
            sort_by="year",
        )
        self.assertEqual(updated["name"], "All Books")
        self.assertEqual(updated["book_count"], 2)

        # Delete
        with self.assertRaises(NotFoundError):
            collections.delete_smart_shelf(self.u2, other["id"])
        self.assertEqual(collections.delete_smart_shelf(self.u1, other["id"]), {"ok": True})
        with self.assertRaises(NotFoundError):
            collections.delete_smart_shelf(self.u1, other["id"])


if __name__ == "__main__":
    unittest.main()
