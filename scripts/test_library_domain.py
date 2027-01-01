#!/usr/bin/env python3
"""Offline domain tests for Ticket 02: app.library below HTTP and MCP.

Tests run directly against an isolated temporary SQLite database and storage
directory with zero FastAPI dependency.

Run: .venv/bin/python scripts/test_library_domain.py
"""
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-library-domain-test-"))
import app.db as db  # noqa: E402
import app.storage as storage  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
storage.BOOKS_DIR = _TMP / "books"
storage.COVERS_DIR = _TMP / "covers"
storage.LINEARIZED_DIR = _TMP / "linearized"
os.environ["BOOKPLATE_ADMIN_USER"] = "libadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"
db.init()

from app import errors, library, services  # noqa: E402


def _mk_user(username: str, role: str = "user") -> dict:
    with db.conn() as con:
        uid = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, services.hash_password("secret6"), role, "active"),
        ).lastrowid
    return {"id": uid, "username": username, "role": role, "status": "active"}


def _mk_epub_bytes(title: str = "Sample EPUB", author: str = "Sample Author") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package version="3.0" xmlns="http://www.idpf.org/2007/opf">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator>'
            '<dc:language>en</dc:language></metadata>'
            '<manifest/><spine/></package>',
        )
    return buf.getvalue()


def _mk_book(
    owner_id: int,
    *,
    title: str = "Test Book",
    authors: str = "Author One",
    ext: str = "epub",
    series: str | None = None,
    series_index: float | None = None,
    year: int | None = None,
    data: bytes | None = None,
    cover_bytes: bytes | None = None,
    cover_ext: str | None = None,
    work_group_id: str | None = None,
    sha: str | None = None,
) -> tuple[int, str]:
    payload = data if data is not None else f"body-{title}-{owner_id}-{os.urandom(4).hex()}".encode()
    sha = sha or f"sha-{os.urandom(8).hex()}"
    p = storage.book_path(sha, ext)
    p.write_bytes(payload)
    c_mtime = None
    if cover_bytes is not None and cover_ext:
        cp = storage.cover_path(sha, cover_ext)
        cp.write_bytes(cover_bytes)
        c_mtime = int(cp.stat().st_mtime)
    with db.conn() as con:
        bid = con.execute(
            """INSERT INTO books(
                 sha256, ext, size, title, norm_title, authors, series, series_index,
                 year, cover_ext, cover_mtime, work_group_id, added_by
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                sha,
                ext,
                len(payload),
                title,
                services.norm_title(title),
                authors,
                series,
                series_index,
                year,
                cover_ext,
                c_mtime,
                work_group_id,
                owner_id,
            ),
        ).lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
    return bid, sha


class LibraryImportIsolationTests(unittest.TestCase):
    def test_library_module_does_not_import_fastapi(self):
        code = (
            "import sys, app.library; "
            "bad = [m for m in sys.modules if m == 'fastapi' or m.startswith('fastapi.')]; "
            "assert not bad, f'unexpected fastapi imports: {bad}'"
        )
        env = os.environ.copy()
        env["BOOKPLATE_DATA"] = str(_TMP)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(pathlib.Path(__file__).resolve().parent.parent),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)


class LibraryShelfTests(unittest.TestCase):
    def test_list_get_and_remove_book(self):
        alice = _mk_user(f"alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"bob-{os.urandom(3).hex()}")

        b1, sha1 = _mk_book(alice["id"], title="Alpha Dune", authors="Frank Herbert", ext="epub")
        b2, _ = _mk_book(alice["id"], title="Beta Dune", authors="Frank Herbert", ext="pdf")
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (alice["id"], b1, "read", 4.0, "sci-fi, classic"),
            )

        rows, total = library.list_books(alice["id"], q="Dune", limit=1, offset=0)
        self.assertEqual(total, 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], b2)

        all_rows, no_total = library.list_books(alice["id"])
        self.assertIsNone(no_total)
        self.assertEqual({r["id"] for r in all_rows}, {b1, b2})
        alpha = next(r for r in all_rows if r["id"] == b1)
        self.assertEqual(alpha["rating"], 4)
        self.assertIs(type(alpha["rating"]), int)

        # Group editions collapses matching work_group_id
        library.group_books(alice, b1, b2)
        grouped, g_total = library.list_books(alice["id"], group_editions=True, limit=10)
        self.assertEqual(g_total, 1)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0]["id"], b1)  # epub wins over pdf
        self.assertEqual([a["id"] for a in grouped[0]["alt_formats"]], [b2])

        # get_book returns alt_formats and ai_enabled
        detail = library.get_book(alice["id"], b1)
        self.assertEqual(detail["id"], b1)
        self.assertIn("ai_enabled", detail)
        self.assertEqual([a["id"] for a in detail["alt_formats"]], [b2])

        # Invisible book raises NotFoundError
        with self.assertRaises(errors.NotFoundError):
            library.get_book(bob["id"], b1)

        # Soft-delete to trash keeps file on disk
        self.assertEqual(library.remove_book(alice["id"], b1, trash=True), {"ok": True})
        self.assertTrue(storage.book_path(sha1, "epub", mkdir=False).exists())
        with self.assertRaises(errors.NotFoundError):
            library.get_book(alice["id"], b1)

        # Hard-delete without purge_trashed raises NotFoundError on trashed book
        with self.assertRaises(errors.NotFoundError):
            library.remove_book(alice["id"], b1, trash=False, purge_trashed=False)

        # Hard-delete with purge_trashed=True purges trashed book and unlinks file
        self.assertEqual(
            library.remove_book(alice["id"], b1, trash=False, purge_trashed=True),
            {"ok": True},
        )
        self.assertFalse(storage.book_path(sha1, "epub", mkdir=False).exists())

    def test_trash_lifecycle_list_restore_purge_empty(self):
        alice = _mk_user(f"trash-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"trash-bob-{os.urandom(3).hex()}")

        b1, sha1 = _mk_book(alice["id"], title="Trash One")
        b2, sha2 = _mk_book(alice["id"], title="Trash Two")
        b3, sha3 = _mk_book(alice["id"], title="Trash Three")

        library.remove_book(alice["id"], b1, trash=True)
        library.remove_book(alice["id"], b2, trash=True)
        library.remove_book(alice["id"], b3, trash=True)

        trashed = library.list_trash(alice["id"])
        self.assertEqual({r["id"] for r in trashed}, {b1, b2, b3})
        self.assertEqual(library.list_trash(bob["id"]), [])

        # Restore b1
        self.assertEqual(library.restore_from_trash(alice["id"], b1), {"ok": True})
        self.assertEqual(library.get_book(alice["id"], b1)["id"], b1)
        with self.assertRaises(errors.NotFoundError):
            library.restore_from_trash(alice["id"], b1)

        # Bob cannot purge Alice's trashed book
        with self.assertRaises(errors.NotFoundError):
            library.purge_from_trash(bob["id"], b2)

        # Alice purges b2
        self.assertEqual(library.purge_from_trash(alice["id"], b2), {"ok": True})
        self.assertFalse(storage.book_path(sha2, "epub", mkdir=False).exists())

        # Empty trash removes remaining b3 and unlinks file
        res = library.empty_trash(alice["id"])
        self.assertEqual(res, {"ok": True, "purged": 1})
        self.assertFalse(storage.book_path(sha3, "epub", mkdir=False).exists())
        self.assertTrue(storage.book_path(sha1, "epub", mkdir=False).exists())
        self.assertEqual(library.list_trash(alice["id"]), [])

    def test_series_authors_work_groups_and_tags(self):
        alice = _mk_user(f"org-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"org-bob-{os.urandom(3).hex()}")

        b1, _ = _mk_book(
            alice["id"],
            title="Foundation",
            authors="Isaac Asimov, Co Author",
            series="Foundation",
            series_index=1,
            year=1951,
            ext="epub",
        )
        b2, _ = _mk_book(
            alice["id"],
            title="Foundation and Empire",
            authors="isaac asimov",
            series="foundation",
            series_index=2,
            year=1952,
            ext="pdf",
        )
        b3, _ = _mk_book(
            alice["id"],
            title="The End of Eternity",
            authors="Isaac Asimov",
            year=1955,
            ext="epub",
        )
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (alice["id"], b1, "read", 5.0, "Sci-Fi, Classic"),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, tags) VALUES(?,?,?,?,?)",
                (alice["id"], b3, "reading", 4.0, "sci-fi"),
            )

        series = library.list_series(alice["id"])
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["count"], 2)
        self.assertEqual([b["id"] for b in series[0]["books"]], [b1, b2])
        self.assertEqual(library.list_series(bob["id"]), [])

        authors = library.list_authors(alice["id"])
        asimov = next(a for a in authors if a["name"].casefold() == "isaac asimov")
        self.assertEqual(asimov["book_count"], 3)
        self.assertEqual(asimov["series_count"], 1)
        self.assertEqual(asimov["read_count"], 1)

        hub = library.get_author_hub(alice["id"], "ISAAC ASIMOV")
        self.assertEqual(hub["stats"]["total"], 3)
        self.assertEqual(hub["stats"]["read"], 1)
        self.assertEqual(hub["stats"]["reading"], 1)
        self.assertEqual(hub["stats"]["avg_rating"], 4.5)
        self.assertEqual(len(hub["series"]), 1)
        self.assertEqual([b["id"] for b in hub["standalone"]], [b3])

        with self.assertRaises(errors.NotFoundError):
            library.get_author_hub(bob["id"], "Isaac Asimov")
        with self.assertRaises(errors.NotFoundError):
            library.get_author_hub(alice["id"], "   ")

        # Group validation and ungroup auto-dissolves singleton group
        with self.assertRaises(errors.ValidationError):
            library.group_books(alice, b1, b1)
        with self.assertRaises(errors.NotFoundError):
            library.group_books(bob, b1, b2)

        grp = library.group_books(alice, b1, b2)
        self.assertEqual({f["id"] for f in grp["formats"]}, {b1, b2})
        # While grouped, synced tag across b1+b2 counts once (+ b3 = 2)
        grouped_tags = library.list_tags(alice["id"])
        self.assertEqual(grouped_tags[0]["tag"].lower(), "sci-fi")
        self.assertEqual(grouped_tags[0]["count"], 2)

        self.assertEqual(library.ungroup_book(alice, b2), {"ok": True})

        # search_library_for_ai escapes % and _ LIKE wildcards
        b_lit, _ = _mk_book(alice["id"], title="Literal Percent", authors="Lit Author", ext="epub")
        b_decoy, _ = _mk_book(alice["id"], title="Decoy Percent", authors="Decoy Author", ext="epub")
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, tags) VALUES(?,?,?)",
                (alice["id"], b_lit, "100%, a_b"),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, tags) VALUES(?,?,?)",
                (alice["id"], b_decoy, "1000, axb"),
            )
        res_pct_ids = {r["id"] for r in library.search_library_for_ai(alice["id"], query="%")}
        self.assertIn(b_lit, res_pct_ids)
        self.assertNotIn(b_decoy, res_pct_ids)
        res_us_ids = {r["id"] for r in library.search_library_for_ai(alice["id"], query="_")}
        self.assertIn(b_lit, res_us_ids)
        self.assertNotIn(b_decoy, res_us_ids)
        self.assertEqual(library.get_book(alice["id"], b1)["work_group_id"], None)

        # After ungrouping, b2 preserves its synced snapshot (ADR 0002) so b1, b2, b3 all carry sci-fi
        tags = library.list_tags(alice["id"])
        self.assertEqual(tags[0]["tag"].lower(), "sci-fi")
        self.assertEqual(tags[0]["count"], 3)
        self.assertEqual(library.list_tags(bob["id"]), [])

    def test_wishlist_crud_and_validation(self):
        alice = _mk_user(f"wl-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"wl-bob-{os.urandom(3).hex()}")

        for bad_kwargs in (
            {"title": "   "},
            {"title": "Valid", "series_index": float("nan")},
            {"title": "Valid", "series_index": float("inf")},
            {"title": "Valid", "series_index": True},
            {"title": "Valid", "cover_url": "javascript:alert(1)"},
            {"title": "Valid", "cover_url": "https://"},
        ):
            with self.assertRaises(errors.ValidationError):
                library.create_wishlist_item(alice["id"], **bad_kwargs)

        item = library.create_wishlist_item(
            alice["id"],
            title="  Hyperion  ",
            authors="  Dan Simmons ",
            isbn="9780553283686",
            series="Hyperion Cantos",
            series_index=1.0,
            cover_url="https://example.com/cover.jpg",
            notes="Must read",
        )
        self.assertEqual(item["title"], "Hyperion")
        self.assertEqual(item["authors"], "Dan Simmons")
        self.assertEqual(item["source"], "manual")
        self.assertEqual(len(library.list_wishlist(alice["id"])), 1)
        self.assertEqual(library.list_wishlist(bob["id"]), [])

        # Update wishlist item (partial fields + validation + isolation)
        updated = library.update_wishlist_item(
            alice["id"],
            item["id"],
            title="  Hyperion (Revised) ",
            series_index=1.5,
            notes="Top priority",
        )
        self.assertEqual(updated["title"], "Hyperion (Revised)")
        self.assertEqual(updated["series_index"], 1.5)
        self.assertEqual(updated["notes"], "Top priority")
        self.assertEqual(updated["authors"], "Dan Simmons")
        with self.assertRaises(errors.NotFoundError):
            library.update_wishlist_item(bob["id"], item["id"], notes="hijack")
        with self.assertRaises(errors.ValidationError):
            library.update_wishlist_item(alice["id"], item["id"], title="   ")

        # Auto-fulfill removes matching items for this user only (via ingestion.ingest_path)
        import asyncio
        from app import ingestion

        bob_item = library.create_wishlist_item(
            bob["id"],
            title="Hyperion",
            authors="Dan Simmons",
            isbn="9780553283686",
            source="store",
        )
        self.assertEqual(bob_item["source"], "store")
        pdf_bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

        async def _fake_meta(_path, _orig):
            return {
                "title": "Hyperion", "authors": "Simmons, Dan", "isbn": "0553283685",
                "language": "en", "categories": "", "description": "", "year": 1989,
                "series": "Hyperion Cantos", "series_index": 1.0, "cover": None, "cover_ext": None,
            }

        asyncio.run(ingestion.ingest_bytes(pdf_bytes, "hyperion.pdf", "upload", alice["id"], metadata_builder=_fake_meta))
        self.assertEqual(library.list_wishlist(alice["id"]), [])
        # Bob's wishlist entry is untouched until Bob acquires the book
        self.assertEqual(len(library.list_wishlist(bob["id"])), 1)
        # Dedup branch also auto-fulfills for Bob
        asyncio.run(ingestion.ingest_bytes(pdf_bytes, "hyperion.pdf", "upload", bob["id"], metadata_builder=_fake_meta))
        self.assertEqual(library.list_wishlist(bob["id"]), [])

        item2 = library.create_wishlist_item(alice["id"], title="Fallback Delete", authors="Someone")
        with self.assertRaises(errors.NotFoundError):
            library.delete_wishlist_item(bob["id"], item2["id"])
        self.assertEqual(library.delete_wishlist_item(alice["id"], item2["id"]), {"ok": True})
        self.assertEqual(library.list_wishlist(alice["id"]), [])

    def test_prepare_book_download_and_filename_sanitization(self):
        self.assertEqual(
            library.sanitize_download_filename("Hello: World / Test?!", "epub"),
            "Hello_ World _ Test.epub",
        )
        self.assertEqual(library.sanitize_download_filename("///", ".pdf"), "book.pdf")
        self.assertEqual(len(library.sanitize_download_filename("a" * 200, "epub")), 120 + 5)
        self.assertEqual(
            library.sanitize_download_filename("My Book", None, default_ext="bin", strict_ext=True),
            "My Book.bin",
        )
        self.assertEqual(
            library.sanitize_download_filename("My Book", ".EPUB!", default_ext="bin", strict_ext=True),
            "My Book.epub",
        )
        self.assertEqual(
            library.sanitize_download_filename("My Book", "!!!", default_ext="bin", strict_ext=True),
            "My Book.bin",
        )

        alice = _mk_user(f"dl-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"dl-bob-{os.urandom(3).hex()}")
        epub_bytes = _mk_epub_bytes(title="Old Title", author="Old Author")
        bid, sha = _mk_book(
            alice["id"],
            title="New Title: Edition 2",
            authors="New Author",
            ext="epub",
            data=epub_bytes,
        )

        # Raw download with title filename
        prep = library.prepare_book_download(alice["id"], bid, embed_meta=False, use_title_filename=True)
        self.assertIsInstance(prep, library.PreparedDownload)
        self.assertEqual(prep.book_id, bid)
        self.assertEqual(prep.ext, "epub")
        self.assertEqual(prep.filename, "New Title_ Edition 2.epub")
        self.assertIsNone(prep.embedded_bytes)
        self.assertEqual(prep.path.read_bytes(), epub_bytes)

        # use_title_filename=False keeps storage basename
        prep_inline = library.prepare_book_download(alice["id"], bid, use_title_filename=False)
        self.assertEqual(prep_inline.filename, f"{sha}.epub")

        # embed_meta=True injects updated title into OPF
        prep_emb = library.prepare_book_download(alice["id"], bid, embed_meta=True)
        self.assertIsNotNone(prep_emb.embedded_bytes)
        with zipfile.ZipFile(io.BytesIO(prep_emb.embedded_bytes)) as zf:
            opf = zf.read("OEBPS/content.opf").decode("utf-8", "ignore")
            self.assertIn("New Title: Edition 2", opf)

        # max_bytes enforced before embedding
        with self.assertRaises(errors.ValidationError):
            library.prepare_book_download(alice["id"], bid, max_bytes=len(epub_bytes) - 1)

        # max_bytes enforced after embedding when embedded archive grows past limit
        big_title_bid, _ = _mk_book(
            alice["id"],
            title="X" * 400,
            authors="Y" * 200,
            ext="epub",
            data=epub_bytes,
            cover_bytes=b"\xff\xd8\xff\xe0" + os.urandom(512) + b"\xff\xd9",
            cover_ext="jpg",
        )
        with self.assertRaises(errors.ValidationError):
            library.prepare_book_download(
                alice["id"],
                big_title_bid,
                embed_meta=True,
                max_bytes=len(epub_bytes),
            )

        # Corrupt EPUB falls back cleanly to embedded_bytes=None
        corrupt_bid, _ = _mk_book(
            alice["id"],
            title="Corrupt EPUB",
            ext="epub",
            data=b"not a real zip file",
        )
        prep_corrupt = library.prepare_book_download(alice["id"], corrupt_bid, embed_meta=True)
        self.assertIsNone(prep_corrupt.embedded_bytes)
        self.assertEqual(prep_corrupt.path.read_bytes(), b"not a real zip file")

        # Invisible book or missing file raises NotFoundError
        with self.assertRaises(errors.NotFoundError):
            library.prepare_book_download(bob["id"], bid)
        prep.path.unlink()
        with self.assertRaises(errors.NotFoundError):
            library.prepare_book_download(alice["id"], bid)

    def test_shelf_owner_can_edit_and_group_after_dedup_and_uploader_purge(self):
        alice = _mk_user(f"own-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"own-bob-{os.urandom(3).hex()}")
        charlie = _mk_user(f"own-charlie-{os.urandom(3).hex()}")
        admin = _mk_user(f"own-admin-{os.urandom(3).hex()}", role="admin")

        b1, _ = _mk_book(alice["id"], title="Shared Orig", ext="epub")
        b2, _ = _mk_book(bob["id"], title="Bob PDF", ext="pdf")
        b3, _ = _mk_book(bob["id"], title="Bob MOBI", ext="mobi")
        b4, _ = _mk_book(alice["id"], title="Alice Other", ext="azw3")
        with db.conn() as con:
            # Bob acquires the same deduplicated file (user_books), Charlie gets direct share only
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (bob["id"], b1))
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (bob["id"], b4))
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (b1, alice["id"], charlie["id"]),
            )
            # Bob is an active Shelf Owner -> allowed
            self.assertEqual(services.editable_book(con, b1, bob)["id"], b1)
            # Direct-share recipient without user_books -> ForbiddenError
            with self.assertRaises(errors.ForbiddenError):
                services.editable_book(con, b1, charlie)
            # Admin with visibility (even without user_books) -> allowed
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (b1, alice["id"], admin["id"]),
            )
            self.assertEqual(services.editable_book(con, b1, admin)["id"], b1)

        # Bob can merge two work groups where Bob is Shelf Owner (even though Alice uploaded b1 & b4)
        library.group_books(bob, b1, b4)
        library.group_books(bob, b2, b3)
        merged = library.group_books(bob, b1, b2)
        self.assertEqual({f["id"] for f in merged["formats"]}, {b1, b2, b3, b4})

        # Alice moves b1 to Trash -> Alice can no longer edit it; Bob still can
        library.remove_book(alice["id"], b1, trash=True)
        with db.conn() as con:
            with self.assertRaises(errors.NotFoundError):
                services.editable_book(con, b1, alice)
            self.assertEqual(services.editable_book(con, b1, bob)["id"], b1)

        # Alice permanently purges b1 -> Bob (sole remaining Shelf Owner) can ungroup b1/b4 cleanly
        library.purge_from_trash(alice["id"], b1)
        library.ungroup_book(bob, b2)
        library.ungroup_book(bob, b3)
        library.ungroup_book(bob, b1)
        with db.conn() as con:
            gids = [
                r["work_group_id"]
                for r in con.execute("SELECT work_group_id FROM books WHERE id IN (?,?)", (b1, b4))
            ]
        self.assertEqual(gids, [None, None])

    def test_trash_preserves_collections_hides_shares_and_vocab_links_and_restores(self):
        from app import collections, notebook

        alice = _mk_user(f"rev-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"rev-bob-{os.urandom(3).hex()}")

        b1, _ = _mk_book(alice["id"], title="Reversible One")
        b2, _ = _mk_book(alice["id"], title="Reversible Two")

        col = collections.create_collection(alice["id"], "Favorites", book_ids=[b1, b2])
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (b1, alice["id"], bob["id"]),
            )
            con.execute(
                "INSERT INTO collection_shares(collection_id, to_user, can_edit) VALUES(?,?,0)",
                (col["id"], bob["id"]),
            )
            con.execute(
                "INSERT INTO vocab_items(user_id, book_id, word, norm_word, definition) VALUES(?,?,?,?,?)",
                (alice["id"], b1, "ephemeral", "ephemeral", "short-lived"),
            )

        # Move b1 to Trash
        library.remove_book(alice["id"], b1, trash=True)

        # collection_books row is preserved in DB
        with db.conn() as con:
            cb = con.execute(
                "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                (col["id"], b1),
            ).fetchone()
            self.assertIsNotNone(cb)

        # Hidden from collection listing/count (both Alice and Bob) and Bob's direct share
        self.assertEqual([b["id"] for b in collections.get_collection(alice["id"], col["id"])["books"]], [b2])
        alice_col = next(c for c in collections.list_collections(alice["id"]) if c["id"] == col["id"])
        self.assertEqual(alice_col["book_count"], 1)
        with self.assertRaises(errors.NotFoundError):
            library.get_book(bob["id"], b1)
        self.assertEqual([b["id"] for b in collections.get_collection(bob["id"], col["id"])["books"]], [b2])

        # Vocabulary item stays present but hides jump link (book_id=None, is_external=True) while trashed
        vocab_trashed = notebook.list_vocab(alice["id"])["items"]
        self.assertEqual(len(vocab_trashed), 1)
        self.assertTrue(vocab_trashed[0]["is_external"])
        self.assertIsNone(vocab_trashed[0]["book_id"])

        # Restore all restores b1 seamlessly into collection, Bob's share, and vocab jump link
        library.remove_book(alice["id"], b2, trash=True)
        res = library.restore_all_from_trash(alice["id"])
        self.assertEqual(res, {"ok": True, "restored": 2})

        self.assertEqual(
            {b["id"] for b in collections.get_collection(alice["id"], col["id"])["books"]},
            {b1, b2},
        )
        self.assertEqual(library.get_book(bob["id"], b1)["id"], b1)
        vocab_restored = notebook.list_vocab(alice["id"])["items"]
        self.assertEqual(vocab_restored[0]["book_id"], b1)
        self.assertFalse(vocab_restored[0]["is_external"])

        # Permanent purge DOES prune collection_books AND outbound direct shares
        library.remove_book(alice["id"], b1, trash=True)
        library.purge_from_trash(alice["id"], b1)
        with db.conn() as con:
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                    (col["id"], b1),
                ).fetchone()
            )
            self.assertIsNone(
                con.execute(
                    "SELECT 1 FROM shares WHERE book_id=? AND from_user=?",
                    (b1, alice["id"]),
                ).fetchone()
            )
        with self.assertRaises(errors.NotFoundError):
            library.get_book(bob["id"], b1)

    def test_hard_delete_and_trash_purge_revoke_outbound_shares_and_prevent_reupload_resurrection(self):
        from app import sharing
        from app.storage import book_path

        alice = _mk_user(f"share-del-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"share-del-bob-{os.urandom(3).hex()}")
        carol = _mk_user(f"share-del-carol-{os.urandom(3).hex()}")

        # 1. Direct hard delete revokes outbound share, cleans unreferenced book + files,
        #    and re-inserting the same sha256 does not resurrect the old share.
        b_hard, sha_hard = _mk_book(alice["id"], title="Hard Deleted Shared Book")
        sharing.share_book(alice["id"], b_hard, bob["username"])
        self.assertEqual(library.get_book(bob["id"], b_hard)["id"], b_hard)

        library.remove_book(alice["id"], b_hard, trash=False)
        with self.assertRaises(errors.NotFoundError):
            library.get_book(bob["id"], b_hard)
        with db.conn() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM shares WHERE book_id=?", (b_hard,)).fetchone())
            self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (b_hard,)).fetchone())
        self.assertFalse(book_path(sha_hard, "epub", mkdir=False).exists())

        # Re-upload with identical sha256 must NOT be visible to Bob.
        b_reup, _ = _mk_book(alice["id"], title="Reuploaded Copy", sha=sha_hard)
        with self.assertRaises(errors.NotFoundError):
            library.get_book(bob["id"], b_reup)

        # 2. Empty Trash revokes outbound shares for trashed books while keeping active books' shares.
        b_trashed, _ = _mk_book(alice["id"], title="Trashed Shared Book")
        b_active, _ = _mk_book(alice["id"], title="Active Shared Book")
        sharing.share_book(alice["id"], b_trashed, bob["username"])
        sharing.share_book(alice["id"], b_active, bob["username"])
        library.remove_book(alice["id"], b_trashed, trash=True)
        res = library.empty_trash(alice["id"])
        self.assertEqual(res["purged"], 1)
        with self.assertRaises(errors.NotFoundError):
            library.get_book(bob["id"], b_trashed)
        self.assertEqual(library.get_book(bob["id"], b_active)["id"], b_active)

        # 3. Multiple owners: Alice deleting her copy does not revoke Carol's copy or Carol's share.
        b_multi, _ = _mk_book(alice["id"], title="Multi Owner Shared Book")
        with db.conn() as con:
            con.execute(
                "INSERT INTO user_books(user_id, book_id) VALUES(?,?)",
                (carol["id"], b_multi),
            )
        sharing.share_book(carol["id"], b_multi, bob["username"])
        library.remove_book(alice["id"], b_multi, trash=False)
        self.assertEqual(library.get_book(carol["id"], b_multi)["id"], b_multi)
        self.assertEqual(library.get_book(bob["id"], b_multi)["id"], b_multi)

    def test_purge_sole_owned_book_demotes_annotations_to_external_clippings(self):
        from app import notebook

        alice = _mk_user(f"demote-alice-{os.urandom(3).hex()}")
        bid, sha = _mk_book(alice["id"], title="Vanishing Classic", authors="Jane Doe")
        with db.conn() as con:
            aid = con.execute(
                """INSERT INTO annotations(user_id, book_id, cfi, text, note, tags)
                   VALUES(?, ?, 'epubcfi(/6/2)', 'Memorable quote', 'my note', 'wisdom')""",
                (alice["id"], bid),
            ).lastrowid

        library.remove_book(alice["id"], bid, trash=True)
        library.purge_from_trash(alice["id"], bid)

        self.assertFalse(storage.book_path(sha, "epub", mkdir=False).exists())
        with db.conn() as con:
            self.assertIsNone(con.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone())
            anno = con.execute("SELECT * FROM annotations WHERE id=?", (aid,)).fetchone()
            self.assertIsNotNone(anno)
            self.assertIsNone(anno["book_id"])
            self.assertEqual(anno["source_title"], "Vanishing Classic")
            self.assertEqual(anno["source_authors"], "Jane Doe")
            self.assertEqual(anno["text"], "Memorable quote")
            self.assertEqual(anno["note"], "my note")
            self.assertEqual(anno["tags"], "wisdom")
        # Appears as external clipping in notebook FTS search by source_title
        found = notebook.list_notebook_highlights(alice["id"], q="Vanishing")["items"]
        self.assertEqual([h["id"] for h in found], [aid])
        self.assertTrue(found[0]["is_external"])

    def test_db_migration_upgrades_annotations_cascade_fk_idempotently(self):
        import sqlite3

        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-mig-"))
        old_data_dir, old_db_path = db.DATA_DIR, db.DB_PATH
        try:
            db.DATA_DIR = tmp_dir
            db.DB_PATH = tmp_dir / "ebook.db"
            con = sqlite3.connect(str(db.DB_PATH))
            con.executescript("""
                CREATE TABLE users(
                  id INTEGER PRIMARY KEY,
                  username TEXT UNIQUE NOT NULL,
                  password_hash TEXT NOT NULL,
                  role TEXT NOT NULL DEFAULT 'user',
                  status TEXT NOT NULL DEFAULT 'active',
                  token_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE books(
                  id INTEGER PRIMARY KEY,
                  sha256 TEXT UNIQUE NOT NULL,
                  ext TEXT NOT NULL,
                  size INTEGER NOT NULL,
                  title TEXT NOT NULL,
                  norm_title TEXT NOT NULL DEFAULT '',
                  authors TEXT NOT NULL DEFAULT '',
                  categories TEXT NOT NULL DEFAULT '',
                  description TEXT NOT NULL DEFAULT '',
                  isbn TEXT NOT NULL DEFAULT '',
                  language TEXT NOT NULL DEFAULT '',
                  year INTEGER,
                  added_by INTEGER REFERENCES users(id),
                  created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE annotations(
                  id INTEGER PRIMARY KEY,
                  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  book_id INTEGER REFERENCES books(id) ON DELETE CASCADE,
                  cfi TEXT NOT NULL,
                  text TEXT NOT NULL DEFAULT '',
                  note TEXT NOT NULL DEFAULT '',
                  color TEXT NOT NULL DEFAULT 'yellow',
                  kind TEXT NOT NULL DEFAULT 'highlight',
                  shared INTEGER NOT NULL DEFAULT 0,
                  tags TEXT NOT NULL DEFAULT '',
                  source_title TEXT NOT NULL DEFAULT '',
                  source_authors TEXT NOT NULL DEFAULT '',
                  source_kind TEXT NOT NULL DEFAULT 'bookplate',
                  source_location TEXT NOT NULL DEFAULT '',
                  dedup_hash TEXT,
                  favorited INTEGER NOT NULL DEFAULT 0,
                  review_state TEXT NOT NULL DEFAULT 'active',
                  review_count INTEGER NOT NULL DEFAULT 0,
                  review_interval_days REAL NOT NULL DEFAULT 1,
                  next_review_at TEXT,
                  last_reviewed_at TEXT,
                  created_at TEXT DEFAULT (datetime('now'))
                );
                INSERT INTO users(id, username, password_hash, role, status) VALUES(1, 'u', 'x:y', 'admin', 'active');
                INSERT INTO books(id, sha256, ext, size, title) VALUES(1, 'aaa', 'epub', 10, 'Legacy Book');
                INSERT INTO annotations(id, user_id, book_id, cfi, text, note, tags, favorited, source_title)
                VALUES(10, 1, 1, 'cfi1', 'Saved text', 'Saved note', 'tag1', 1, 'Prev Title');
            """)
            con.commit()
            con.close()

            db.init()
            db.init()  # idempotent second run

            with db.conn() as c2:
                fks = list(c2.execute("PRAGMA foreign_key_list(annotations)"))
                book_fk = next(fk for fk in fks if fk["table"] == "books" and fk["from"] == "book_id")
                self.assertEqual(book_fk["on_delete"].upper(), "SET NULL")
                row = c2.execute("SELECT * FROM annotations WHERE id=10").fetchone()
                self.assertEqual(row["text"], "Saved text")
                self.assertEqual(row["note"], "Saved note")
                self.assertEqual(row["tags"], "tag1")
                self.assertEqual(row["favorited"], 1)
                self.assertEqual(row["source_title"], "Prev Title")
                idxs = {r[1] for r in c2.execute("PRAGMA index_list(annotations)")}
                self.assertIn("idx_annotations_user_book", idxs)
                self.assertIn("idx_annotations_book_user", idxs)
                self.assertIn("idx_annotations_user_review", idxs)
                self.assertIn("idx_annotations_user_dedup", idxs)
        finally:
            db.DATA_DIR, db.DB_PATH = old_data_dir, old_db_path


class WorkGroupAndAuthorSplittingTests(unittest.TestCase):
    def test_last_first_author_names_not_split(self):
        alice = _mk_user(f"lf-alice-{os.urandom(3).hex()}")
        _mk_book(alice["id"], title="The Hobbit", authors="Tolkien, J.R.R.")
        _mk_book(alice["id"], title="Dune", authors="Herbert, Frank")
        _mk_book(alice["id"], title="Earthsea", authors="Le Guin, Ursula K.")
        _mk_book(alice["id"], title="Collab", authors="Isaac Asimov, Co Author")
        _mk_book(alice["id"], title="Semi", authors="Tolkien, J. R. R.; Martin, George R. R.")

        authors = {a["name"]: a["book_count"] for a in library.list_authors(alice["id"])}
        self.assertEqual(authors.get("Tolkien, J.R.R."), 1)
        self.assertEqual(authors.get("Herbert, Frank"), 1)
        self.assertEqual(authors.get("Le Guin, Ursula K."), 1)
        self.assertEqual(authors.get("Isaac Asimov"), 1)
        self.assertEqual(authors.get("Co Author"), 1)
        self.assertEqual(authors.get("Tolkien, J. R. R."), 1)
        self.assertEqual(authors.get("Martin, George R. R."), 1)
        self.assertNotIn("Tolkien", authors)
        self.assertNotIn("J.R.R.", authors)
        self.assertNotIn("Frank", authors)
        self.assertNotIn("Herbert", authors)

        hub = library.get_author_hub(alice["id"], "Tolkien, J.R.R.")
        self.assertEqual(hub["stats"]["total"], 1)
        self.assertEqual(hub["standalone"][0]["title"], "The Hobbit")

    def test_group_books_merges_journals_and_ungroup_preserves_snapshot(self):
        alice = _mk_user(f"gm-alice-{os.urandom(3).hex()}")
        b_epub, _ = _mk_book(alice["id"], title="Dune", authors="Frank Herbert", ext="epub", series="Dune", series_index=1)
        b_pdf, _ = _mk_book(alice["id"], title="Dune", authors="Frank Herbert", ext="pdf", series="Dune", series_index=1)
        b_other, _ = _mk_book(alice["id"], title="Dune Messiah", authors="Frank Herbert", ext="epub", series="Dune", series_index=2)

        with db.conn() as con:
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, review, tags) VALUES(?,?,?,?,?,?)",
                (alice["id"], b_epub, "want", 4.0, "", "sci-fi"),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, review, tags) VALUES(?,?,?,?,?,?)",
                (alice["id"], b_pdf, "read", None, "Masterpiece", "classic"),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating) VALUES(?,?,?,?)",
                (alice["id"], b_other, "read", 5.0),
            )
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, cfi, pct) VALUES(?,?,?,?)",
                (alice["id"], b_epub, "epubcfi(/6/4)", 40),
            )
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, cfi, pct) VALUES(?,?,?,?)",
                (alice["id"], b_pdf, "page:12", 10),
            )

        library.group_books(alice, b_epub, b_pdf)

        # Both editions now carry merged status/rating/review/tags while progress stays per-file
        d_epub = library.get_book(alice["id"], b_epub)
        d_pdf = library.get_book(alice["id"], b_pdf)
        for d in (d_epub, d_pdf):
            self.assertEqual(d["status"], "read")
            self.assertEqual(d["rating"], 4)
            self.assertIs(type(d["rating"]), int)
            self.assertEqual(d["review"], "Masterpiece")
            self.assertEqual({t.strip().lower() for t in d["tags"].split(",") if t.strip()}, {"sci-fi", "classic"})
        self.assertEqual(d_epub["progress_pct"], 40)
        self.assertEqual(d_pdf["progress_pct"], 10)

        # Series, Authors, and Author Hub deduplicate Work Groups and normalize ratings
        series = library.list_series(alice["id"])
        self.assertEqual(series[0]["count"], 2)
        self.assertEqual([b["id"] for b in series[0]["books"]], [b_epub, b_other])
        self.assertIs(type(series[0]["books"][0]["rating"]), int)
        self.assertEqual(series[0]["books"][0]["rating"], 4)

        authors = library.list_authors(alice["id"])
        fh = next(a for a in authors if a["name"] == "Frank Herbert")
        self.assertEqual(fh["book_count"], 2)
        self.assertEqual(fh["read_count"], 2)

        hub = library.get_author_hub(alice["id"], "Frank Herbert")
        self.assertEqual(hub["stats"]["total"], 2)
        self.assertEqual(hub["stats"]["read"], 2)
        self.assertEqual(hub["stats"]["avg_rating"], 4.5)
        self.assertIs(type(hub["series"][0]["books"][0]["rating"]), int)

        # Unlinking preserves the last synced snapshot on both editions
        library.ungroup_book(alice, b_pdf)
        u_epub = library.get_book(alice["id"], b_epub)
        u_pdf = library.get_book(alice["id"], b_pdf)
        self.assertEqual(u_epub["status"], "read")
        self.assertEqual(u_pdf["status"], "read")
        self.assertEqual(u_pdf["review"], "Masterpiece")
        self.assertEqual(u_epub["rating"], 4)
        self.assertEqual(u_pdf["rating"], 4)


class PersonalTagAndMetadataSearchTests(unittest.TestCase):
    def test_search_matches_personal_tags_reviews_language_year_and_ext_per_user(self):
        from app import reading_activity

        alice = _mk_user(f"srch-alice-{os.urandom(3).hex()}")
        bob = _mk_user(f"srch-bob-{os.urandom(3).hex()}")

        b1, _ = _mk_book(
            alice["id"],
            title="Solaris",
            authors="Stanislaw Lem",
            ext="epub",
            year=1961,
        )
        b2, _ = _mk_book(
            alice["id"],
            title="Blindsight",
            authors="Peter Watts",
            ext="cbz",
            year=2006,
        )
        with db.conn() as con:
            con.execute("UPDATE books SET language='pl' WHERE id=?", (b1,))
            con.execute("UPDATE books SET language='en' WHERE id=?", (b2,))
            # Share b1 with Bob so we can verify per-user privacy of tags/reviews
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (b1, alice["id"], bob["id"]),
            )

        reading_activity.update_book_meta(
            alice["id"],
            b1,
            tags="comfort-read, kosmos",
            review="Hypnotic ocean philosophy",
        )
        reading_activity.update_book_meta(
            bob["id"],
            b1,
            tags="bobtagonly",
            review="Bob private reaction",
        )

        # Search by personal tag
        rows, _ = library.list_books(alice["id"], q="comfort-read")
        self.assertEqual([r["id"] for r in rows], [b1])
        # Search by personal review
        rows, _ = library.list_books(alice["id"], q="hypnotic")
        self.assertEqual([r["id"] for r in rows], [b1])
        # Multi-term search spanning catalog title + personal tag
        rows, _ = library.list_books(alice["id"], q="solaris kosmos")
        self.assertEqual([r["id"] for r in rows], [b1])
        # Per-user privacy: Alice does not see Bob's tag/review and vice versa
        self.assertEqual(library.list_books(bob["id"], q="comfort-read")[0], [])
        self.assertEqual(library.list_books(bob["id"], q="hypnotic")[0], [])
        self.assertEqual(library.list_books(alice["id"], q="bobtagonly")[0], [])
        self.assertEqual([r["id"] for r in library.list_books(bob["id"], q="bobtagonly")[0]], [b1])

        # Search by language, year, format (ext)
        self.assertEqual([r["id"] for r in library.list_books(alice["id"], q="pl")[0]], [b1])
        self.assertEqual([r["id"] for r in library.list_books(alice["id"], q="1961")[0]], [b1])
        self.assertEqual([r["id"] for r in library.list_books(alice["id"], q="cbz")[0]], [b2])
        self.assertEqual([r["id"] for r in library.list_books(alice["id"], q="2006")[0]], [b2])

        # Updating/clearing personal tags stays in sync with search
        reading_activity.update_book_meta(alice["id"], b1, tags="retagged", review="")
        self.assertEqual(library.list_books(alice["id"], q="comfort-read")[0], [])
        self.assertEqual(library.list_books(alice["id"], q="hypnotic")[0], [])
        self.assertEqual([r["id"] for r in library.list_books(alice["id"], q="retagged")[0]], [b1])

    def test_db_migration_upgrades_books_fts_and_backfills_user_book_meta_fts(self):
        import sqlite3

        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-fts-mig-"))
        old_data_dir, old_db_path = db.DATA_DIR, db.DB_PATH
        try:
            db.DATA_DIR = tmp_dir
            db.DB_PATH = tmp_dir / "ebook.db"
            con = sqlite3.connect(str(db.DB_PATH))
            con.executescript("""
                CREATE TABLE users(
                  id INTEGER PRIMARY KEY,
                  username TEXT UNIQUE NOT NULL,
                  password_hash TEXT NOT NULL,
                  role TEXT NOT NULL DEFAULT 'user',
                  status TEXT NOT NULL DEFAULT 'active',
                  token_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE books(
                  id INTEGER PRIMARY KEY,
                  sha256 TEXT UNIQUE NOT NULL,
                  ext TEXT NOT NULL,
                  size INTEGER NOT NULL,
                  title TEXT NOT NULL,
                  norm_title TEXT NOT NULL DEFAULT '',
                  authors TEXT NOT NULL DEFAULT '',
                  categories TEXT NOT NULL DEFAULT '',
                  description TEXT NOT NULL DEFAULT '',
                  isbn TEXT NOT NULL DEFAULT '',
                  language TEXT NOT NULL DEFAULT '',
                  year INTEGER,
                  series TEXT,
                  series_index REAL,
                  added_by INTEGER REFERENCES users(id),
                  created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE user_book_meta(
                  user_id INTEGER NOT NULL,
                  book_id INTEGER NOT NULL,
                  status TEXT,
                  rating REAL,
                  started_at TEXT,
                  finished_at TEXT,
                  review TEXT NOT NULL DEFAULT '',
                  tags TEXT NOT NULL DEFAULT '',
                  reread_count INTEGER NOT NULL DEFAULT 0,
                  updated_at TEXT DEFAULT (datetime('now')),
                  PRIMARY KEY(user_id, book_id)
                );
                CREATE VIRTUAL TABLE books_fts USING fts5(
                  title, authors, categories, isbn, series, description,
                  content='books', content_rowid='id'
                );
                INSERT INTO users(id, username, password_hash, role, status) VALUES(1, 'u', 'x:y', 'admin', 'active');
                INSERT INTO books(id, sha256, ext, size, title, language, year)
                VALUES(1, 'aaa', 'fb2', 10, 'Legacy Solaris', 'vi', 1979);
                INSERT INTO user_book_meta(user_id, book_id, tags, review)
                VALUES(1, 1, 'legacy-tag', 'legacy review note');
            """)
            con.commit()
            con.close()

            db.init()
            db.init()  # idempotent second run

            with db.conn() as c2:
                bcols = {r["name"] for r in c2.execute("PRAGMA table_info(books_fts)")}
                self.assertTrue({"language", "year", "ext"}.issubset(bcols))
                ucols = {r["name"] for r in c2.execute("PRAGMA table_info(user_book_meta_fts)")}
                self.assertTrue({"user_id", "book_id", "tags", "review"}.issubset(ucols))
                self.assertEqual(
                    [r[0] for r in c2.execute("SELECT rowid FROM books_fts WHERE books_fts MATCH 'fb2'")],
                    [1],
                )
                self.assertEqual(
                    [r[0] for r in c2.execute("SELECT rowid FROM books_fts WHERE books_fts MATCH '1979'")],
                    [1],
                )
                self.assertEqual(
                    [r[0] for r in c2.execute("SELECT book_id FROM user_book_meta_fts WHERE user_id=1 AND user_book_meta_fts MATCH '\"legacy-tag\"'")],
                    [1],
                )
        finally:
            db.DATA_DIR, db.DB_PATH = old_data_dir, old_db_path


if __name__ == "__main__":
    unittest.main()
