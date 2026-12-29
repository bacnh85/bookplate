#!/usr/bin/env python3
"""Direct domain-layer tests for app.sharing (zero FastAPI dependency).

Run: .venv/bin/python scripts/test_sharing_domain.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-sharing-domain-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"
db.init()

from app import errors, services  # noqa: E402
from app.storage import book_path, cover_path  # noqa: E402


def _reset():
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


def _mk_user(username: str, *, role: str = "user", status: str = "active") -> dict:
    with db.conn() as con:
        uid = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, services.hash_password("secret6"), role, status),
        ).lastrowid
    return {"id": uid, "username": username, "role": role, "status": status}


def _mk_book(title: str, owner_id: int, sha: str, *, with_files: bool = True) -> int:
    if with_files:
        book_path(sha, "epub").write_bytes(b"PK\x03\x04payload-" + title.encode("utf-8"))
        cover_path(sha, "jpg").write_bytes(b"\xff\xd8\xff\xe0cover")
    with db.conn() as con:
        bid = con.execute(
            "INSERT INTO books(sha256, ext, size, title, authors, cover_ext, added_by) "
            "VALUES(?,?,?,?,?,?,?)",
            (sha, "epub", 128, title, "Author", "jpg" if with_files else None, owner_id),
        ).lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


class SharingDomainImportTest(unittest.TestCase):
    def test_no_fastapi_imported_by_sharing(self):
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        code = (
            "import sys; "
            f"sys.path.insert(0, {repo!r}); "
            "import app.sharing; "
            "assert 'fastapi' not in sys.modules, 'fastapi was imported!'; "
            "assert 'app.auth' not in sys.modules, 'app.auth was imported!'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class DirectBookSharesDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")
        self.co = _mk_user("coowner")
        self.outsider = _mk_user("outsider")
        self.admin = _mk_user("admin", role="admin")

    def tearDown(self):
        _reset()

    def test_share_list_coowner_admin_and_revoke_with_pruning(self):
        from app import sharing

        sha = "1" * 64
        bid = _mk_book("Shared Book", self.alice["id"], sha)

        # Non-owner cannot share
        with self.assertRaises(errors.NotFoundError):
            sharing.share_book(self.outsider["id"], bid, "bob")

        # Unknown recipient -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            sharing.share_book(self.alice["id"], bid, "ghost")

        # Owner shares with Bob (case/whitespace insensitive) and is idempotent
        self.assertEqual(sharing.share_book(self.alice["id"], bid, "  BOB "), {"ok": True})
        self.assertEqual(sharing.share_book(self.alice["id"], bid, "bob"), {"ok": True})

        # Owner lists shares
        shares = sharing.list_book_shares(self.alice, bid)
        self.assertEqual([s["username"] for s in shares], ["bob"])

        # Recipient sees book but cannot list/revoke shares (ForbiddenError)
        with self.assertRaises(errors.ForbiddenError):
            sharing.list_book_shares(self.bob, bid)
        with self.assertRaises(errors.ForbiddenError):
            sharing.revoke_book_share(self.bob, bid, self.bob["id"])

        # Outsider gets NotFoundError
        with self.assertRaises(errors.NotFoundError):
            sharing.list_book_shares(self.outsider, bid)
        with self.assertRaises(errors.NotFoundError):
            sharing.revoke_book_share(self.outsider, bid, self.bob["id"])

        # Missing book -> NotFoundError even for admin
        with self.assertRaises(errors.NotFoundError):
            sharing.list_book_shares(self.admin, 999999)
        with self.assertRaises(errors.NotFoundError):
            sharing.revoke_book_share(self.admin, 999999, self.bob["id"])

        # Co-owner isolation: cannot see or revoke Alice's share
        with db.conn() as con:
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.co["id"], bid))
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)", (self.bob["id"], "Bob Col")
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bid))

        self.assertEqual(sharing.list_book_shares(self.co, bid), [])
        with self.assertRaises(errors.NotFoundError):
            sharing.revoke_book_share(self.co, bid, self.bob["id"])

        # Admin sees all shares even without owning
        self.assertEqual([s["username"] for s in sharing.list_book_shares(self.admin, bid)], ["bob"])

        # Revoking share prunes Bob's collection membership
        self.assertEqual(sharing.revoke_book_share(self.alice, bid, self.bob["id"]), {"ok": True})
        self.assertEqual(sharing.list_book_shares(self.alice, bid), [])
        with db.conn() as con:
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                    (cid, bid),
                ).fetchone()
            )
            self.assertIsNone(services.book_visible(con, self.bob["id"], bid))

    def test_revoke_book_share_unlinks_unreferenced_files(self):
        from app import sharing

        sha = "2" * 64
        bid = _mk_book("Orphan Direct Share", self.alice["id"], sha)
        sharing.share_book(self.alice["id"], bid, "bob")

        # Simulate no remaining user_books row (only direct share holds book alive)
        with db.conn() as con:
            con.execute("DELETE FROM user_books WHERE book_id=?", (bid,))

        self.assertTrue(book_path(sha, "epub", mkdir=False).exists())
        self.assertTrue(cover_path(sha, "jpg", mkdir=False).exists())

        sharing.revoke_book_share(self.admin, bid, self.bob["id"])

        with db.conn() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone())
        self.assertFalse(book_path(sha, "epub", mkdir=False).exists())
        self.assertFalse(cover_path(sha, "jpg", mkdir=False).exists())

    def test_share_book_rejects_self_pending_and_disabled(self):
        from app import sharing

        pending = _mk_user("pending_u", status="pending")
        disabled = _mk_user("disabled_u", status="disabled")
        bid = _mk_book("Validated Book", self.alice["id"], "3" * 64)

        with self.assertRaises(errors.ValidationError):
            sharing.share_book(self.alice["id"], bid, "alice")
        with self.assertRaises(errors.ValidationError):
            sharing.share_book(self.alice["id"], bid, "  ALICE ")
        with self.assertRaises(errors.NotFoundError):
            sharing.share_book(self.alice["id"], bid, pending["username"])
        with self.assertRaises(errors.NotFoundError):
            sharing.share_book(self.alice["id"], bid, disabled["username"])
        self.assertEqual(sharing.list_book_shares(self.alice, bid), [])


class CollectionSharesDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")
        self.charlie = _mk_user("charlie")
        self.pending = _mk_user("pending_user", status="pending")

    def tearDown(self):
        _reset()

    def test_collection_share_readonly_edit_validation_and_listing(self):
        from app import sharing

        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "Family"),
            ).lastrowid

        # Non-owner cannot list, share, or revoke
        with self.assertRaises(errors.NotFoundError):
            sharing.list_collection_shares(self.bob["id"], cid)
        with self.assertRaises(errors.NotFoundError):
            sharing.share_collection(self.bob["id"], cid, "charlie")
        with self.assertRaises(errors.NotFoundError):
            sharing.revoke_collection_share(self.bob["id"], cid, self.charlie["id"])

        # Inactive or missing target -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            sharing.share_collection(self.alice["id"], cid, "ghost")
        with self.assertRaises(errors.NotFoundError):
            sharing.share_collection(self.alice["id"], cid, "pending_user")

    def test_leave_collection_share_prunes_orphans_and_validates_recipient(self):
        from app import sharing

        sha = "4" * 64
        bid = _mk_book("Shared Col Book", self.alice["id"], sha)
        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "Alice Shared"),
            ).lastrowid
            con.execute(
                "INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)",
                (cid, bid),
            )
            bob_cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.bob["id"], "Bob Derived"),
            ).lastrowid
            con.execute(
                "INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)",
                (bob_cid, bid),
            )
        sharing.share_collection(self.alice["id"], cid, "bob", can_edit=False)

        # Owner or non-recipient cannot leave
        with self.assertRaises(errors.NotFoundError):
            sharing.leave_collection_share(self.alice["id"], cid)
        with self.assertRaises(errors.NotFoundError):
            sharing.leave_collection_share(self.charlie["id"], cid)

        # Bob leaves shared collection -> membership pruned and Bob loses visibility
        self.assertEqual(sharing.leave_collection_share(self.bob["id"], cid), {"ok": True})
        self.assertEqual(sharing.list_collection_shares(self.alice["id"], cid), [])
        with db.conn() as con:
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                    (bob_cid, bid),
                ).fetchone()
            )
            self.assertIsNone(services.book_visible(con, self.bob["id"], bid))
            # Alice still owns the book
            self.assertIsNotNone(services.book_visible(con, self.alice["id"], bid))

        # Self-share -> ValidationError
        with self.assertRaises(errors.ValidationError):
            sharing.share_collection(self.alice["id"], cid, "alice")

        # Share read-only then upgrade to can_edit=True
        res = sharing.share_collection(self.alice["id"], cid, "  BOB ", can_edit=False)
        self.assertEqual(res["user_id"], self.bob["id"])
        self.assertEqual(res["username"], "bob")
        self.assertFalse(res["can_edit"])

        listed = sharing.list_collection_shares(self.alice["id"], cid)
        self.assertEqual(len(listed), 1)
        self.assertFalse(listed[0]["can_edit"])

        res_up = sharing.share_collection(self.alice["id"], cid, "bob", can_edit=True)
        self.assertTrue(res_up["can_edit"])
        self.assertTrue(sharing.list_collection_shares(self.alice["id"], cid)[0]["can_edit"])

    def test_revoke_collection_share_prunes_downstream_orphans_and_unlinks(self):
        from app import sharing

        sha = "3" * 64
        bid = _mk_book("Orphaned Col Book", self.alice["id"], sha)
        with db.conn() as con:
            c_alice = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "Alice Pack"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (c_alice, bid))
        sharing.share_collection(self.alice["id"], c_alice, "bob", can_edit=False)

        # Bob creates a downstream collection containing bid and shares it with Charlie
        with db.conn() as con:
            c_bob = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.bob["id"], "Bob Pack"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (c_bob, bid))
            c_charlie = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.charlie["id"], "Charlie Pack"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (c_charlie, bid))
        sharing.share_collection(self.bob["id"], c_bob, "charlie", can_edit=False)

        # Remove owner's user_books row so only the shared collection chain keeps bid alive
        with db.conn() as con:
            con.execute("DELETE FROM user_books WHERE book_id=?", (bid,))

        # Revoking non-existent share raises NotFoundError
        with self.assertRaises(errors.NotFoundError):
            sharing.revoke_collection_share(self.alice["id"], c_alice, self.charlie["id"])

        # Revoke Alice->Bob share: prunes Bob & Charlie collections and deletes book + files
        self.assertEqual(
            sharing.revoke_collection_share(self.alice["id"], c_alice, self.bob["id"]),
            {"ok": True},
        )
        with db.conn() as con:
            self.assertEqual(
                con.execute("SELECT COUNT(*) n FROM collection_books WHERE book_id=?", (bid,)).fetchone()["n"],
                0,
            )
            self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone())
        self.assertFalse(book_path(sha, "epub", mkdir=False).exists())
        self.assertFalse(cover_path(sha, "jpg", mkdir=False).exists())


class PublicLinksDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")

    def tearDown(self):
        _reset()

    def test_create_list_validation_password_and_revoke(self):
        from app import sharing

        bid = _mk_book("Linked Book", self.alice["id"], "4" * 64)
        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "Linked Col"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bid))

        # Validation errors
        with self.assertRaises(errors.ValidationError):
            sharing.list_public_links(self.alice["id"], target_type="invalid")
        with self.assertRaises(errors.ValidationError):
            sharing.create_public_link(self.alice["id"], target_type="invalid", target_id=bid)
        with self.assertRaises(errors.ValidationError):
            sharing.create_public_link(self.alice["id"], target_type="book", target_id=bid, max_downloads=0)
        with self.assertRaises(errors.ValidationError):
            sharing.create_public_link(self.alice["id"], target_type="book", target_id=bid, expires_hours=0)
        with self.assertRaises(errors.ValidationError):
            sharing.create_public_link(self.alice["id"], target_type="book", target_id=bid, expires_hours=8761)
        with self.assertRaises(errors.ValidationError) as cm:
            sharing.create_public_link(self.alice["id"], target_type="book", target_id=bid, label="x" * 121)
        self.assertEqual(cm.exception.detail, "label must be at most 120 characters")
        with self.assertRaises(errors.ValidationError) as cm:
            sharing.create_public_link(self.alice["id"], target_type="book", target_id=bid, password="p" * 257)
        self.assertEqual(cm.exception.detail, "password must be at most 256 characters")

        # Ownership checks (even share recipient cannot mint public link)
        sharing.share_book(self.alice["id"], bid, "bob")
        with self.assertRaises(errors.NotFoundError):
            sharing.create_public_link(self.bob["id"], target_type="book", target_id=bid)
        with self.assertRaises(errors.NotFoundError):
            sharing.create_public_link(self.bob["id"], target_type="collection", target_id=cid)

        # Create book link with password
        created = sharing.create_public_link(
            self.alice["id"],
            target_type="book",
            target_id=bid,
            label="  Club Link  ",
            password="open-sesame",
            max_downloads=3,
            expires_hours=24,
        )
        token = created["token"]
        self.assertTrue(token.startswith("sh_"))
        self.assertEqual(created["url"], f"/s/{token}")
        self.assertEqual(created["label"], "Club Link")
        self.assertTrue(created["has_password"])
        self.assertEqual(created["max_downloads"], 3)
        self.assertEqual(created["download_count"], 0)
        self.assertIsNotNone(created["expires_at"])

        # Create collection link too
        col_link = sharing.create_public_link(
            self.alice["id"],
            target_type="collection",
            target_id=cid,
        )

        # List all and filtered (never returns raw token)
        all_links = sharing.list_public_links(self.alice["id"])
        self.assertEqual(len(all_links), 2)
        self.assertNotIn(token, str(all_links))
        self.assertIsNone(all_links[0]["url_path"])

        book_links = sharing.list_public_links(self.alice["id"], target_type="book", target_id=bid)
        self.assertEqual([x["id"] for x in book_links], [created["id"]])

        # Password stored as services hash
        with db.conn() as con:
            link = sharing.resolve_public_link(con, token)
            self.assertTrue(services.verify_password("open-sesame", link["password_hash"]))
            self.assertFalse(services.verify_password("wrong", link["password_hash"]))

        # Revocation enforces ownership and hides link from resolve_public_link
        with self.assertRaises(errors.NotFoundError):
            sharing.revoke_public_link(self.bob["id"], created["id"])
        self.assertEqual(sharing.revoke_public_link(self.alice["id"], created["id"]), {"ok": True})
        # Idempotent re-revoke
        self.assertEqual(sharing.revoke_public_link(self.alice["id"], created["id"]), {"ok": True})
        with db.conn() as con:
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, token)
            # Collection link still active
            self.assertEqual(sharing.resolve_public_link(con, col_link["token"])["id"], col_link["id"])

    def test_resolve_expiry_deleted_target_and_atomic_download_limit(self):
        from app import sharing

        sha1 = "5" * 64
        sha2 = "6" * 64
        bid = _mk_book("Limited", self.alice["id"], sha1)
        other_bid = _mk_book("Other", self.alice["id"], sha2)
        nofile_bid = _mk_book("NoFile", self.alice["id"], "7" * 64, with_files=False)

        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "ColPack"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bid))

        # Empty / unknown token -> NotFoundError
        with db.conn() as con:
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, "")
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, "sh_unknown")

        # Expired link -> GoneError
        exp_link = sharing.create_public_link(
            self.alice["id"], target_type="book", target_id=bid, expires_hours=1
        )
        with db.conn() as con:
            con.execute(
                "UPDATE public_links SET expires_at=datetime('now', '-1 hour') WHERE id=?",
                (exp_link["id"],),
            )
            with self.assertRaises(errors.GoneError) as cm:
                sharing.resolve_public_link(con, exp_link["token"])
            self.assertEqual(cm.exception.detail, "share link expired")

        # Deleted target -> NotFoundError
        del_link = sharing.create_public_link(
            self.alice["id"], target_type="book", target_id=other_bid
        )
        with db.conn() as con:
            con.execute(
                "UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                (self.alice["id"], other_bid),
            )
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, del_link["token"])

        # Missing backing file -> NotFoundError without consuming count
        nf_link = sharing.create_public_link(
            self.alice["id"], target_type="book", target_id=nofile_bid, max_downloads=1
        )
        with db.conn() as con:
            link = sharing.resolve_public_link(con, nf_link["token"])
            with self.assertRaises(errors.NotFoundError):
                sharing.consume_public_link_download(con, link, nofile_bid)
            cnt = con.execute(
                "SELECT download_count FROM public_links WHERE id=?", (nf_link["id"],)
            ).fetchone()["download_count"]
            self.assertEqual(cnt, 0)

        # Atomic max_downloads=1 -> first succeeds, second raises GoneError
        lim_link = sharing.create_public_link(
            self.alice["id"], target_type="book", target_id=bid, max_downloads=1
        )
        with db.conn() as con:
            link = sharing.resolve_public_link(con, lim_link["token"])
            title, books = sharing.target_books_for_link(con, link)
            self.assertEqual(title, "Limited")
            self.assertEqual([b["id"] for b in books], [bid])
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_book_in_link(con, link, other_bid)
            book, path = sharing.consume_public_link_download(con, link, bid)
            self.assertEqual(book["id"], bid)
            self.assertTrue(path.exists())
            with self.assertRaises(errors.GoneError) as cm:
                sharing.consume_public_link_download(con, link, bid)
            self.assertEqual(cm.exception.detail, "Download limit reached")

        # Collection link target_books_for_link & resolve_book_in_link
        col_link = sharing.create_public_link(
            self.alice["id"], target_type="collection", target_id=cid
        )
        with db.conn() as con:
            cl = sharing.resolve_public_link(con, col_link["token"])
            ctitle, cbooks = sharing.target_books_for_link(con, cl)
            self.assertEqual(ctitle, "ColPack")
            self.assertEqual([b["id"] for b in cbooks], [bid])
            self.assertEqual(sharing.resolve_book_in_link(con, cl, bid)["id"], bid)
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_book_in_link(con, cl, other_bid)

    def test_collection_public_link_excludes_non_owned_shared_books(self):
        from app import sharing

        owned_bid = _mk_book("Alice Owned", self.alice["id"], "8" * 64)
        bob_bid = _mk_book("Bob Private Shared", self.bob["id"], "9" * 64)
        sharing.share_book(self.bob["id"], bob_bid, "alice")
        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "Mixed Pack"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, owned_bid))
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bob_bid))

        col_link = sharing.create_public_link(
            self.alice["id"], target_type="collection", target_id=cid
        )
        with db.conn() as con:
            cl = sharing.resolve_public_link(con, col_link["token"])
            _, cbooks = sharing.target_books_for_link(con, cl)
            self.assertEqual([b["id"] for b in cbooks], [owned_bid])
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_book_in_link(con, cl, bob_bid)
            with self.assertRaises(errors.NotFoundError):
                sharing.consume_public_link_download(con, cl, bob_bid)

    def test_resolve_public_link_rejects_disabled_creator(self):
        from app import sharing

        bid = _mk_book("Owner Book", self.alice["id"], "a" * 64)
        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?,?)",
                (self.alice["id"], "Owner Col"),
            ).lastrowid
            con.execute("INSERT INTO collection_books(collection_id, book_id) VALUES(?,?)", (cid, bid))

        book_link = sharing.create_public_link(self.alice["id"], target_type="book", target_id=bid)
        col_link = sharing.create_public_link(self.alice["id"], target_type="collection", target_id=cid)

        with db.conn() as con:
            con.execute("UPDATE users SET status='disabled' WHERE id=?", (self.alice["id"],))
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, book_link["token"])
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, col_link["token"])

            con.execute("UPDATE users SET status='pending' WHERE id=?", (self.alice["id"],))
            with self.assertRaises(errors.NotFoundError):
                sharing.resolve_public_link(con, book_link["token"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
