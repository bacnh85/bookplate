#!/usr/bin/env python3
"""Direct-SQLite behavioral tests for transport-agnostic app/notebook.py.

Uses an isolated temporary SQLite database and zero FastAPI/TestClient setup.
Run: .venv/bin/python scripts/test_notebook_domain.py
"""
import csv
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-notebook-domain-test-"))
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
db.init()

from app import errors, notebook, services  # noqa: E402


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
    authors: str = "",
    isbn: str = "",
    series: str = "",
    series_index: float | None = None,
) -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO books(sha256, ext, size, title, norm_title, authors, isbn, series, series_index, added_by) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (sha, "epub", 1234, title, services.norm_title(title), authors, isbn, series, series_index, owner_id),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


def share_book(book_id: int, from_user: int, to_user: int) -> None:
    with db.conn() as con:
        con.execute(
            "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
            (book_id, from_user, to_user),
        )


def clear_db() -> None:
    with db.conn() as con:
        for t in (
            "review_logs",
            "review_settings",
            "vocab_items",
            "annotations",
            "user_book_meta",
            "wishlist",
            "shares",
            "user_books",
            "books",
            "users",
        ):
            con.execute(f"DELETE FROM {t}")


class NotebookDomainBoundaryTests(unittest.TestCase):
    def test_zero_transport_dependencies(self):
        code = (
            "import sys\n"
            "import app.notebook\n"
            "bad = [m for m in ('fastapi', 'starlette', 'pydantic', 'app.auth', 'app.routers') if m in sys.modules]\n"
            "assert not bad, bad\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=pathlib.Path(__file__).resolve().parent.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)


class AnnotationCrudTests(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        self.bob = mk_user("bob")
        self.b1 = mk_book("Dune", self.alice, "sha-dune", authors="Frank Herbert", isbn="0441172717")

    def test_create_update_list_delete_raw_int_flags_and_ownership(self):
        created = notebook.create_annotation(
            self.alice,
            self.b1,
            cfi="epubcfi(/6/4)",
            text="Fear is the mind-killer",
            note="Litany",
            tags="Philosophy, Sci-Fi, philosophy",
        )
        # Raw DB row dict keeps shared/favorited as 0/1 int (required by MCP test contract)
        self.assertEqual(created["shared"], 0)
        self.assertIs(type(created["shared"]), int)
        self.assertEqual(created["favorited"], 0)
        self.assertIs(type(created["favorited"]), int)
        self.assertEqual(created["tags"], "Philosophy, Sci-Fi")
        self.assertIsNotNone(created["next_review_at"])

        # Bookmark gets NULL next_review_at
        bm = notebook.create_annotation(self.alice, self.b1, cfi="epubcfi(/6/8)", kind="bookmark")
        self.assertIsNone(bm["next_review_at"])

        # Empty update -> ValidationError
        with self.assertRaises(errors.ValidationError):
            notebook.update_annotation(self.alice, created["id"])

        # Invalid color/kind/review_state/cfi -> ValidationError
        with self.assertRaises(errors.ValidationError):
            notebook.create_annotation(self.alice, self.b1, cfi="")
        with self.assertRaises(errors.ValidationError):
            notebook.create_annotation(self.alice, self.b1, cfi="c1", color="purple")
        with self.assertRaises(errors.ValidationError):
            notebook.update_annotation(self.alice, created["id"], review_state="deleted")

        # Update shared & favorited return int 1
        updated = notebook.update_annotation(
            self.alice,
            created["id"],
            note="Updated litany",
            color="blue",
            shared=True,
            favorited=True,
            tags="Mindset",
        )
        self.assertEqual(updated["note"], "Updated litany")
        self.assertEqual(updated["color"], "blue")
        self.assertEqual(updated["shared"], 1)
        self.assertIs(type(updated["shared"]), int)
        self.assertEqual(updated["favorited"], 1)
        self.assertIs(type(updated["favorited"]), int)
        self.assertEqual(updated["tags"], "Mindset")

        # Bob cannot see or mutate Alice's unshared book/annotation
        with self.assertRaises(errors.NotFoundError):
            notebook.list_annotations(self.bob, self.b1)
        with self.assertRaises(errors.NotFoundError):
            notebook.create_annotation(self.bob, self.b1, cfi="c2")
        with self.assertRaises(errors.NotFoundError):
            notebook.update_annotation(self.bob, created["id"], note="hack")
        with self.assertRaises(errors.NotFoundError):
            notebook.delete_annotation(self.bob, created["id"])

        # Share book with Bob: Bob sees shared annotation with include_shared=True
        share_book(self.b1, self.alice, self.bob)
        self.assertEqual(notebook.list_annotations(self.bob, self.b1), [])
        shared_list = notebook.list_annotations(self.bob, self.b1, include_shared=True)
        self.assertEqual(len(shared_list), 1)
        self.assertEqual(shared_list[0]["username"], "alice")
        self.assertIs(shared_list[0]["is_own"], False)

        # Bob still cannot modify/delete Alice's shared annotation
        with self.assertRaises(errors.NotFoundError):
            notebook.update_annotation(self.bob, created["id"], note="nope")
        with self.assertRaises(errors.NotFoundError):
            notebook.delete_annotation(self.bob, created["id"])

        # Owner deletes cleanly
        self.assertEqual(notebook.delete_annotation(self.alice, created["id"]), {"ok": True})
        self.assertEqual([r["id"] for r in notebook.list_annotations(self.alice, self.b1)], [bm["id"]])


class NotebookQueryAndLinkTests(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        self.bob = mk_user("bob")
        self.b1 = mk_book("Dune", self.alice, "sha-dune", authors="Frank Herbert")
        share_book(self.b1, self.alice, self.bob)

    def test_filters_tags_shared_privacy_and_external_linking(self):
        a_shelf = notebook.create_annotation(
            self.alice,
            self.b1,
            cfi="c1",
            text="Plans within plans",
            note="Strategy note",
            color="green",
            shared=True,
            tags="Strategy, Politics",
        )
        notebook.update_annotation(self.alice, a_shelf["id"], favorited=True, review_state="archived")

        # Insert an external highlight & external vocab row directly
        with db.conn() as con:
            ext_cur = con.execute(
                """INSERT INTO annotations(
                     user_id, book_id, cfi, text, note, color, kind, tags,
                     source_title, source_authors, source_kind, source_location
                   ) VALUES(?,NULL,'',?,?,?,?,?,'Dune','Frank Herbert','kindle','Location 100')""",
                (self.alice, "Spice extends life", "External note", "yellow", "highlight", "strategy"),
            )
            ext_id = ext_cur.lastrowid
            con.execute(
                """INSERT INTO vocab_items(
                     user_id, book_id, word, norm_word, definition, tags,
                     source_title, source_authors, source_kind
                   ) VALUES(?,NULL,'gom jabbar','gom jabbar','High-handed enemy','lore','Dune','Frank Herbert','kindle')""",
                (self.alice,),
            )

        # Invalid source -> ValidationError
        with self.assertRaises(errors.ValidationError):
            notebook.list_notebook_highlights(self.alice, source="bogus")

        # Source filters: all / shelf / external
        self.assertEqual(notebook.list_notebook_highlights(self.alice, source="all")["total"], 2)
        shelf_res = notebook.list_notebook_highlights(self.alice, source="shelf", color="green", tag="politics")
        self.assertEqual(shelf_res["total"], 1)
        self.assertEqual(shelf_res["items"][0]["id"], a_shelf["id"])
        self.assertIs(shelf_res["items"][0]["shared"], True)
        self.assertIs(shelf_res["items"][0]["favorited"], True)

        ext_res = notebook.list_notebook_highlights(self.alice, source="external", q="spice")
        self.assertEqual(ext_res["total"], 1)
        self.assertIs(ext_res["items"][0]["is_external"], True)
        self.assertEqual(len(ext_res["external_groups"]), 1)
        self.assertEqual(ext_res["books"][0]["id"], self.b1)

        # Shared tab scrubs Alice's private review/favorite state for Bob
        bob_shared = notebook.list_notebook_highlights(self.bob, source="shared")
        self.assertEqual(bob_shared["total"], 1)
        item = bob_shared["items"][0]
        self.assertIs(item["is_own"], False)
        self.assertEqual(item["username"], "alice")
        self.assertIs(item["favorited"], False)
        self.assertEqual(item["review_state"], "active")
        self.assertIsNone(item["next_review_at"])

        # Tags aggregate across annotations & vocab (case-insensitive)
        tags = notebook.list_notebook_tags(self.alice)
        tag_map = {t["tag"].lower(): t["count"] for t in tags}
        self.assertEqual(tag_map["strategy"], 2)
        self.assertEqual(tag_map["politics"], 1)
        self.assertEqual(tag_map["lore"], 1)

        # AI search returns both highlights and vocab with truncated fields
        ai_res = notebook.search_notebook_for_ai(self.alice, "spice", kind="all", limit=5)
        self.assertEqual(len(ai_res["highlights"]), 1)
        self.assertEqual(ai_res["highlights"][0]["id"], ext_id)
        ai_vocab = notebook.search_notebook_for_ai(self.alice, "jabbar", kind="vocab", limit=5)
        self.assertEqual(ai_vocab["highlights"], [])
        self.assertEqual(len(ai_vocab["vocab"]), 1)
        self.assertEqual(ai_vocab["vocab"][0]["word"], "gom jabbar")

        # Linking validation & ownership
        with self.assertRaises(errors.ValidationError):
            notebook.link_external_highlights(self.alice, self.b1)
        stranger = mk_user("charlie")
        with self.assertRaises(errors.NotFoundError):
            notebook.link_external_highlights(stranger, self.b1, source_title="Dune")

        # Link by source_title links both annotations and vocab
        linked = notebook.link_external_highlights(self.alice, self.b1, source_title="Dune", source_authors="Frank Herbert")
        self.assertEqual(linked, {"linked": 1, "vocab_linked": 1})
        self.assertEqual(notebook.list_notebook_highlights(self.alice, source="external")["total"], 0)
        self.assertEqual(notebook.list_notebook_highlights(self.alice, source="shelf")["total"], 2)

        # Link by annotation_ids only links specified external annotations
        with db.conn() as con:
            ext2 = con.execute(
                """INSERT INTO annotations(user_id, book_id, cfi, text, source_title, source_kind)
                   VALUES(?,NULL,'','By id','Other','kindle')""",
                (self.alice,),
            ).lastrowid
        linked_id = notebook.link_external_highlights(self.alice, self.b1, annotation_ids=[ext2])
        self.assertEqual(linked_id, {"linked": 1, "vocab_linked": 0})


class VocabCrudAndExportTests(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        self.bob = mk_user("bob")
        self.b1 = mk_book("The Odyssey", self.alice, "sha-ody", authors="Homer")

    def test_norm_word_preserves_nfc_thai_and_devanagari(self):
        self.assertEqual(notebook.norm_word("cafe\u0301"), notebook.norm_word("café"))
        self.assertNotEqual(notebook.norm_word("cafe"), notebook.norm_word("café"))
        self.assertTrue(notebook.norm_word("नमस्ते").endswith("े"))
        self.assertTrue(notebook.norm_word("สวัสดี").endswith("ี"))
        self.assertEqual(notebook.norm_word('  "Hello, world!"  '), "hello, world")
        self.assertEqual(notebook.norm_word("   ...   "), "")

    def test_crud_upsert_merge_conflict_and_blank_word(self):
        # Blank/whitespace word -> ValidationError
        with self.assertRaises(errors.ValidationError):
            notebook.save_vocab(self.alice, word="   ")

        # Unvisible book -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            notebook.save_vocab(self.bob, word="ephemeral", book_id=self.b1)

        # Initial save fills book metadata automatically
        first = notebook.save_vocab(
            self.alice,
            word="cafe\u0301",
            definition="coffeehouse",
            tags="French",
            book_id=self.b1,
        )
        self.assertIs(first["merged"], False)
        vid = first["item"]["id"]
        self.assertEqual(first["item"]["display_title"], "The Odyssey")

        # Upsert with NFC merges tags, fills blank translation, updates non-blank definition, keeps existing book link
        second = notebook.save_vocab(
            self.alice,
            word="café",
            definition="updated coffeehouse",
            translation="quán cà phê",
            target_lang="vi",
            tags="Drink",
        )
        self.assertIs(second["merged"], True)
        self.assertEqual(second["item"]["id"], vid)
        self.assertEqual(second["item"]["definition"], "updated coffeehouse")
        self.assertEqual(second["item"]["translation"], "quán cà phê")
        self.assertEqual(second["item"]["book_id"], self.b1)
        self.assertEqual(second["item"]["tags_list"], ["French", "Drink"])

        # Another distinct word
        other = notebook.save_vocab(self.alice, word="odyssey", definition="long journey")["item"]

        # Update errors: empty, blank word, conflict, foreign user
        with self.assertRaises(errors.ValidationError):
            notebook.update_vocab(self.alice, vid)
        with self.assertRaises(errors.ValidationError):
            notebook.update_vocab(self.alice, vid, word="   ")
        with self.assertRaises(errors.ValidationError):
            notebook.update_vocab(self.alice, vid, state="archived")
        with self.assertRaises(errors.ConflictError):
            notebook.update_vocab(self.alice, other["id"], word="CAFÉ")
        with self.assertRaises(errors.NotFoundError):
            notebook.update_vocab(self.bob, vid, notes="hack")
        with self.assertRaises(errors.NotFoundError):
            notebook.delete_vocab(self.bob, vid)

        # Valid update
        upd = notebook.update_vocab(self.alice, other["id"], word="  Odyssey  ", notes="epic", state="review")
        self.assertEqual(upd["word"], "Odyssey")
        self.assertEqual(upd["state"], "review")

        # Filter & list
        listed = notebook.list_vocab(self.alice, state="review")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["items"][0]["id"], other["id"])

        # Delete
        self.assertEqual(notebook.delete_vocab(self.alice, other["id"]), {"ok": True})
        self.assertEqual(notebook.list_vocab(self.alice)["total"], 1)

    def test_save_and_update_vocab_reject_overlong_fields_before_db(self):
        create_cases = [
            ("word", 200),
            ("definition", 4000),
            ("translation", 2000),
            ("target_lang", 40),
            ("context_sentence", 2000),
            ("notes", 2000),
            ("tags", 500),
            ("cfi", 512),
            ("source_title", 300),
            ("source_authors", 300),
            ("source_kind", 32),
        ]
        for field, max_len in create_cases:
            kwargs = {"word": "validword", "book_id": 999999}
            kwargs[field] = "x" * (max_len + 1)
            with self.subTest(op="save", field=field):
                with self.assertRaises(errors.ValidationError):
                    notebook.save_vocab(self.alice, **kwargs)
        self.assertEqual(notebook.list_vocab(self.alice)["total"], 0)

        saved = notebook.save_vocab(self.alice, word="concise", definition="brief")["item"]
        update_cases = [
            ("word", 200),
            ("definition", 4000),
            ("translation", 2000),
            ("target_lang", 40),
            ("context_sentence", 2000),
            ("notes", 2000),
            ("tags", 500),
        ]
        for field, max_len in update_cases:
            with self.subTest(op="update", field=field):
                with self.assertRaises(errors.ValidationError):
                    notebook.update_vocab(self.alice, 999999, **{field: "x" * (max_len + 1)})
        # Saved card remains untouched
        refetched = notebook.list_vocab(self.alice)["items"][0]
        self.assertEqual(refetched["id"], saved["id"])
        self.assertEqual(refetched["definition"], "brief")

    def test_vocab_exports_anki_csv_json(self):
        notebook.save_vocab(
            self.alice,
            word="#pragma",
            definition="<b>directive</b>\nline 2",
            translation="chỉ thị",
            target_lang="vi",
            notes="=SUM(A1)",
            tags="c lang, compiler",
            book_id=self.b1,
        )
        notebook.save_vocab(
            self.alice,
            word="=CMD('calc')",
            definition="+1 danger",
        )

        with self.assertRaises(errors.ValidationError):
            notebook.export_vocab(self.alice, format="xml")

        # Anki TSV: HTML escaped, newline -> <br>, leading # -> &#35;, tags underscored
        anki = notebook.export_vocab(self.alice, format="anki")
        self.assertEqual(anki.filename, "bookplate-vocab-anki.tsv")
        self.assertIn("#separator:tab", anki.body)
        self.assertIn("\n&#35;pragma\t", anki.body)
        self.assertIn("&lt;b&gt;directive&lt;/b&gt;<br>line 2<br>(vi) chỉ thị", anki.body)
        self.assertIn("c_lang compiler", anki.body)

        # CSV: UTF-8 BOM + formula-injection neutralization
        csv_exp = notebook.export_vocab(self.alice, format="csv")
        self.assertEqual(csv_exp.filename, "bookplate-vocab.csv")
        self.assertTrue(csv_exp.body.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(csv_exp.body.decode("utf-8-sig"))))
        self.assertEqual(rows[0][0], "Word")
        flat = "\n".join(",".join(r) for r in rows[1:])
        self.assertIn("'=CMD('calc')", flat)
        self.assertIn("'+1 danger", flat)
        self.assertIn("'=SUM(A1)", flat)

        # JSON
        j_exp = notebook.export_vocab(self.alice, format="json")
        self.assertEqual(j_exp.filename, "bookplate-vocab.json")
        parsed = json.loads(j_exp.body)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(len(j_exp.items), 2)


class DailyReviewAndSm2Tests(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        self.bob = mk_user("bob")
        self.b1 = mk_book("Atomic Habits", self.alice, "sha-ah", authors="James Clear")

    def test_apply_sm2_all_actions_and_cap(self):
        self.assertEqual(notebook.apply_sm2(2.5, 0, 0, 0, "again"), (2.3, 1.0, 0, 1, "learning"))
        self.assertEqual(notebook.apply_sm2(2.5, 0, 0, 0, "hard"), (2.35, 1.0, 1, 0, "review"))
        self.assertEqual(notebook.apply_sm2(2.5, 10, 2, 0, "hard"), (2.35, 12.0, 3, 0, "review"))
        self.assertEqual(notebook.apply_sm2(2.5, 0, 0, 0, "good"), (2.5, 1.0, 1, 0, "review"))
        self.assertEqual(notebook.apply_sm2(2.5, 1, 1, 0, "good"), (2.5, 6.0, 2, 0, "review"))
        self.assertEqual(notebook.apply_sm2(2.5, 6, 2, 0, "good"), (2.5, 15.0, 3, 0, "review"))
        self.assertEqual(notebook.apply_sm2(2.5, 0, 0, 0, "easy"), (2.65, 4.0, 1, 0, "review"))
        ef, interval, reps, lapses, state = notebook.apply_sm2(2.95, 3000, 10, 0, "easy")
        self.assertEqual(ef, 3.0)
        self.assertEqual(interval, 3650.0)
        self.assertEqual(state, "review")
        with self.assertRaises(errors.ValidationError):
            notebook.apply_sm2(2.5, 1, 1, 0, "skip")

    def test_settings_queue_caps_highlight_actions_and_bookmark_rejection(self):
        # Defaults
        self.assertEqual(
            notebook.get_review_settings(self.alice),
            {"daily_highlights": 5, "daily_vocab": 10, "include_external": True},
        )
        # Bounds & type validation
        with self.assertRaises(errors.ValidationError):
            notebook.update_review_settings(self.alice, daily_highlights=51)
        with self.assertRaises(errors.ValidationError):
            notebook.update_review_settings(self.alice, daily_vocab=-1)
        for bad in (True, False, 2.5, "5"):
            with self.subTest(bad=bad, field="daily_highlights"):
                with self.assertRaises(errors.ValidationError):
                    notebook.update_review_settings(self.alice, daily_highlights=bad)
            with self.subTest(bad=bad, field="daily_vocab"):
                with self.assertRaises(errors.ValidationError):
                    notebook.update_review_settings(self.alice, daily_vocab=bad)

        cfg = notebook.update_review_settings(self.alice, daily_highlights=2, daily_vocab=2, include_external=False)
        self.assertEqual(cfg, {"daily_highlights": 2, "daily_vocab": 2, "include_external": False})

        # Seed 3 due shelf highlights, 1 due external highlight, 1 bookmark, 3 due vocab
        h_ids = [
            notebook.create_annotation(self.alice, self.b1, cfi=f"c{i}", text=f"Quote {i}")["id"]
            for i in range(4)
        ]
        bm_id = notebook.create_annotation(self.alice, self.b1, cfi="bm1", kind="bookmark")["id"]
        with db.conn() as con:
            con.execute(
                "UPDATE annotations SET next_review_at=datetime('now', '-1 hour') WHERE user_id=?",
                (self.alice,),
            )
            con.execute(
                """INSERT INTO annotations(user_id, book_id, cfi, text, kind, next_review_at)
                   VALUES(?,NULL,'','External due','highlight',datetime('now', '-1 hour'))""",
                (self.alice,),
            )
        v_ids = [
            notebook.save_vocab(self.alice, word=f"word{i}", definition=f"def{i}", book_id=self.b1)["item"]["id"]
            for i in range(3)
        ]

        # Queue respects daily caps and include_external=False
        today = notebook.get_daily_review(self.alice)
        self.assertEqual(len(today["highlights"]), 2)
        self.assertEqual(len(today["vocab"]), 2)
        self.assertEqual(today["counts"]["due_highlights_total"], 4)
        self.assertEqual(today["counts"]["due_vocab_total"], 3)

        # Reject invalid item_type, invalid actions (before DB lookup), bookmark review, foreign user
        with self.assertRaises(errors.ValidationError):
            notebook.submit_review(self.alice, item_type="book", item_id=1, action="keep")
        with self.assertRaises(errors.ValidationError):
            notebook.submit_review(self.alice, item_type="highlight", item_id=999999, action="good")
        with self.assertRaises(errors.ValidationError):
            notebook.submit_review(self.alice, item_type="vocab", item_id=999999, action="keep")
        with self.assertRaises(errors.ValidationError):
            notebook.submit_review(self.alice, item_type="highlight", item_id=bm_id, action="keep")
        with self.assertRaises(errors.NotFoundError):
            notebook.submit_review(self.bob, item_type="highlight", item_id=h_ids[0], action="keep")
        with self.assertRaises(errors.NotFoundError):
            notebook.submit_review(self.bob, item_type="vocab", item_id=v_ids[0], action="good")

        # Highlight actions: keep, favorite, snooze, archive
        keep_res = notebook.submit_review(self.alice, item_type="highlight", item_id=h_ids[0], action="keep")
        self.assertEqual(keep_res["item"]["review_count"], 1)
        self.assertEqual(keep_res["item"]["review_interval_days"], 3.0)
        self.assertEqual(keep_res["counts"]["streak_days"], 1)

        fav_res = notebook.submit_review(self.alice, item_type="highlight", item_id=h_ids[1], action="favorite")
        self.assertIs(fav_res["item"]["favorited"], True)
        self.assertEqual(fav_res["item"]["review_interval_days"], 3.0)

        snooze_res = notebook.submit_review(self.alice, item_type="highlight", item_id=h_ids[2], action="snooze")
        self.assertEqual(snooze_res["item"]["review_count"], 0)
        self.assertIsNotNone(snooze_res["item"]["next_review_at"])

        arch_res = notebook.submit_review(self.alice, item_type="highlight", item_id=h_ids[3], action="archive")
        self.assertEqual(arch_res["item"]["review_state"], "archived")
        self.assertIsNone(arch_res["item"]["next_review_at"])

        # Vocab SM-2 submit
        v_good = notebook.submit_review(self.alice, item_type="vocab", item_id=v_ids[0], action="good")
        self.assertEqual(v_good["item"]["interval_days"], 1.0)
        self.assertEqual(v_good["item"]["state"], "review")
        v_again = notebook.submit_review(self.alice, item_type="vocab", item_id=v_ids[1], action="again")
        self.assertEqual(v_again["item"]["state"], "learning")
        self.assertEqual(v_again["item"]["lapses"], 1)

    def test_review_next_intervals_undo_archived_filter_and_vocab_visibility(self):
        # Create a trashed book with a highlight & vocab, plus an external vocab item
        b_trash = mk_book("Trashed Book", self.alice, "sha-trash-rv", authors="Nobody")
        notebook.save_vocab(self.alice, word="visible_word", definition="ok", tags="vis", book_id=self.b1)
        notebook.save_vocab(self.alice, word="trashed_word", definition="gone", tags="hidetag", book_id=b_trash)
        notebook.save_vocab(
            self.alice,
            word="kobo_only_word",
            definition="ext",
            source_title="Kobo Zero Highlights",
            source_authors="K. Author",
            source_kind="kobo",
        )
        h1 = notebook.create_annotation(self.alice, self.b1, cfi="c-rv", text="Keep or archive")["id"]
        with db.conn() as con:
            con.execute(
                "UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                (self.alice, b_trash),
            )
            con.execute("UPDATE annotations SET next_review_at=datetime('now', '-1 hour') WHERE id=?", (h1,))

        # include_external=False excludes external vocab & trashed book vocab from review counts & queue
        notebook.update_review_settings(self.alice, daily_highlights=5, daily_vocab=10, include_external=False)
        today = notebook.get_daily_review(self.alice)
        self.assertEqual([v["word"] for v in today["vocab"]], ["visible_word"])
        self.assertEqual(today["counts"]["due_vocab_total"], 1)
        # next_intervals preview exists on vocab card
        ni = today["vocab"][0]["next_intervals"]
        self.assertEqual(ni, {"again": 1, "hard": 1, "good": 1, "easy": 4})

        # Vocabulary list keeps trashed-book word with masked link (Ticket 01 contract),
        # hides trashed book from book_id filter & books dropdown, and surfaces Kobo external group
        vl = notebook.list_vocab(self.alice)
        by_word = {v["word"]: v for v in vl["items"]}
        self.assertEqual(set(by_word.keys()), {"visible_word", "trashed_word", "kobo_only_word"})
        self.assertIsNone(by_word["trashed_word"]["book_id"])
        self.assertTrue(by_word["trashed_word"]["is_external"])
        self.assertEqual(notebook.list_vocab(self.alice, book_id=b_trash)["total"], 0)
        self.assertEqual([b["id"] for b in vl["books"]], [self.b1])
        self.assertEqual(vl["external_groups"][0]["source_title"], "Kobo Zero Highlights")

        hl = notebook.list_notebook_highlights(self.alice)
        self.assertTrue(any(g["source_title"] == "Kobo Zero Highlights" for g in hl["external_groups"]))

        tag_names = {t["tag"] for t in notebook.list_notebook_tags(self.alice)}
        self.assertIn("vis", tag_names)
        self.assertNotIn("hidetag", tag_names)

        # Undo highlight archive
        arch = notebook.submit_review(self.alice, item_type="highlight", item_id=h1, action="archive")
        self.assertIn("review_log_id", arch)
        self.assertEqual(arch["item"]["review_state"], "archived")
        archived_list = notebook.list_notebook_highlights(self.alice, review_state="archived")
        self.assertEqual([it["id"] for it in archived_list["items"]], [h1])

        undone_h = notebook.undo_review(self.alice, log_id=arch["review_log_id"])
        self.assertTrue(undone_h["ok"])
        self.assertEqual(undone_h["item"]["review_state"], "active")
        self.assertIsNotNone(undone_h["item"]["next_review_at"])

        # Undo vocab review
        vid = today["vocab"][0]["id"]
        sub_v = notebook.submit_review(self.alice, item_type="vocab", item_id=vid, action="easy")
        self.assertEqual(sub_v["item"]["interval_days"], 4.0)
        undone_v = notebook.undo_review(self.alice, log_id=sub_v["review_log_id"])
        self.assertTrue(undone_v["ok"])
        self.assertEqual(undone_v["item"]["state"], "new")
        self.assertEqual(undone_v["item"]["repetitions"], 0)
        self.assertEqual(undone_v["item"]["interval_days"], 0.0)

        # Foreign user cannot undo
        with self.assertRaises(errors.NotFoundError):
            notebook.undo_review(self.bob, log_id=sub_v["review_log_id"])


class ImporterTests(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        # Stored with ISBN-10; Kobo will supply matching 978 ISBN-13!
        self.b_dune = mk_book("Dune", self.alice, "sha-dune", authors="Frank Herbert", isbn="0441172717")
        # Stored with "First Last"; Kindle will supply inverted "Last, First"
        self.b_habits = mk_book("Atomic Habits", self.alice, "sha-ah", authors="James Clear")

    def test_kindle_import_matching_dedup_and_validation(self):
        with self.assertRaises(errors.ValidationError):
            notebook.import_kindle_clippings(self.alice, b"")
        with self.assertRaises(errors.ValidationError):
            notebook.import_kindle_clippings(self.alice, b"not a clippings file")

        clippings = """Atomic Habits (Clear, James)
- Your Highlight on page 12 | Location 180-185 | Added on Monday

Systems beat goals.
==========
Atomic Habits (Clear, James)
- Your Note on Location 185 | Added on Monday

Remember this!
==========
Atomic Habits (Clear, James)
- Your Highlight on page 13 | Location 200-210 | Added on Monday

<You have reached the clipping limit for this item>
==========
Unknown Essay (Nobody)
- Your Highlight on Location 10-20 | Added on Monday

An unmatched insight.
==========
El Quijote (Cervantes)
- Tu marcador en la página 5 | Añadido el lunes
==========
"""
        raw = clippings.encode("utf-8-sig")
        preview = notebook.import_kindle_clippings(self.alice, raw, dry_run=True)
        self.assertIs(preview["dry_run"], True)
        self.assertEqual(preview["new_highlights"], 3)
        self.assertEqual(preview["matched_books"][0]["book_id"], self.b_habits)
        self.assertEqual(notebook.list_notebook_highlights(self.alice)["total"], 0)

        # Actual import merges note into highlight, links inverted author, wishlists unmatched
        res = notebook.import_kindle_clippings(self.alice, raw, add_unmatched_to_wishlist=True)
        self.assertEqual(res["new_highlights"], 3)
        self.assertEqual(res["wishlisted"], 2)
        linked = notebook.list_annotations(self.alice, self.b_habits)
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0]["note"], "Remember this!")

        # Idempotent re-import
        dup = notebook.import_kindle_clippings(self.alice, raw)
        self.assertEqual(dup["new_highlights"], 0)
        self.assertEqual(dup["duplicate_highlights"], 3)

    def test_kobo_sqlite_wal_isbn13_to_10_and_vocab_import(self):
        with self.assertRaises(errors.ValidationError):
            notebook.import_kobo_sqlite(self.alice, b"not sqlite data!!")

        wal_path = _TMP / "KoboDomainWal.sqlite"
        con = sqlite3.connect(wal_path)
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
            CREATE TABLE content(ContentID TEXT, ContentType INTEGER, Title TEXT, Attribution TEXT, ISBN TEXT);
            CREATE TABLE Bookmark(volumeid TEXT, text TEXT, annotation TEXT, startcontainerpath TEXT, hidden INTEGER);
            CREATE TABLE WordList(text TEXT, volumeid TEXT);
            INSERT INTO content VALUES('v-dune', 6, 'Dune (Enhanced Edition)', 'Herbert, Frank', '9780441172719');
            INSERT INTO content VALUES('v-ch', 9, 'Chapter 1', '', '');
            INSERT INTO Bookmark VALUES('v-dune', 'Litany against fear', 'Kobo note', 'ch1#1', 0);
            INSERT INTO Bookmark VALUES('v-dune', 'Hidden quote', '', 'ch1#2', 1);
            INSERT INTO WordList VALUES('kwisatz', 'v-dune');
        """)
        con.commit()
        con.close()
        wal_bytes = wal_path.read_bytes()

        res = notebook.import_kobo_sqlite(self.alice, wal_bytes)
        self.assertEqual(res["source"], "kobo")
        self.assertEqual(res["new_highlights"], 1)
        self.assertEqual(res["new_vocab"], 1)
        self.assertEqual(res["matched_books"][0]["book_id"], self.b_dune)

        # Highlight and vocab both linked via ISBN-13 -> ISBN-10 conversion
        self.assertEqual(len(notebook.list_annotations(self.alice, self.b_dune)), 1)
        vocab = notebook.list_vocab(self.alice, book_id=self.b_dune)
        self.assertEqual(vocab["total"], 1)
        self.assertEqual(vocab["items"][0]["word"], "kwisatz")


class UnifiedExporterTests(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        self.bob = mk_user("bob")
        self.b1 = mk_book(
            "The Odyssey",
            self.alice,
            "sha-ody",
            authors="Homer",
            isbn="9780140268867",
            series="Greek Epics",
            series_index=2.0,
        )
        self.b2 = mk_book("Aeneid", self.alice, "sha-aen", authors="Virgil")
        share_book(self.b1, self.alice, self.bob)
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags, started_at, finished_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (self.alice, self.b1, "read", 4.5, "classics, epic", "2026-01-01", "2026-02-01"),
            )
        self.a1 = notebook.create_annotation(
            self.alice,
            self.b1,
            cfi="epubcfi(/6/2)",
            text="Tell me, O Muse",
            note="Line 1\nLine 2",
            color="green",
            shared=True,
            tags="Homer, Invocation",
        )
        notebook.update_annotation(self.alice, self.a1["id"], favorited=True)
        notebook.create_annotation(
            self.alice,
            self.b1,
            cfi="epubcfi(/6/4)",
            note="Bookmark note line 1\nBookmark note line 2",
            kind="bookmark",
        )
        notebook.create_annotation(self.alice, self.b2, cfi="epubcfi(/8/2)", text="Arms and the man")
        # External highlight (should appear in export_notebook, NOT in export_annotations)
        with db.conn() as con:
            con.execute(
                """INSERT INTO annotations(
                     user_id, book_id, cfi, text, note, kind, tags,
                     source_title, source_authors, source_kind, source_location
                   ) VALUES(?,NULL,'','External quote','Ext line 1\nExt line 2','highlight','imported',
                            'External Book','Ext Author','kindle','Location 42')""",
                (self.alice,),
            )

    def test_helpers_yaml_scalar_and_obsidian_callout(self):
        self.assertEqual(notebook.yaml_scalar('He said "hi"'), '"He said \\"hi\\""')
        self.assertEqual(notebook.yaml_scalar(None), '""')
        callout = notebook.obsidian_callout("quote", ["First", "", "Second"])
        self.assertEqual(callout, "> [!quote]\n> First\n>\n> Second\n")

    def test_export_annotations_single_book_and_shelf_contracts(self):
        # Visibility & format errors
        stranger = mk_user("charlie")
        with self.assertRaises(errors.NotFoundError):
            notebook.export_annotations(stranger, book_id=self.b1)
        with self.assertRaises(errors.ValidationError):
            notebook.export_annotations(self.alice, format="pdf")

        # Single-book Obsidian frontmatter (book meta tags, series #2, multiline callouts)
        obs = notebook.export_annotations(self.alice, book_id=self.b1, format="obsidian")
        self.assertEqual(obs.filename, f"notes-book-{self.b1}-obsidian.md")
        body = obs.body
        self.assertTrue(body.startswith("---\n"))
        self.assertIn('title: "The Odyssey"', body)
        self.assertIn('authors: "Homer"', body)
        self.assertIn('isbn: "9780140268867"', body)
        self.assertIn('series: "Greek Epics #2"', body)
        self.assertIn('status: "read"', body)
        self.assertIn("rating: 4.5", body)
        self.assertIn('tags: ["classics", "epic"]', body)
        self.assertIn('started_at: "2026-01-01"', body)
        self.assertIn('finished_at: "2026-02-01"', body)
        self.assertIn("> [!quote]\n> Tell me, O Muse\n>\n> **Note:** Line 1\n> Line 2\n>\n> ★ Favorited\n>\n> #Homer #Invocation\n", body)
        self.assertIn("> [!bookmark]\n> Location: `epubcfi(/6/4)`\n>\n> Bookmark note line 1\n> Bookmark note line 2\n", body)
        self.assertNotIn("External quote", body)

        # Whole-shelf Obsidian frontmatter & title ordering (Aeneid before The Odyssey)
        shelf_obs = notebook.export_annotations(self.alice, format="obsidian")
        self.assertEqual(shelf_obs.filename, "notes-obsidian.md")
        self.assertIn('title: "My notes"', shelf_obs.body)
        self.assertIn('source: "Bookplate"', shelf_obs.body)
        self.assertNotIn("count:", shelf_obs.body)
        self.assertLess(shelf_obs.body.index("## Aeneid"), shelf_obs.body.index("## The Odyssey"))
        self.assertIn("status: read · rating: 4.5/5 · tags: classics, epic", shelf_obs.body)

        # Whole-shelf plain Markdown (now includes bookmark notes and tags)
        md = notebook.export_annotations(self.alice, format="markdown")
        self.assertEqual(md.filename, "notes.md")
        self.assertIn("# My notes", md.body)
        self.assertNotIn("[!quote]", md.body)
        self.assertLess(md.body.index("## Aeneid"), md.body.index("## The Odyssey"))
        self.assertIn("- Bookmark at epubcfi(/6/4) — Bookmark note line 1\nBookmark note line 2", md.body)
        self.assertIn("*Tags:* Homer, Invocation", md.body)
        self.assertNotIn("External quote", md.body)

        # Unified Readwise JSON envelope {"highlights": [...]} with tags & favorited
        rw = notebook.export_annotations(self.alice, format="json")
        self.assertEqual(rw.filename, "notes.json")
        self.assertEqual(len(rw.items), 3)
        self.assertEqual(rw.items[0]["title"], "Aeneid")
        self.assertEqual(
            set(rw.items[1].keys()),
            {"text", "title", "author", "note", "tags", "location", "color", "kind", "favorited", "highlighted_at"},
        )
        self.assertEqual(rw.items[1]["location"], "epubcfi(/6/2)")
        self.assertEqual(rw.items[1]["tags"], ["Homer", "Invocation"])
        self.assertEqual(json.loads(rw.body), {"highlights": rw.items})

        # Single-book filtered export_notebook Obsidian emits book YAML frontmatter
        nb_single = notebook.export_notebook(self.alice, book_id=self.b1, format="obsidian")
        self.assertIn('title: "The Odyssey"', nb_single.body)
        self.assertIn('authors: "Homer"', nb_single.body)
        self.assertIn('isbn: "9780140268867"', nb_single.body)
        self.assertIn('series: "Greek Epics #2"', nb_single.body)

    def test_export_notebook_contracts_multiline_obsidian_and_shared_privacy(self):
        with self.assertRaises(errors.ValidationError):
            notebook.export_notebook(self.alice, format="docx")

        # Extended Obsidian export includes external badge, multiline-safe notes, tags, count
        nb_obs = notebook.export_notebook(self.alice, format="obsidian")
        self.assertEqual(nb_obs.filename, "bookplate-notebook-obsidian.md")
        self.assertIn('title: "Bookplate Notebook"', nb_obs.body)
        self.assertIn("count: 4", nb_obs.body)
        self.assertIn("## External Book (external)", nb_obs.body)
        self.assertIn("> **Note:** Ext line 1\n> Ext line 2", nb_obs.body)
        self.assertIn("> **Note:** Line 1\n> Line 2", nb_obs.body)
        self.assertIn("> #Homer #Invocation", nb_obs.body)

        # Extended Markdown export
        nb_md = notebook.export_notebook(self.alice, format="markdown")
        self.assertEqual(nb_md.filename, "bookplate-notebook.md")
        self.assertIn("# Bookplate Notebook", nb_md.body)
        self.assertIn("## External Book (external)", nb_md.body)
        self.assertIn("*Note:* Ext line 1\nExt line 2", nb_md.body)
        self.assertIn("*Tags:* Homer, Invocation", nb_md.body)

        # Extended 12-field JSON export (includes external) wrapped in {"highlights": [...]}
        nb_json = notebook.export_notebook(self.alice, format="json")
        self.assertEqual(nb_json.filename, "bookplate-notebook.json")
        nb_parsed = json.loads(nb_json.body)
        self.assertIsInstance(nb_parsed, dict)
        self.assertEqual(list(nb_parsed.keys()), ["highlights"])
        self.assertEqual(len(nb_parsed["highlights"]), 4)
        self.assertIsInstance(nb_parsed["highlights"][0]["favorited"], bool)
        self.assertEqual(len(nb_json.items), 4)
        self.assertEqual(
            set(nb_json.items[0].keys()),
            {
                "text", "title", "author", "note", "tags", "location",
                "color", "kind", "source_kind", "is_external", "favorited", "highlighted_at",
            },
        )

        # source="shared" honors Book Club tag filters, ignores private favorited oracle, and adds username/is_own while scrubbing favorited
        shared_tag_miss = notebook.export_notebook(
            self.bob,
            format="json",
            source="shared",
            tag="nonexistent",
        )
        self.assertEqual(len(shared_tag_miss.items), 0)

        shared_json = notebook.export_notebook(
            self.bob,
            format="json",
            source="shared",
            favorited=1,
        )
        self.assertEqual(len(shared_json.items), 1)
        item = shared_json.items[0]
        self.assertEqual(item["username"], "alice")
        self.assertIs(item["is_own"], False)
        self.assertIs(item["favorited"], False)
        self.assertIn("username", item)
        self.assertIn("is_own", item)

        # Invalid source coerces to "all"
        coerced = notebook.export_notebook(self.alice, format="json", source="invalid")
        self.assertEqual(len(coerced.items), 4)

        # >500 items not truncated
        with db.conn() as con:
            con.executemany(
                "INSERT INTO annotations(user_id, book_id, cfi, text, kind) VALUES(?,?,?,?,?)",
                [(self.alice, self.b2, f"bulk-{i}", f"Bulk {i}", "highlight") for i in range(510)],
            )
        bulk = notebook.export_notebook(self.alice, format="json")
        self.assertEqual(len(bulk.items), 514)


class TestOfflineAnnotationIdempotencyAndLWW(unittest.TestCase):
    def setUp(self):
        clear_db()
        self.alice = mk_user("alice")
        self.bob = mk_user("bob")
        self.book = mk_book("Book", self.alice, "sha-offline-1", authors="Author")
        share_book(self.book, self.alice, self.bob)

    def tearDown(self):
        clear_db()

    def test_create_annotation_default_updated_at_is_iso_utc(self):
        # Default updated_at uses ISO-8601 UTC format matching update_annotation
        a_def = notebook.create_annotation(self.alice, self.book, cfi="epubcfi(/6/99)", text="ISO TS")
        self.assertRegex(a_def["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

    def test_create_annotation_idempotent_by_client_id(self):
        a1 = notebook.create_annotation(
            self.alice,
            self.book,
            cfi="epubcfi(/6/2)",
            text="Quote",
            client_id="cid-1",
            client_ts="2026-04-01T10:00:00.000Z",
        )
        a2 = notebook.create_annotation(
            self.alice,
            self.book,
            cfi="epubcfi(/6/2)",
            text="Quote retry",
            client_id="cid-1",
            client_ts="2026-04-01T10:00:05.000Z",
        )
        self.assertEqual(a1["id"], a2["id"])
        self.assertEqual(a2["text"], "Quote")

        # Same client_id for a different user creates a distinct row
        b1 = notebook.create_annotation(
            self.bob,
            self.book,
            cfi="epubcfi(/6/2)",
            text="Bob quote",
            client_id="cid-1",
            client_ts="2026-04-01T10:00:00.000Z",
        )
        self.assertNotEqual(a1["id"], b1["id"])
        self.assertEqual(len(notebook.list_annotations(self.alice, self.book)), 1)
        self.assertEqual(len(notebook.list_annotations(self.bob, self.book)), 1)

    def test_update_and_delete_last_write_wins_by_client_ts(self):
        a = notebook.create_annotation(
            self.alice,
            self.book,
            cfi="epubcfi(/6/4)",
            text="Passage",
            note="v1",
            client_id="cid-lww",
            client_ts="2026-04-01T10:05:00.000Z",
        )
        # Stale edit is ignored
        stale = notebook.update_annotation(
            self.alice,
            a["id"],
            note="stale-v0",
            client_ts="2026-04-01T10:04:00.000Z",
        )
        self.assertEqual(stale["note"], "v1")

        # Newer edit wins
        fresh = notebook.update_annotation(
            self.alice,
            a["id"],
            note="fresh-v2",
            client_ts="2026-04-01T10:06:00.000Z",
        )
        self.assertEqual(fresh["note"], "fresh-v2")

        # Stale delete does NOT remove newer annotation
        del_stale = notebook.delete_annotation(
            self.alice,
            a["id"],
            client_ts="2026-04-01T10:05:30.000Z",
        )
        self.assertTrue(del_stale.get("stale"))
        self.assertEqual(len(notebook.list_annotations(self.alice, self.book)), 1)

        # Newer delete removes annotation
        del_fresh = notebook.delete_annotation(
            self.alice,
            a["id"],
            client_ts="2026-04-01T10:07:00.000Z",
        )
        self.assertTrue(del_fresh["ok"])
        self.assertEqual(len(notebook.list_annotations(self.alice, self.book)), 0)

    def test_validation_bounds_enforced_before_db_access(self):
        from unittest.mock import patch

        with patch.object(db, "conn", side_effect=AssertionError("DB touched")):
            with self.assertRaises(errors.ValidationError):
                notebook.create_annotation(self.alice, self.book, cfi="c", client_id="")
            with self.assertRaises(errors.ValidationError):
                notebook.create_annotation(self.alice, self.book, cfi="c", client_id="x" * 129)
            with self.assertRaises(errors.ValidationError):
                notebook.create_annotation(self.alice, self.book, cfi="c", client_ts="not-a-date")
            with self.assertRaises(errors.ValidationError):
                notebook.update_annotation(self.alice, 1, note="ok", client_ts="x" * 65)
            with self.assertRaises(errors.ValidationError):
                notebook.delete_annotation(self.alice, 1, client_ts="bad-ts")

    def test_db_migration_adds_client_id_and_updated_at_idempotently(self):
        legacy_dir = tempfile.TemporaryDirectory(prefix="bookplate-nb-legacy-")
        try:
            lp = pathlib.Path(legacy_dir.name)
            orig_d, orig_p = db.DATA_DIR, db.DB_PATH
            db.DATA_DIR = lp
            db.DB_PATH = lp / "ebook.db"
            try:
                db.init()
                con = sqlite3.connect(str(db.DB_PATH))
                con.execute("PRAGMA foreign_keys=OFF")
                con.execute("DROP TRIGGER IF EXISTS annotations_fts_ai")
                con.execute("DROP TRIGGER IF EXISTS annotations_fts_ad")
                con.execute("DROP TRIGGER IF EXISTS annotations_fts_au")
                con.execute("DROP TABLE IF EXISTS annotations_fts")
                con.execute("DROP INDEX IF EXISTS idx_annotations_user_client_id")
                con.execute("DROP TABLE annotations")
                con.execute(
                    """CREATE TABLE annotations(
                        id INTEGER PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        book_id INTEGER REFERENCES books(id) ON DELETE SET NULL,
                        cfi TEXT NOT NULL,
                        text TEXT NOT NULL DEFAULT '',
                        note TEXT NOT NULL DEFAULT '',
                        color TEXT NOT NULL DEFAULT 'yellow',
                        kind TEXT NOT NULL DEFAULT 'highlight',
                        shared INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT DEFAULT (datetime('now'))
                    )"""
                )
                con.commit()
                con.close()
                db.init()
                db.init()  # idempotent second run
                with db.conn() as c:
                    cols = {r["name"] for r in c.execute("PRAGMA table_info(annotations)")}
                    self.assertIn("client_id", cols)
                    self.assertIn("updated_at", cols)
            finally:
                db.DATA_DIR, db.DB_PATH = orig_d, orig_p
        finally:
            legacy_dir.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
