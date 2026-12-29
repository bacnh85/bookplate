#!/usr/bin/env python3
"""Offline tests for the Unified Notebook, Vocabulary & Daily Review Hub:
- Legacy DB migration (book_id NOT NULL -> nullable + new columns + FTS5 rebuild + idempotency)
- Cross-book Notebook FTS5 search, tag filter, Book Club shared tab, linking external highlights, exports
- Vocabulary CRUD, Define+Translate merge, FTS5 search, Anki .tsv & CSV export
- Hybrid Daily Review: daily caps, highlight keep/favorite/snooze/archive, vocab SM-2 scheduling, streaks
- Kindle My Clippings.txt & Kobo KoboReader.sqlite (incl. WordList) dry-run preview & idempotent import
- Ask AI search_notebook read-only tool loop
- MCP tool parity

Run: .venv/bin/python scripts/test_notebook.py
"""
import asyncio
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-notebook-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402

from app import ai, errors, ingestion, main, mcp_server, notebook as nb, services, settings  # noqa: E402
from app.auth import hash_password, make_token  # noqa: E402


def mk_user(username, role="user"):
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, hash_password("secret6"), role, "active"),
        )
        return cur.lastrowid


def mk_book(title, authors, owner_id, sha, isbn=""):
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO books(sha256, ext, size, title, norm_title, authors, isbn, added_by) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (sha, "epub", 1234, title, services.norm_title(title), authors, isbn, owner_id),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


def auth_headers(uid, username, role="user"):
    tok = make_token(uid, 1)
    return {"Cookie": f"session={tok}", "X-Requested-With": "fetch"}


class LegacyMigrationTests(unittest.TestCase):
    def test_legacy_annotations_migration_and_idempotency(self):
        legacy_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-legacy-"))
        legacy_db = legacy_dir / "ebook.db"
        con = sqlite3.connect(legacy_db)
        con.executescript("""
            CREATE TABLE users(
              id INTEGER PRIMARY KEY,
              username TEXT UNIQUE NOT NULL,
              password_hash TEXT NOT NULL,
              role TEXT DEFAULT 'admin',
              status TEXT DEFAULT 'active'
            );
            CREATE TABLE books(
              id INTEGER PRIMARY KEY,
              sha256 TEXT UNIQUE NOT NULL,
              ext TEXT NOT NULL,
              size INTEGER NOT NULL,
              title TEXT NOT NULL,
              norm_title TEXT NOT NULL DEFAULT '',
              authors TEXT NOT NULL DEFAULT '',
              isbn TEXT NOT NULL DEFAULT '',
              language TEXT NOT NULL DEFAULT '',
              categories TEXT NOT NULL DEFAULT '',
              description TEXT NOT NULL DEFAULT '',
              year INTEGER,
              source TEXT NOT NULL DEFAULT 'upload',
              added_by INTEGER,
              created_at TEXT DEFAULT (datetime('now'))
            );
            CREATE TABLE annotations(
              id INTEGER PRIMARY KEY,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
              cfi TEXT NOT NULL,
              text TEXT NOT NULL DEFAULT '',
              note TEXT NOT NULL DEFAULT '',
              color TEXT NOT NULL DEFAULT 'yellow',
              kind TEXT NOT NULL DEFAULT 'highlight',
              created_at TEXT DEFAULT (datetime('now'))
            );
            INSERT INTO users(id, username, password_hash) VALUES(1, 'alice', 'hash');
            INSERT INTO books(id, sha256, ext, size, title) VALUES(1, 'abc', 'epub', 100, 'Dune');
            INSERT INTO annotations(id, user_id, book_id, cfi, text, note)
              VALUES(7, 1, 1, 'epubcfi(/6/2)', 'Fear is the mind-killer.', 'classic quote');
        """)
        con.commit()
        con.close()

        orig_dir, orig_path = db.DATA_DIR, db.DB_PATH
        try:
            db.DATA_DIR = legacy_dir
            db.DB_PATH = legacy_db
            db.init()
            # Idempotent second call
            db.init()

            with db.conn() as c:
                info = {r["name"]: r for r in c.execute("PRAGMA table_info(annotations)")}
                self.assertEqual(info["book_id"]["notnull"], 0, "book_id must be nullable after migration")
                for col in ("tags", "source_title", "source_kind", "dedup_hash", "favorited", "review_state", "next_review_at"):
                    self.assertIn(col, info)
                row = c.execute("SELECT * FROM annotations WHERE id=7").fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["text"], "Fear is the mind-killer.")
                self.assertEqual(row["note"], "classic quote")
                fts_hit = c.execute(
                    "SELECT rowid FROM annotations_fts WHERE annotations_fts MATCH 'mind'"
                ).fetchall()
                self.assertEqual([r["rowid"] for r in fts_hit], [7])
                # Inserting NULL book_id must succeed
                c.execute(
                    "INSERT INTO annotations(user_id, book_id, cfi, text, source_title, source_kind) "
                    "VALUES(1, NULL, '', 'External quote', 'Meditations', 'kindle')"
                )
        finally:
            db.DATA_DIR, db.DB_PATH = orig_dir, orig_path


class NotebookFeatureTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.u1 = mk_user("alice")
        self.u2 = mk_user("bob")
        self.h1 = auth_headers(self.u1, "alice")
        self.h2 = auth_headers(self.u2, "bob")
        self.b1 = mk_book("Atomic Habits", "James Clear", self.u1, f"sha-{self.u1}-1", isbn="9780735211292")
        self.b2 = mk_book("Deep Work", "Cal Newport", self.u1, f"sha-{self.u1}-2")
        # Share b1 with bob
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (self.b1, self.u1, self.u2),
            )

    def tearDown(self):
        with db.conn() as con:
            for t in ("review_logs", "review_settings", "vocab_items", "annotations", "wishlist", "shares", "user_books", "books", "users"):
                con.execute(f"DELETE FROM {t}")

    def test_notebook_search_tags_bookclub_and_export(self):
        r1 = self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={
                "cfi": "epubcfi(/6/2)",
                "text": "Habits are the compound interest of self-improvement.",
                "note": "Key takeaway",
                "color": "yellow",
                "kind": "highlight",
                "shared": True,
                "tags": "Habits, compounding, habits",
            },
            headers=self.h1,
        )
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.json()["tags"], "Habits, compounding")

        r2 = self.client.post(
            f"/api/books/{self.b2}/annotations",
            json={
                "cfi": "epubcfi(/6/4)",
                "text": "Clarity about what matters provides clarity about what does not.",
                "color": "blue",
                "kind": "highlight",
                "shared": True,
                "tags": "focus",
            },
            headers=self.h1,
        )
        self.assertEqual(r2.status_code, 201)

        # FTS search
        s = self.client.get("/api/notebook/highlights?q=compound", headers=self.h1)
        self.assertEqual(s.status_code, 200)
        self.assertEqual(s.json()["total"], 1)
        self.assertEqual(s.json()["items"][0]["display_title"], "Atomic Habits")

        # Tag filter (case-insensitive)
        tf = self.client.get("/api/notebook/highlights?tag=COMPOUNDING", headers=self.h1)
        self.assertEqual(tf.json()["total"], 1)

        # Tag counts
        tags = self.client.get("/api/notebook/tags", headers=self.h1).json()
        self.assertEqual({t["tag"].lower() for t in tags}, {"habits", "compounding", "focus"})

        # Book Club: Bob sees Alice's shared highlight on b1 (shared with Bob), NOT b2
        club = self.client.get("/api/notebook/highlights?source=shared", headers=self.h2)
        self.assertEqual(club.status_code, 200)
        self.assertEqual(club.json()["total"], 1)
        self.assertEqual(club.json()["items"][0]["username"], "alice")
        self.assertFalse(club.json()["items"][0]["is_own"])

        # Exports
        md = self.client.get("/api/notebook/export?format=markdown&q=compound", headers=self.h1)
        self.assertEqual(md.status_code, 200)
        self.assertIn("compound interest", md.text)
        obs = self.client.get("/api/notebook/export?format=obsidian&q=compound", headers=self.h1)
        self.assertEqual(obs.status_code, 200)
        self.assertIn("> [!quote]", obs.text)
        js = self.client.get("/api/notebook/export?format=json&q=compound", headers=self.h1)
        self.assertEqual(len(js.json()["highlights"]), 1)

    def test_vocab_crud_merge_and_exports(self):
        # Save from Define
        r1 = self.client.post(
            "/api/vocab",
            json={
                "word": "Serendipity!",
                "definition": "The occurrence of events by chance in a happy way.",
                "context_sentence": "It was pure serendipity that we met.",
                "tags": "literary",
                "book_id": self.b1,
                "cfi": "epubcfi(/6/6)",
            },
            headers=self.h1,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertFalse(r1.json()["merged"])
        vid = r1.json()["item"]["id"]

        # Save same word from Translate -> merges cleanly!
        r2 = self.client.post(
            "/api/vocab",
            json={
                "word": "serendipity",
                "translation": "sự tình cờ may mắn",
                "target_lang": "Vietnamese",
                "tags": "bilingual, Literary",
            },
            headers=self.h1,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["merged"])
        merged = r2.json()["item"]
        self.assertEqual(merged["id"], vid)
        self.assertIn("by chance", merged["definition"])
        self.assertEqual(merged["translation"], "sự tình cờ may mắn")
        self.assertEqual(merged["target_lang"], "Vietnamese")
        self.assertEqual(merged["tags"], "literary, bilingual")

        # FTS5 search
        s = self.client.get("/api/vocab?q=chance", headers=self.h1)
        self.assertEqual(s.json()["total"], 1)

        # Anki TSV export
        anki = self.client.get("/api/vocab/export?format=anki", headers=self.h1)
        self.assertEqual(anki.status_code, 200)
        self.assertIn("#separator:tab", anki.text)
        self.assertIn("#columns:Front\tBack\tContext\tSource\tTags", anki.text)
        self.assertIn("Serendipity!", anki.text)
        self.assertIn("sự tình cờ may mắn", anki.text)

        # CSV export
        csv_r = self.client.get("/api/vocab/export?format=csv", headers=self.h1)
        self.assertEqual(csv_r.status_code, 200)
        self.assertIn("Word,Definition,Translation", csv_r.text.lstrip("\ufeff"))

        # Patch & Delete
        p = self.client.patch(f"/api/vocab/{vid}", json={"notes": "Favorite word"}, headers=self.h1)
        self.assertEqual(p.status_code, 200)
        self.assertEqual(p.json()["notes"], "Favorite word")
        d = self.client.delete(f"/api/vocab/{vid}", headers=self.h1)
        self.assertEqual(d.status_code, 200)
        self.assertEqual(self.client.get("/api/vocab", headers=self.h1).json()["total"], 0)

    def test_daily_review_caps_sm2_and_resurfacing(self):
        # Create 2 highlights made immediately due
        ids = []
        for idx, txt in enumerate(["First quote", "Second quote"]):
            r = self.client.post(
                f"/api/books/{self.b1}/annotations",
                json={"cfi": f"c{idx}", "text": txt, "kind": "highlight"},
                headers=self.h1,
            )
            ids.append(r.json()["id"])
        with db.conn() as con:
            con.execute("UPDATE annotations SET next_review_at=datetime('now', '-1 hour')")

        v1 = self.client.post("/api/vocab", json={"word": "ephemeral", "definition": "lasting short"}, headers=self.h1).json()["item"]["id"]
        v2 = self.client.post("/api/vocab", json={"word": "laconic", "definition": "using few words"}, headers=self.h1).json()["item"]["id"]

        # Set daily cap = 1 highlight, 2 vocab
        cfg = self.client.put("/api/review/settings", json={"daily_highlights": 1, "daily_vocab": 2, "include_external": True}, headers=self.h1)
        self.assertEqual(cfg.status_code, 200)

        today = self.client.get("/api/review/today", headers=self.h1).json()
        self.assertEqual(len(today["highlights"]), 1)
        self.assertEqual(len(today["vocab"]), 2)
        self.assertEqual(today["counts"]["due_highlights_total"], 2)

        # Favorite highlight -> cap hit for highlights today
        h_id = today["highlights"][0]["id"]
        sub_h = self.client.post("/api/review/submit", json={"item_type": "highlight", "item_id": h_id, "action": "favorite"}, headers=self.h1)
        self.assertEqual(sub_h.status_code, 200)
        self.assertTrue(sub_h.json()["item"]["favorited"])
        self.assertEqual(sub_h.json()["counts"]["due_highlights"], 0)
        self.assertEqual(sub_h.json()["counts"]["streak_days"], 1)

        # SM-2: 'easy' on v1 -> interval 4, ease 2.65
        sub_v1 = self.client.post("/api/review/submit", json={"item_type": "vocab", "item_id": v1, "action": "easy"}, headers=self.h1).json()
        self.assertEqual(sub_v1["item"]["interval_days"], 4.0)
        self.assertAlmostEqual(sub_v1["item"]["ease_factor"], 2.65)
        self.assertEqual(sub_v1["item"]["state"], "review")

        # SM-2: 'again' on v2 -> lapses=1, ease 2.3, state='learning'
        sub_v2 = self.client.post("/api/review/submit", json={"item_type": "vocab", "item_id": v2, "action": "again"}, headers=self.h1).json()
        self.assertEqual(sub_v2["item"]["lapses"], 1)
        self.assertAlmostEqual(sub_v2["item"]["ease_factor"], 2.3)
        self.assertEqual(sub_v2["item"]["state"], "learning")

        # Archive remaining highlight
        other_id = next(x for x in ids if x != h_id)
        arch = self.client.post("/api/review/submit", json={"item_type": "highlight", "item_id": other_id, "action": "archive"}, headers=self.h1).json()
        self.assertEqual(arch["item"]["review_state"], "archived")

    def test_kindle_clippings_import_preview_dedup_and_link(self):
        clippings = """\ufeffAtomic Habits (James Clear)
- Your Highlight on Location 100-105 | Added on Monday, January 1, 2024 10:00:00 AM

You do not rise to the level of your goals.
==========
Atomic Habits (James Clear)
- Your Note on Location 105 | Added on Monday, January 1, 2024 10:01:00 AM

Great reminder about systems!
==========
Meditations (Classic Edition) (Marcus Aurelius)
- Your Highlight on Location 42-48 | Added on Tuesday, January 2, 2024 8:00:00 AM

The impediment to action advances action.
==========
"""
        # 1. Dry-run preview
        r_dry = self.client.post(
            "/api/notebook/import/kindle",
            files={"file": ("My Clippings.txt", clippings.encode("utf-8"), "text/plain")},
            data={"dry_run": "true"},
            headers=self.h1,
        )
        self.assertEqual(r_dry.status_code, 200)
        d = r_dry.json()
        self.assertTrue(d["dry_run"])
        self.assertEqual(d["new_highlights"], 2)  # note merged into preceding highlight
        self.assertEqual(len(d["matched_books"]), 1)
        self.assertEqual(d["matched_books"][0]["book_id"], self.b1)
        self.assertEqual(len(d["unmatched_books"]), 1)
        self.assertEqual(d["unmatched_books"][0]["title"], "Meditations (Classic Edition)")
        # Nothing written yet
        self.assertEqual(self.client.get("/api/notebook/highlights", headers=self.h1).json()["total"], 0)

        # 2. Real import with wishlist
        r_imp = self.client.post(
            "/api/notebook/import/kindle",
            files={"file": ("My Clippings.txt", clippings.encode("utf-8"), "text/plain")},
            data={"dry_run": "false", "add_unmatched_to_wishlist": "true"},
            headers=self.h1,
        )
        self.assertEqual(r_imp.status_code, 200)
        self.assertEqual(r_imp.json()["new_highlights"], 2)
        self.assertEqual(r_imp.json()["wishlisted"], 1)

        # Note merged properly
        ah = self.client.get("/api/notebook/highlights?q=goals", headers=self.h1).json()["items"][0]
        self.assertEqual(ah["note"], "Great reminder about systems!")
        self.assertEqual(ah["book_id"], self.b1)

        # External highlight stored without fake book
        ext = self.client.get("/api/notebook/highlights?source=external", headers=self.h1).json()
        self.assertEqual(ext["total"], 1)
        self.assertTrue(ext["items"][0]["is_external"])

        # 3. Re-import is idempotent
        r_dup = self.client.post(
            "/api/notebook/import/kindle",
            files={"file": ("My Clippings.txt", clippings.encode("utf-8"), "text/plain")},
            data={"dry_run": "false"},
            headers=self.h1,
        )
        self.assertEqual(r_dup.json()["new_highlights"], 0)
        self.assertEqual(r_dup.json()["duplicate_highlights"], 2)

        # 4. Link external highlight to shelf book
        b3 = mk_book("Meditations", "Marcus Aurelius", self.u1, f"sha-{self.u1}-3")
        lnk = self.client.post(
            "/api/notebook/link",
            json={"source_title": "Meditations (Classic Edition)", "book_id": b3},
            headers=self.h1,
        )
        self.assertEqual(lnk.status_code, 200)
        self.assertEqual(lnk.json()["linked"], 1)
        self.assertEqual(self.client.get("/api/notebook/highlights?source=external", headers=self.h1).json()["total"], 0)

    def test_kobo_sqlite_import_highlights_and_wordlist(self):
        kobo_path = _TMP / "KoboReader.sqlite"
        con = sqlite3.connect(kobo_path)
        con.executescript("""
            CREATE TABLE content(ContentID TEXT, Title TEXT, Attribution TEXT, ISBN TEXT);
            CREATE TABLE Bookmark(VolumeID TEXT, Text TEXT, Annotation TEXT, StartContainerPath TEXT, Hidden TEXT);
            CREATE TABLE WordList(Text TEXT, VolumeId TEXT);
            INSERT INTO content VALUES('vol1', 'Atomic Habits', 'James Clear', '9780735211292');
            INSERT INTO content VALUES('vol2', 'Unknown Book', 'Some Author', '');
            INSERT INTO Bookmark VALUES('vol1', 'Small habits compound.', 'Nice', 'OEBPS/ch1.xhtml#p1', 'false');
            INSERT INTO Bookmark VALUES('vol1', 'Hidden quote', '', 'OEBPS/ch1.xhtml#p2', 'true');
            INSERT INTO Bookmark VALUES('vol2', 'External Kobo quote', '', 'OEBPS/ch2.xhtml#p1', 'false');
            INSERT INTO WordList VALUES('perspicacious', 'vol1');
            INSERT INTO WordList VALUES('ubiquitous', 'vol2');
        """)
        con.commit()
        con.close()
        raw = kobo_path.read_bytes()

        dry = self.client.post(
            "/api/notebook/import/kobo",
            files={"file": ("KoboReader.sqlite", raw, "application/x-sqlite3")},
            data={"dry_run": "true"},
            headers=self.h1,
        )
        self.assertEqual(dry.status_code, 200)
        self.assertEqual(dry.json()["new_highlights"], 2)  # hidden skipped
        self.assertEqual(dry.json()["new_vocab"], 2)

        imp = self.client.post(
            "/api/notebook/import/kobo",
            files={"file": ("KoboReader.sqlite", raw, "application/x-sqlite3")},
            data={"dry_run": "false"},
            headers=self.h1,
        )
        self.assertEqual(imp.status_code, 200)
        self.assertEqual(imp.json()["new_highlights"], 2)
        self.assertEqual(imp.json()["new_vocab"], 2)
        self.assertEqual(self.client.get("/api/vocab?q=perspicacious", headers=self.h1).json()["total"], 1)

        # Idempotent re-import
        imp2 = self.client.post(
            "/api/notebook/import/kobo",
            files={"file": ("KoboReader.sqlite", raw, "application/x-sqlite3")},
            data={"dry_run": "false"},
            headers=self.h1,
        )
        self.assertEqual(imp2.json()["new_highlights"], 0)
        self.assertEqual(imp2.json()["new_vocab"], 0)
        self.assertEqual(imp2.json()["duplicate_highlights"], 2)
        self.assertEqual(imp2.json()["duplicate_vocab"], 2)

    def test_ai_search_notebook_tool_loop(self):
        self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={"cfi": "c1", "text": "Tiny changes yield remarkable compounding results.", "tags": "habits"},
            headers=self.h1,
        )
        self.client.post("/api/vocab", json={"word": "compounding", "definition": "growing exponentially"}, headers=self.h1)

        # Mock two LLM responses: tool call -> final reply
        seen_tool_payload = {}

        class FakeResp:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        calls = {"n": 0}

        async def fake_post(self_cx, url, headers=None, json=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return FakeResp({
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "tc1",
                                "type": "function",
                                "function": {
                                    "name": "search_notebook",
                                    "arguments": '{"query": "compounding", "kind": "all"}',
                                },
                            }],
                        }
                    }]
                })
            # Inspect the tool message handed back to the model
            for m in json["messages"]:
                if m.get("role") == "tool":
                    seen_tool_payload.update(__import__("json").loads(m["content"]))
            return FakeResp({
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "You highlighted that tiny changes yield remarkable compounding results.",
                    }
                }]
            })

        async def fake_store(q, src=None):
            return []

        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "sk-test")
        try:
            with patch("httpx.AsyncClient.post", new=fake_post):
                out = asyncio.run(ai.ai_chat(
                    "system",
                    [{"role": "user", "content": "What did I highlight about compounding?"}],
                    fake_store,
                    search_notebook=lambda q, kind="all": nb.search_notebook_for_ai(self.u1, q, kind=kind),
                ))
        finally:
            settings.set("ai.enabled", "0")
            settings.set("ai.api_key", "")

        self.assertIn("compounding", out["reply"])
        self.assertEqual(len(seen_tool_payload["highlights"]), 1)
        self.assertEqual(len(seen_tool_payload["vocab"]), 1)

    def test_mcp_notebook_tools(self):
        with patch.object(mcp_server, "_tool_user", return_value={"id": self.u1, "username": "alice", "role": "user"}):
            saved = asyncio.run(mcp_server.save_vocab(word="heuristic", definition="practical shortcut", tags="thinking"))
            self.assertEqual(saved["item"]["word"], "heuristic")
            with self.assertRaises(errors.ValidationError):
                asyncio.run(mcp_server.save_vocab(word="x" * 201))
            with self.assertRaises(errors.ValidationError):
                asyncio.run(mcp_server.save_vocab(word="verbiage", tags="t" * 501))
            vlist = asyncio.run(mcp_server.list_vocab(query="heuristic"))
            self.assertEqual(vlist["total"], 1)
            tags = asyncio.run(mcp_server.list_notebook_tags())
            self.assertTrue(any(t["tag"] == "thinking" for t in tags))
            rev = asyncio.run(mcp_server.get_daily_review())
            self.assertEqual(rev["counts"]["due_vocab"], 1)
            sub = asyncio.run(mcp_server.submit_review(item_type="vocab", item_id=saved["item"]["id"], action="good"))
            self.assertEqual(sub["item"]["state"], "review")
            hl = asyncio.run(mcp_server.search_notebook(query=""))
            self.assertIn("items", hl)
            dl = asyncio.run(mcp_server.delete_vocab(vocab_id=saved["item"]["id"]))
            self.assertTrue(dl["ok"])

    def test_cross_user_idor_and_shared_privacy(self):
        # Alice creates a highlight on unshared b2 and a vocab card
        h_alice = self.client.post(
            f"/api/books/{self.b2}/annotations",
            json={"cfi": "c1", "text": "Secret note", "shared": True, "tags": "private"},
            headers=self.h1,
        ).json()["id"]
        h_shared = self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={"cfi": "c2", "text": "Shared quote", "shared": True},
            headers=self.h1,
        ).json()["id"]
        self.client.post("/api/review/submit", json={"item_type": "highlight", "item_id": h_shared, "action": "favorite"}, headers=self.h1)
        v_alice = self.client.post("/api/vocab", json={"word": "arcane", "definition": "understood by few"}, headers=self.h1).json()["item"]["id"]

        # Bob cannot patch/delete Alice's vocab or review Alice's items
        self.assertEqual(self.client.patch(f"/api/vocab/{v_alice}", json={"notes": "hack"}, headers=self.h2).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/vocab/{v_alice}", headers=self.h2).status_code, 404)
        self.assertEqual(self.client.post("/api/review/submit", json={"item_type": "vocab", "item_id": v_alice, "action": "good"}, headers=self.h2).status_code, 404)
        self.assertEqual(self.client.post("/api/review/submit", json={"item_type": "highlight", "item_id": h_alice, "action": "archive"}, headers=self.h2).status_code, 404)

        # Bob cannot link to unshared b2 or attach vocab to unshared b2
        self.assertEqual(self.client.post("/api/notebook/link", json={"book_id": self.b2, "source_title": "X"}, headers=self.h2).status_code, 404)
        self.assertEqual(self.client.post("/api/vocab", json={"word": "nope", "book_id": self.b2}, headers=self.h2).status_code, 404)

        # Bob cannot link Alice's external annotations
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO annotations(user_id, book_id, cfi, text, source_title, source_kind) VALUES(?, NULL, '', 'ext', 'ExtBook', 'kindle')",
                (self.u1,),
            )
            ext_id = cur.lastrowid
        lnk = self.client.post("/api/notebook/link", json={"book_id": self.b1, "annotation_ids": [ext_id]}, headers=self.h2)
        self.assertEqual(lnk.status_code, 200)
        self.assertEqual(lnk.json()["linked"], 0)

        # Shared highlight seen by Bob omits Alice's private favorited/review metadata
        club = self.client.get("/api/notebook/highlights?source=shared", headers=self.h2).json()["items"]
        self.assertEqual(len(club), 1)
        self.assertFalse(club[0]["favorited"])
        self.assertEqual(club[0]["review_count"], 0)
        self.assertIsNone(club[0]["next_review_at"])

        # Adding a non-favorited shared highlight: favorited=1 must NOT act as an oracle on source=shared
        self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={"cfi": "c3", "text": "Unfavorited shared quote", "shared": True},
            headers=self.h1,
        )
        club_fav = self.client.get("/api/notebook/highlights?source=shared&favorited=1", headers=self.h2).json()["items"]
        self.assertEqual(len(club_fav), 2, "favorited=1 must be ignored on source=shared to prevent leaking private favorites")

        # Shared export attributes non-own highlights properly
        md = self.client.get("/api/notebook/export?format=markdown&source=shared", headers=self.h2).text
        self.assertIn("shared by alice", md)
        js = self.client.get("/api/notebook/export?format=json&source=shared", headers=self.h2).json()["highlights"]
        self.assertEqual(js[0]["username"], "alice")
        self.assertIs(js[0]["favorited"], False)

    def test_book_replace_and_delete_preserve_highlights_and_vocab_attribution(self):
        self.client.post(
            f"/api/books/{self.b2}/annotations",
            json={"cfi": "c1", "text": "Keep me across replace", "tags": "important"},
            headers=self.h1,
        )
        vid = self.client.post(
            "/api/vocab",
            json={"word": "resilient", "definition": "able to recover", "book_id": self.b2},
            headers=self.h1,
        ).json()["item"]["id"]
        b_new = mk_book("Deep Work v2", "Cal Newport", self.u1, f"sha-{self.u1}-new")

        with db.conn() as con:
            ingestion.migrate_and_trash_replaced_book(con, self.u1, self.b2, b_new)
            con.execute("DELETE FROM user_books WHERE user_id=? AND book_id=?", (self.u1, self.b2))
            services.cleanup_unreferenced_books(con, [self.b2])

        hl = self.client.get("/api/notebook/highlights?q=Keep", headers=self.h1).json()["items"]
        self.assertEqual(len(hl), 1)
        self.assertEqual(hl[0]["book_id"], b_new)
        v = self.client.get("/api/vocab?q=resilient", headers=self.h1).json()["items"][0]
        self.assertEqual(v["id"], vid)
        self.assertEqual(v["book_id"], b_new)
        self.assertEqual(v["source_title"], "Deep Work")

    def test_fts_safety_and_unicode_normalization(self):
        self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={"cfi": "c1", "text": "Café culture and résumé writing."},
            headers=self.h1,
        )
        for bad_q in ("a\x00b", '"unterminated', "OR NOT NEAR", "***", "!!!"):
            r = self.client.get("/api/notebook/highlights", params={"q": bad_q}, headers=self.h1)
            self.assertEqual(r.status_code, 200, f"failed on query {bad_q!r}")
            rv = self.client.get("/api/vocab", params={"q": bad_q}, headers=self.h1)
            self.assertEqual(rv.status_code, 200, f"vocab failed on query {bad_q!r}")

        # NFD vs NFC normalization must preserve combining marks & merge properly
        r_nfd = self.client.post("/api/vocab", json={"word": "cafe\u0301", "definition": "coffee shop"}, headers=self.h1)
        r_nfc = self.client.post("/api/vocab", json={"word": "café", "translation": "quán cà phê"}, headers=self.h1)
        self.assertTrue(r_nfc.json()["merged"])
        self.assertEqual(r_nfd.json()["item"]["id"], r_nfc.json()["item"]["id"])
        # Plain "cafe" must NOT collide with "café"
        r_plain = self.client.post("/api/vocab", json={"word": "cafe", "definition": "ASCII"}, headers=self.h1)
        self.assertFalse(r_plain.json()["merged"])
        # Indic / Thai combining marks preserved
        self.assertTrue(nb.norm_word("नमस्ते").endswith("े"))
        self.assertTrue(nb.norm_word("สวัสดี").endswith("ี"))

    def test_export_safety_filters_and_over_500_items(self):
        # Formula injection in CSV + leading '#' in Anki TSV + state/favorited filtering
        self.client.post("/api/vocab", json={"word": "=CMD('calc')", "definition": "+1 danger", "notes": "@SUM(A1)"}, headers=self.h1)
        self.client.post("/api/vocab", json={"word": "#pragma", "definition": "compiler directive"}, headers=self.h1)
        csv_text = self.client.get("/api/vocab/export?format=csv", headers=self.h1).text.lstrip("\ufeff")
        self.assertIn("'=CMD('calc')", csv_text)
        self.assertIn("'+1 danger", csv_text)
        self.assertIn("'@SUM(A1)", csv_text)
        anki_text = self.client.get("/api/vocab/export?format=anki", headers=self.h1).text
        self.assertIn("\n&#35;pragma\t", anki_text)

        # Filtered export: favorited=1 & >500 items not truncated
        with db.conn() as con:
            con.executemany(
                "INSERT INTO annotations(user_id, book_id, cfi, text, favorited, kind) VALUES(?,?,?,?,?,?)",
                [(self.u1, self.b1, f"c{i}", f"Bulk quote {i}", 1 if i < 2 else 0, "highlight") for i in range(520)],
            )
        fav_only = self.client.get("/api/notebook/export?format=json&favorited=1", headers=self.h1).json()["highlights"]
        self.assertEqual(len(fav_only), 2)
        all_items = self.client.get("/api/notebook/export?format=json", headers=self.h1).json()["highlights"]
        self.assertEqual(len(all_items), 520)

    def test_sm2_overflow_cap_and_bookmark_reject(self):
        ef, interval, reps, lapses = 2.5, 1.0, 0, 0
        for _ in range(25):
            ef, interval, reps, lapses, state = nb.apply_sm2(ef, interval, reps, lapses, "easy")
            self.assertLessEqual(interval, 3650.0)
            self.assertEqual(state, "review")
        # hard / good / snooze / keep + bookmark reject
        vid = self.client.post("/api/vocab", json={"word": "tenacious", "definition": "persistent"}, headers=self.h1).json()["item"]["id"]
        g1 = self.client.post("/api/review/submit", json={"item_type": "vocab", "item_id": vid, "action": "good"}, headers=self.h1).json()["item"]
        self.assertEqual(g1["interval_days"], 1.0)
        g2 = self.client.post("/api/review/submit", json={"item_type": "vocab", "item_id": vid, "action": "good"}, headers=self.h1).json()["item"]
        self.assertEqual(g2["interval_days"], 6.0)
        bm = self.client.post(f"/api/books/{self.b1}/annotations", json={"cfi": "c9", "kind": "bookmark"}, headers=self.h1).json()["id"]
        self.assertEqual(self.client.post("/api/review/submit", json={"item_type": "highlight", "item_id": bm, "action": "keep"}, headers=self.h1).status_code, 400)

    def test_kindle_page_plus_location_multilingual_and_kobo_wal_edge_cases(self):
        # Page + Location precedence & Spanish/Japanese + clipping limit skip
        clippings = """Atomic Habits (James Clear)
- Your Highlight on page 12 | Location 180-185 | Added on Monday

Systems beat goals.
==========
Atomic Habits (James Clear)
- Your Note on Location 185 | Added on Monday

Remember this!
==========
Atomic Habits (James Clear)
- Your Highlight on page 13 | Location 200-210 | Added on Monday

<You have reached the clipping limit for this item>
==========
El Quijote (Cervantes)
- Tu marcador en la página 5 | Añadido el lunes
==========
"""
        parsed = nb.parse_kindle_clippings(clippings)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["note"], "Remember this!")
        self.assertEqual(parsed[1]["kind"], "bookmark")

        # Kobo WAL-mode SQLite with integer Hidden=1, ContentType=6, mixed column casing
        wal_path = _TMP / "KoboWal.sqlite"
        con = sqlite3.connect(wal_path)
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
            CREATE TABLE content(ContentID TEXT, ContentType INTEGER, Title TEXT, Attribution TEXT, ISBN TEXT);
            CREATE TABLE Bookmark(volumeid TEXT, text TEXT, annotation TEXT, startcontainerpath TEXT, hidden INTEGER);
            CREATE TABLE WordList(text TEXT, volumeid TEXT);
            INSERT INTO content VALUES('v1', 6, 'Atomic Habits', 'James Clear', '9780735211292');
            INSERT INTO content VALUES('v1-ch1', 9, 'Chapter 1', '', '');
            INSERT INTO Bookmark VALUES('v1', 'Visible WAL quote', 'note', 'ch1#1', 0);
            INSERT INTO Bookmark VALUES('v1', 'Hidden int quote', '', 'ch1#2', 1);
            INSERT INTO WordList VALUES('salient', 'v1');
        """)
        con.commit()
        con.close()
        wal_bytes = wal_path.read_bytes()
        r = self.client.post(
            "/api/notebook/import/kobo",
            files={"file": ("KoboReader.sqlite", wal_bytes, "application/x-sqlite3")},
            data={"dry_run": "true"},
            headers=self.h1,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["new_highlights"], 1)
        self.assertEqual(r.json()["new_vocab"], 1)

    def test_ai_unknown_tool_and_stream_search_notebook(self):
        called_store = []

        async def fake_store(q, src=None):
            called_store.append(q)
            return []

        res = asyncio.run(ai._run_tool(fake_store, {"query": "x"}, name="bogus_tool"))
        self.assertIn("unknown tool", res)
        self.assertEqual(called_store, [])

        self.client.post(f"/api/books/{self.b1}/annotations", json={"cfi": "c1", "text": "Streamed compounding insight"}, headers=self.h1)

        class FakeStreamResp:
            status_code = 200
            headers = {"content-type": "application/json"}

            def __init__(self, payload):
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aread(self):
                return json.dumps(self._payload).encode()

        step = {"n": 0}

        def fake_stream(self_cx, method, url, headers=None, json=None):
            step["n"] += 1
            if step["n"] == 1:
                return FakeStreamResp({
                    "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "s1", "type": "function",
                        "function": {"name": "search_notebook", "arguments": '{"query": "Streamed"}'},
                    }]}}]
                })
            return FakeStreamResp({
                "choices": [{"message": {"role": "assistant", "content": "Found your streamed insight!"}}]
            })

        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "sk-test")
        try:
            async def _collect():
                evs = []
                with patch("httpx.AsyncClient.stream", new=fake_stream):
                    async for ev in ai.ai_chat_stream(
                        "sys", [{"role": "user", "content": "find streamed"}], fake_store,
                        search_notebook=lambda q, kind="all": nb.search_notebook_for_ai(self.u1, q, kind=kind),
                    ):
                        evs.append(ev)
                return evs

            events = asyncio.run(_collect())
        finally:
            settings.set("ai.enabled", "0")
            settings.set("ai.api_key", "")
        self.assertTrue(any(ev.get("done") and "streamed insight" in ev.get("reply", "") for ev in events))

    def test_imports_use_shared_shelf_matcher_isbn10_and_inverted_author(self):
        # Shelf has ISBN-13 for Atomic Habits (self.b1: 9780735211292) and "Frank Herbert" for Dune
        b_dune = mk_book("Dune", "Frank Herbert", self.u1, f"sha-{self.u1}-dune-inv")
        b_amb1 = mk_book("The Awakening", "Kate Chopin", self.u1, f"sha-{self.u1}-amb1")
        mk_book("The Awakening", "Nora Roberts", self.u1, f"sha-{self.u1}-amb2")

        # Kobo import carries ISBN-10 (0735211299) with a different edition title -> matches self.b1 via ISBN-13/10
        kobo_path = _TMP / "KoboIsbn10.sqlite"
        con = sqlite3.connect(kobo_path)
        con.executescript("""
            CREATE TABLE content(ContentID TEXT, Title TEXT, Attribution TEXT, ISBN TEXT);
            CREATE TABLE Bookmark(VolumeID TEXT, Text TEXT, Annotation TEXT, StartContainerPath TEXT, Hidden TEXT);
            INSERT INTO content VALUES('v-isbn10', 'Atomic Habits: Tiny Changes', 'James Clear', '0735211299');
            INSERT INTO Bookmark VALUES('v-isbn10', 'ISBN-10 matched highlight', '', 'ch1#1', 'false');
        """)
        con.commit()
        con.close()
        r_kobo = self.client.post(
            "/api/notebook/import/kobo",
            files={"file": ("KoboReader.sqlite", kobo_path.read_bytes(), "application/x-sqlite3")},
            data={"dry_run": "true"},
            headers=self.h1,
        )
        self.assertEqual(r_kobo.status_code, 200)
        self.assertEqual([m["book_id"] for m in r_kobo.json()["matched_books"]], [self.b1])

        # Kindle import: inverted author links to Dune; ambiguous title w/o author stays unmatched;
        # matching author resolves ambiguity; mismatched author on unique title stays unmatched
        clippings = """Dune (Herbert, Frank)
- Your Highlight on Location 10-12 | Added on Monday, January 1, 2024 10:00:00 AM

Fear is the mind-killer.
==========
The Awakening ()
- Your Highlight on Location 20-22 | Added on Monday, January 1, 2024 10:05:00 AM

Ambiguous without author.
==========
The Awakening (Chopin, Kate)
- Your Highlight on Location 30-32 | Added on Monday, January 1, 2024 10:06:00 AM

Resolved by inverted author.
==========
Dune (Someone Else)
- Your Highlight on Location 40-42 | Added on Monday, January 1, 2024 10:07:00 AM

Wrong author should not link.
==========
"""
        r_kindle = self.client.post(
            "/api/notebook/import/kindle",
            files={"file": ("My Clippings.txt", clippings.encode("utf-8"), "text/plain")},
            data={"dry_run": "true"},
            headers=self.h1,
        )
        self.assertEqual(r_kindle.status_code, 200)
        dj = r_kindle.json()
        matched_ids = {m["book_id"]: m["count"] for m in dj["matched_books"]}
        self.assertEqual(matched_ids, {b_dune: 1, b_amb1: 1})
        self.assertEqual(len(dj["unmatched_books"]), 2)

    def test_db_init_rebuilds_missing_fts_table(self):
        with db.conn() as con:
            con.execute("INSERT INTO annotations(user_id, book_id, cfi, text) VALUES(?,?,?,?)", (self.u1, self.b1, "c1", "Self-healing FTS phrase"))
            con.execute("DROP TABLE annotations_fts")
        db.init()
        with db.conn() as con:
            hits = con.execute("SELECT rowid FROM annotations_fts WHERE annotations_fts MATCH 'healing'").fetchall()
            self.assertEqual(len(hits), 1)

    def test_book_club_filters_and_tags(self):
        # Share b1 (alice owns) with bob, and b2 (alice owns) with bob
        self.client.post(f"/api/books/{self.b1}/share", json={"username": "bob"}, headers=self.h1)
        self.client.post(f"/api/books/{self.b2}/share", json={"username": "bob"}, headers=self.h1)

        self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={"cfi": "c1", "text": "Alice yellow club", "color": "yellow", "kind": "highlight", "tags": "theme", "shared": True},
            headers=self.h1,
        )
        self.client.post(
            f"/api/books/{self.b2}/annotations",
            json={"cfi": "c2", "text": "Bob green underline", "color": "green", "kind": "underline", "tags": "craft", "shared": True},
            headers=self.h2,
        )
        self.client.post(
            f"/api/books/{self.b1}/annotations",
            json={"cfi": "c3", "text": "Alice private secret", "color": "red", "kind": "highlight", "tags": "secret", "shared": False},
            headers=self.h1,
        )

        # Unfiltered Book Club returns both shared items + books + members
        all_club = self.client.get("/api/notebook/highlights?source=shared", headers=self.h2).json()
        self.assertEqual(all_club["total"], 2)
        self.assertEqual({b["id"] for b in all_club["books"]}, {self.b1, self.b2})
        self.assertEqual({m["username"] for m in all_club["members"]}, {"alice", "bob"})

        # Filter by member
        by_alice = self.client.get("/api/notebook/highlights?source=shared&member=alice", headers=self.h2).json()
        self.assertEqual([x["text"] for x in by_alice["items"]], ["Alice yellow club"])

        # Filter by book_id
        by_b2 = self.client.get(f"/api/notebook/highlights?source=shared&book_id={self.b2}", headers=self.h2).json()
        self.assertEqual([x["text"] for x in by_b2["items"]], ["Bob green underline"])

        # Filter by tag, color, kind
        by_tag = self.client.get("/api/notebook/highlights?source=shared&tag=CRAFT", headers=self.h2).json()
        self.assertEqual([x["text"] for x in by_tag["items"]], ["Bob green underline"])
        by_color = self.client.get("/api/notebook/highlights?source=shared&color=yellow", headers=self.h2).json()
        self.assertEqual([x["text"] for x in by_color["items"]], ["Alice yellow club"])
        by_kind = self.client.get("/api/notebook/highlights?source=shared&kind=underline", headers=self.h2).json()
        self.assertEqual([x["text"] for x in by_kind["items"]], ["Bob green underline"])

        # Shared tags endpoint excludes private tags
        shared_tags = self.client.get("/api/notebook/tags?source=shared", headers=self.h2).json()
        self.assertEqual({t["tag"] for t in shared_tags}, {"theme", "craft"})

        # Export respects member and tag on source=shared
        exp = self.client.get("/api/notebook/export?format=json&source=shared&member=alice&tag=theme", headers=self.h2).json()["highlights"]
        self.assertEqual([x["text"] for x in exp], ["Alice yellow club"])


if __name__ == "__main__":
    unittest.main()
