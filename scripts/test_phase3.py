#!/usr/bin/env python3
"""Offline tests for Phase 3 backend endpoints and SSE streaming."""
import asyncio
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-phase3-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from app import ai, errors, main, settings, storage  # noqa: E402
from app.auth import hash_password, make_token, session_user, verify_password  # noqa: E402
from app.routers import journal as journal_router  # noqa: E402
from fastapi import BackgroundTasks, HTTPException, Response, UploadFile  # noqa: E402
from starlette.requests import Request  # noqa: E402

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
    b"\x00\x04\x00\x01\xdd\x8d\xb4\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _dummy_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "scheme": "https"})


def mk_user(username: str, pw: str = "secret6", role: str = "user") -> dict:
    with db.conn() as con:
        ph = hash_password(pw) if pw else ""
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, ph, role, "active"))
        return dict(con.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())


class Phase3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.u1 = mk_user("p3_owner")
        cls.u2 = mk_user("p3_other")
        cls.sso = mk_user("p3_sso", pw="")

    def test_password_change_and_token_rotation(self):
        # Short password -> 400
        with self.assertRaises(HTTPException) as cm:
            main.auth_change_password(
                main.ChangePasswordReq(current_password="secret6", new_password="123"),
                _dummy_request(), Response(), self.u1)
        self.assertEqual(cm.exception.status_code, 400)

        # Wrong current password -> 401
        with self.assertRaises(HTTPException) as cm:
            main.auth_change_password(
                main.ChangePasswordReq(current_password="wrong", new_password="newpass6"),
                _dummy_request(), Response(), self.u1)
        self.assertEqual(cm.exception.status_code, 401)

        old_tok = make_token(self.u1["id"], 1)
        resp = Response()
        out = main.auth_change_password(
            main.ChangePasswordReq(current_password="secret6", new_password="newpass6"),
            _dummy_request(), resp, self.u1)
        self.assertEqual(out, {"ok": True})
        # Old token invalidated via token_version increment
        self.assertIsNone(session_user(old_tok))
        # Password updated in DB & fresh cookie issued
        with db.conn() as con:
            row = con.execute("SELECT password_hash, token_version FROM users WHERE id=?", (self.u1["id"],)).fetchone()
        self.assertTrue(verify_password("newpass6", row["password_hash"]))
        self.assertGreaterEqual(row["token_version"], 2)
        self.assertIn("session=", resp.headers.get("set-cookie", ""))

        # Passwordless SSO user can set an initial password without current_password
        out2 = main.auth_change_password(
            main.ChangePasswordReq(current_password="", new_password="firstpw6"),
            _dummy_request(), Response(), self.sso)
        self.assertEqual(out2, {"ok": True})

    def test_custom_cover_upload_and_shares(self):
        sha = "c" * 64
        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                (sha, "epub", 500, "Cover Book", self.u1["id"])).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))

        # Non-owner rejected (404 because not visible yet)
        from app.errors import ForbiddenError, NotFoundError
        uf_svg = UploadFile(filename="x.svg", file=io.BytesIO(b"<svg/>"))
        with self.assertRaises(NotFoundError):
            asyncio.run(main.upload_book_cover(bid, uf_svg, user=self.u2))

        # Share with u2, u2 still cannot upload cover (403)
        main.share_book(bid, main.ShareReq(username="p3_other"), user=self.u1)
        with self.assertRaises(ForbiddenError):
            asyncio.run(main.upload_book_cover(bid, UploadFile(filename="x.png", file=io.BytesIO(_PNG_1X1)), user=self.u2))

        # Owner uploading non-raster (SVG) -> ValidationError (400)
        with self.assertRaises(errors.ValidationError):
            asyncio.run(main.upload_book_cover(bid, UploadFile(filename="x.svg", file=io.BytesIO(b"<svg/>")), user=self.u1))

        # Oversized (>5MB) -> 413
        big = UploadFile(filename="big.png", file=io.BytesIO(b"\x89PNG" + b"0" * (5 * 1024 * 1024 + 10)))
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(main.upload_book_cover(bid, big, user=self.u1))
        self.assertEqual(cm.exception.status_code, 413)

        # Valid PNG upload succeeds
        res = asyncio.run(main.upload_book_cover(bid, UploadFile(filename="ok.png", file=io.BytesIO(_PNG_1X1)), user=self.u1))
        self.assertTrue(res["ok"])
        self.assertEqual(res["cover_ext"], "png")
        self.assertTrue(storage.cover_path(sha, "png", mkdir=False).exists())

        # List & revoke shares
        shares = main.list_book_shares(bid, user=self.u1)
        self.assertEqual([s["username"] for s in shares], ["p3_other"])
        main.revoke_book_share(bid, self.u2["id"], user=self.u1)
        self.assertEqual(main.list_book_shares(bid, user=self.u1), [])

    def test_pagination_and_bulk_actions(self):
        bids = []
        for i in range(4):
            sha = f"{i}" * 64
            storage.book_path(sha, "epub").write_bytes(b"EPUB")
            with db.conn() as con:
                bid = con.execute(
                    "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                    (sha, "epub", 4, f"Bulk {i}", self.u1["id"])).lastrowid
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
                bids.append(bid)

        resp = Response()
        page1 = main.list_books(q="", limit=2, offset=0, response=resp, user=self.u1)
        self.assertEqual(len(page1), 2)
        self.assertGreaterEqual(int(resp.headers["X-Total-Count"]), 4)
        self.assertIn("progress_at", page1[0])

        # Invisible book owned by another user must be skipped by bulk status & delete
        other_sha = "e" * 64
        with db.conn() as con:
            other_bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                (other_sha, "epub", 4, "Hidden Book", self.u2["id"])).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u2["id"], other_bid))

        # Bulk status auto-fills started_at/finished_at, skips invisible, clears status, and schedules scrobbles
        with mock.patch.object(journal_router, "scrobble_to_hardcover") as scrobble:
            bg_reading = BackgroundTasks()
            out = main.bulk_books(
                main.BulkBooksReq(book_ids=[*bids[:2], other_bid], action="status", status="reading"),
                user=self.u1,
                background_tasks=bg_reading,
            )
            self.assertEqual(out, {"ok": True, "affected": 2})
            self.assertEqual(len(bg_reading.tasks), 2)
            self.assertIs(bg_reading.tasks[0].func, scrobble)
            self.assertEqual({t.args[1]["id"] for t in bg_reading.tasks}, set(bids[:2]))
            with db.conn() as con:
                row0 = con.execute(
                    "SELECT status, started_at, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.u1["id"], bids[0]),
                ).fetchone()
            self.assertEqual(row0["status"], "reading")
            self.assertRegex(row0["started_at"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertIsNone(row0["finished_at"])

            bg_read = BackgroundTasks()
            out_read = main.bulk_books(
                main.BulkBooksReq(book_ids=[bids[0]], action="status", status="read"),
                user=self.u1,
                background_tasks=bg_read,
            )
            self.assertEqual(out_read, {"ok": True, "affected": 1})
            self.assertEqual(len(bg_read.tasks), 1)
            with db.conn() as con:
                row_read = con.execute(
                    "SELECT status, finished_at FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.u1["id"], bids[0]),
                ).fetchone()
            self.assertEqual(row_read["status"], "read")
            self.assertRegex(row_read["finished_at"], r"^\d{4}-\d{2}-\d{2}$")

            bg_clr = BackgroundTasks()
            out_clr = main.bulk_books(
                main.BulkBooksReq(book_ids=bids[:1], action="status", status=None),
                user=self.u1,
                background_tasks=bg_clr,
            )
            self.assertEqual(out_clr, {"ok": True, "affected": 1})
            self.assertEqual(len(bg_clr.tasks), 1)
            with db.conn() as con:
                row_clr = con.execute(
                    "SELECT status FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.u1["id"], bids[0]),
                ).fetchone()
            self.assertIsNone(row_clr["status"])

        # Bulk collection add
        cid = main.create_collection(main.CollectionReq(name="BulkCol"), user=self.u1)["id"]
        out_col = main.bulk_books(main.BulkBooksReq(book_ids=bids[:3], action="collection_add", collection_id=cid), user=self.u1)
        self.assertEqual(out_col["affected"], 3)

        # Bulk delete soft-deletes to Trash, preserves collection_books, skips invisible, keeps files on disk
        out_del = main.bulk_books(main.BulkBooksReq(book_ids=[*bids[:2], other_bid], action="delete"), user=self.u1)
        self.assertEqual(out_del, {"ok": True, "affected": 2})
        self.assertTrue(storage.book_path("0" * 64, "epub", mkdir=False).exists())
        self.assertTrue(storage.book_path("1" * 64, "epub", mkdir=False).exists())
        with db.conn() as con:
            col_bids = [
                r["book_id"]
                for r in con.execute("SELECT book_id FROM collection_books WHERE collection_id=?", (cid,))
            ]
            self.assertEqual(set(col_bids), set(bids[:3]))
            trashed = {
                r["book_id"]
                for r in con.execute(
                    "SELECT book_id FROM user_books WHERE user_id=? AND deleted_at IS NOT NULL",
                    (self.u1["id"],),
                )
            }
            self.assertTrue(set(bids[:2]).issubset(trashed))
            self.assertNotIn(bids[2], trashed)
            self.assertIsNotNone(
                con.execute("SELECT 1 FROM user_books WHERE user_id=? AND book_id=?", (self.u2["id"], other_bid)).fetchone()
            )
        # Trashed books are hidden from collection listing
        col_view = main.get_collection(cid, user=self.u1)
        self.assertEqual([b["id"] for b in col_view["books"]], [bids[2]])

    def test_ai_chat_stream_sse_and_fallback(self):
        settings.set("ai.api_key", "sk-test-phase3")
        settings.set("ai.enabled", "1")

        # Fake SSE stream payload
        chunks = [
            b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"world! ```actions\\n[{\\"type\\":\\"refetch_cover\\",\\"book_id\\":7}]\\n```"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]

        class FakeResp:
            status_code = 200
            headers = {"content-type": "text/event-stream"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aiter_lines(self):
                for line in b"".join(chunks).decode().splitlines():
                    yield line

        class FakeClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, *a, **kw):
                return FakeResp()

        async def collect():
            with mock.patch("app.ai.httpx.AsyncClient", FakeClient):
                return [ev async for ev in ai.ai_chat_stream("sys", [{"role": "user", "content": "hi"}], None)]

        evs = asyncio.run(collect())
        done_ev = next(e for e in evs if e.get("done"))
        self.assertEqual(done_ev["reply"], "Hello world!")
        self.assertEqual(done_ev["actions"], [{"type": "refetch_cover", "book_id": 7}])
        deltas = "".join(e["delta"] for e in evs if "delta" in e)
        self.assertNotIn("```actions", deltas)

        # Partial ```actions marker split across chunks must not leak backticks in delta
        split_chunks = [
            b'data: {"choices":[{"delta":{"content":"Answer."}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"```"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"actions\\n[]\\n```"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]

        class SplitResp(FakeResp):
            async def aiter_lines(self):
                for line in b"".join(split_chunks).decode().splitlines():
                    yield line

        class SplitClient(FakeClient):
            def stream(self, *a, **kw):
                return SplitResp()

        async def collect_split():
            with mock.patch("app.ai.httpx.AsyncClient", SplitClient):
                return [ev async for ev in ai.ai_chat_stream("sys", [{"role": "user", "content": "hi"}], None)]

        evs2 = asyncio.run(collect_split())
        deltas2 = "".join(e["delta"] for e in evs2 if "delta" in e)
        self.assertEqual(deltas2, "Answer.")

    def test_cross_owner_shares_idor_meta_clear_annotation_kind_and_define(self):
        adm = mk_user("p3_admin", role="admin")
        co = mk_user("p3_coowner")
        rec = mk_user("p3_recipient")
        sha = "d" * 64
        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, year, series_index, added_by) VALUES(?,?,?,?,?,?,?)",
                (sha, "epub", 100, "Shared Co Book", 2020, 2.0, self.u1["id"])).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (co["id"], bid))
            con.execute("INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)", (bid, self.u1["id"], rec["id"]))
            cid = con.execute("INSERT INTO collections(user_id, name) VALUES(?,?)", (rec["id"], "RecCol")).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bid))

        # Co-owner cannot see or revoke u1's shares
        self.assertEqual(main.list_book_shares(bid, user=co), [])
        with self.assertRaises(errors.NotFoundError):
            main.revoke_book_share(bid, rec["id"], user=co)

        # Admin can see all shares even when not owning the book
        self.assertEqual([s["username"] for s in main.list_book_shares(bid, user=adm)], ["p3_recipient"])

        # Owner revoking share cleans up recipient's collection_books entry too
        main.revoke_book_share(bid, rec["id"], user=self.u1)
        with db.conn() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?", (cid, bid)).fetchone())

        # PATCH book can clear year & series_index to None
        patched = main.update_book(bid, main.BookPatch(year=None, series_index=None), user=self.u1)
        self.assertIsNone(patched["year"])
        self.assertIsNone(patched["series_index"])

        # PATCH annotation updates kind
        anno = main.create_annotation(bid, main.AnnotationReq(cfi="epubcfi(/6/2)", kind="underline", color="under"), user=self.u1)
        anno2 = main.update_annotation(anno["id"], main.AnnotationPatch(color="yellow", kind="highlight"), user=self.u1)
        self.assertEqual(anno2["kind"], "highlight")
        self.assertEqual(anno2["color"], "yellow")

        # GET /api/define validates word and parses meanings via SSRF-pinned fetch
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(main.define_word("123!", user=self.u1))
        self.assertEqual(cm.exception.status_code, 400)
        fake_dict = json.dumps([{"meanings": [{"partOfSpeech": "noun", "definitions": [{"definition": "A test."}]}]}]).encode()
        with mock.patch.object(main, "fetch_bytes", new=mock.AsyncMock(return_value=fake_dict)):
            res = asyncio.run(main.define_word("book", user=self.u1))
            self.assertEqual(res["meanings"], [{"part": "noun", "definition": "A test."}])

    def test_bulk_delete_skips_invisible_and_missing_books(self):
        sha_own = os.urandom(32).hex()
        sha_other = os.urandom(32).hex()
        with db.conn() as con:
            owned_bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                (sha_own, "epub", 10, "Bulk Own", self.u1["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], owned_bid))
            other_bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                (sha_other, "epub", 10, "Bulk Other", self.u2["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u2["id"], other_bid))

        res = main.bulk_books(
            main.BulkBooksReq(book_ids=[owned_bid, other_bid, 999999], action="delete"),
            user=self.u1,
        )
        self.assertEqual(res, {"ok": True, "affected": 1})
        with db.conn() as con:
            owned_ub = con.execute(
                "SELECT deleted_at FROM user_books WHERE user_id=? AND book_id=?",
                (self.u1["id"], owned_bid),
            ).fetchone()
            self.assertIsNotNone(owned_ub["deleted_at"])
            self.assertIsNotNone(con.execute("SELECT 1 FROM books WHERE id=?", (owned_bid,)).fetchone())
            self.assertIsNotNone(con.execute("SELECT 1 FROM books WHERE id=?", (other_bid,)).fetchone())

    def test_bulk_collection_remove_tags_group_and_remetadata(self):
        bids = []
        with db.conn() as con:
            for i in range(3):
                sha = f"b{i}" * 32
                storage.book_path(sha, "epub").write_bytes(b"data")
                bid = con.execute(
                    "INSERT INTO books(sha256, ext, size, title, added_by) VALUES(?,?,?,?,?)",
                    (sha, "epub", 4, f"Bulk Extra {i}", self.u1["id"]),
                ).lastrowid
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.u1["id"], bid))
                bids.append(bid)

        # collection_add + collection_remove
        cid = main.create_collection(main.CollectionReq(name="BulkRmCol"), user=self.u1)["id"]
        main.bulk_books(main.BulkBooksReq(book_ids=bids, action="collection_add", collection_id=cid), user=self.u1)
        out_rm = main.bulk_books(
            main.BulkBooksReq(book_ids=bids[:2], action="collection_remove", collection_id=cid),
            user=self.u1,
        )
        self.assertEqual(out_rm, {"ok": True, "affected": 2})
        with db.conn() as con:
            rem = [r["book_id"] for r in con.execute("SELECT book_id FROM collection_books WHERE collection_id=?", (cid,))]
        self.assertEqual(rem, [bids[2]])

        # tag_add + tag_remove (case-insensitive dedup + removal)
        out_ta = main.bulk_books(
            main.BulkBooksReq(book_ids=bids[:2], action="tag_add", tag="sci-fi, classic"),
            user=self.u1,
        )
        self.assertEqual(out_ta, {"ok": True, "affected": 2})
        out_ta2 = main.bulk_books(
            main.BulkBooksReq(book_ids=[bids[0]], action="tag_add", tag="SCI-FI, favorite"),
            user=self.u1,
        )
        self.assertEqual(out_ta2, {"ok": True, "affected": 1})
        with db.conn() as con:
            t0 = con.execute("SELECT tags FROM user_book_meta WHERE user_id=? AND book_id=?", (self.u1["id"], bids[0])).fetchone()["tags"]
            t1 = con.execute("SELECT tags FROM user_book_meta WHERE user_id=? AND book_id=?", (self.u1["id"], bids[1])).fetchone()["tags"]
        self.assertEqual({t.strip().lower() for t in t0.split(",")}, {"sci-fi", "classic", "favorite"})
        self.assertEqual({t.strip().lower() for t in t1.split(",")}, {"sci-fi", "classic"})

        out_tr = main.bulk_books(
            main.BulkBooksReq(book_ids=bids[:2], action="tag_remove", tag="Classic"),
            user=self.u1,
        )
        self.assertEqual(out_tr, {"ok": True, "affected": 2})
        with db.conn() as con:
            t0r = con.execute("SELECT tags FROM user_book_meta WHERE user_id=? AND book_id=?", (self.u1["id"], bids[0])).fetchone()["tags"]
            t1r = con.execute("SELECT tags FROM user_book_meta WHERE user_id=? AND book_id=?", (self.u1["id"], bids[1])).fetchone()["tags"]
        self.assertEqual({t.strip().lower() for t in t0r.split(",")}, {"sci-fi", "favorite"})
        self.assertEqual({t.strip().lower() for t in t1r.split(",")}, {"sci-fi"})

        # group (link as editions)
        out_grp = main.bulk_books(
            main.BulkBooksReq(book_ids=bids[:2], action="group"),
            user=self.u1,
        )
        self.assertEqual(out_grp, {"ok": True, "affected": 2})
        with db.conn() as con:
            gids = [
                r["work_group_id"]
                for r in con.execute("SELECT work_group_id FROM books WHERE id IN (?,?)", (bids[0], bids[1]))
            ]
        self.assertTrue(gids[0])
        self.assertEqual(gids[0], gids[1])

        # group with fewer than 2 books raises ValidationError (HTTP 400)
        with self.assertRaises(errors.ValidationError):
            main.bulk_books(main.BulkBooksReq(book_ids=[bids[0]], action="group"), user=self.u1)

        # remetadata
        with mock.patch("app.ingestion.remetadata_book", mock.AsyncMock(return_value={"changed": ["description"]})):
            out_re = main.bulk_books(
                main.BulkBooksReq(book_ids=bids[:2], action="remetadata"),
                user=self.u1,
            )
        self.assertEqual(out_re, {"ok": True, "affected": 2})

        # remetadata isolates per-book errors and continues the batch
        async def _flaky_remeta(_user, bid):
            if bid == bids[0]:
                raise RuntimeError("boom on first book")
            return {"changed": ["description"]}

        with mock.patch("app.ingestion.remetadata_book", side_effect=_flaky_remeta):
            out_re_err = main.bulk_books(
                main.BulkBooksReq(book_ids=bids[:2], action="remetadata"),
                user=self.u1,
            )
        self.assertTrue(out_re_err["ok"])
        self.assertEqual(out_re_err["affected"], 1)
        self.assertEqual(len(out_re_err["failed"]), 1)
        self.assertEqual(out_re_err["failed"][0]["book_id"], bids[0])


if __name__ == "__main__":
    unittest.main()
