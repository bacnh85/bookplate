#!/usr/bin/env python3
"""Offline tests for Feature 5 (Reader Power-Ups):
- POST /api/translate (unconfigured 400, stubbed OpenAI-compatible response, 422 on >3000 chars)
- GET /api/tts/config (never leaks key) & POST /api/tts (disabled 400, stubbed MP3 bytes, 422 on >2000 chars)
- Custom fonts CRUD: admin-only 403 for non-admin, valid .woff2/.ttf/.otf upload & serve with nosniff,
  bad magic-byte rejection (400), path traversal rejection (400/404), delete
- GET /api/annotations/export.md?format=obsidian (YAML frontmatter + callouts) + default unchanged
- GET /api/annotations/export.json (Readwise format + per-user visibility isolation)

Run: .venv/bin/python scripts/test_reader_tools.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-reader-tools-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, main, settings  # noqa: E402


class StubUpstream:
    """In-process MockTransport for OpenAI-compatible /chat/completions and /audio/speech."""

    def __init__(self):
        self.requests = []
        self.translation_reply = "Xin chào thế giới."
        self.mp3_bytes = b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x00fake-mp3"
        self.url = "http://stub-upstream.local/v1"
        self._orig_client = httpx.AsyncClient
        self._patcher = patch("app.routers.reader_tools.httpx.AsyncClient", side_effect=self._make_client)
        self._patcher.start()

    def _make_client(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(self._handle)
        return self._orig_client(*args, **kwargs)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        self.requests.append({
            "path": request.url.path,
            "auth": request.headers.get("authorization", ""),
            "body": body,
        })
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": self.translation_reply}}]},
            )
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(
                200,
                content=self.mp3_bytes,
                headers={"Content-Type": "audio/mpeg"},
            )
        return httpx.Response(404)

    def close(self):
        self._patcher.stop()


def _mk_user(username: str, role: str = "user") -> tuple[int, dict]:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,'active')",
            (username, auth.hash_password("secret6"), role),
        )
        uid = cur.lastrowid
    tok = auth.make_token(uid, 1)
    return uid, {"Cookie": f"session={tok}", "X-Requested-With": "fetch"}


def _mk_book(title: str, owner_id: int, sha: str, authors: str = "Author One") -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO books(sha256, ext, size, title, authors, isbn, series, series_index) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (sha, "epub", 1234, title, authors, "9780140449136", "Test Series", 2),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


class ReaderToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = StubUpstream()
        cls.client = TestClient(main.app)

    @classmethod
    def tearDownClass(cls):
        cls.stub.close()

    def setUp(self):
        with db.conn() as con:
            for t in ("annotations", "user_book_meta", "shares", "user_books", "books", "users", "settings"):
                con.execute(f"DELETE FROM {t}")
        self.stub.requests.clear()
        self.admin_id, self.admin_hdr = _mk_user("admin1", "admin")
        self.u1_id, self.u1_hdr = _mk_user("alice", "user")
        self.u2_id, self.u2_hdr = _mk_user("bob", "user")
        self.b1 = _mk_book("The Odyssey", self.u1_id, "sha-odyssey-1", "Homer")

    def test_translate_unconfigured_and_validation_and_success(self):
        # 400 when AI unconfigured
        r = self.client.post(
            "/api/translate",
            headers=self.u1_hdr,
            json={"text": "Hello world.", "target_lang": "Vietnamese"},
        )
        self.assertEqual(r.status_code, 400)

        # 422 when text > 3000 chars
        r_long = self.client.post(
            "/api/translate",
            headers=self.u1_hdr,
            json={"text": "a" * 3001, "target_lang": "Vietnamese"},
        )
        self.assertEqual(r_long.status_code, 422)

        # Configure AI against stub
        settings.set("ai.enabled", "1")
        settings.set("ai.api_key", "sk-test-ai-key")
        settings.set("ai.base_url", self.stub.url)
        settings.set("ai.model", "test-model")

        r_ok = self.client.post(
            "/api/translate",
            headers=self.u1_hdr,
            json={"text": "Hello world.", "target_lang": "Vietnamese", "context": "The Odyssey"},
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        data = r_ok.json()
        self.assertEqual(data["translation"], "Xin chào thế giới.")
        self.assertEqual(data["target_lang"], "Vietnamese")
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(self.stub.requests[0]["path"], "/v1/chat/completions")
        self.assertEqual(self.stub.requests[0]["auth"], "Bearer sk-test-ai-key")
        self.assertIn("Vietnamese", self.stub.requests[0]["body"]["messages"][0]["content"])

    def test_tts_config_and_synthesize(self):
        # Disabled by default
        cfg0 = self.client.get("/api/tts/config", headers=self.u1_hdr)
        self.assertEqual(cfg0.status_code, 200)
        self.assertFalse(cfg0.json()["enabled"])
        self.assertNotIn("api_key", json.dumps(cfg0.json()))

        # 400 when disabled
        r_off = self.client.post("/api/tts", headers=self.u1_hdr, json={"text": "Read this."})
        self.assertEqual(r_off.status_code, 400)

        # 422 when > 2000 chars
        r_long = self.client.post("/api/tts", headers=self.u1_hdr, json={"text": "x" * 2001})
        self.assertEqual(r_long.status_code, 422)

        # Enable via admin settings (also tests admin_put_settings validation)
        put_bad = self.client.put(
            "/api/admin/settings",
            headers=self.admin_hdr,
            json={"values": {"tts.enabled": "maybe"}},
        )
        self.assertEqual(put_bad.status_code, 400)

        put_ok = self.client.put(
            "/api/admin/settings",
            headers=self.admin_hdr,
            json={"values": {
                "tts.enabled": "1",
                "tts.base_url": self.stub.url,
                "tts.api_key": "sk-tts-secret-9999",
                "tts.model": "tts-1-hd",
                "tts.voice": "nova",
            }},
        )
        self.assertEqual(put_ok.status_code, 200)

        cfg = self.client.get("/api/tts/config", headers=self.u1_hdr)
        self.assertEqual(cfg.status_code, 200)
        cfg_json = cfg.json()
        self.assertTrue(cfg_json["enabled"])
        self.assertEqual(cfg_json["voice"], "nova")
        self.assertEqual(cfg_json["model"], "tts-1-hd")
        self.assertIn("alloy", cfg_json["voices"])
        self.assertNotIn("sk-tts-secret-9999", json.dumps(cfg_json))

        # Admin settings masks tts.api_key
        adm_s = self.client.get("/api/admin/settings", headers=self.admin_hdr).json()
        self.assertEqual(adm_s["tts.api_key"], {"set": True, "hint": "…9999"})

        r_tts = self.client.post(
            "/api/tts",
            headers=self.u1_hdr,
            json={"text": "Sing in me, Muse.", "voice": "coral", "speed": 1.25},
        )
        self.assertEqual(r_tts.status_code, 200)
        self.assertEqual(r_tts.headers["content-type"], "audio/mpeg")
        self.assertEqual(r_tts.content, self.stub.mp3_bytes)
        self.assertEqual(self.stub.requests[-1]["path"], "/v1/audio/speech")
        self.assertEqual(self.stub.requests[-1]["auth"], "Bearer sk-tts-secret-9999")
        self.assertEqual(self.stub.requests[-1]["body"]["voice"], "coral")
        self.assertEqual(self.stub.requests[-1]["body"]["speed"], 1.25)

        # Setting a custom tts.base_url without tts.api_key must NOT forward ai.api_key
        settings.set("ai.api_key", "sk-ai-secret-do-not-leak")
        settings.set("tts.api_key", "")
        settings.set("tts.base_url", self.stub.url)
        r_local = self.client.post(
            "/api/tts",
            headers=self.u1_hdr,
            json={"text": "Local Piper voice."},
        )
        self.assertEqual(r_local.status_code, 200)
        self.assertEqual(self.stub.requests[-1]["auth"], "")

    def test_custom_fonts_crud_and_security(self):
        # Non-admin cannot upload or delete
        r_user = self.client.post(
            "/api/admin/fonts",
            headers=self.u1_hdr,
            files={"file": ("Test-Font.woff2", b"wOF2\x00\x01\x00\x00dummy", "font/woff2")},
        )
        self.assertEqual(r_user.status_code, 403)

        # Bad magic bytes rejected
        r_bad = self.client.post(
            "/api/admin/fonts",
            headers=self.admin_hdr,
            files={"file": ("Fake.woff2", b"not-a-font", "font/woff2")},
        )
        self.assertEqual(r_bad.status_code, 400)

        # Path traversal filename rejected on upload & delete
        r_trav_up = self.client.post(
            "/api/admin/fonts",
            headers=self.admin_hdr,
            files={"file": ("../evil.woff2", b"wOF2dummy", "font/woff2")},
        )
        self.assertEqual(r_trav_up.status_code, 400)
        r_trav_del = self.client.delete("/api/admin/fonts/..%2Fevil.woff2", headers=self.admin_hdr)
        self.assertEqual(r_trav_del.status_code, 400)
        r_dotdot = self.client.get("/api/fonts/..%2Febook.db", headers=self.u1_hdr)
        self.assertEqual(r_dotdot.status_code, 400)

        # Valid uploads: woff2, ttf, otf
        samples = [
            ("EB-Garamond.woff2", b"wOF2\x00\x01\x00\x00woff2data", "font/woff2", "EB Garamond"),
            ("Charter_Regular.ttf", b"\x00\x01\x00\x00ttfdata", "font/ttf", "Charter Regular"),
            ("Palatino-Pro.otf", b"OTTOotfdata", "font/otf", "Palatino Pro"),
        ]
        for fname, content, expected_mime, expected_family in samples:
            up = self.client.post(
                "/api/admin/fonts",
                headers=self.admin_hdr,
                files={"file": (fname, content, expected_mime)},
            )
            self.assertEqual(up.status_code, 200, up.text)
            self.assertEqual(up.json()["family"], expected_family)

            got = self.client.get(f"/api/fonts/{fname}", headers=self.u1_hdr)
            self.assertEqual(got.status_code, 200)
            self.assertEqual(got.content, content)
            self.assertEqual(got.headers["x-content-type-options"], "nosniff")
            self.assertEqual(got.headers["cache-control"], "private, max-age=3600")
            self.assertIn(expected_mime, got.headers["content-type"])

        lst = self.client.get("/api/fonts", headers=self.u1_hdr)
        self.assertEqual(lst.status_code, 200)
        self.assertEqual(len(lst.json()), 3)

        # Non-admin cannot delete
        self.assertEqual(
            self.client.delete("/api/admin/fonts/EB-Garamond.woff2", headers=self.u1_hdr).status_code,
            403,
        )
        # Admin deletes
        self.assertEqual(
            self.client.delete("/api/admin/fonts/EB-Garamond.woff2", headers=self.admin_hdr).status_code,
            200,
        )
        self.assertEqual(
            self.client.get("/api/fonts/EB-Garamond.woff2", headers=self.u1_hdr).status_code,
            404,
        )

    def test_obsidian_and_readwise_exports_and_visibility(self):
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags, started_at, finished_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (self.u1_id, self.b1, "read", 4.5, "classics, epic", "2026-01-01", "2026-02-01"),
            )
            con.execute(
                "INSERT INTO annotations(user_id, book_id, cfi, text, note, color, kind) VALUES(?,?,?,?,?,?,?)",
                (self.u1_id, self.b1, "epubcfi(/6/2)", "Tell me, O Muse", "Opening invocation", "yellow", "highlight"),
            )
            con.execute(
                "INSERT INTO annotations(user_id, book_id, cfi, text, note, color, kind) VALUES(?,?,?,?,?,?,?)",
                (self.u1_id, self.b1, "epubcfi(/6/4)", "", "", "yellow", "bookmark"),
            )

        # Default export.md remains plain markdown
        r_plain = self.client.get(f"/api/annotations/export.md?book_id={self.b1}", headers=self.u1_hdr)
        self.assertEqual(r_plain.status_code, 200)
        self.assertIn("# My notes", r_plain.text)
        self.assertIn("## The Odyssey", r_plain.text)
        self.assertNotIn("[!quote]", r_plain.text)

        # Obsidian export.md has YAML frontmatter + callouts
        r_obs = self.client.get(f"/api/annotations/export.md?book_id={self.b1}&format=obsidian", headers=self.u1_hdr)
        self.assertEqual(r_obs.status_code, 200)
        obs = r_obs.text
        self.assertTrue(obs.startswith("---\n"))
        for key in ("title:", "authors:", "isbn:", "series:", "status:", "rating:", "tags:", "started_at:", "finished_at:"):
            self.assertIn(key, obs)
        self.assertIn('"The Odyssey"', obs)
        self.assertIn('"Homer"', obs)
        self.assertIn('"Test Series #2"', obs)
        self.assertIn("> [!quote]", obs)
        self.assertIn("> Tell me, O Muse", obs)
        self.assertIn("> **Note:** Opening invocation", obs)
        self.assertIn("> [!bookmark]", obs)
        self.assertIn("epubcfi(/6/4)", obs)

        # Readwise JSON export
        r_json = self.client.get(f"/api/annotations/export.json?book_id={self.b1}", headers=self.u1_hdr)
        self.assertEqual(r_json.status_code, 200)
        payload = r_json.json()
        self.assertIn("highlights", payload)
        items = payload["highlights"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["text"], "Tell me, O Muse")
        self.assertEqual(items[0]["title"], "The Odyssey")
        self.assertEqual(items[0]["author"], "Homer")
        self.assertEqual(items[0]["note"], "Opening invocation")
        self.assertEqual(items[0]["location"], "epubcfi(/6/2)")
        self.assertEqual(items[0]["color"], "yellow")
        self.assertEqual(items[0]["kind"], "highlight")
        self.assertIn("tags", items[0])
        self.assertIn("favorited", items[0])
        self.assertIn("highlighted_at", items[0])

        # Bob cannot see Alice's book annotations
        self.assertEqual(
            self.client.get(f"/api/annotations/export.json?book_id={self.b1}", headers=self.u2_hdr).status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/api/annotations/export.json", headers=self.u2_hdr).json(),
            {"highlights": []},
        )

    def test_define_word_non_ascii_and_validation(self):
        # Non-ASCII words (Vietnamese, accented European, CJK, Cyrillic) return 200 gracefully
        for raw_word, expected in [
            ("Việt", "việt"),
            ("«café»", "café"),
            ("日本語。", "日本語"),
            ("привет!", "привет"),
            ("naïve", "naïve"),
            ("từ", "từ"),
        ]:
            with patch.object(main, "fetch_bytes") as mock_fetch:
                r = self.client.get(f"/api/define?word={raw_word}", headers=self.u1_hdr)
                self.assertEqual(r.status_code, 200, f"failed for {raw_word!r}: {r.text}")
                self.assertEqual(r.json(), {"word": expected, "meanings": []})
                mock_fetch.assert_not_called()

        # Punctuation-only, empty, control chars, or >64 chars still return 400
        for bad in ("123!", "---", "   ", "abc\x00def", "a" * 65):
            r = self.client.get("/api/define", params={"word": bad}, headers=self.u1_hdr)
            self.assertEqual(r.status_code, 400, f"expected 400 for {bad!r}, got {r.status_code}")

        # ASCII English word still hits upstream dictionary proxy
        fake_dict = json.dumps([{"meanings": [{"partOfSpeech": "noun", "definitions": [{"definition": "A bound set of pages."}]}]}]).encode()
        with patch.object(main, "fetch_bytes", return_value=fake_dict) as mock_fetch:
            r = self.client.get("/api/define?word=%22Book,%22", headers=self.u1_hdr)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["word"], "book")
            self.assertEqual(r.json()["meanings"], [{"part": "noun", "definition": "A bound set of pages."}])
            mock_fetch.assert_called_once()

    def test_tts_rate_limit_allows_fast_playback_burst(self):
        settings.set("tts.enabled", "1")
        settings.set("tts.base_url", self.stub.url)
        settings.set("tts.api_key", "sk-tts-burst")
        # Clear any prior rate limit buckets for this user
        auth.reset_rate_limit("tts", str(self.u1_id)) if hasattr(auth, "reset_rate_limit") else None
        # 80 rapid requests (fast 2x playback + lookahead prefetch) must not trip HTTP 429
        for i in range(80):
            r = self.client.post(
                "/api/tts",
                headers=self.u1_hdr,
                json={"text": f"Sentence {i}.", "speed": 2.0},
            )
            self.assertEqual(r.status_code, 200, f"request {i} tripped {r.status_code}: {r.text}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
