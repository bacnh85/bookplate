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
) -> tuple[int, str]:
    payload = data if data is not None else f"body-{title}-{owner_id}-{os.urandom(4).hex()}".encode()
    sha = f"sha-{os.urandom(8).hex()}"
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
        self.assertEqual(library.ungroup_book(alice, b2), {"ok": True})
        self.assertEqual(library.get_book(alice["id"], b1)["work_group_id"], None)

        tags = library.list_tags(alice["id"])
        self.assertEqual(tags[0]["tag"].lower(), "sci-fi")
        self.assertEqual(tags[0]["count"], 2)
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


if __name__ == "__main__":
    unittest.main()
