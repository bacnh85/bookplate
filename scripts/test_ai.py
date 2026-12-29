#!/usr/bin/env python3
"""Offline tests for the AI assistant: actions parser, tool loop (against a stub
OpenAI-compatible endpoint), and the /api/ai/chat endpoint (auth-free route call
with fake user dicts — real auth is UserDep, exercised by the e2e suite).

Run: .venv/bin/python scripts/test_ai.py
"""
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import unittest

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

# isolate the DB before anything imports app.*
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-ai-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from app import ai, main, settings  # noqa: E402  (runs db.init on the temp dir)
from app.auth import hash_password  # noqa: E402


def mk_user(username):
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,'active')",
            (username, hash_password("secret6"), "user"))
        return cur.lastrowid


def mk_book(title, author=""):
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO books(sha256, ext, size, title, authors) VALUES(?,?,?,?,?)",
            (f"sha-{title}-{author}", "epub", 1000, title, author))
        return cur.lastrowid


def own_book(uid, bid):
    with db.conn() as con:
        con.execute("INSERT OR IGNORE INTO user_books(user_id, book_id) VALUES(?,?)", (uid, bid))


# ---------- stub OpenAI-compatible endpoint ----------

class StubAI:
    """Scripted /chat/completions via httpx.MockTransport: each call pops a step.
    Steps are dicts:
    {"tool": {...args...}}  → assistant message with a tool_call
    {"text": "..."}         → plain assistant message
    {"status": 400, "body": "..."} → error response
    Every request body is recorded in .requests."""

    def __init__(self):
        self.steps = []
        self.requests = []
        self._transport = httpx.MockTransport(self._handle)
        self._prev_transport = ai.set_http_transport(self._transport)

    @property
    def url(self):
        return "http://stub-ai.test/v1"

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        step = self.steps.pop(0) if self.steps else {"text": "stub default"}
        status = step.get("status", 200)
        if "status" in step:
            return httpx.Response(status, json={"error": step["body"]})
        if "tool" in step:
            msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": step.get("tool_name", "search_store"),
                             "arguments": json.dumps(step["tool"])}}]}
        else:
            msg = {"role": "assistant", "content": step["text"]}
        return httpx.Response(status, json={"choices": [{"message": msg}]})

    def stop(self):
        ai.set_http_transport(self._prev_transport)


class SplitActionsTests(unittest.TestCase):
    def test_no_block(self):
        self.assertEqual(ai.split_actions("Just prose."), ("Just prose.", []))

    def test_array_block(self):
        text = (
            'Look:\n```actions\n[{"type":"queue","source":"libgen","id":" md5 ",'
            '"extension":"EPUB","isbn":"9780441172719","year":"1965",'
            '"language":"English","publisher":"Ace","description":"Classic"}]\n```'
        )
        clean, acts = ai.split_actions(text)
        self.assertEqual(clean, "Look:")
        self.assertEqual(acts, [{"type": "queue", "source": "libgen", "id": "md5",
                                 "name": "", "authors": "", "cover": "",
                                 "extension": "epub", "size": "",
                                 "isbn": "9780441172719", "year": "1965",
                                 "language": "English", "publisher": "Ace",
                                 "description": "Classic"}])

    def test_object_block_and_last_wins(self):
        text = ('```actions\n[{"type":"queue","id":"a"}]\n```\n'
                '```actions\n{"actions":[{"type":"collection_create","name":" Sci-Fi ","book_ids":["1","x",2]}]}\n```')
        _, acts = ai.split_actions(text)
        self.assertEqual(acts, [{"type": "collection_create", "name": "Sci-Fi",
                                 "book_ids": [1, 2]}])

    def test_malformed_and_unknown_types_dropped(self):
        text = '```actions\nnot json\n```'
        self.assertEqual(ai.split_actions(text)[1], [])
        text = '```actions\n[{"type":"delete_everything"},{"type":"queue"},{"type":"collection_add","collection_id":"5","book_ids":[3]}]\n```'
        acts = ai.split_actions(text)[1]
        self.assertEqual([a["type"] for a in acts], ["collection_add"])
        self.assertEqual(acts[0]["collection_id"], 5)

    def test_queue_without_id_dropped(self):
        text = '```actions\n[{"type":"queue","source":"zlibrary"}]\n```'
        self.assertEqual(ai.split_actions(text)[1], [])

    def test_queue_without_source_dropped(self):
        # a source-less id must NOT default to a store — it would queue a doomed
        # job that burns a real download attempt
        text = '```actions\n[{"type":"queue","id":"md5hash"},{"type":"queue","id":"1","source":"goodreads"}]\n```'
        self.assertEqual(ai.split_actions(text)[1], [])

    def test_meta_action_parsing(self):
        text = ('```actions\n[{"type":"remetadata","book_id":"3","query":"A - T"},'
                '{"type":"refetch_cover","book_id":5},'
                '{"type":"update_meta","book_id":"7","fields":{"title":"New",'
                '"year":"2001","hack":"x","description":"  "}}]\n```')
        acts = ai.split_actions(text)[1]
        self.assertEqual([a["type"] for a in acts], ["remetadata", "refetch_cover", "update_meta"])
        self.assertEqual(acts[0], {"type": "remetadata", "book_id": 3, "query": "A - T"})
        self.assertEqual(acts[1], {"type": "refetch_cover", "book_id": 5})
        self.assertEqual(acts[2]["fields"], {"title": "New", "year": 2001})  # hack+blank dropped

    def test_meta_action_invalid_dropped(self):
        text = ('```actions\n[{"type":"remetadata"},{"type":"refetch_cover","book_id":"x"},'
                '{"type":"update_meta","book_id":1,"fields":{}},'
                '{"type":"update_meta","book_id":1,"fields":{"title":""}}]\n```')
        self.assertEqual(ai.split_actions(text)[1], [])

    def test_expanded_action_types_and_series_fields(self):
        text = (
            '```actions\n['
            '{"type":"update_meta","book_id":7,"fields":{"series":" Dune Saga ","series_index":"1.5"}},'
            '{"type":"journal_update","book_id":"7","status":"read","rating":4.5,"tags":"sci-fi, fav"},'
            '{"type":"journal_update","book_id":7,"status":"bogus","rating":7},'
            '{"type":"wishlist_add","title":" Dune Messiah ","authors":"Frank Herbert","series":"Dune Saga","series_index":2,"cover_url":"https://example.com/c.jpg","notes":"next"},'
            '{"type":"wishlist_add","title":"Bad Cover","cover_url":"javascript:alert(1)"},'
            '{"type":"wishlist_add","title":""},'
            '{"type":"collection_remove","collection_id":"3","book_ids":[1,"2","x"]},'
            '{"type":"collection_remove","collection_id":3,"book_ids":[]}'
            ']\n```'
        )
        acts = ai.split_actions(text)[1]
        self.assertEqual(
            [a["type"] for a in acts],
            ["update_meta", "journal_update", "wishlist_add", "wishlist_add", "collection_remove"],
        )
        self.assertEqual(acts[0]["fields"], {"series": "Dune Saga", "series_index": 1.5})
        self.assertEqual(
            acts[1],
            {"type": "journal_update", "book_id": 7, "status": "read", "rating": 4.5, "tags": "sci-fi, fav"},
        )
        self.assertEqual(
            acts[2],
            {
                "type": "wishlist_add",
                "title": "Dune Messiah",
                "authors": "Frank Herbert",
                "series": "Dune Saga",
                "series_index": 2,
                "cover_url": "https://example.com/c.jpg",
                "notes": "next",
            },
        )
        self.assertEqual(acts[3], {"type": "wishlist_add", "title": "Bad Cover"})
        self.assertEqual(acts[4], {"type": "collection_remove", "collection_id": 3, "book_ids": [1, 2]})


class AichatLoopTests(unittest.TestCase):
    def setUp(self):
        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "test-key")
        self.stub = StubAI()
        settings.set("ai.base_url", self.stub.url)

    def tearDown(self):
        self.stub.stop()
        with db.conn() as con:
            con.execute("DELETE FROM settings")

    async def _chat(self, system="s", msgs=None, search=None):
        async def _default(q, s):
            return [{"id": "99", "name": "Row"}]  # async, per the documented contract

        return await ai.ai_chat(system, msgs or [{"role": "user", "content": "hi"}],
                                search or _default)

    def test_tool_loop_then_actions(self):
        self.stub.steps = [
            {"tool": {"query": "le guin", "source": "zlibrary"}},
            {"text": "Found it.\n```actions\n[{\"type\":\"queue\",\"source\":\"zlibrary\","
                     "\"id\":\"99\",\"name\":\"The Dispossessed\"}]\n```"},
        ]
        seen = {}

        async def search(query, source):
            seen["args"] = (query, source)
            return [{"id": "99", "name": "The Dispossessed", "authors": "U. Le Guin"}]

        out = asyncio.run(self._chat(search=search))
        self.assertEqual(seen["args"], ("le guin", "zlibrary"))
        # second request carried the tool result
        second = self.stub.requests[1]["messages"]
        self.assertEqual([m["role"] for m in second][-1], "tool")
        self.assertIn("Dispossessed", second[-1]["content"])
        self.assertEqual(out["reply"], "Found it.")
        self.assertEqual(out["actions"][0]["id"], "99")
        # first request had the tool schema
        self.assertIn("tools", self.stub.requests[0])

    def test_unsupported_tools_falls_back(self):
        self.stub.steps = [
            {"status": 400, "body": "function calling is not supported"},  # no 'tool' substring
            {"text": "Plain answer."},
        ]
        out = asyncio.run(self._chat())
        self.assertEqual(out, {"reply": "Plain answer.", "actions": []})
        self.assertNotIn("tools", self.stub.requests[1])

    def test_http_error_maps_to_unavailable(self):
        self.stub.steps = [{"status": 401, "body": "bad key"}]
        with self.assertRaises(ai.AIUnavailable):
            asyncio.run(self._chat())

    def test_round_exhaustion_forces_plain_answer(self):
        self.stub.steps = [
            {"tool": {"query": "a"}}, {"tool": {"query": "b"}}, {"tool": {"query": "c"}},
            {"tool": {"query": "d"}},  # 4th tool_call — round budget exhausted
            {"text": "Final prose answer."},
        ]
        out = asyncio.run(self._chat())
        self.assertEqual(out["reply"], "Final prose answer.")
        self.assertEqual(out["actions"], [])
        self.assertNotIn("tools", self.stub.requests[-1])  # forced no-tools call
        # the async stub's real rows (not {"error":…}) must reach the relay
        self.assertIn('"Row"', self.stub.requests[1]["messages"][-1]["content"])

    def test_not_configured(self):
        settings.set("ai.api_key", "")
        with self.assertRaises(ai.AIUnavailable):
            asyncio.run(self._chat())

    def test_key_is_stripped(self):
        settings.set("ai.api_key", " k123.abc ")
        self.assertEqual(ai._cfg()[0], "k123.abc")

    def test_whitespace_key_counts_as_unconfigured(self):
        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "   ")
        self.assertFalse(ai.ai_enabled())


class EndpointTests(unittest.TestCase):
    def setUp(self):
        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "test-key")
        self.stub = StubAI()
        settings.set("ai.base_url", self.stub.url)
        self.uid = mk_user("alice")
        self.other = mk_user("bob")
        main._AI_RATE.pop(self.uid, None)
        main._AI_RATE.pop(self.other, None)

    def tearDown(self):
        self.stub.stop()
        with db.conn() as con:
            con.execute("DELETE FROM settings")
            con.execute("DELETE FROM user_book_meta")
            con.execute("DELETE FROM reading_progress")
            con.execute("DELETE FROM reading_goals")
            con.execute("DELETE FROM wishlist")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM shares")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users WHERE id>1")

    def _chat(self, text, user=None):
        req = main.ChatReq(messages=[{"role": "user", "content": text}])
        return asyncio.run(main.ai_chat_endpoint(req, user={"id": user or self.uid}))

    def test_requires_config(self):
        settings.set("ai.api_key", "")
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            self._chat("hi")
        self.assertEqual(cm.exception.status_code, 403)

    def test_last_message_must_be_user(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            req = main.ChatReq(messages=[{"role": "assistant", "content": "hi"}])
            asyncio.run(main.ai_chat_endpoint(req, user={"id": self.uid}))
        self.assertEqual(cm.exception.status_code, 400)

    def test_context_visible_books_only(self):
        b1 = mk_book("Own Book", "A. Author")
        b2 = mk_book("Foreign Book")
        own_book(self.uid, b1)
        own_book(self.other, b2)
        self.stub.steps = [{"text": "ok"}]
        out = self._chat("what do I have?")
        sys_prompt = self.stub.requests[0]["messages"][0]["content"]
        self.assertIn("Own Book", sys_prompt)
        self.assertNotIn("Foreign Book", sys_prompt)
        self.assertEqual(out["reply"], "ok")

    def test_shared_books_are_visible(self):
        b1 = mk_book("Shared With Me")
        own_book(self.other, b1)
        with db.conn() as con:
            con.execute("INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                        (b1, self.other, self.uid))
        self.stub.steps = [{"text": "ok"}]
        self._chat("hi")
        self.assertIn("Shared With Me", self.stub.requests[0]["messages"][0]["content"])

    def test_queue_action_end_to_end(self):
        import unittest.mock as mock
        b1 = mk_book("Own Book")
        own_book(self.uid, b1)
        self.stub.steps = [{"text": "On it.\n```actions\n["
                           "{\"type\":\"queue\",\"source\":\"zlibrary\",\"id\":\"42\","
                           "\"name\":\"Result\",\"authors\":\"R. Auth\",\"extension\":\"epub\"}]\n```"}]
        async def fake_zlib_search(q, count=20):
            return [{"id": "42", "name": "Result"}]
        with mock.patch.object(main.zlib_source, "search", fake_zlib_search):
            out = self._chat("find Result")
        self.assertEqual(out["actions"][0]["type"], "queue")
        with db.conn() as con:
            row = con.execute("SELECT * FROM download_jobs WHERE user_id=? AND zlib_id='42'",
                              (self.uid,)).fetchone()
        self.assertIsNone(row)  # endpoint NEVER applies actions itself

    def test_history_trimmed(self):
        self.stub.steps = [{"text": "ok"}]
        msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
                for i in range(31)]  # ends on a user turn
        req = main.ChatReq(messages=msgs)
        asyncio.run(main.ai_chat_endpoint(req, user={"id": self.uid}))
        sent = self.stub.requests[0]["messages"]
        self.assertEqual(len(sent), 17)  # system + last 16

    def test_message_too_long_rejected(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            main.ChatReq(messages=[{"role": "user", "content": "x" * 8001}])

    def test_throttle_10_per_minute(self):
        with db.conn() as con:
            con.execute("DELETE FROM settings")
        uid = 999
        self.assertTrue(all(main._ai_throttle(uid) for _ in range(10)))
        self.assertFalse(main._ai_throttle(uid))
        main._AI_RATE.pop(uid)

    def test_sourceless_search_prefers_configured_store(self):
        import unittest.mock as mock
        # zlib creds and pool accounts unset (even though the CLI binary exists on this machine)
        settings.set("zlib.email", "")
        with db.conn() as con:
            con.execute("DELETE FROM zlib_accounts")
        settings.set("libgen.enabled", "1")
        self.stub.steps = [{"tool": {"query": "anything"}}]  # model omits source
        calls = []

        async def fake_libgen_search(q, count=20, page=1, ext="", lang=""):
            calls.append(("libgen", q))
            return []

        async def fail_zlib_search(q, count=20, page=1, ext="", lang=""):
            calls.append(("zlib", q))
            return []

        with mock.patch.object(main.libgen_source, "search", fake_libgen_search), \
             mock.patch.object(main.zlib_source, "search", fail_zlib_search):
            self._chat("find anything")
        self.assertEqual(calls, [("libgen", "anything")])

    def test_search_library_finds_books_beyond_200_limit(self):
        oldest_id = mk_book("Forgotten Odyssey", "Homer Old")
        own_book(self.uid, oldest_id)
        with db.conn() as con:
            con.execute(
                "UPDATE books SET series='Epic Cycle', series_index=1, created_at='2020-01-01 00:00:00' WHERE id=?",
                (oldest_id,),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (self.uid, oldest_id, "read", 4.5, "mythology, classic"),
            )
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, pct) VALUES(?,?,?)",
                (self.uid, oldest_id, 100),
            )
            for i in range(205):
                cur = con.execute(
                    "INSERT INTO books(sha256, ext, size, title, authors, created_at) VALUES(?,?,?,?,?,?)",
                    (f"sha-bulk-{i}", "epub", 100, f"Filler Book {i}", "Anon", "2025-01-01 00:00:00"),
                )
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.uid, cur.lastrowid))
        other_bid = mk_book("Forgotten Odyssey Secret", "Other")
        own_book(self.other, other_bid)

        self.stub.steps = [
            {"tool_name": "search_library", "tool": {"query": "Forgotten Odyssey", "status": "read"}},
            {"text": "Yes, you have Forgotten Odyssey."},
        ]
        out = self._chat("Do I have Forgotten Odyssey?")
        self.assertEqual(out["reply"], "Yes, you have Forgotten Odyssey.")
        tool_names = [t["function"]["name"] for t in self.stub.requests[0]["tools"]]
        self.assertIn("search_library", tool_names)
        sys_prompt = self.stub.requests[0]["messages"][0]["content"]
        self.assertNotIn("Forgotten Odyssey", sys_prompt)
        self.assertIn("search_library", sys_prompt)
        tool_msg = json.loads(self.stub.requests[1]["messages"][-1]["content"])
        self.assertEqual(len(tool_msg), 1)
        self.assertEqual(tool_msg[0]["id"], oldest_id)
        self.assertEqual(tool_msg[0]["status"], "read")
        self.assertEqual(tool_msg[0]["rating"], 4.5)
        self.assertEqual(tool_msg[0]["progress_pct"], 100)
        self.assertEqual(tool_msg[0]["tags"], "mythology, classic")
        self.assertEqual(tool_msg[0]["series"], "Epic Cycle")
        self.assertEqual(tool_msg[0]["series_index"], 1)

    def test_context_includes_status_progress_rating_tags_series_wishlist_goals(self):
        b1 = mk_book("Dune", "Frank Herbert")
        own_book(self.uid, b1)
        with db.conn() as con:
            con.execute("UPDATE books SET series='Dune Saga', series_index=1, year=1965 WHERE id=?", (b1,))
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (self.uid, b1, "reading", 4.5, "sci-fi, desert"),
            )
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, pct) VALUES(?,?,?)",
                (self.uid, b1, 42),
            )
            con.execute(
                "INSERT INTO wishlist(user_id, title, authors, series, series_index, notes) VALUES(?,?,?,?,?,?)",
                (self.uid, "Dune Messiah", "Frank Herbert", "Dune Saga", 2, "next up"),
            )
            con.execute(
                "INSERT INTO reading_goals(user_id, yearly_books, daily_minutes) VALUES(?,?,?)",
                (self.uid, 12, 30),
            )
            con.execute(
                "INSERT INTO reading_goals(user_id, yearly_books, daily_minutes) VALUES(?,?,?)",
                (self.other, 99, 99),
            )
            con.execute(
                "INSERT INTO wishlist(user_id, title, authors) VALUES(?,?,?)",
                (self.other, "Other Wish", "Nobody"),
            )
        self.stub.steps = [{"text": "Read Dune Messiah next."}]
        self._chat("What should I read next?")
        sys_prompt = self.stub.requests[0]["messages"][0]["content"]
        self.assertIn("Dune Saga #1", sys_prompt)
        self.assertIn("status=reading", sys_prompt)
        self.assertIn("42%", sys_prompt)
        self.assertIn("4.5★", sys_prompt)
        self.assertIn("tags:sci-fi, desert", sys_prompt)
        self.assertIn("Dune Messiah", sys_prompt)
        self.assertIn("Dune Saga #2", sys_prompt)
        self.assertNotIn("Other Wish", sys_prompt)
        self.assertIn("Reading goals:", sys_prompt)
        self.assertIn("0/12", sys_prompt)
        self.assertIn("0/30", sys_prompt)

    def test_search_store_forwards_ext_lang_and_all_federated(self):
        import unittest.mock as mock
        b1 = mk_book("Matched Book", "Real Author")
        own_book(self.uid, b1)
        settings.set("libgen.enabled", "1")
        seen = {}

        async def fake_search_all(q, count=20, page=1, ext="", lang=""):
            seen["args"] = (q, count, page, ext, lang)
            return {
                "results": [{"id": "lg-1", "source": "libgen", "name": "Matched Book", "authors": "Real Author"}],
                "sources": ["libgen"],
                "errors": {},
            }

        self.stub.steps = [
            {"tool_name": "search_store", "tool": {"query": "matched", "source": "all", "ext": "epub", "lang": "vi"}},
            {"text": "Found it."},
        ]
        with mock.patch.object(main.registry, "search_all", fake_search_all):
            self._chat("find matched epub in Vietnamese")

        schema = [t["function"] for t in self.stub.requests[0]["tools"] if t["function"]["name"] == "search_store"][0]
        props = schema["parameters"]["properties"]
        self.assertIn("all", props["source"]["enum"])
        self.assertIn("ext", props)
        self.assertIn("lang", props)
        self.assertEqual(seen["args"], ("matched", 8, 1, "epub", "vi"))
        tool_out = json.loads(self.stub.requests[1]["messages"][-1]["content"])
        self.assertTrue(tool_out[0]["in_library"])
        self.assertEqual(tool_out[0]["book_id"], b1)

    def test_search_store_quota_zero_falls_back_to_libgen(self):
        import unittest.mock as mock
        settings.set("libgen.enabled", "1")
        with db.conn() as con:
            con.execute(
                "INSERT INTO zlib_accounts(label, email, password, domain, enabled) VALUES(?,?,?,?,1)",
                ("A", "a@example.com", "pw", "z-library.sk"),
            )
        calls = []

        def fake_quota():
            return {
                "total_remaining": 0,
                "total_allowed": 10,
                "accounts": [{"id": 1, "label": "A", "daily_remaining": 0, "daily_allowed": 10}],
            }

        async def fake_libgen_search(q, count=20, page=1, ext="", lang=""):
            calls.append(("libgen", q, ext, lang))
            return [{"id": "lg-9", "source": "libgen", "name": "Free Copy", "authors": "Auth"}]

        async def fail_zlib_search(q, count=20, page=1, ext="", lang=""):
            calls.append(("zlibrary", q, ext, lang))
            raise AssertionError("should not burn exhausted zlib quota")

        self.stub.steps = [
            {"tool_name": "search_store", "tool": {"query": "free copy", "source": "zlibrary", "ext": "pdf", "lang": "en"}},
            {"text": "LibGen has a no-quota copy."},
        ]
        try:
            with mock.patch.object(main.zlib_source, "quota_summary", fake_quota), \
                 mock.patch.object(main.libgen_source, "search", fake_libgen_search), \
                 mock.patch.object(main.zlib_source, "search", fail_zlib_search):
                self._chat("find free copy on zlib")
        finally:
            with db.conn() as con:
                con.execute("DELETE FROM zlib_accounts")

        self.assertEqual(calls, [("libgen", "free copy", "pdf", "en")])
        tool_out = json.loads(self.stub.requests[1]["messages"][-1]["content"])
        self.assertEqual(tool_out["fallback_from"], "zlibrary")
        self.assertEqual(tool_out["source"], "libgen")
        self.assertEqual(tool_out["results"][0]["id"], "lg-9")

    def test_queue_action_marked_on_shelf(self):
        b1 = mk_book("Existing Dune", "Frank Herbert")
        own_book(self.uid, b1)
        self.stub.steps = [
            {
                "text": 'Already on your shelf.\n```actions\n'
                        '[{"type":"queue","source":"libgen","id":"lg-42",'
                        '"name":"Existing Dune","authors":"Frank Herbert"}]\n```'
            }
        ]
        out = self._chat("find Existing Dune")
        self.assertTrue(out["actions"][0]["in_library"])
        self.assertEqual(out["actions"][0]["book_id"], b1)

    def test_stream_emits_tool_progress_events(self):
        self.stub.steps = [
            {"tool_name": "search_store", "tool": {"query": "hyperion", "source": "libgen"}},
            {"tool_name": "search_notebook", "tool": {"query": "shrike"}},
            {"tool_name": "search_library", "tool": {"query": "simmons"}},
            {"text": "All done."},
        ]

        async def collect():
            evs = []
            async def fake_store(q, s):
                return []
            async for ev in ai.ai_chat_stream(
                "sys",
                [{"role": "user", "content": "hi"}],
                fake_store,
                search_notebook=lambda q, kind="all": {"highlights": [], "vocab": []},
                search_library=lambda q, status=None, limit=10: [],
            ):
                evs.append(ev)
            return evs

        events = asyncio.run(collect())
        tool_events = [e for e in events if "tool" in e]
        self.assertEqual(
            [e["tool"] for e in tool_events],
            ["search_store", "search_notebook", "search_library"],
        )
        self.assertIn("LibGen", tool_events[0]["status"])
        self.assertIn("Notebook", tool_events[1]["status"])
        self.assertIn("Shelf", tool_events[2]["status"])
        self.assertEqual(events[-1]["done"], True)
        self.assertEqual(events[-1]["reply"], "All done.")

    def test_admin_ai_test_connection(self):
        from fastapi import HTTPException
        self.stub.steps = [{"text": "pong"}]
        out = asyncio.run(
            main.admin_ai_test(
                main.AiTestReq(base_url=self.stub.url, model="custom-model"),
                admin={"id": 1, "role": "admin"},
            )
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["model"], "custom-model")
        self.assertEqual(out["base_url"], self.stub.url)
        self.assertIsInstance(out["latency_ms"], int)
        self.assertEqual(self.stub.requests[0]["model"], "custom-model")

        # works even when ai.enabled == "0" so admin can test before enabling
        settings.set("ai.enabled", "0")
        self.stub.steps = [{"text": "pong"}]
        out2 = asyncio.run(main.admin_ai_test(None, admin={"id": 1, "role": "admin"}))
        self.assertTrue(out2["ok"])

        # error translates to HTTP 503
        self.stub.steps = [{"status": 401, "body": "invalid key"}]
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(main.admin_ai_test(None, admin={"id": 1, "role": "admin"}))
        self.assertEqual(cm.exception.status_code, 503)

        # missing key translates to HTTP 503
        settings.set("ai.api_key", "")
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(main.admin_ai_test(None, admin={"id": 1, "role": "admin"}))
        self.assertEqual(cm.exception.status_code, 503)


class MetadataEndpointTests(unittest.TestCase):
    """PATCH / remetadata / cover endpoints (offline, enrichment stubbed)."""

    def setUp(self):
        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "test-key")
        self.stub = StubAI()
        settings.set("ai.base_url", self.stub.url)
        self.uid = mk_user("carol")
        self.mate = mk_user("dave")
        self.bid = mk_book("Junk Title", "W. Writer")
        own_book(self.uid, self.bid)
        with db.conn() as con:
            con.execute("UPDATE books SET added_by=? WHERE id=?", (self.uid, self.bid))

    def tearDown(self):
        self.stub.stop()
        with db.conn() as con:
            con.execute("DELETE FROM settings")
            con.execute("DELETE FROM user_book_meta")
            con.execute("DELETE FROM reading_progress")
            con.execute("DELETE FROM reading_goals")
            con.execute("DELETE FROM wishlist")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM shares")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users WHERE id>1")

    def _patch(self, fields, user=None):
        return main.update_book(self.bid, main.BookPatch(**fields), user={"id": user or self.uid, "role": "user"})

    def test_patch_updates_and_fts(self):
        out = self._patch({"title": " Real New Name ", "year": 2011})
        self.assertEqual(out["title"], "Real New Name")
        self.assertEqual(out["year"], 2011)
        with db.conn() as con:
            hit = con.execute(
                "SELECT b.title FROM books_fts f JOIN books b ON b.id=f.rowid "
                "WHERE books_fts MATCH ?", ('"Real New"*',)).fetchall()
        self.assertEqual(len(hit), 1)

    def test_patch_empty_body_rejected(self):
        from app.errors import ValidationError
        with self.assertRaises(ValidationError):
            self._patch({})

    def test_shared_nonowner_gets_403(self):
        from app.errors import ForbiddenError
        # Direct-share recipient (NOT a Shelf Owner) still gets 403
        with db.conn() as con:
            con.execute("INSERT OR IGNORE INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                        (self.bid, self.uid, self.mate))
        with self.assertRaises(ForbiddenError):
            self._patch({"title": "X"}, user=self.mate)
        with self.assertRaises(ForbiddenError):
            asyncio.run(main.remetadata_book(
                self.bid, main.RemetaReq(query="Q"), user={"id": self.mate, "role": "user"}))
        # Once mate holds an active user_books row (Shelf Owner per ADR 0001), edits succeed
        own_book(self.mate, self.bid)
        self.assertEqual(self._patch({"title": "Co-owner Edit"}, user=self.mate)["title"], "Co-owner Edit")

    def test_invisible_book_404(self):
        from app.errors import NotFoundError
        with self.assertRaises(NotFoundError):
            self._patch({"title": "X"}, user=self.mate)  # dave can't see it at all

    def test_remetadata_enriches_and_keeps_blanks(self):
        import unittest.mock as mock
        import app.storage as storage
        sha = self._sha()
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        async def fake_build(path, orig):
            return {
                "title": "Real Book",
                "authors": "Kleppmann",
                "year": 1999,
                "cover": fake_png,
                "cover_ext": "png",
            }
        with mock.patch.object(main.metadata, "build_metadata", fake_build):
            out = asyncio.run(main.remetadata_book(
                self.bid, main.RemetaReq(query="Kleppmann - Real Book"), user={"id": self.uid, "role": "user"}))
        self.assertEqual(out["before"]["title"], "Junk Title")
        self.assertEqual(out["after"]["title"], "Real Book")  # from the query hint's parse
        self.assertEqual(out["after"]["year"], 1999)
        self.assertIn("title", out["changed"])
        self.assertEqual(out["after"]["authors"], "Kleppmann")  # non-blank hint wins
        self.assertTrue(storage.cover_path(sha, "png", mkdir=False).exists())

    def test_cover_helper_writes_and_swaps_ext(self):
        from app import ingestion
        import app.storage as storage
        sha = f"sha-{self.bid}"
        with db.conn() as con:
            con.execute("UPDATE books SET cover_ext='svg' WHERE id=?", (self.bid,))
        old = storage.cover_path(sha, "svg")
        old.write_bytes(b"old-svg")
        ext, _color, _mtime, _created, stale = ingestion.persist_cover_bytes(
            sha, b"png-bytes", "png", old_ext="svg"
        )
        self.assertEqual(ext, "png")
        self.assertEqual(storage.cover_path(sha, "png").read_bytes(), b"png-bytes")
        self.assertTrue(old.exists())  # old cover kept until caller's DB commit succeeds
        self.assertEqual(stale, old)

    def _sha(self):
        with db.conn() as con:
            return con.execute("SELECT sha256 FROM books WHERE id=?", (self.bid,)).fetchone()[0]

    def test_refetch_cover_nothing_found_leaves_existing(self):
        import unittest.mock as mock
        import app.storage as storage
        sha = self._sha()
        with db.conn() as con:
            con.execute("UPDATE books SET cover_ext='jpg' WHERE id=?", (self.bid,))
        storage.cover_path(sha, "jpg").write_bytes(b"existing-jpg")  # a real cover on disk
        async def fake_google(title, author):
            return {}  # no cover found anywhere
        with mock.patch.object(main.metadata, "_google", fake_google):
            out = asyncio.run(main.refetch_cover(self.bid, user={"id": self.uid, "role": "user"}))
        self.assertEqual(out, {"updated": False})  # real cover left alone

    def test_refetch_cover_generates_when_file_missing(self):
        import unittest.mock as mock
        import app.storage as storage
        sha = self._sha()
        async def fake_google(title, author):
            return {}
        with mock.patch.object(main.metadata, "_google", fake_google):
            out = asyncio.run(main.refetch_cover(self.bid, user={"id": self.uid, "role": "user"}))
        self.assertEqual(out["updated"], True)
        self.assertEqual(out["cover_ext"], "svg")  # app guarantee: every book has a cover
        import app.storage as storage
        self.assertTrue(storage.cover_path(sha, "svg").exists())

class RemetadataOffloadTests(unittest.TestCase):
    """The chain must run off the event loop: while a slow remetadata executes,
    the loop keeps serving. Regression for the sync-blocked-loop finding."""

    def setUp(self):
        self.uid = mk_user("hank")
        self.bid = mk_book("Loop Book", "L. Auth")
        own_book(self.uid, self.bid)
        with db.conn() as con:
            con.execute("UPDATE books SET added_by=? WHERE id=?", (self.uid, self.bid))

    def tearDown(self):
        with db.conn() as con:
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users WHERE id>1")

    def test_slow_chain_does_not_block_loop(self):
        import unittest.mock as mock
        import time
        async def slow_build(path, orig):
            await asyncio.sleep(0.8)  # simulate the slow chain
            return {}
        with mock.patch.object(main.metadata, "build_metadata", slow_build):
            async def go():
                task = asyncio.ensure_future(main.remetadata_book(
                    self.bid, main.RemetaReq(query="Q"),
                    user={"id": self.uid, "role": "user"}))
                await asyncio.sleep(0.1)   # loop must stay responsive meanwhile
                dt = time.monotonic()
                await asyncio.sleep(0)     # schedule: proves the loop is not blocked
                waited = time.monotonic() - dt
                done = task.done()
                await task
                return waited, done
            waited, done = asyncio.run(go())
            self.assertLess(waited, 0.5)   # 0.1s sleep fired promptly
            self.assertFalse(done)         # chain still running in its thread


class OwnershipBoundaryTests(unittest.TestCase):
    """_editable_book is the whole authz surface of the new mutation endpoints:
    share-recipient 403, invisible 404, owner 200, admin 200 — a regression that
    drops the added_by check must fail here."""

    def setUp(self):
        self.owner = mk_user("owner1")
        self.mate = mk_user("mate1")
        self.outsider = mk_user("out1")
        self.bid = mk_book("Shared Book", "S. Auth")
        own_book(self.owner, self.bid)
        with db.conn() as con:
            con.execute("UPDATE books SET added_by=? WHERE id=?", (self.owner, self.bid))
            con.execute("INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                        (self.bid, self.owner, self.mate))

    def tearDown(self):
        with db.conn() as con:
            con.execute("DELETE FROM shares")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users WHERE id>1")

    def _u(self, uid, role="user"):
        return {"id": uid, "role": role}

    def test_patch_boundary(self):
        from app.errors import ForbiddenError, NotFoundError
        for user, exc in ((self.mate, ForbiddenError), (self.outsider, NotFoundError), (self.owner, None)):
            if exc is None:
                out = main.update_book(self.bid, main.BookPatch(year=2020), user=self._u(user))
                self.assertEqual(out["year"], 2020)
            else:
                with self.assertRaises(exc):
                    main.update_book(self.bid, main.BookPatch(year=2020), user=self._u(user))

    def test_admin_bypasses_on_all_three(self):
        import unittest.mock as mock
        with db.conn() as con:
            admin_id = con.execute("SELECT id FROM users WHERE role='admin'").fetchone()[0]
            con.execute("INSERT OR IGNORE INTO user_books(user_id, book_id) VALUES(?,?)",
                        (admin_id, self.bid))  # admin must at least see the book
        admin = self._u(admin_id, role="admin")
        with mock.patch.object(main.metadata, "build_metadata",
                               mock.AsyncMock(return_value={})):
            out = main.update_book(self.bid, main.BookPatch(title="Admin Edit"), user=admin)
            self.assertEqual(out["title"], "Admin Edit")
            out = asyncio.run(main.remetadata_book(
                self.bid, main.RemetaReq(), user=admin))  # no raise, no real network
            self.assertIn("after", out)
            asyncio.run(main.refetch_cover(self.bid, user=admin))  # must not raise

    def test_remetadata_and_cover_boundary(self):
        import unittest.mock as mock
        from app.errors import ForbiddenError, NotFoundError
        with mock.patch.object(main.metadata, "build_metadata",
                               mock.AsyncMock(return_value={})):
            for user, exc in ((self.mate, ForbiddenError), (self.outsider, NotFoundError), (self.owner, None)):
                u = self._u(user)
                if exc is None:
                    out = asyncio.run(main.remetadata_book(
                        self.bid, main.RemetaReq(), user=u))
                    self.assertIn("after", out)
                    out = asyncio.run(main.refetch_cover(self.bid, user=u))
                    self.assertTrue(out["updated"])
                    continue
                for call in (("remetadata",
                              lambda: main.remetadata_book(
                                  self.bid, main.RemetaReq(), user=u)),
                             ("cover",
                              lambda: main.refetch_cover(self.bid, user=u))):
                    with self.assertRaises(exc, msg=f"{call[0]} {exc.__name__}"):
                        asyncio.run(call[1]())



if __name__ == "__main__":
    unittest.main()
