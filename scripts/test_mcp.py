#!/usr/bin/env python3
"""MCP server tests:
- In-process behavioral tests against isolated temp SQLite + temp storage +
  injected Kindle sender stub (zero uvicorn / TCP server).
- Concise ASGI/HTTP smoke test verifying bearer token auth (401 on missing,
  invalid/revoked, and inactive-user tokens) and a streamable-HTTP
  initialize -> list_tools -> call_tool round-trip over httpx.ASGITransport.

Run: .venv/bin/python scripts/test_mcp.py
"""
import asyncio
import base64
import inspect
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-mcp-test-"))
os.environ["BOOKPLATE_DATA_DIR"] = str(_TMP)
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_DATA_DIR"] = str(_TMP)  # storage dirs follow the DB

from app import auth, main, mcp_server  # noqa: E402  (runs db.init)
from app.auth import hash_password  # noqa: E402

# seed: a user with a book and a token
with db.conn() as con:
    cur = con.execute(
        "INSERT INTO users(username, password_hash, role, status) VALUES('mcpuser', ?, 'user', 'active')",
        (hash_password("secret6"),))
    uid = cur.lastrowid
    cur = con.execute(
        "INSERT INTO books(sha256, ext, size, title, authors, added_by) "
        "VALUES('mcpsHA1', 'epub', 10, 'MCP Test Book', 'A. Author', ?)", (uid,))
    bid = cur.lastrowid
    con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (uid, bid))
def _mk_token(user_id: int, label: str = "") -> tuple[int, str]:
    raw, h = auth.make_api_token()
    with db.conn() as con:
        tid = con.execute(
            "INSERT INTO api_tokens(user_id, token_hash, label) VALUES(?,?,?)",
            (user_id, h, label),
        ).lastrowid
    return tid, raw


UID = uid  # module-level for tests
_, TOKEN = _mk_token(uid, "smoke")


def make_minimal_epub(title: str = "Sample EPUB", author: str = "Jane Doe") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        z.writestr(
            "OEBPS/content.opf",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator>'
            f'<dc:language>en</dc:language><dc:identifier id="uid">urn:uuid:12345</dc:identifier>'
            f'</metadata>'
            f'<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            f'<spine><itemref idref="c1"/></spine></package>',
        )
        z.writestr(
            "OEBPS/ch1.xhtml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Hello bookplate.</p></body></html>',
        )
    return buf.getvalue()


_MINIMAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _fake_ctx(token: str):
    """Lightweight Context double carrying an Authorization: Bearer header."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = types.SimpleNamespace(headers=headers)
    req_ctx = types.SimpleNamespace(request=req)
    return types.SimpleNamespace(request_context=req_ctx)


class _ToolResult:
    def __init__(self, payload=None, *, is_error: bool = False, error: Exception | None = None):
        self.payload = payload
        self.isError = is_error
        self.error = error
        self.content = str(error) if is_error else payload


def _tool_payload(res):
    if isinstance(res, _ToolResult):
        return res.payload
    if res.structuredContent and "result" in res.structuredContent:
        return res.structuredContent["result"]
    if res.content and hasattr(res.content[0], "text"):
        txt = res.content[0].text
        try:
            return json.loads(txt)
        except Exception:
            return txt
    return None


class _InProcessSession:
    """In-process MCP tool caller mirroring ClientSession.call_tool / list_tools."""

    def __init__(self, token: str):
        self._ctx = _fake_ctx(token)

    async def list_tools(self):
        return types.SimpleNamespace(tools=await mcp_server.mcp.list_tools())

    async def call_tool(self, name: str, arguments: dict | None = None) -> _ToolResult:
        fn = getattr(mcp_server, name)
        kwargs = dict(arguments or {})
        if "ctx" in inspect.signature(fn).parameters:
            kwargs["ctx"] = self._ctx
        try:
            out = await fn(**kwargs)
            return _ToolResult(out, is_error=False)
        except Exception as exc:  # noqa: BLE001 — mirrors FastMCP wrapping tool exceptions as isError
            return _ToolResult(None, is_error=True, error=exc)


class McpTests(unittest.TestCase):
    def test_search_library_capped_at_200(self):
        with db.conn() as con:
            for i in range(210):
                cur = con.execute(
                    "INSERT INTO books(sha256, ext, size, title, added_by, created_at) "
                    "VALUES(?, 'epub', 1, ?, ?, datetime('now', ?))",
                    (f"cap{i:04d}", f"Cap Filler {i}", UID,
                     f"-{i} minutes"))
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)",
                            (uid, cur.lastrowid))

        async def run():
            s = _InProcessSession(TOKEN)
            res = await s.call_tool("search_library", {"query": ""})
            self.assertFalse(res.isError, msg=res.content)
            rows = _tool_payload(res)
            self.assertEqual(len(rows), 200)  # bounded, not the whole shelf
            self.assertEqual(rows[0]["title"], "Cap Filler 0")  # newest first
        asyncio.run(run())

    def test_full_round_trip(self):
        async def run():
            s = _InProcessSession(TOKEN)
            tools = await s.list_tools()
            names = {t.name for t in tools.tools}
            self.assertTrue({"search_library", "get_book", "create_collection",
                             "queue_book", "remetadata", "update_book",
                             "upload_book", "upload_cover", "delete_book",
                             "list_trash", "restore_book"} <= names)
            # search finds the seeded book
            res = await s.call_tool("search_library", {"query": "MCP Test"})
            self.assertFalse(res.isError, msg=res.content)
            self.assertIn("MCP Test Book", json.dumps(_tool_payload(res)))
            # collection round-trip
            res = await s.call_tool("create_collection",
                                    {"name": "From MCP", "book_ids": [bid]})
            self.assertFalse(res.isError, msg=res.content)
            self.assertIn("From MCP", json.dumps(_tool_payload(res)))
            cols = await s.call_tool("list_collections", {})
            self.assertIn("From MCP", json.dumps(_tool_payload(cols)))
            # metadata PATCH round-trip
            res = await s.call_tool("update_book",
                                    {"book_id": bid, "title": "Renamed via MCP"})
            self.assertFalse(res.isError, msg=res.content)
            self.assertIn("Renamed via MCP", json.dumps(_tool_payload(res)))
            return True
        self.assertTrue(asyncio.run(run()))

    def test_update_book_partial_preserves_fields(self):
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, categories, year, "
                "description, language, isbn, added_by) "
                "VALUES('partialsha1', 'epub', 100, 'Orig Title', 'Orig Author', 'Fiction', "
                "2021, 'Orig Desc', 'vi', '9781234567890', ?)",
                (UID,),
            )
            pbid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (UID, pbid))

        async def run():
            s = _InProcessSession(TOKEN)
            res = await s.call_tool(
                "update_book",
                {"book_id": pbid, "title": "Updated Only Title",
                 "series": "Saga", "series_index": 2.0},
            )
            self.assertFalse(res.isError, msg=res.content)
            b = _tool_payload(res)
            self.assertEqual(b["title"], "Updated Only Title")
            self.assertEqual(b["authors"], "Orig Author")
            self.assertEqual(b["categories"], "Fiction")
            self.assertEqual(b["year"], 2021)
            self.assertEqual(b["description"], "Orig Desc")
            self.assertEqual(b["language"], "vi")
            self.assertEqual(b["isbn"], "9781234567890")
            self.assertEqual(b["series"], "Saga")
            self.assertEqual(b["series_index"], 2.0)

            empty_res = await s.call_tool("update_book", {"book_id": pbid})
            self.assertTrue(empty_res.isError)

            # whitespace-only strings must be ignored, not wipe existing fields
            ws_res = await s.call_tool(
                "update_book",
                {"book_id": pbid, "authors": "   ", "series": "   "},
            )
            self.assertTrue(ws_res.isError)
            still = _tool_payload(await s.call_tool("get_book", {"book_id": pbid}))
            self.assertEqual(still["authors"], "Orig Author")
            self.assertEqual(still["series"], "Saga")

            # search_library limit & offset + queue_book invalid source
            page1 = _tool_payload(
                await s.call_tool("search_library", {"query": "", "limit": 1, "offset": 0})
            )
            page2 = _tool_payload(
                await s.call_tool("search_library", {"query": "", "limit": 1, "offset": 1})
            )
            self.assertEqual(len(page1), 1)
            self.assertEqual(len(page2), 1)
            self.assertNotEqual(page1[0]["id"], page2[0]["id"])
            bad_q = await s.call_tool(
                "queue_book", {"source": "unknown", "id": "123"}
            )
            self.assertTrue(bad_q.isError)
            retired_q = await s.call_tool(
                "queue_book", {"source": "annas", "id": "0" * 32}
            )
            self.assertTrue(retired_q.isError)
        asyncio.run(run())

    def test_upload_replace_cover_and_trash_lifecycle(self):
        epub1 = make_minimal_epub("Lo Mot Doi v1", "Tac Gia")
        epub2 = make_minimal_epub("Lo Mot Doi v2", "Tac Gia")
        b64_1 = base64.b64encode(epub1).decode("ascii")
        b64_2 = base64.b64encode(epub2).decode("ascii")
        png_b64 = base64.b64encode(_MINIMAL_PNG).decode("ascii")

        async def run():
            s = _InProcessSession(TOKEN)
            # create a collection to file into
            col_res = await s.call_tool("create_collection", {"name": "Upload Shelf"})
            cid = _tool_payload(col_res)["id"]

            # valid upload + overrides + collection filing
            up1 = await s.call_tool(
                "upload_book",
                {
                    "filename": "lo-mot-doi.epub",
                    "content_base64": b64_1,
                    "title": "Lo Mot Doi Custom",
                    "series": "Hoi Ky",
                    "series_index": 1,
                    "collection_id": cid,
                },
            )
            self.assertFalse(up1.isError, msg=str(up1.content))
            d1 = _tool_payload(up1)
            self.assertFalse(d1["duplicate"])
            bid1 = d1["book"]["id"]
            self.assertEqual(d1["book"]["title"], "Lo Mot Doi Custom")
            self.assertEqual(d1["book"]["series"], "Hoi Ky")

            # duplicate upload detected
            dup_res = await s.call_tool(
                "upload_book",
                {"filename": "lo-mot-doi.epub", "content_base64": b64_1},
            )
            self.assertFalse(dup_res.isError)
            self.assertTrue(_tool_payload(dup_res)["duplicate"])

            # self-replace (same sha256) is a safe no-op and does not trash itself
            self_rep = await s.call_tool(
                "upload_book",
                {
                    "filename": "lo-mot-doi.epub",
                    "content_base64": b64_1,
                    "replace_book_id": bid1,
                },
            )
            self.assertFalse(self_rep.isError)
            self.assertIsNone(_tool_payload(self_rep)["replaced_book_id"])
            self.assertFalse((await s.call_tool("get_book", {"book_id": bid1})).isError)

            # input validation errors: XOR, malformed base64, SSRF URL, invalid override (no orphan book)
            self.assertTrue(
                (await s.call_tool("upload_book", {"filename": "x.epub"})).isError
            )
            self.assertTrue(
                (await s.call_tool(
                    "upload_book",
                    {"filename": "x.epub", "content_base64": b64_1, "source_url": "https://example.com/a.epub"},
                )).isError
            )
            self.assertTrue(
                (await s.call_tool(
                    "upload_book",
                    {"filename": "x.epub", "content_base64": "not!valid!b64"},
                )).isError
            )
            self.assertTrue(
                (await s.call_tool(
                    "upload_book",
                    {"filename": "ssrf.epub", "source_url": "http://127.0.0.1:9/api/me"},
                )).isError
            )
            epub_unique = make_minimal_epub("Atomic Check", "Tester")
            with db.conn() as con:
                before_cnt = con.execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
            bad_year = await s.call_tool(
                "upload_book",
                {
                    "filename": "..\\..\\atomic.epub",
                    "content_base64": base64.b64encode(epub_unique).decode("ascii"),
                    "year": 9999,
                },
            )
            self.assertTrue(bad_year.isError)
            with db.conn() as con:
                after_cnt = con.execute("SELECT COUNT(*) c FROM books").fetchone()["c"]
            self.assertEqual(before_cnt, after_cnt)

            # invalid extension rejected
            bad_ext = await s.call_tool(
                "upload_book",
                {"filename": "notes.txt", "content_base64": b64_1},
            )
            self.assertTrue(bad_ext.isError)

            # bad magic bytes rejected
            bad_magic = await s.call_tool(
                "upload_book",
                {
                    "filename": "fake.epub",
                    "content_base64": base64.b64encode(b"not a zip at all").decode("ascii"),
                },
            )
            self.assertTrue(bad_magic.isError)

            # oversized base64 rejected
            prev_limit = os.environ.get("BOOKPLATE_MCP_MAX_UPLOAD_MB")
            os.environ["BOOKPLATE_MCP_MAX_UPLOAD_MB"] = "1"
            try:
                too_big = await s.call_tool(
                    "upload_book",
                    {
                        "filename": "huge.epub",
                        "content_base64": "A" * (((1024 * 1024 + 3) // 3) * 4 + 16),
                    },
                )
                self.assertTrue(too_big.isError)
            finally:
                if prev_limit is None:
                    os.environ.pop("BOOKPLATE_MCP_MAX_UPLOAD_MB", None)
                else:
                    os.environ["BOOKPLATE_MCP_MAX_UPLOAD_MB"] = prev_limit

            # seed journal meta on bid1 before replacing it
            with db.conn() as con:
                con.execute(
                    "INSERT INTO user_book_meta(user_id, book_id, status, rating, review, tags) "
                    "VALUES(?, ?, 'reading', 4.5, 'Great start', 'vietnam')",
                    (UID, bid1),
                )

            # replace_book_id migrates collection & journal meta and trashes old book
            up2 = await s.call_tool(
                "upload_book",
                {
                    "filename": "lo-mot-doi-v2.epub",
                    "content_base64": b64_2,
                    "replace_book_id": bid1,
                },
            )
            self.assertFalse(up2.isError, msg=str(up2.content))
            d2 = _tool_payload(up2)
            bid2 = d2["book"]["id"]
            self.assertNotEqual(bid2, bid1)
            self.assertEqual(d2["replaced_book_id"], bid1)

            got2 = _tool_payload(await s.call_tool("get_book", {"book_id": bid2}))
            self.assertEqual(got2["status"], "reading")
            self.assertEqual(got2["rating"], 4.5)
            self.assertEqual(got2["review"], "Great start")
            with db.conn() as con:
                in_col = con.execute(
                    "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                    (cid, bid2),
                ).fetchone()
                self.assertIsNotNone(in_col)

            # old book is in trash and no longer visible via get_book
            old_get = await s.call_tool("get_book", {"book_id": bid1})
            self.assertTrue(old_get.isError)
            trash_rows = _tool_payload(await s.call_tool("list_trash", {}))
            self.assertTrue(any(r["id"] == bid1 for r in trash_rows))

            # upload_cover valid + invalid
            cov_ok = await s.call_tool(
                "upload_cover",
                {"book_id": bid2, "content_base64": png_b64},
            )
            self.assertFalse(cov_ok.isError, msg=str(cov_ok.content))
            self.assertEqual(_tool_payload(cov_ok)["cover_ext"], "png")

            cov_bad = await s.call_tool(
                "upload_cover",
                {
                    "book_id": bid2,
                    "content_base64": base64.b64encode(b"not-an-image").decode("ascii"),
                },
            )
            self.assertTrue(cov_bad.isError)

            # lock cover and verify refetch_cover(force=False) respects lock vs force=True
            with db.conn() as con:
                con.execute(
                    "UPDATE books SET locked_fields=? WHERE id=?",
                    (json.dumps(["cover"]), bid2),
                )
            rf_locked = _tool_payload(
                await s.call_tool("refetch_cover", {"book_id": bid2, "force": False})
            )
            self.assertTrue(rf_locked.get("locked"))
            rf_forced = _tool_payload(
                await s.call_tool("refetch_cover", {"book_id": bid2, "force": True})
            )
            self.assertFalse(rf_forced.get("locked", False))

            # download_book round-trip (raw & embed_meta=True + size cap)
            dl_raw = await s.call_tool("download_book", {"book_id": bid2})
            self.assertFalse(dl_raw.isError, msg=str(dl_raw.content))
            dl_data = _tool_payload(dl_raw)
            self.assertEqual(dl_data["book_id"], bid2)
            self.assertEqual(dl_data["ext"], "epub")
            raw_bytes = base64.b64decode(dl_data["content_base64"])
            self.assertEqual(raw_bytes, epub2)
            self.assertEqual(dl_data["size"], len(epub2))

            dl_emb = await s.call_tool("download_book", {"book_id": bid2, "embed_meta": True})
            self.assertFalse(dl_emb.isError, msg=str(dl_emb.content))
            emb_bytes = base64.b64decode(_tool_payload(dl_emb)["content_base64"])
            self.assertTrue(emb_bytes.startswith(b"PK\x03\x04"))
            with zipfile.ZipFile(io.BytesIO(emb_bytes)) as ez:
                opf_xml = ez.read("OEBPS/content.opf").decode("utf-8", "ignore")
                self.assertIn("Lo Mot Doi v2", opf_xml)

            # download_book size cap enforcement
            prev_lim = os.environ.get("BOOKPLATE_MCP_MAX_UPLOAD_MB")
            with db.conn() as con:
                big_bid = con.execute(
                    "INSERT INTO books(sha256, ext, size, title, added_by) "
                    "VALUES('bigdlsha1', 'epub', 2000000, 'Too Big DL', ?)",
                    (UID,),
                ).lastrowid
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (UID, big_bid))
            from app.storage import book_path
            big_p = book_path("bigdlsha1", "epub")
            big_p.write_bytes(b"PK\x03\x04" + b"\x00" * (1024 * 1024 + 64))
            os.environ["BOOKPLATE_MCP_MAX_UPLOAD_MB"] = "1"
            try:
                self.assertTrue((await s.call_tool("download_book", {"book_id": big_bid})).isError)
            finally:
                big_p.unlink(missing_ok=True)
                if prev_lim is None:
                    os.environ.pop("BOOKPLATE_MCP_MAX_UPLOAD_MB", None)
                else:
                    os.environ["BOOKPLATE_MCP_MAX_UPLOAD_MB"] = prev_lim

            # delete_book -> list_trash -> restore_book
            del_res = await s.call_tool("delete_book", {"book_id": bid2, "trash": True})
            self.assertFalse(del_res.isError)
            self.assertTrue((await s.call_tool("get_book", {"book_id": bid2})).isError)
            rest_res = await s.call_tool("restore_book", {"book_id": bid2})
            self.assertFalse(rest_res.isError)
            self.assertFalse((await s.call_tool("get_book", {"book_id": bid2})).isError)

            # delete_book(trash=False) purges a trashed book (bid1) permanently
            purge_res = await s.call_tool("delete_book", {"book_id": bid1, "trash": False})
            self.assertFalse(purge_res.isError, msg=str(purge_res.content))
            trash_after = _tool_payload(await s.call_tool("list_trash", {}))
            self.assertFalse(any(r["id"] == bid1 for r in trash_after))

            return bid2
        bid2 = asyncio.run(run())

        # cross-user isolation for Phase 1 tools + dedup-owned replace
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('p1stranger', ?, 'user', 'active')",
                (hash_password("secret6"),),
            )
            sid = cur.lastrowid
        _, other = _mk_token(sid, "p1s")
        epub3 = make_minimal_epub("Lo Mot Doi v3", "Tac Gia")
        b64_3 = base64.b64encode(epub3).decode("ascii")

        async def run_stranger():
            s = _InProcessSession(other)
            self.assertTrue(
                (await s.call_tool("download_book", {"book_id": bid2})).isError
            )
            self.assertTrue(
                (await s.call_tool("upload_cover", {"book_id": bid2, "content_base64": png_b64})).isError
            )
            self.assertTrue(
                (await s.call_tool("delete_book", {"book_id": bid2})).isError
            )
            self.assertTrue(
                (await s.call_tool("restore_book", {"book_id": bid2})).isError
            )
            self.assertTrue(
                (await s.call_tool(
                    "upload_book",
                    {"filename": "hack.epub", "content_base64": b64_1, "replace_book_id": bid2},
                )).isError
            )
            # cross-user dedup + metadata override fails cleanly without adding to stranger's shelf
            self.assertTrue(
                (await s.call_tool(
                    "upload_book",
                    {"filename": "dup.epub", "content_base64": b64_2, "title": "Hijack"},
                )).isError
            )
            self.assertTrue((await s.call_tool("get_book", {"book_id": bid2})).isError)
            # dedup without overrides works and stranger can replace their own copy
            dedup_ok = await s.call_tool(
                "upload_book", {"filename": "dup.epub", "content_base64": b64_2}
            )
            self.assertFalse(dedup_ok.isError)
            rep_own = await s.call_tool(
                "upload_book",
                {"filename": "v3.epub", "content_base64": b64_3, "replace_book_id": bid2},
            )
            self.assertFalse(rep_own.isError, msg=str(rep_own.content))
            self.assertEqual(len(_tool_payload(await s.call_tool("list_trash", {}))), 1)
        asyncio.run(run_stranger())

    def test_token_of_other_user_sees_nothing(self):
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('stranger', ?, 'user', 'active')", (hash_password("secret6"),))
            sid = cur.lastrowid
        _, other = _mk_token(sid, "s")

        async def run():
            s = _InProcessSession(other)
            res = await s.call_tool("search_library", {"query": "MCP Test"})
            self.assertFalse(res.isError)
            self.assertNotIn("MCP Test Book", json.dumps(_tool_payload(res)))  # empty result, no leak
        asyncio.run(run())

    def test_phase2_tools_and_isolation(self):
        with db.conn() as con:
            b1 = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, series, series_index, added_by) "
                "VALUES('p2sha1', 'epub', 100, 'Phase2 Book One', 'Phase Two Author', 'P2 Series', 1, ?)",
                (UID,),
            ).lastrowid
            b2 = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, series, series_index, added_by) "
                "VALUES('p2sha2', 'pdf', 200, 'Phase2 Book Two', 'Phase Two Author', 'P2 Series', 2, ?)",
                (UID,),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (UID, b1))
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (UID, b2))
            jid = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, authors, ext, status, error, attempts) "
                "VALUES(?, 'p2job1', 'Failed Job', 'Author', 'epub', 'failed', 'timeout', 3)",
                (UID,),
            ).lastrowid
            dl_jid = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, authors, ext, status) "
                "VALUES(?, 'p2job2', 'Active Job', 'Author', 'epub', 'downloading')",
                (UID,),
            ).lastrowid

        async def run():
            s = _InProcessSession(TOKEN)
            tools = await s.list_tools()
            names = {t.name for t in tools.tools}
            self.assertTrue({
                "get_collection", "remove_from_collection", "rename_collection",
                "delete_collection", "remove_queue_job", "retry_queue_job",
                "search_metadata_candidates", "apply_metadata", "set_book_locks",
                "list_series", "list_authors", "get_author",
                "group_books", "ungroup_book",
            } <= names)

            # Collection CRUD: create -> get -> rename -> remove_from_collection -> delete
            col = _tool_payload(
                await s.call_tool("create_collection", {"name": "P2 Col", "book_ids": [b1, b2]})
            )
            cid = col["id"]
            got_col = _tool_payload(await s.call_tool("get_collection", {"collection_id": cid}))
            self.assertEqual(len(got_col["books"]), 2)

            ren = await s.call_tool("rename_collection", {"collection_id": cid, "name": "P2 Renamed"})
            self.assertFalse(ren.isError)
            got_col2 = _tool_payload(await s.call_tool("get_collection", {"collection_id": cid}))
            self.assertEqual(got_col2["name"], "P2 Renamed")

            rem = _tool_payload(
                await s.call_tool("remove_from_collection", {"collection_id": cid, "book_ids": [b1, b1]})
            )
            self.assertEqual(rem["removed"], 1)
            # partial failure must be atomic (b2 remains in collection)
            self.assertTrue(
                (await s.call_tool("remove_from_collection", {"collection_id": cid, "book_ids": [b2, 999999]})).isError
            )
            got_col3 = _tool_payload(await s.call_tool("get_collection", {"collection_id": cid}))
            self.assertEqual([b["id"] for b in got_col3["books"]], [b2])

            # Queue control: retry failed job -> cannot retry queued -> remove job; cannot remove downloading
            ret = await s.call_tool("retry_queue_job", {"job_id": jid})
            self.assertFalse(ret.isError, msg=str(ret.content))
            self.assertTrue((await s.call_tool("retry_queue_job", {"job_id": jid})).isError)
            self.assertTrue((await s.call_tool("remove_queue_job", {"job_id": dl_jid})).isError)
            jobs = _tool_payload(await s.call_tool("list_queue", {}))
            row = next(j for j in jobs if j["id"] == jid)
            self.assertEqual(row["status"], "queued")

            del_j = await s.call_tool("remove_queue_job", {"job_id": jid})
            self.assertFalse(del_j.isError)
            jobs_after = _tool_payload(await s.call_tool("list_queue", {}))
            self.assertFalse(any(j["id"] == jid for j in jobs_after))

            # Metadata picker, apply & locks (+ error paths)
            cands = _tool_payload(
                await s.call_tool("search_metadata_candidates", {"book_id": b1, "query": "Dune"})
            )
            self.assertIn("candidates", cands)
            self.assertTrue((await s.call_tool("apply_metadata", {"book_id": b1})).isError)
            self.assertTrue(
                (await s.call_tool("apply_metadata", {"book_id": b1, "cover_url": "http://127.0.0.1:9/api/me"})).isError
            )
            self.assertTrue(
                (await s.call_tool("apply_metadata", {"book_id": b1, "fields": {"bogus": "x"}})).isError
            )
            self.assertTrue(
                (await s.call_tool("apply_metadata", {"book_id": b1, "fields": {"series_index": "inf"}})).isError
            )

            applied = _tool_payload(
                await s.call_tool(
                    "apply_metadata",
                    {
                        "book_id": b1,
                        "fields": {"title": "Applied P2 Title", "year": 2024},
                        "lock_applied": True,
                    },
                )
            )
            self.assertEqual(applied["title"], "Applied P2 Title")
            self.assertEqual(applied["year"], 2024)
            self.assertEqual(set(applied["locked_fields_list"]), {"title", "year"})

            locks = _tool_payload(
                await s.call_tool(
                    "set_book_locks",
                    {"book_id": b1, "locked_fields": ["authors", "cover"]},
                )
            )
            self.assertEqual(locks["locked_fields"], ["authors", "cover"])

            # Series & Authors discovery (+ 404 for unknown author)
            series_list = _tool_payload(await s.call_tool("list_series", {}))
            self.assertTrue(any(sr["series"] == "P2 Series" for sr in series_list))

            authors_list = _tool_payload(await s.call_tool("list_authors", {}))
            self.assertTrue(any(a["name"] == "Phase Two Author" for a in authors_list))

            hub = _tool_payload(await s.call_tool("get_author", {"author_name": "Phase Two Author"}))
            self.assertEqual(hub["name"], "Phase Two Author")
            self.assertEqual(hub["stats"]["total"], 2)
            self.assertTrue((await s.call_tool("get_author", {"author_name": "No Such Author"})).isError)

            # Multi-format grouping (+ self-group rejection)
            self.assertTrue((await s.call_tool("group_books", {"book_id": b1, "other_book_id": b1})).isError)
            grp = _tool_payload(
                await s.call_tool("group_books", {"book_id": b1, "other_book_id": b2})
            )
            self.assertEqual(len(grp["formats"]), 2)
            ungrp = await s.call_tool("ungroup_book", {"book_id": b2})
            self.assertFalse(ungrp.isError)
            self.assertEqual(_tool_payload(await s.call_tool("get_book", {"book_id": b2}))["alt_formats"], [])

            del_c = await s.call_tool("delete_collection", {"collection_id": cid})
            self.assertFalse(del_c.isError)
            self.assertTrue((await s.call_tool("get_collection", {"collection_id": cid})).isError)

            col2 = _tool_payload(
                await s.call_tool("create_collection", {"name": "Victim Col", "book_ids": [b1]})
            )
            return col2["id"]
        victim_cid = asyncio.run(run())

        with db.conn() as con:
            sid = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('p2stranger', ?, 'user', 'active')",
                (hash_password("secret6"),),
            ).lastrowid
        _, other = _mk_token(sid, "p2s")

        async def run_stranger():
            s = _InProcessSession(other)
            for tool, args in (
                ("get_collection", {"collection_id": victim_cid}),
                ("rename_collection", {"collection_id": victim_cid, "name": "Hacked"}),
                ("add_to_collection", {"collection_id": victim_cid, "book_ids": []}),
                ("remove_from_collection", {"collection_id": victim_cid, "book_ids": []}),
                ("remove_from_collection", {"collection_id": victim_cid, "book_ids": [b1]}),
                ("delete_collection", {"collection_id": victim_cid}),
                ("remove_queue_job", {"job_id": dl_jid}),
                ("retry_queue_job", {"job_id": dl_jid}),
                ("search_metadata_candidates", {"book_id": b1}),
                ("apply_metadata", {"book_id": b1, "fields": {"title": "Hacked"}}),
                ("set_book_locks", {"book_id": b1, "locked_fields": ["title"]}),
                ("group_books", {"book_id": b1, "other_book_id": b2}),
                ("ungroup_book", {"book_id": b1}),
                ("get_author", {"author_name": "Phase Two Author"}),
            ):
                self.assertTrue((await s.call_tool(tool, args)).isError, msg=f"{tool} should fail for stranger")
            self.assertFalse(any(sr["series"] == "P2 Series" for sr in _tool_payload(await s.call_tool("list_series", {}))))
            self.assertFalse(any(a["name"] == "Phase Two Author" for a in _tool_payload(await s.call_tool("list_authors", {}))))
        asyncio.run(run_stranger())

    def test_phase3_tools_docs_and_isolation(self):
        expected_90 = {
            # Original 11
            "search_library", "get_book", "list_collections", "create_collection",
            "add_to_collection", "search_store", "queue_book", "list_queue",
            "remetadata", "refetch_cover", "update_book",
            # Phase 1 (6)
            "upload_book", "download_book", "upload_cover", "delete_book", "list_trash", "restore_book",
            # Phase 2 (14)
            "get_collection", "remove_from_collection", "rename_collection",
            "delete_collection", "remove_queue_job", "retry_queue_job",
            "search_metadata_candidates", "apply_metadata", "set_book_locks",
            "list_series", "list_authors", "get_author", "group_books", "ungroup_book",
            # Phase 3 (17)
            "update_book_journal", "list_tags", "get_reading_stats",
            "list_annotations", "create_annotation", "delete_annotation",
            "export_annotations", "list_wishlist", "add_to_wishlist",
            "remove_from_wishlist", "list_smart_shelves", "get_smart_shelf_books",
            "list_kindle_devices", "send_to_kindle",
            "list_public_links", "create_public_link", "revoke_public_link",
            # Phase 4 (20)
            "update_annotation", "update_reading_progress",
            "get_reading_goals", "set_reading_goals",
            "list_read_logs", "add_read_log", "delete_read_log",
            "preview_smart_shelf", "create_smart_shelf", "update_smart_shelf", "delete_smart_shelf",
            "share_book", "list_book_shares", "revoke_book_share",
            "list_collection_shares", "share_collection", "revoke_collection_share",
            "empty_trash", "add_kindle_device", "delete_kindle_device",
            # Notebook, Vocabulary & Daily Review (8)
            "search_notebook", "list_notebook_tags", "link_external_highlights",
            "list_vocab", "save_vocab", "delete_vocab",
            "get_daily_review", "submit_review",
            # Ticket 12 parity (14)
            "get_me", "list_sources", "get_zlib_limits",
            "get_kobo_config", "create_kobo_token", "update_kobo_config",
            "revoke_kobo_token", "list_kobo_archived", "restore_kobo_archived",
            "bulk_books", "update_vocab", "export_vocab",
            "get_review_settings", "update_review_settings",
        }
        self.assertEqual(len(expected_90), 90)

        docs_src = (pathlib.Path(__file__).resolve().parent.parent / "web" / "docs.html").read_text()
        for tool_name in sorted(expected_90):
            self.assertIn(f"<code>{tool_name}</code>", docs_src, f"missing {tool_name} in web/docs.html")

        with db.conn() as con:
            p3_bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, added_by) "
                "VALUES('p3sha1', 'epub', 100, 'Phase3 Book', 'P3 Author', ?)",
                (UID,),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (UID, p3_bid))
            con.execute(
                "INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes) "
                "VALUES(?, ?, 0, 50, 12.5)",
                (UID, p3_bid),
            )
            shelf_id = con.execute(
                "INSERT INTO smart_shelves(user_id, name, rules_json, sort_by) "
                "VALUES(?, 'P3 Reading Shelf', ?, 'recent')",
                (UID, json.dumps({"match": "all", "rules": [{"field": "authors", "op": "contains", "value": "P3 Author"}]})),
            ).lastrowid
            kdev_id = con.execute(
                "INSERT INTO kindle_devices(user_id, label, email) "
                "VALUES(?, 'My Kindle', 'p3reader@kindle.com')",
                (UID,),
            ).lastrowid
            p3_col_id = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?, 'P3 Public Col')",
                (UID,),
            ).lastrowid

        async def run():
            s = _InProcessSession(TOKEN)
            tools = await s.list_tools()
            names = {t.name for t in tools.tools}
            self.assertEqual(names, expected_90)

            # Journal & partial update preservation + field clearing + tags + stats
            self.assertTrue((await s.call_tool("update_book_journal", {"book_id": p3_bid})).isError)
            j1 = _tool_payload(
                await s.call_tool(
                    "update_book_journal",
                    {
                        "book_id": p3_bid,
                        "status": "reading",
                        "rating": 4.5,
                        "tags": "vietnam, history",
                        "review": "Rich detail",
                    },
                )
            )
            self.assertEqual(j1["status"], "reading")
            self.assertEqual(j1["rating"], 4.5)
            j2 = _tool_payload(
                await s.call_tool("update_book_journal", {"book_id": p3_bid, "reread_count": 2})
            )
            self.assertEqual(j2["status"], "reading")
            self.assertEqual(j2["rating"], 4.5)
            self.assertEqual(j2["review"], "Rich detail")
            self.assertEqual(j2["reread_count"], 2)

            j_clear = _tool_payload(
                await s.call_tool("update_book_journal", {"book_id": p3_bid, "rating": 0, "started_at": ""})
            )
            self.assertIsNone(j_clear["rating"])
            self.assertIsNone(j_clear["started_at"])

            # create_collection atomicity & book_count + search_store validation
            self.assertTrue(
                (await s.call_tool("create_collection", {"name": "Atomic Fail", "book_ids": [999999]})).isError
            )
            c_with_books = _tool_payload(
                await s.call_tool("create_collection", {"name": "P3 Counted", "book_ids": [p3_bid, p3_bid]})
            )
            self.assertEqual(c_with_books["book_count"], 1)
            self.assertTrue((await s.call_tool("search_store", {"query": "test", "source": "bogus"})).isError)
            self.assertTrue((await s.call_tool("search_store", {"query": "test", "source": "annas"})).isError)
            self.assertTrue((await s.call_tool("search_store", {"query": "test", "ext": "exe"})).isError)

            tags = _tool_payload(await s.call_tool("list_tags", {}))
            self.assertTrue(any(t["tag"].lower() == "vietnam" for t in tags))

            stats = _tool_payload(await s.call_tool("get_reading_stats", {}))
            self.assertGreaterEqual(stats["minutes_total"], 12)

            # Annotations & export
            ann = _tool_payload(
                await s.call_tool(
                    "create_annotation",
                    {
                        "book_id": p3_bid,
                        "cfi": "epubcfi(/6/2!/4/2/1:0)",
                        "text": "Highlighted passage",
                        "note": "Important note",
                        "color": "blue",
                        "kind": "highlight",
                    },
                )
            )
            aid = ann["id"]
            anns = _tool_payload(await s.call_tool("list_annotations", {"book_id": p3_bid}))
            self.assertTrue(any(a["id"] == aid for a in anns))

            exp_md = _tool_payload(
                await s.call_tool("export_annotations", {"book_id": p3_bid, "format": "markdown"})
            )
            self.assertEqual(exp_md["format"], "markdown")
            self.assertIn("Highlighted passage", exp_md["content"])

            exp_obs = _tool_payload(
                await s.call_tool("export_annotations", {"book_id": p3_bid, "format": "obsidian"})
            )
            self.assertEqual(exp_obs["format"], "obsidian")
            self.assertIn("Highlighted passage", exp_obs["content"])
            self.assertTrue(
                (await s.call_tool("export_annotations", {"book_id": p3_bid, "format": "pdf"})).isError
            )

            del_ann = await s.call_tool("delete_annotation", {"annotation_id": aid})
            self.assertFalse(del_ann.isError)
            self.assertFalse(
                any(a["id"] == aid for a in _tool_payload(await s.call_tool("list_annotations", {"book_id": p3_bid})))
            )

            # Re-create a shared annotation for whole-shelf export & cross-user include_shared test
            ann2_id = _tool_payload(
                await s.call_tool(
                    "create_annotation",
                    {"book_id": p3_bid, "cfi": "epubcfi(/6/2!/4/2/2:0)", "text": "Shared Note", "shared": True},
                )
            )["id"]
            exp_all = _tool_payload(await s.call_tool("export_annotations", {}))
            self.assertIn("Shared Note", exp_all["content"])

            # Wishlist
            witem = _tool_payload(
                await s.call_tool(
                    "add_to_wishlist",
                    {"title": "Future Read", "authors": "W. Author", "notes": "Check later"},
                )
            )
            wid = witem["id"]
            wlist = _tool_payload(await s.call_tool("list_wishlist", {}))
            self.assertTrue(any(w["id"] == wid for w in wlist))
            self.assertFalse((await s.call_tool("remove_from_wishlist", {"item_id": wid})).isError)
            wlist2 = _tool_payload(await s.call_tool("list_wishlist", {}))
            self.assertFalse(any(w["id"] == wid for w in wlist2))
            wid2 = _tool_payload(
                await s.call_tool("add_to_wishlist", {"title": "Victim Wish"})
            )["id"]

            # Smart shelves
            shelves_res = await s.call_tool("list_smart_shelves", {})
            self.assertFalse(shelves_res.isError, msg=str(shelves_res.content))
            shelves = _tool_payload(shelves_res)
            self.assertTrue(any(sh["id"] == shelf_id for sh in shelves))
            sh_books = _tool_payload(await s.call_tool("get_smart_shelf_books", {"shelf_id": shelf_id}))
            self.assertTrue(any(b["id"] == p3_bid for b in sh_books["books"]))

            # Kindle devices (happy path via mcp_server.kindle_sender_override + real uploaded file)
            devs = _tool_payload(await s.call_tool("list_kindle_devices", {}))
            self.assertTrue(any(d["id"] == kdev_id for d in devs))
            real_up = _tool_payload(
                await s.call_tool(
                    "upload_book",
                    {
                        "filename": "kindle-test.epub",
                        "content_base64": base64.b64encode(make_minimal_epub("Kindle Book", "K. Author")).decode("ascii"),
                    },
                )
            )
            k_bid = real_up["book"]["id"]
            sent_calls = []
            with mcp_server.kindle_sender_override(lambda *a, **kw: sent_calls.append((a, kw))):
                ks_ok = await s.call_tool("send_to_kindle", {"book_id": k_bid, "device_id": kdev_id})
                self.assertFalse(ks_ok.isError, msg=str(ks_ok.content))
                self.assertEqual(len(sent_calls), 1)

            # Public share links (book + passworded collection link)
            plink = _tool_payload(
                await s.call_tool(
                    "create_public_link",
                    {"target_type": "book", "target_id": p3_bid, "label": "Friend Share", "expires_hours": 24},
                )
            )
            lid = plink["id"]
            self.assertTrue(plink["token"].startswith("sh_"))
            clink = _tool_payload(
                await s.call_tool(
                    "create_public_link",
                    {
                        "target_type": "collection",
                        "target_id": p3_col_id,
                        "password": "secret-pw",
                        "max_downloads": 5,
                    },
                )
            )
            self.assertTrue(clink["has_password"])
            self.assertEqual(clink["max_downloads"], 5)
            plinks = _tool_payload(
                await s.call_tool("list_public_links", {"target_type": "book", "target_id": p3_bid})
            )
            self.assertTrue(any(l["id"] == lid for l in plinks))
            self.assertFalse((await s.call_tool("revoke_public_link", {"link_id": lid})).isError)
            plinks_after = _tool_payload(await s.call_tool("list_public_links", {}))
            rev_row = next(l for l in plinks_after if l["id"] == lid)
            self.assertIsNotNone(rev_row["revoked_at"])

            return ann2_id, wid2, lid, k_bid
        ann2_id, wid2, lid, k_bid = asyncio.run(run())

        with db.conn() as con:
            sid = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('p3stranger', ?, 'user', 'active')",
                (hash_password("secret6"),),
            ).lastrowid
            # Share p3_bid directly and p3_col_id with can_edit=1 to stranger to test shared-vs-owned boundaries
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (p3_bid, UID, sid),
            )
            con.execute(
                "INSERT INTO collection_shares(collection_id, to_user, can_edit) VALUES(?,?,1)",
                (p3_col_id, sid),
            )
        _, other = _mk_token(sid, "p3s")

        async def run_stranger():
            s = _InProcessSession(other)
            # Stranger sees shared annotation only when include_shared=True
            priv_anns = _tool_payload(await s.call_tool("list_annotations", {"book_id": p3_bid, "include_shared": False}))
            self.assertEqual(priv_anns, [])
            sh_anns = _tool_payload(await s.call_tool("list_annotations", {"book_id": p3_bid, "include_shared": True}))
            self.assertTrue(any(a["id"] == ann2_id for a in sh_anns))

            for tool, args in (
                ("update_book_journal", {"book_id": k_bid, "status": "read"}),
                ("list_annotations", {"book_id": k_bid}),
                ("create_annotation", {"book_id": k_bid, "cfi": "epubcfi(/6/2!/4/2:0)"}),
                ("delete_annotation", {"annotation_id": ann2_id}),
                ("export_annotations", {"book_id": k_bid}),
                ("remove_from_wishlist", {"item_id": wid2}),
                ("get_smart_shelf_books", {"shelf_id": shelf_id}),
                ("send_to_kindle", {"book_id": p3_bid, "device_id": kdev_id}),
                ("create_public_link", {"target_type": "book", "target_id": p3_bid}),
                ("create_public_link", {"target_type": "collection", "target_id": p3_col_id}),
                ("revoke_public_link", {"link_id": lid}),
            ):
                self.assertTrue((await s.call_tool(tool, args)).isError, msg=f"{tool} should fail for stranger")
            self.assertEqual(_tool_payload(await s.call_tool("list_wishlist", {})), [])
            self.assertEqual(_tool_payload(await s.call_tool("list_smart_shelves", {})), [])
            self.assertEqual(_tool_payload(await s.call_tool("list_kindle_devices", {})), [])
            self.assertEqual(_tool_payload(await s.call_tool("list_public_links", {})), [])
        asyncio.run(run_stranger())

    def test_phase4_mcp_tools_and_isolation(self):
        with db.conn() as con:
            u1_id = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('p4owner', ?, 'user', 'active')",
                (hash_password("secret6"),),
            ).lastrowid
            u2_id = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('p4friend', ?, 'user', 'active')",
                (hash_password("secret6"),),
            ).lastrowid
            b1 = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, added_by) "
                "VALUES('p4sha1', 'epub', 100, 'Phase4 Book', 'P4 Author', ?)",
                (u1_id,),
            ).lastrowid
            b_trash = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, added_by) "
                "VALUES('p4trashsha', 'epub', 50, 'Trashed Book', 'P4 Author', ?)",
                (u1_id,),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (u1_id, b1))
            con.execute(
                "INSERT INTO user_books(user_id, book_id, deleted_at) VALUES(?,?,datetime('now'))",
                (u1_id, b_trash),
            )
            col_id = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?, 'P4 Share Col')",
                (u1_id,),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (col_id, b1))

        _, tok1 = _mk_token(u1_id, "p4o")
        _, tok2 = _mk_token(u2_id, "p4f")

        async def run_owner():
            s = _InProcessSession(tok1)

            # Annotations: update_annotation + export_annotations(format="json")
            ann = _tool_payload(
                await s.call_tool(
                    "create_annotation",
                    {"book_id": b1, "cfi": "epubcfi(/6/2!/4/2/1:0)", "text": "P4 quote"},
                )
            )
            self.assertFalse((await s.call_tool("update_annotation", {"annotation_id": ann["id"], "note": "Updated"})).isError)
            upd_ann = _tool_payload(
                await s.call_tool(
                    "update_annotation",
                    {"annotation_id": ann["id"], "color": "green", "shared": True},
                )
            )
            self.assertEqual(upd_ann["color"], "green")
            self.assertEqual(upd_ann["shared"], 1)
            self.assertTrue((await s.call_tool("update_annotation", {"annotation_id": ann["id"]})).isError)

            exp_json = _tool_payload(
                await s.call_tool("export_annotations", {"book_id": b1, "format": "json"})
            )
            self.assertEqual(exp_json["format"], "json")
            self.assertEqual(exp_json["items"][0]["text"], "P4 quote")

            # Progress & Goals
            prog = _tool_payload(
                await s.call_tool("update_reading_progress", {"book_id": b1, "pct": 42, "cfi": "epubcfi(/6/2)"})
            )
            self.assertTrue(prog["ok"])
            g0 = _tool_payload(await s.call_tool("get_reading_goals", {}))
            self.assertEqual(g0["yearly_books"], 0)
            g1 = _tool_payload(
                await s.call_tool("set_reading_goals", {"yearly_books": 24, "daily_minutes": 45})
            )
            self.assertEqual(g1["yearly_books"], 24)
            self.assertEqual(g1["daily_minutes"], 45)
            # Validation bounds enforced in domain layer for MCP direct calls
            for tool, bad_args in (
                ("update_reading_progress", {"book_id": b1, "pct": 10, "cfi": "c" * 513}),
                ("update_book_journal", {"book_id": b1, "review": "r" * 8001}),
                ("update_book_journal", {"book_id": b1, "tags": "t" * 1001}),
                ("update_book_journal", {"book_id": b1, "reread_count": 501}),
                ("add_read_log", {"book_id": b1, "notes": "n" * 4001}),
                ("set_reading_goals", {"yearly_books": 1001, "daily_minutes": 10}),
            ):
                self.assertTrue((await s.call_tool(tool, bad_args)).isError, f"{tool} should reject {list(bad_args)}")

            # Read logs
            rlog = _tool_payload(
                await s.call_tool(
                    "add_read_log",
                    {"book_id": b1, "started_at": "2026-01-01", "finished_at": "2026-01-10", "rating": 5.0, "notes": "Loved it"},
                )
            )
            logs = _tool_payload(await s.call_tool("list_read_logs", {"book_id": b1}))
            self.assertEqual(len(logs), 1)
            self.assertFalse(
                (await s.call_tool("delete_read_log", {"book_id": b1, "log_id": rlog["id"]})).isError
            )
            self.assertEqual(_tool_payload(await s.call_tool("list_read_logs", {"book_id": b1})), [])

            # Smart Shelves CRUD
            prev = _tool_payload(
                await s.call_tool(
                    "preview_smart_shelf",
                    {"match": "all", "rules": [{"field": "authors", "op": "contains", "value": "P4"}]},
                )
            )
            self.assertEqual(prev["count"], 1)
            sh = _tool_payload(
                await s.call_tool(
                    "create_smart_shelf",
                    {
                        "name": "P4 Shelf",
                        "rules": {"match": "all", "rules": [{"field": "authors", "op": "contains", "value": "P4"}]},
                    },
                )
            )
            self.assertTrue((await s.call_tool("update_smart_shelf", {"shelf_id": sh["id"]})).isError)
            sh2 = _tool_payload(
                await s.call_tool("update_smart_shelf", {"shelf_id": sh["id"], "name": "P4 Shelf Renamed", "sort_by": "title"})
            )
            self.assertEqual(sh2["name"], "P4 Shelf Renamed")
            self.assertFalse((await s.call_tool("delete_smart_shelf", {"shelf_id": sh["id"]})).isError)

            # Household Sharing (book + collection)
            self.assertFalse(
                (await s.call_tool("share_book", {"book_id": b1, "username": "p4friend"})).isError
            )
            bshares = _tool_payload(await s.call_tool("list_book_shares", {"book_id": b1}))
            self.assertEqual([x["username"] for x in bshares], ["p4friend"])
            self.assertFalse(
                (await s.call_tool("revoke_book_share", {"book_id": b1, "target_user_id": u2_id})).isError
            )
            self.assertEqual(_tool_payload(await s.call_tool("list_book_shares", {"book_id": b1})), [])

            cs = _tool_payload(
                await s.call_tool(
                    "share_collection",
                    {"collection_id": col_id, "username": "p4friend", "can_edit": True},
                )
            )
            self.assertTrue(cs["can_edit"])
            cshares = _tool_payload(await s.call_tool("list_collection_shares", {"collection_id": col_id}))
            self.assertEqual(len(cshares), 1)
            self.assertFalse(
                (await s.call_tool("revoke_collection_share", {"collection_id": col_id, "target_user_id": u2_id})).isError
            )
            self.assertEqual(_tool_payload(await s.call_tool("list_collection_shares", {"collection_id": col_id})), [])

            # Kindle devices CRUD
            devs = _tool_payload(
                await s.call_tool("add_kindle_device", {"email": "p4user@kindle.com", "label": "Paperwhite"})
            )
            self.assertEqual(len(devs), 1)
            dev_id = devs[0]["id"]
            self.assertFalse((await s.call_tool("delete_kindle_device", {"device_id": dev_id})).isError)
            self.assertEqual(_tool_payload(await s.call_tool("list_kindle_devices", {})), [])

            # Empty trash
            et = _tool_payload(await s.call_tool("empty_trash", {}))
            self.assertEqual(et["purged"], 1)
            self.assertEqual(_tool_payload(await s.call_tool("list_trash", {})), [])

            return ann["id"]
        ann_id = asyncio.run(run_owner())

        async def run_stranger():
            s = _InProcessSession(tok2)
            for tool, args in (
                ("update_annotation", {"annotation_id": ann_id, "note": "Hacked"}),
                ("update_reading_progress", {"book_id": b1, "pct": 99}),
                ("list_read_logs", {"book_id": b1}),
                ("add_read_log", {"book_id": b1, "notes": "Fake"}),
                ("share_book", {"book_id": b1, "username": "p4friend"}),
                ("list_book_shares", {"book_id": b1}),
                ("list_collection_shares", {"collection_id": col_id}),
                ("share_collection", {"collection_id": col_id, "username": "p4owner"}),
            ):
                self.assertTrue((await s.call_tool(tool, args)).isError, msg=f"{tool} should fail for stranger")
        asyncio.run(run_stranger())

    def test_ticket12_parity_filters_and_hardcover_scrobble(self):
        from unittest.mock import patch
        from app import hardcover
        from app.sources import registry

        with db.conn() as con:
            u_id = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('t12user', ?, 'user', 'active')",
                (hash_password("secret6"),),
            ).lastrowid
            b_epub = con.execute(
                "INSERT INTO books(sha256, ext, size, title, norm_title, authors, isbn, work_group_id, added_by) "
                "VALUES('t12sha1', 'epub', 100, 'Alpha Book', 'alpha book', 'Ada Writer', '9780441172719', 'wg-t12', ?)",
                (u_id,),
            ).lastrowid
            b_pdf = con.execute(
                "INSERT INTO books(sha256, ext, size, title, norm_title, authors, work_group_id, added_by) "
                "VALUES('t12sha2', 'pdf', 200, 'Alpha Book', 'alpha book', 'Ada Writer', 'wg-t12', ?)",
                (u_id,),
            ).lastrowid
            b_other = con.execute(
                "INSERT INTO books(sha256, ext, size, title, norm_title, authors, added_by) "
                "VALUES('t12sha3', 'cbz', 300, 'Zeta Comic', 'zeta comic', 'Bob Artist', ?)",
                (u_id,),
            ).lastrowid
            for bid in (b_epub, b_pdf, b_other):
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (u_id, bid))
            col_id = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?, 'T12 Kobo Col')",
                (u_id,),
            ).lastrowid

        _, tok = _mk_token(u_id, "t12")

        class FakeAdapter:
            id = "libgen"

            def __init__(self):
                self.last_page = None

            async def search_page(self, query, count=8, page=1, ext="", lang=""):
                self.last_page = page
                return {
                    "results": [
                        {
                            "source": "libgen",
                            "id": "lg-alpha",
                            "name": "Alpha Book",
                            "authors": "Ada Writer",
                            "isbn": "9780441172719",
                        },
                        {
                            "source": "libgen",
                            "id": "lg-new",
                            "name": "Brand New Book",
                            "authors": "Unknown",
                            "isbn": "",
                        },
                    ],
                    "page": page,
                    "has_more": False,
                }

        fake_adapter = FakeAdapter()

        async def run():
            s = _InProcessSession(tok)

            # get_me, list_sources, get_zlib_limits
            me = _tool_payload(await s.call_tool("get_me", {}))
            self.assertEqual(me["username"], "t12user")
            self.assertIn("sources", me)
            self.assertIn("kindle_from", me)

            srcs = _tool_payload(await s.call_tool("list_sources", {}))
            self.assertIn("sources", srcs)
            self.assertIn("default", srcs)

            lim = _tool_payload(await s.call_tool("get_zlib_limits", {}))
            self.assertIn("total_remaining", lim)
            self.assertIn("total_allowed", lim)

            # Hardcover scrobbling wired into update_book_journal & update_reading_progress
            scrobbles = []
            with patch.object(hardcover, "schedule_scrobble_async", side_effect=scrobbles.append):
                j_res = _tool_payload(
                    await s.call_tool("update_book_journal", {"book_id": b_epub, "status": "reading", "rating": 4.0})
                )
                self.assertEqual(j_res, {"status": "reading", "rating": 4.0})
                self.assertEqual(len(scrobbles), 1)
                self.assertIsNotNone(scrobbles[0])

                p_res = _tool_payload(
                    await s.call_tool("update_reading_progress", {"book_id": b_epub, "pct": 100})
                )
                self.assertEqual(set(p_res.keys()), {"ok", "updated_at"})
                self.assertTrue(p_res["ok"])
                self.assertEqual(len(scrobbles), 2)
                self.assertIsNotNone(scrobbles[1])

            # search_library filters: status, format, sort, group_editions
            by_fmt = _tool_payload(await s.call_tool("search_library", {"format": "pdf"}))
            self.assertEqual([r["id"] for r in by_fmt], [b_pdf])

            by_status = _tool_payload(await s.call_tool("search_library", {"status": "read"}))
            self.assertIn(b_epub, [r["id"] for r in by_status])
            self.assertNotIn(b_other, [r["id"] for r in by_status])

            grouped = _tool_payload(await s.call_tool("search_library", {"group_editions": True, "sort": "title"}))
            self.assertEqual(len(grouped), 2)
            self.assertEqual(grouped[0]["title"], "Alpha Book")
            self.assertEqual(grouped[1]["title"], "Zeta Comic")

            self.assertTrue((await s.call_tool("search_library", {"status": "bogus"})).isError)
            self.assertTrue((await s.call_tool("search_library", {"sort": "bogus"})).isError)

            # search_store pagination + in_library enrichment
            with patch.object(registry, "get", return_value=fake_adapter):
                s_rows = _tool_payload(
                    await s.call_tool("search_store", {"query": "Alpha", "source": "libgen", "page": 3})
                )
            self.assertEqual(fake_adapter.last_page, 3)
            self.assertTrue(s_rows[0]["in_library"])
            self.assertEqual(s_rows[0]["book_id"], b_epub)
            self.assertFalse(s_rows[1].get("in_library", False))

            # bulk_books
            b_res = _tool_payload(
                await s.call_tool("bulk_books", {"book_ids": [b_other], "action": "tag_add", "tag": "sci-fi, fav"})
            )
            self.assertEqual(b_res, {"ok": True, "affected": 1})
            b_col = _tool_payload(
                await s.call_tool("bulk_books", {"book_ids": [b_other], "action": "collection_add", "collection_id": col_id})
            )
            self.assertEqual(b_col, {"ok": True, "affected": 1})
            self.assertTrue((await s.call_tool("bulk_books", {"book_ids": [b_other], "action": "bogus"})).isError)

            # create_annotation / update_annotation with tags, favorited, review_state
            ann = _tool_payload(
                await s.call_tool(
                    "create_annotation",
                    {"book_id": b_epub, "cfi": "epubcfi(/6/2!/4/1)", "text": "Quoted", "tags": "theme, quote"},
                )
            )
            self.assertEqual(ann["tags"], "theme, quote")
            upd = _tool_payload(
                await s.call_tool(
                    "update_annotation",
                    {"annotation_id": ann["id"], "tags": "updated", "favorited": True, "review_state": "archived"},
                )
            )
            self.assertEqual(upd["tags"], "updated")
            self.assertEqual(upd["favorited"], 1)
            self.assertEqual(upd["review_state"], "archived")

            # update_vocab, export_vocab, review settings
            saved = _tool_payload(await s.call_tool("save_vocab", {"word": "lacuna", "definition": "a gap"}))
            vid = saved["item"]["id"]
            uv = _tool_payload(
                await s.call_tool("update_vocab", {"vocab_id": vid, "notes": "latin", "state": "learning"})
            )
            self.assertEqual(uv["notes"], "latin")
            self.assertEqual(uv["state"], "learning")
            exp_v = _tool_payload(await s.call_tool("export_vocab", {"format": "json"}))
            self.assertEqual(exp_v["format"], "json")
            self.assertEqual(exp_v["items"][0]["word"], "lacuna")

            rs0 = _tool_payload(await s.call_tool("get_review_settings", {}))
            self.assertIn("daily_highlights", rs0)
            rs1 = _tool_payload(
                await s.call_tool(
                    "update_review_settings",
                    {"daily_highlights": 8, "daily_vocab": 15, "include_external": False},
                )
            )
            self.assertEqual(rs1["daily_highlights"], 8)
            self.assertEqual(rs1["daily_vocab"], 15)
            self.assertFalse(bool(rs1["include_external"]))

            # Kobo config / token / archived tools
            k0 = _tool_payload(await s.call_tool("get_kobo_config", {}))
            self.assertFalse(k0["configured"])
            ktok = _tool_payload(await s.call_tool("create_kobo_token", {"base_url": "https://books.example"}))
            self.assertTrue(ktok["token"].startswith("kobo_"))
            self.assertIn("https://books.example/kobo/", ktok["api_endpoint"])
            kcfg = _tool_payload(
                await s.call_tool(
                    "update_kobo_config",
                    {"shelf_type": "collection", "shelf_id": col_id, "kepub_enabled": False, "enabled": True},
                )
            )
            self.assertEqual(kcfg["shelf_type"], "collection")
            self.assertEqual(kcfg["shelf_id"], col_id)
            self.assertFalse(kcfg["kepub_enabled"])
            with db.conn() as con:
                con.execute(
                    "INSERT INTO kobo_synced_books(user_id, book_id, archived) VALUES(?,?,1)",
                    (u_id, b_epub),
                )
            arch = _tool_payload(await s.call_tool("list_kobo_archived", {}))
            self.assertEqual([a["book_id"] for a in arch], [b_epub])
            rest = _tool_payload(await s.call_tool("restore_kobo_archived", {"book_id": b_epub}))
            self.assertTrue(rest["ok"])
            self.assertEqual(_tool_payload(await s.call_tool("list_kobo_archived", {})), [])
            krev = _tool_payload(await s.call_tool("revoke_kobo_token", {}))
            self.assertTrue(krev["ok"])
            self.assertFalse(_tool_payload(await s.call_tool("get_kobo_config", {}))["configured"])

        asyncio.run(run())


class McpHttpSmokeTests(unittest.TestCase):
    """Concise ASGI smoke test verifying auth gating and streamable-HTTP transport."""

    def test_auth_401_and_streamable_http_round_trip(self):
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        with db.conn() as con:
            pending_id = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('mcppending', ?, 'user', 'pending')",
                (hash_password("secret6"),),
            ).lastrowid
            disabled_id = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('mcpdisabled', ?, 'user', 'disabled')",
                (hash_password("secret6"),),
            ).lastrowid
            revoked_user_id = con.execute(
                "INSERT INTO users(username, password_hash, role, status) "
                "VALUES('mcprevoked', ?, 'user', 'active')",
                (hash_password("secret6"),),
            ).lastrowid

        _, pending_tok = _mk_token(pending_id, "p")
        _, disabled_tok = _mk_token(disabled_id, "d")
        revoked_id, revoked_tok = _mk_token(revoked_user_id, "r")
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens WHERE id=?", (revoked_id,))

        transport = httpx.ASGITransport(app=main.app)

        def asgi_client_factory(headers=None, timeout=None, auth=None):
            return httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers=headers,
                timeout=timeout,
                auth=auth,
            )

        async def run():
            async with mcp_server.mcp.session_manager.run():
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as cx:
                    # Missing token -> 401
                    r_missing = await cx.post("/mcp", json={})
                    self.assertEqual(r_missing.status_code, 401)
                    # Invalid / revoked token -> 401
                    for bad_tok in ("bp_invalid", revoked_tok, pending_tok, disabled_tok):
                        r_bad = await cx.post(
                            "/mcp",
                            json={},
                            headers={"Authorization": f"Bearer {bad_tok}"},
                        )
                        self.assertEqual(r_bad.status_code, 401, f"expected 401 for {bad_tok[:12]}")

                # Full streamable-HTTP round-trip over ASGI
                async with streamablehttp_client(
                    "http://testserver/mcp",
                    headers={"Authorization": f"Bearer {TOKEN}"},
                    httpx_client_factory=asgi_client_factory,
                ) as (r, w, _):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        tools = await s.list_tools()
                        names = {t.name for t in tools.tools}
                        self.assertIn("search_library", names)
                        res = await s.call_tool("search_library", {"query": "MCP"})
                        self.assertFalse(res.isError)
                        self.assertIn("MCP", str(res.content))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
