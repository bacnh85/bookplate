#!/usr/bin/env python3
"""Offline tests for Feature 6: Expiring Public Share Links, Shared Household Collections,
and Book Club Annotations.

Run: .venv/bin/python scripts/test_sharing.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-sharing-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from app import auth, main, services  # noqa: E402
from app.storage import book_path, cover_path  # noqa: E402


def _reset():
    auth.reset_rate_limits()
    with db.conn() as con:
        for tbl in (
            "public_links",
            "collection_shares",
            "collection_books",
            "collections",
            "shares",
            "annotations",
            "user_books",
            "books",
            "users",
        ):
            con.execute(f"DELETE FROM {tbl}")


def _mk_user(username: str, status: str = "active") -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, auth.hash_password("hunter22"), "user", status),
        )
        return cur.lastrowid


def _mk_book(
    title: str,
    owner_id: int,
    sha: str,
    *,
    description: str = "Sample description",
    with_files: bool = True,
) -> int:
    if with_files:
        bp = book_path(sha, "epub")
        bp.write_bytes(b"PK\x03\x04fake-epub-payload-" + title.encode("utf-8", "ignore"))
        cp = cover_path(sha, "jpg")
        cp.write_bytes(b"\xff\xd8\xff\xe0fake-jpg")
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO books(sha256, ext, size, title, authors, description, cover_ext, added_by) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (sha, "epub", 1234, title, "Test Author", description, "jpg" if with_files else None, owner_id),
        )
        bid = cur.lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


class SharingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset()
        self.alice_id = _mk_user("alice")
        self.bob_id = _mk_user("bob")
        self.charlie_id = _mk_user("charlie")
        self.alice_hdrs = {"Authorization": f"Bearer {auth.make_token(self.alice_id)}"}
        self.bob_hdrs = {"Authorization": f"Bearer {auth.make_token(self.bob_id)}"}
        self.charlie_hdrs = {"Authorization": f"Bearer {auth.make_token(self.charlie_id)}"}

    def tearDown(self):
        _reset()

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://testserver",
            follow_redirects=False,
        )

    async def test_public_book_link_xss_cover_download_and_revoke(self):
        evil_title = '<script>alert(1)</script> Book'
        evil_desc = '<img src=x onerror="alert(2)">Desc'
        bid = _mk_book(evil_title, self.alice_id, "1" * 64, description=evil_desc)

        async with self._client() as cx:
            # Non-owner cannot create public link for Alice's book
            r_forbid = await cx.post(
                "/api/public-links",
                headers=self.bob_hdrs,
                json={"target_type": "book", "target_id": bid},
            )
            self.assertEqual(r_forbid.status_code, 404)

            # Non-owner share recipient cannot mint a public link for Alice's book
            await cx.post(f"/api/books/{bid}/share", headers=self.alice_hdrs, json={"username": "bob"})
            r_bob_pub = await cx.post(
                "/api/public-links",
                headers=self.bob_hdrs,
                json={"target_type": "book", "target_id": bid},
            )
            self.assertEqual(r_bob_pub.status_code, 404)

            # Create public link
            r_create = await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "book", "target_id": bid, "label": "Book Club <test>"},
            )
            self.assertEqual(r_create.status_code, 201)
            data = r_create.json()
            token = data["token"]
            self.assertTrue(token.startswith("sh_"))
            self.assertEqual(data["url"], f"/s/{token}")

            # Listing never reconstructs plaintext token
            r_list = await cx.get("/api/public-links", headers=self.alice_hdrs)
            self.assertEqual(r_list.status_code, 200)
            listed = r_list.json()
            self.assertEqual(len(listed), 1)
            self.assertIsNone(listed[0]["url_path"])
            self.assertNotIn(token, str(listed))
            self.assertEqual(listed[0]["token_prefix"], token[:10])

            # Guest landing page (no auth) escapes XSS
            r_page = await cx.get(f"/s/{token}")
            self.assertEqual(r_page.status_code, 200)
            html_body = r_page.text
            self.assertNotIn("<script>alert(1)</script>", html_body)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_body)
            self.assertNotIn('onerror="alert(2)"', html_body)
            self.assertIn("nosniff", r_page.headers.get("x-content-type-options", ""))

            # Cover & download work without auth
            r_cov = await cx.get(f"/s/{token}/cover/{bid}")
            self.assertEqual(r_cov.status_code, 200)
            self.assertEqual(r_cov.headers.get("x-content-type-options"), "nosniff")

            r_dl = await cx.get(f"/s/{token}/download/{bid}")
            self.assertEqual(r_dl.status_code, 200)
            self.assertTrue(r_dl.headers.get("content-disposition", "").startswith("attachment"))
            self.assertEqual(r_dl.headers.get("x-content-type-options"), "nosniff")
            self.assertIn(b"fake-epub-payload-", r_dl.content)

            # Unrelated book returns 404 on this token
            other_bid = _mk_book("Other", self.alice_id, "2" * 64)
            r_other = await cx.get(f"/s/{token}/download/{other_bid}")
            self.assertEqual(r_other.status_code, 404)

            # Revoke link
            r_del = await cx.delete(f"/api/public-links/{data['id']}", headers=self.alice_hdrs)
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual((await cx.get(f"/s/{token}")).status_code, 404)
            self.assertEqual((await cx.get(f"/s/{token}/download/{bid}")).status_code, 404)

    async def test_public_collection_link_and_scoping(self):
        b1 = _mk_book("Col Book 1", self.alice_id, "3" * 64)
        b_out = _mk_book("Outside Book", self.alice_id, "4" * 64)
        async with self._client() as cx:
            c = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Shared Pack"})).json()
            await cx.post(f"/api/collections/{c['id']}/books", headers=self.alice_hdrs, json={"book_id": b1})

            r_link = await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "collection", "target_id": c["id"]},
            )
            self.assertEqual(r_link.status_code, 201)
            tok = r_link.json()["token"]

            r_page = await cx.get(f"/s/{tok}")
            self.assertEqual(r_page.status_code, 200)
            self.assertIn("Shared Pack", r_page.text)
            self.assertIn("Col Book 1", r_page.text)
            self.assertNotIn("Outside Book", r_page.text)

            self.assertEqual((await cx.get(f"/s/{tok}/download/{b1}")).status_code, 200)
            self.assertEqual((await cx.get(f"/s/{tok}/download/{b_out}")).status_code, 404)

    async def test_public_collection_link_cannot_reshare_non_owned_book(self):
        b_alice = _mk_book("Alice Owned", self.alice_id, "4" * 64)
        b_bob = _mk_book("Bob Secret", self.bob_id, "5" * 64)
        async with self._client() as cx:
            await cx.post(f"/api/books/{b_bob}/share", headers=self.bob_hdrs, json={"username": "alice"})
            c = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Re-share Test"})).json()
            await cx.post(f"/api/collections/{c['id']}/books", headers=self.alice_hdrs, json={"book_id": b_alice})
            await cx.post(f"/api/collections/{c['id']}/books", headers=self.alice_hdrs, json={"book_id": b_bob})

            r_link = await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "collection", "target_id": c["id"]},
            )
            self.assertEqual(r_link.status_code, 201)
            tok = r_link.json()["token"]

            r_page = await cx.get(f"/s/{tok}")
            self.assertEqual(r_page.status_code, 200)
            self.assertIn("Alice Owned", r_page.text)
            self.assertNotIn("Bob Secret", r_page.text)
            self.assertEqual((await cx.get(f"/s/{tok}/download/{b_alice}")).status_code, 200)
            self.assertEqual((await cx.get(f"/s/{tok}/download/{b_bob}")).status_code, 404)
            self.assertEqual((await cx.get(f"/s/{tok}/cover/{b_bob}")).status_code, 404)

    async def test_disabled_creator_invalidates_public_links(self):
        b_alice = _mk_book("Alice Active", self.alice_id, "6" * 64)
        async with self._client() as cx:
            c = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Alice Col"})).json()
            await cx.post(f"/api/collections/{c['id']}/books", headers=self.alice_hdrs, json={"book_id": b_alice})
            tok_book = (await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "book", "target_id": b_alice},
            )).json()["token"]
            tok_col = (await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "collection", "target_id": c["id"]},
            )).json()["token"]

            self.assertEqual((await cx.get(f"/s/{tok_book}")).status_code, 200)
            self.assertEqual((await cx.get(f"/s/{tok_col}")).status_code, 200)

            with db.conn() as con:
                con.execute("UPDATE users SET status='disabled' WHERE id=?", (self.alice_id,))

            self.assertEqual((await cx.get(f"/s/{tok_book}")).status_code, 404)
            self.assertEqual((await cx.get(f"/s/{tok_book}/download/{b_alice}")).status_code, 404)
            self.assertEqual((await cx.get(f"/s/{tok_col}")).status_code, 404)
            self.assertEqual((await cx.get(f"/s/{tok_col}/download/{b_alice}")).status_code, 404)

    async def test_expiry_and_atomic_max_downloads(self):
        bid = _mk_book("Limited Book", self.alice_id, "5" * 64)
        async with self._client() as cx:
            # 1. max_downloads = 1
            r1 = await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "book", "target_id": bid, "max_downloads": 1},
            )
            self.assertEqual(r1.status_code, 201)
            tok1 = r1.json()["token"]
            self.assertEqual((await cx.get(f"/s/{tok1}/download/{bid}")).status_code, 200)
            r_over = await cx.get(f"/s/{tok1}/download/{bid}")
            self.assertEqual(r_over.status_code, 410)

            # 2. Expired link returns 410
            r2 = await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "book", "target_id": bid, "expires_hours": 1},
            )
            self.assertEqual(r2.status_code, 201)
            lid2 = r2.json()["id"]
            tok2 = r2.json()["token"]
            with db.conn() as con:
                con.execute("UPDATE public_links SET expires_at=datetime('now', '-1 hour') WHERE id=?", (lid2,))
            self.assertEqual((await cx.get(f"/s/{tok2}")).status_code, 410)
            self.assertEqual((await cx.get(f"/s/{tok2}/download/{bid}")).status_code, 410)

    async def test_password_protected_public_link(self):
        bid = _mk_book("Secret Tome", self.alice_id, "6" * 64)
        async with self._client() as cx:
            r = await cx.post(
                "/api/public-links",
                headers=self.alice_hdrs,
                json={"target_type": "book", "target_id": bid, "password": "open-sesame"},
            )
            self.assertEqual(r.status_code, 201)
            tok = r.json()["token"]
            self.assertTrue(r.json()["has_password"])

            # Without cookie: page prompts for password, download/cover blocked 403
            r_prompt = await cx.get(f"/s/{tok}")
            self.assertEqual(r_prompt.status_code, 200)
            self.assertIn('type="password"', r_prompt.text)
            self.assertNotIn("Secret Tome", r_prompt.text)
            self.assertEqual((await cx.get(f"/s/{tok}/cover/{bid}")).status_code, 403)
            self.assertEqual((await cx.get(f"/s/{tok}/download/{bid}")).status_code, 403)

            # Wrong password -> 403
            r_bad = await cx.post(f"/s/{tok}/unlock", data={"password": "wrong"})
            self.assertEqual(r_bad.status_code, 403)

            # Correct password -> 303 + signed cookie, then access works
            r_ok = await cx.post(f"/s/{tok}/unlock", data={"password": "open-sesame"})
            self.assertEqual(r_ok.status_code, 303)
            self.assertEqual((await cx.get(f"/s/{tok}")).status_code, 200)
            self.assertIn("Secret Tome", (await cx.get(f"/s/{tok}")).text)
            self.assertEqual((await cx.get(f"/s/{tok}/cover/{bid}")).status_code, 200)
            self.assertEqual((await cx.get(f"/s/{tok}/download/{bid}")).status_code, 200)

    async def test_shared_household_collections(self):
        b_alice = _mk_book("Alice Book", self.alice_id, "7" * 64)
        b_bob = _mk_book("Bob Book", self.bob_id, "8" * 64)
        async with self._client() as cx:
            c = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Family Reads"})).json()
            cid = c["id"]
            await cx.post(f"/api/collections/{cid}/books", headers=self.alice_hdrs, json={"book_id": b_alice})

            # Share read-only with Bob
            r_sh = await cx.post(
                f"/api/collections/{cid}/shares",
                headers=self.alice_hdrs,
                json={"username": "bob", "can_edit": False},
            )
            self.assertEqual(r_sh.status_code, 200)
            self.assertFalse(r_sh.json()["can_edit"])

            # Bob sees collection and the book inside it everywhere
            bob_cols = (await cx.get("/api/collections", headers=self.bob_hdrs)).json()
            self.assertEqual(len(bob_cols), 1)
            self.assertEqual(bob_cols[0]["own"], 0)
            self.assertEqual(bob_cols[0]["shared_by"], "alice")
            self.assertEqual(bob_cols[0]["can_edit"], 0)
            self.assertEqual(bob_cols[0]["book_count"], 1)

            bob_col_detail = (await cx.get(f"/api/collections/{cid}", headers=self.bob_hdrs)).json()
            self.assertEqual([b["id"] for b in bob_col_detail["books"]], [b_alice])
            self.assertEqual(bob_col_detail["own"], 0)
            self.assertEqual(bob_col_detail["shared_by"], "alice")

            bob_books = (await cx.get("/api/books", headers=self.bob_hdrs)).json()
            self.assertTrue(any(b["id"] == b_alice for b in bob_books))
            with db.conn() as con:
                self.assertIsNotNone(services.book_visible(con, self.bob_id, b_alice))
                self.assertIsNone(services.book_visible(con, self.charlie_id, b_alice))

            # Read-only Bob cannot mutate collection
            self.assertEqual(
                (await cx.post(f"/api/collections/{cid}/books", headers=self.bob_hdrs, json={"book_id": b_bob})).status_code,
                403,
            )
            self.assertEqual(
                (await cx.delete(f"/api/collections/{cid}/books/{b_alice}", headers=self.bob_hdrs)).status_code,
                403,
            )
            self.assertEqual(
                (await cx.patch(f"/api/collections/{cid}", headers=self.bob_hdrs, json={"name": "Hijack"})).status_code,
                404,
            )
            self.assertEqual(
                (await cx.delete(f"/api/collections/{cid}", headers=self.bob_hdrs)).status_code,
                404,
            )

            # Non-owner Bob cannot delete Alice's book or collection membership
            await cx.delete(f"/api/books/{b_alice}", headers=self.bob_hdrs)
            with db.conn() as con:
                self.assertIsNotNone(con.execute("SELECT 1 FROM books WHERE id=?", (b_alice,)).fetchone())
                self.assertIsNotNone(
                    con.execute("SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?", (cid, b_alice)).fetchone()
                )

            # Charlie (unshared) gets 404
            self.assertEqual((await cx.get(f"/api/collections/{cid}", headers=self.charlie_hdrs)).status_code, 404)

            # Upgrade Bob to can_edit=True
            b_alice2 = _mk_book("Alice Book 2", self.alice_id, "a" * 64)
            r_up = await cx.post(
                f"/api/collections/{cid}/shares",
                headers=self.alice_hdrs,
                json={"username": "bob", "can_edit": True},
            )
            self.assertEqual(r_up.status_code, 200)
            self.assertTrue(r_up.json()["can_edit"])

            # Collaborator cannot add their own private book into Alice's collection (403)
            r_priv_add = await cx.post(
                f"/api/collections/{cid}/books",
                headers=self.bob_hdrs,
                json={"book_id": b_bob},
            )
            self.assertEqual(r_priv_add.status_code, 403)
            r_priv_bulk = await cx.post(
                "/api/books/bulk",
                headers=self.bob_hdrs,
                json={"book_ids": [b_alice2, b_bob], "action": "collection_add", "collection_id": cid},
            )
            self.assertEqual(r_priv_bulk.status_code, 403)

            # Collaborator CAN add & remove books accessible to both collaborator and owner
            await cx.post(f"/api/books/{b_alice2}/share", headers=self.alice_hdrs, json={"username": "bob"})
            self.assertEqual(
                (await cx.post(f"/api/collections/{cid}/books", headers=self.bob_hdrs, json={"book_id": b_alice2})).status_code,
                200,
            )
            self.assertEqual(
                (await cx.delete(f"/api/collections/{cid}/books/{b_alice2}", headers=self.bob_hdrs)).status_code,
                200,
            )

            # Unshare removes Bob's visibility
            self.assertEqual(
                (await cx.delete(f"/api/collections/{cid}/shares/{self.bob_id}", headers=self.alice_hdrs)).status_code,
                200,
            )
            self.assertEqual((await cx.get(f"/api/collections/{cid}", headers=self.bob_hdrs)).status_code, 404)
            with db.conn() as con:
                self.assertIsNone(services.book_visible(con, self.bob_id, b_alice))

    async def test_delete_collection_and_revoke_share_cleanup_orphans(self):
        sha1 = "b" * 64
        sha2 = "c" * 64
        b1 = _mk_book("Orphan Via Col Delete", self.alice_id, sha1)
        b2 = _mk_book("Orphan Via Share Revoke", self.alice_id, sha2)
        async with self._client() as cx:
            c1 = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Col Del"})).json()
            c2 = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Share Rev"})).json()
            await cx.post(f"/api/collections/{c1['id']}/books", headers=self.alice_hdrs, json={"book_id": b1})
            await cx.post(f"/api/collections/{c2['id']}/books", headers=self.alice_hdrs, json={"book_id": b2})
            await cx.post(f"/api/collections/{c1['id']}/shares", headers=self.alice_hdrs, json={"username": "bob"})
            await cx.post(f"/api/collections/{c2['id']}/shares", headers=self.alice_hdrs, json={"username": "bob"})

            # Simulate owner user_books gone while shared collection reference remained
            with db.conn() as con:
                con.execute("DELETE FROM user_books WHERE book_id IN (?,?)", (b1, b2))

            # Deleting c1 cleans up b1 + files
            self.assertEqual((await cx.delete(f"/api/collections/{c1['id']}", headers=self.alice_hdrs)).status_code, 200)
            with db.conn() as con:
                self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (b1,)).fetchone())
            self.assertFalse(book_path(sha1, "epub", mkdir=False).exists())

            # Revoking c2 share cleans up b2 + files (no shares remain on c2)
            self.assertEqual(
                (await cx.delete(f"/api/collections/{c2['id']}/shares/{self.bob_id}", headers=self.alice_hdrs)).status_code,
                200,
            )
            with db.conn() as con:
                self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (b2,)).fetchone())
            self.assertFalse(book_path(sha2, "epub", mkdir=False).exists())

    async def test_recipient_removing_share_preserves_trashed_owner_collection(self):
        bid = _mk_book("Trash Col Preserved", self.alice_id, "d" * 64)
        async with self._client() as cx:
            c = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Alice Keep"})).json()
            await cx.post(f"/api/collections/{c['id']}/books", headers=self.alice_hdrs, json={"book_id": bid})
            await cx.post(f"/api/books/{bid}/share", headers=self.alice_hdrs, json={"username": "bob"})
            # Bob also has a direct copy of the book (e.g. co-owner / recipient before trash)
            with db.conn() as con:
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?, ?)", (self.bob_id, bid))
            # Alice trashes the book (her collection_books row is preserved in Trash)
            self.assertEqual((await cx.delete(f"/api/books/{bid}?trash=1", headers=self.alice_hdrs)).status_code, 200)
            # Bob removes his copy of the book
            self.assertEqual((await cx.delete(f"/api/books/{bid}", headers=self.bob_hdrs)).status_code, 200)
            # Alice's collection_books row must STILL be preserved while book is in Trash
            with db.conn() as con:
                cb = con.execute(
                    "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                    (c["id"], bid),
                ).fetchone()
            self.assertIsNotNone(cb, "Alice's collection membership must survive while book is in Trash")

    async def test_recipient_can_leave_shared_collection(self):
        async with self._client() as cx:
            c = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Leave Me"})).json()
            r = await cx.post(
                f"/api/collections/{c['id']}/shares",
                headers=self.alice_hdrs,
                json={"username": "bob", "can_edit": False},
            )
            self.assertEqual(r.status_code, 200)
            leave = await cx.delete(f"/api/collections/{c['id']}/shares/me", headers=self.bob_hdrs)
            self.assertEqual(leave.status_code, 200)
            self.assertEqual(leave.json(), {"ok": True})
            self.assertEqual((await cx.get(f"/api/collections/{c['id']}", headers=self.bob_hdrs)).status_code, 404)

    async def test_book_club_annotations(self):
        bid = _mk_book("Club Read", self.alice_id, "9" * 64)
        async with self._client() as cx:
            await cx.post(f"/api/books/{bid}/share", headers=self.alice_hdrs, json={"username": "bob"})

            # Alice creates one private and one shared annotation
            r_priv = await cx.post(
                f"/api/books/{bid}/annotations",
                headers=self.alice_hdrs,
                json={"cfi": "epubcfi(/6/2)", "text": "Private quote", "note": "secret", "shared": False},
            )
            self.assertEqual(r_priv.status_code, 201)
            self.assertEqual(r_priv.json()["shared"], 0)

            r_pub = await cx.post(
                f"/api/books/{bid}/annotations",
                headers=self.alice_hdrs,
                json={"cfi": "epubcfi(/6/4)", "text": "Shared quote", "note": "great line", "shared": True},
            )
            self.assertEqual(r_pub.status_code, 201)
            self.assertEqual(r_pub.json()["shared"], 1)
            pub_id = r_pub.json()["id"]

            # Default include_shared=0 hides Alice's shared annotation from Bob
            r_bob_def = await cx.get(f"/api/books/{bid}/annotations", headers=self.bob_hdrs)
            self.assertEqual(r_bob_def.status_code, 200)
            self.assertEqual(r_bob_def.json(), [])

            # include_shared=1 reveals only shared annotations with is_own=False & username
            r_bob_club = await cx.get(f"/api/books/{bid}/annotations?include_shared=1", headers=self.bob_hdrs)
            self.assertEqual(r_bob_club.status_code, 200)
            items = r_bob_club.json()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], pub_id)
            self.assertFalse(items[0]["is_own"])
            self.assertEqual(items[0]["username"], "alice")

            # Bob cannot edit or delete Alice's shared annotation
            self.assertEqual(
                (await cx.patch(f"/api/annotations/{pub_id}", headers=self.bob_hdrs, json={"note": "hack"})).status_code,
                404,
            )
            self.assertEqual((await cx.delete(f"/api/annotations/{pub_id}", headers=self.bob_hdrs)).status_code, 404)

            # Alice toggles shared=False -> hidden from Bob again
            r_unshare = await cx.patch(
                f"/api/annotations/{pub_id}",
                headers=self.alice_hdrs,
                json={"shared": False},
            )
            self.assertEqual(r_unshare.status_code, 200)
            self.assertEqual(r_unshare.json()["shared"], 0)
            self.assertEqual(
                (await cx.get(f"/api/books/{bid}/annotations?include_shared=1", headers=self.bob_hdrs)).json(),
                [],
            )

    async def test_collection_remove_book_prunes_downstream_chain_and_files(self):
        sha = "d" * 64
        bid = _mk_book("Upstream Book", self.alice_id, sha)
        async with self._client() as cx:
            c_alice = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Alice Pack"})).json()
            await cx.post(f"/api/collections/{c_alice['id']}/books", headers=self.alice_hdrs, json={"book_id": bid})
            await cx.post(f"/api/collections/{c_alice['id']}/shares", headers=self.alice_hdrs, json={"username": "bob"})

            c_bob = (await cx.post("/api/collections", headers=self.bob_hdrs, json={"name": "Bob Pack"})).json()
            await cx.post(f"/api/collections/{c_bob['id']}/books", headers=self.bob_hdrs, json={"book_id": bid})
            await cx.post(f"/api/collections/{c_bob['id']}/shares", headers=self.bob_hdrs, json={"username": "charlie"})

            c_charlie = (await cx.post("/api/collections", headers=self.charlie_hdrs, json={"name": "Charlie Pack"})).json()
            await cx.post(f"/api/collections/{c_charlie['id']}/books", headers=self.charlie_hdrs, json={"book_id": bid})

            with db.conn() as con:
                con.execute("DELETE FROM user_books WHERE book_id=?", (bid,))

            r_del = await cx.delete(f"/api/collections/{c_alice['id']}/books/{bid}", headers=self.alice_hdrs)
            self.assertEqual(r_del.status_code, 200)

            with db.conn() as con:
                self.assertEqual(
                    con.execute("SELECT COUNT(*) n FROM collection_books WHERE book_id=?", (bid,)).fetchone()["n"],
                    0,
                )
                self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone())
            self.assertFalse(book_path(sha, "epub", mkdir=False).exists())

    async def test_revoke_book_share_preserves_collection_membership_when_still_visible(self):
        b1 = _mk_book("Dual Visibility", self.alice_id, "e" * 64)
        b2 = _mk_book("Multi Share", self.alice_id, "f" * 64)
        async with self._client() as cx:
            # Case A: Bob has direct share AND shared collection visibility from Alice
            c_alice = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Shared Shelf"})).json()
            await cx.post(f"/api/collections/{c_alice['id']}/books", headers=self.alice_hdrs, json={"book_id": b1})
            await cx.post(f"/api/collections/{c_alice['id']}/shares", headers=self.alice_hdrs, json={"username": "bob"})
            await cx.post(f"/api/books/{b1}/share", headers=self.alice_hdrs, json={"username": "bob"})

            c_bob = (await cx.post("/api/collections", headers=self.bob_hdrs, json={"name": "Bob Keeps"})).json()
            await cx.post(f"/api/collections/{c_bob['id']}/books", headers=self.bob_hdrs, json={"book_id": b1})

            self.assertEqual(
                (await cx.delete(f"/api/books/{b1}/shares/{self.bob_id}", headers=self.alice_hdrs)).status_code,
                200,
            )
            bob_col = (await cx.get(f"/api/collections/{c_bob['id']}", headers=self.bob_hdrs)).json()
            self.assertEqual([b["id"] for b in bob_col["books"]], [b1])

            # Removing from the remaining shared collection now prunes Bob's collection
            self.assertEqual(
                (await cx.delete(f"/api/collections/{c_alice['id']}/books/{b1}", headers=self.alice_hdrs)).status_code,
                200,
            )
            bob_col_after = (await cx.get(f"/api/collections/{c_bob['id']}", headers=self.bob_hdrs)).json()
            self.assertEqual(bob_col_after["books"], [])

            # Case B: Bob also owns b2 (or has another direct share)
            await cx.post(f"/api/books/{b2}/share", headers=self.alice_hdrs, json={"username": "bob"})
            with db.conn() as con:
                con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.bob_id, b2))
            await cx.post(f"/api/collections/{c_bob['id']}/books", headers=self.bob_hdrs, json={"book_id": b2})

            self.assertEqual(
                (await cx.delete(f"/api/books/{b2}/shares/{self.bob_id}", headers=self.alice_hdrs)).status_code,
                200,
            )
            bob_col_b2 = (await cx.get(f"/api/collections/{c_bob['id']}", headers=self.bob_hdrs)).json()
            self.assertEqual([b["id"] for b in bob_col_b2["books"]], [b2])

    async def test_revoke_book_share_preserves_trashed_owner_collection_membership(self):
        bid = _mk_book("Alice Trashed Copy", self.alice_id, "d" * 64)
        with db.conn() as con:
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.bob_id, bid))
        async with self._client() as cx:
            c_alice = (await cx.post("/api/collections", headers=self.alice_hdrs, json={"name": "Alice Shelf"})).json()
            self.assertEqual(
                (await cx.post(f"/api/collections/{c_alice['id']}/books", headers=self.alice_hdrs, json={"book_id": bid})).status_code,
                200,
            )
            # Alice moves her own copy to Trash, then Bob shares the book directly to Alice and revokes it
            self.assertEqual(
                (await cx.delete(f"/api/books/{bid}?trash=1", headers=self.alice_hdrs)).status_code,
                200,
            )
            self.assertEqual(
                (await cx.post(f"/api/books/{bid}/share", headers=self.bob_hdrs, json={"username": "alice"})).status_code,
                200,
            )
            self.assertEqual(
                (await cx.delete(f"/api/books/{bid}/shares/{self.alice_id}", headers=self.bob_hdrs)).status_code,
                200,
            )
            # Restoring Alice's copy from Trash must retain her collection membership
            self.assertEqual(
                (await cx.post(f"/api/trash/{bid}/restore", headers=self.alice_hdrs)).status_code,
                200,
            )
            alice_col = (await cx.get(f"/api/collections/{c_alice['id']}", headers=self.alice_hdrs)).json()
            self.assertEqual([b["id"] for b in alice_col["books"]], [bid])


if __name__ == "__main__":
    unittest.main(verbosity=2)
