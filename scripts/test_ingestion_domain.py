#!/usr/bin/env python3
"""Offline unit tests for the transport-agnostic app.ingestion domain module.

Run: .venv/bin/python scripts/test_ingestion_domain.py
"""
import asyncio
import hashlib
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DATA = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-ingestion-test-"))
os.environ["BOOKPLATE_DATA_DIR"] = str(TMP_DATA)

from app import db, errors, metadata, storage, webfetch  # noqa: E402

FAKE_JPG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
FAKE_GIF = b"GIF89a" + b"\x00" * 32
FAKE_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24


def _make_pdf_bytes(tag: str = "one") -> bytes:
    return f"%PDF-1.4\n% bookplate test {tag}\n%%EOF\n".encode("ascii")


def _make_epub_bytes(tag: str = "one") -> bytes:
    return b"PK\x03\x04" + f"epub-payload-{tag}".encode("ascii")


def _write_temp_file(directory: pathlib.Path, name: str, data: bytes) -> pathlib.Path:
    p = directory / name
    p.write_bytes(data)
    return p


class IngestionTestCase(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.conn() as con:
            con.execute("DELETE FROM vocab_items")
            con.execute("DELETE FROM annotations")
            con.execute("DELETE FROM reading_log")
            con.execute("DELETE FROM user_book_meta")
            con.execute("DELETE FROM collection_books")
            con.execute("DELETE FROM collections")
            con.execute("DELETE FROM shares")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users")
            con.execute("INSERT INTO users(id, username, password_hash, role) VALUES(1, 'alice', 'x:y', 'user')")
            con.execute("INSERT INTO users(id, username, password_hash, role) VALUES(2, 'bob', 'x:y', 'user')")
            con.execute("INSERT INTO users(id, username, password_hash, role) VALUES(3, 'admin', 'x:y', 'admin')")
        self.alice = {"id": 1, "username": "alice", "role": "user"}
        self.bob = {"id": 2, "username": "bob", "role": "user"}
        self.admin = {"id": 3, "username": "admin", "role": "admin"}
        self.work_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-ing-work-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def _stub_meta(self, **overrides):
        async def _builder(path: pathlib.Path, orig_name: str) -> dict:
            m = metadata.blank()
            m["title"] = overrides.get("title", "Stub Title")
            m["authors"] = overrides.get("authors", "Stub Author")
            for k, v in overrides.items():
                m[k] = v
            return m
        return _builder


class TestImageKindAndHelpers(IngestionTestCase):
    def test_public_image_kind(self):
        self.assertEqual(metadata.image_kind(FAKE_JPG), "jpg")
        self.assertEqual(metadata.image_kind(FAKE_PNG), "png")
        self.assertEqual(metadata.image_kind(FAKE_GIF), "gif")
        self.assertEqual(metadata.image_kind(FAKE_WEBP), "webp")
        self.assertIsNone(metadata.image_kind(b"not-an-image"))

    def test_tmp_dir_and_max_upload_bytes(self):
        from app import ingestion
        td = ingestion.tmp_dir()
        self.assertEqual(td, db.DATA_DIR / "tmp")
        self.assertTrue(td.is_dir())
        with mock.patch.dict(os.environ, {"BOOKPLATE_MAX_UPLOAD_MB": "42"}):
            self.assertEqual(ingestion.max_upload_bytes(), 42 * 1024 * 1024)

    def test_validate_extension_and_magic(self):
        from app import ingestion
        self.assertEqual(ingestion.validate_extension("Novel.EPUB"), "epub")
        with self.assertRaises(errors.ValidationError):
            ingestion.validate_extension("notes.exe")
        with self.assertRaises(errors.ValidationError):
            ingestion.validate_extension("noext")

        good_pdf = _write_temp_file(self.work_dir, "good.pdf", _make_pdf_bytes("ok"))
        bad_pdf = _write_temp_file(self.work_dir, "bad.pdf", b"plain text not pdf")
        ingestion.validate_file_magic(good_pdf, "pdf")
        with self.assertRaises(ingestion.InvalidFileContentError):
            ingestion.validate_file_magic(bad_pdf, "pdf")

    def test_default_cover_fetcher_uses_webfetch_and_image_kind(self):
        from app import ingestion
        with mock.patch.object(webfetch, "fetch_bytes", mock.AsyncMock(return_value=FAKE_WEBP)) as m:
            got = asyncio.run(ingestion.default_cover_fetcher("  https://img.example/c.webp  "))
        m.assert_awaited_once_with("https://img.example/c.webp", max_bytes=webfetch.MAX_COVER_BYTES)
        self.assertEqual(got, (FAKE_WEBP, "webp"))

        with mock.patch.object(webfetch, "fetch_bytes", mock.AsyncMock(return_value=b"bad")):
            self.assertIsNone(asyncio.run(ingestion.default_cover_fetcher("https://img.example/bad")))


class TestIngestPathAndBytes(IngestionTestCase):
    def test_ingest_path_creates_book_placeholder_cover_and_dedups_with_backfill_and_trash_restore(self):
        from app import ingestion
        raw = _make_pdf_bytes("dedup-1")
        sha = hashlib.sha256(raw).hexdigest()
        md5_hex = hashlib.md5(raw).hexdigest()
        tmp1 = _write_temp_file(self.work_dir, "first.pdf", raw)

        book, dup = asyncio.run(
            ingestion.ingest_path(
                tmp1,
                "first.pdf",
                "upload",
                self.alice["id"],
                metadata_builder=self._stub_meta(title="Dune", authors="Frank Herbert"),
            )
        )
        self.assertFalse(dup)
        self.assertEqual(book["sha256"], sha)
        self.assertEqual(book["md5"], md5_hex)
        self.assertEqual(book["cover_ext"], "svg")
        self.assertTrue(storage.book_path(sha, "pdf", mkdir=False).exists())
        self.assertTrue(storage.cover_path(sha, "svg", mkdir=False).exists())

        # Soft-delete to Trash and blank md5 to verify backfill + Trash restore on re-ingest
        with db.conn() as con:
            con.execute("UPDATE books SET md5='' WHERE id=?", (book["id"],))
            con.execute(
                "UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                (self.alice["id"], book["id"]),
            )

        tmp2 = _write_temp_file(self.work_dir, "second.pdf", raw)
        book2, dup2, restored2 = asyncio.run(
            ingestion.ingest_path_with_status(
                tmp2,
                "second.pdf",
                "zlibrary",
                self.alice["id"],
                store_id="zlib-123",
                metadata_builder=self._stub_meta(title="Should Not Run"),
            )
        )
        self.assertTrue(dup2)
        self.assertTrue(restored2)
        self.assertEqual(book2["id"], book["id"])
        self.assertEqual(book2["md5"], md5_hex)
        self.assertEqual(book2["zlib_id"], "zlib-123")
        with db.conn() as con:
            ub = con.execute(
                "SELECT deleted_at FROM user_books WHERE user_id=? AND book_id=?",
                (self.alice["id"], book["id"]),
            ).fetchone()
        self.assertIsNone(ub["deleted_at"])

        # Re-ingesting while already active reports dup=True, restored=False
        tmp3 = _write_temp_file(self.work_dir, "third.pdf", raw)
        _, dup3, restored3 = asyncio.run(
            ingestion.ingest_path_with_status(
                tmp3,
                "third.pdf",
                "upload",
                self.alice["id"],
                metadata_builder=self._stub_meta(title="Should Not Run"),
            )
        )
        self.assertTrue(dup3)
        self.assertFalse(restored3)

    def test_ingest_path_merges_fallback_metadata_and_fetches_cover(self):
        from app import ingestion
        raw = _make_pdf_bytes("fallback-bytes")
        tmp = _write_temp_file(self.work_dir, "fb.pdf", raw)
        cover_fetcher = mock.AsyncMock(return_value=(FAKE_PNG, "png"))
        fallback = {
            "name": "Fallback Name",
            "authors": "FB Author",
            "categories": "Fiction - Science Fiction",
            "description": "Long blurb",
            "isbn": "9781234567890" + "9" * 40,
            "language": "English" + "x" * 80,
            "year": "Published in 1965 edition",
            "cover": "https://mirror.example/cover.png",
            "cover_bytes": FAKE_JPG,
            "cover_ext": "jpg",
        }
        book, dup = asyncio.run(
            ingestion.ingest_path(
                tmp,
                "fb.pdf",
                "libgen",
                self.alice["id"],
                fallback=fallback,
                metadata_builder=self._stub_meta(title="Unknown title", authors=""),
                cover_fetcher=cover_fetcher,
            )
        )
        self.assertFalse(dup)
        cover_fetcher.assert_awaited_once_with("https://mirror.example/cover.png")
        self.assertEqual(book["title"], "Fallback Name")
        self.assertEqual(book["authors"], "FB Author")
        self.assertEqual(book["categories"], "Science Fiction")
        self.assertEqual(book["description"], "Long blurb")
        self.assertEqual(len(book["isbn"]), 32)
        self.assertEqual(len(book["language"]), 64)
        self.assertEqual(book["year"], 1965)
        self.assertEqual(book["cover_ext"], "png")
        self.assertEqual(
            storage.cover_path(book["sha256"], "png", mkdir=False).read_bytes(),
            FAKE_PNG,
        )

    def test_ingest_bytes_uses_injectable_cover_fetcher_and_validates(self):
        from app import ingestion
        with self.assertRaises(errors.ValidationError):
            asyncio.run(ingestion.ingest_bytes(b"not-a-pdf", "bad.pdf", "mcp", self.alice["id"]))
        with self.assertRaises(errors.ValidationError):
            asyncio.run(
                ingestion.ingest_bytes(
                    _make_pdf_bytes("bad-ext"),
                    "book.bin",
                    "mcp",
                    self.alice["id"],
                    ext="exe",
                )
            )

        cover_fetcher = mock.AsyncMock(return_value=(FAKE_PNG, "png"))
        book, dup = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("bytes-ok"),
                "remote-book",
                "mcp",
                self.alice["id"],
                ext="pdf",
                fallback={"cover": "https://covers.example/pic.png"},
                metadata_builder=self._stub_meta(title="Bytes Book", authors="Writer"),
                cover_fetcher=cover_fetcher,
            )
        )
        self.assertFalse(dup)
        cover_fetcher.assert_awaited_once_with("https://covers.example/pic.png")
        self.assertEqual(book["cover_ext"], "png")
        self.assertEqual(
            storage.cover_path(book["sha256"], "png", mkdir=False).read_bytes(),
            FAKE_PNG,
        )

    def test_ingest_path_rolls_back_disk_files_on_db_error(self):
        from app import ingestion
        raw = _make_pdf_bytes("rollback-1")
        sha = hashlib.sha256(raw).hexdigest()
        tmp = _write_temp_file(self.work_dir, "rb.pdf", raw)

        real_conn = db.conn
        calls = 0

        def failing_conn():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("boom on insert")
            return real_conn()

        with mock.patch.object(db, "conn", side_effect=failing_conn):
            with self.assertRaisesRegex(RuntimeError, "boom on insert"):
                asyncio.run(
                    ingestion.ingest_path(
                        tmp,
                        "rb.pdf",
                        "upload",
                        self.alice["id"],
                        metadata_builder=self._stub_meta(title="Rollback", cover=FAKE_JPG, cover_ext="jpg"),
                    )
                )

        self.assertFalse(storage.book_path(sha, "pdf", mkdir=False).exists())
        self.assertFalse(storage.cover_path(sha, "jpg", mkdir=False).exists())

    def test_ingest_path_rolls_back_book_file_on_persist_cover_error(self):
        from app import ingestion
        raw = _make_pdf_bytes("rollback-cover-err")
        sha = hashlib.sha256(raw).hexdigest()
        tmp = _write_temp_file(self.work_dir, "rb-cov.pdf", raw)

        with mock.patch.object(ingestion, "persist_cover_bytes", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                asyncio.run(
                    ingestion.ingest_path(
                        tmp,
                        "rb-cov.pdf",
                        "upload",
                        self.alice["id"],
                        metadata_builder=self._stub_meta(title="Cover Boom", cover=FAKE_JPG, cover_ext="jpg"),
                    )
                )

        self.assertFalse(storage.book_path(sha, "pdf", mkdir=False).exists())

    def test_ingest_path_recovers_from_integrity_error_race(self):
        from app import ingestion
        raw = _make_pdf_bytes("race-1")
        sha = hashlib.sha256(raw).hexdigest()
        md5_hex = hashlib.md5(raw).hexdigest()
        tmp = _write_temp_file(self.work_dir, "race.pdf", raw)

        # Pre-insert an existing book row to simulate a racing writer committing first.
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, md5, ext, size, title, norm_title, source, added_by) "
                "VALUES(?, '', 'pdf', ?, 'Existing Race', 'existing race', 'upload', ?)",
                (sha, len(raw), self.bob["id"]),
            )
            existing_id = cur.lastrowid

        class _ProxyCon:
            def __init__(self, real):
                self._real = real
                self._first_insert = True

            def execute(self, sql, params=()):
                if self._first_insert and sql.lstrip().startswith("INSERT INTO books"):
                    self._first_insert = False
                    raise sqlite3.IntegrityError("UNIQUE constraint failed: books.sha256")
                return self._real.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._real, name)

        from contextlib import contextmanager

        real_conn = db.conn
        calls = 0

        @contextmanager
        def racing_conn():
            nonlocal calls
            calls += 1
            with real_conn() as con:
                if calls == 1:
                    # Simulate first SELECT missing the row before the racing commit.
                    class _MissSelect:
                        def execute(self, sql, params=()):
                            if "SELECT * FROM books WHERE sha256=?" in sql:
                                class _Empty:
                                    def fetchone(self):
                                        return None
                                return _Empty()
                            return con.execute(sql, params)
                    yield _MissSelect()
                else:
                    yield _ProxyCon(con)

        with mock.patch.object(db, "conn", side_effect=racing_conn):
            book, dup = asyncio.run(
                ingestion.ingest_path(
                    tmp,
                    "race.pdf",
                    "zlibrary",
                    self.alice["id"],
                    store_id="race-zlib-9",
                    metadata_builder=self._stub_meta(title="Race New"),
                )
            )

        self.assertTrue(dup)
        self.assertEqual(book["id"], existing_id)
        self.assertEqual(book["md5"], md5_hex)
        self.assertEqual(book["zlib_id"], "race-zlib-9")
        # Disk file created by this writer stays intact because book exists.
        self.assertTrue(storage.book_path(sha, "pdf", mkdir=False).exists())
        with db.conn() as con:
            ub = con.execute(
                "SELECT deleted_at FROM user_books WHERE user_id=? AND book_id=?",
                (self.alice["id"], existing_id),
            ).fetchone()
        self.assertIsNotNone(ub)
        self.assertIsNone(ub["deleted_at"])


class TestSimilarAndReplacement(IngestionTestCase):
    def test_find_similar_books_scopes_to_visible_and_normalized_title(self):
        from app import ingestion
        b1, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("sim-1"), "dune1.pdf", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(title="Dune (Illustrated)"),
            )
        )
        b2, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_epub_bytes("sim-2"), "dune2.epub", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(title="dune!"),
            )
        )
        # Bob's private book with same title must not leak to Alice
        asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("sim-3"), "dune3.pdf", "upload", self.bob["id"],
                metadata_builder=self._stub_meta(title="Dune"),
            )
        )
        sims = ingestion.find_similar_books(self.alice["id"], b1["id"], "Dune (Anniversary)")
        self.assertEqual([s["id"] for s in sims], [b2["id"]])
        self.assertEqual(ingestion.find_similar_books(self.alice["id"], b1["id"], "()"), [])

    def test_ensure_owned_book_rejects_missing_other_user_and_trashed(self):
        from app import ingestion
        b1, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("own-1"), "own.pdf", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(title="Owned"),
            )
        )
        ingestion.ensure_owned_book(self.alice["id"], b1["id"])
        with self.assertRaises(errors.NotFoundError):
            ingestion.ensure_owned_book(self.bob["id"], b1["id"])
        with self.assertRaises(errors.NotFoundError):
            ingestion.ensure_owned_book(self.alice["id"], 999999)
        with db.conn() as con:
            con.execute(
                "UPDATE user_books SET deleted_at=datetime('now') WHERE user_id=? AND book_id=?",
                (self.alice["id"], b1["id"]),
            )
        with self.assertRaises(errors.NotFoundError):
            ingestion.ensure_owned_book(self.alice["id"], b1["id"])

    def test_migrate_and_trash_replaced_book_merges_all_tables_and_trashes_old(self):
        from app import ingestion
        old_b, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("rep-old"), "old.pdf", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(title="Old Edition"),
            )
        )
        new_b, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_epub_bytes("rep-new"), "new.epub", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(title="New Edition"),
            )
        )
        with db.conn() as con:
            cid = con.execute(
                "INSERT INTO collections(user_id, name) VALUES(?, 'Favorites')",
                (self.alice["id"],),
            ).lastrowid
            con.execute(
                "INSERT INTO collection_books(collection_id, book_id) VALUES(?, ?)",
                (cid, old_b["id"]),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, review, tags, reread_count) "
                "VALUES(?, ?, 'reading', 4.5, 'old review', 'sci-fi', 2)",
                (self.alice["id"], old_b["id"]),
            )
            con.execute(
                "INSERT INTO user_book_meta(user_id, book_id, status, rating, review, tags, reread_count) "
                "VALUES(?, ?, NULL, NULL, 'keep new review', '', 1)",
                (self.alice["id"], new_b["id"]),
            )
            con.execute(
                "INSERT INTO reading_log(user_id, book_id, finished_at) VALUES(?, ?, '2025-01-01')",
                (self.alice["id"], old_b["id"]),
            )
            con.execute(
                "INSERT INTO annotations(user_id, book_id, kind, cfi, text) VALUES(?, ?, 'highlight', 'epubcfi(/1)', 'quote')",
                (self.alice["id"], old_b["id"]),
            )
            con.execute(
                "INSERT INTO vocab_items(user_id, book_id, word, norm_word, definition) VALUES(?, ?, 'spice', 'spice', 'melange')",
                (self.alice["id"], old_b["id"]),
            )
            unlinks = ingestion.migrate_and_trash_replaced_book(con, self.alice["id"], old_b["id"], new_b["id"])
        self.assertEqual(unlinks, [])
        with db.conn() as con:
            self.assertIsNotNone(
                con.execute(
                    "SELECT 1 FROM collection_books WHERE collection_id=? AND book_id=?",
                    (cid, new_b["id"]),
                ).fetchone()
            )
            meta = dict(
                con.execute(
                    "SELECT * FROM user_book_meta WHERE user_id=? AND book_id=?",
                    (self.alice["id"], new_b["id"]),
                ).fetchone()
            )
            self.assertEqual(meta["status"], "reading")
            self.assertEqual(meta["rating"], 4.5)
            self.assertEqual(meta["review"], "keep new review")
            self.assertEqual(meta["tags"], "sci-fi")
            self.assertEqual(meta["reread_count"], 3)
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM reading_log WHERE book_id=?", (new_b["id"],)).fetchone()[0],
                1,
            )
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM annotations WHERE book_id=?", (new_b["id"],)).fetchone()[0],
                1,
            )
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM vocab_items WHERE book_id=?", (new_b["id"],)).fetchone()[0],
                1,
            )
            old_ub = con.execute(
                "SELECT deleted_at FROM user_books WHERE user_id=? AND book_id=?",
                (self.alice["id"], old_b["id"]),
            ).fetchone()
            self.assertIsNotNone(old_ub["deleted_at"])

        self.assertIsNone(ingestion.replace_existing_book(self.alice["id"], new_b["id"], new_b["id"]))

    def test_migrate_and_trash_replaced_book_is_lossless(self):
        from app import ingestion, services

        old_b, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("lossless-old"), "old.pdf", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(
                    title="Curated Title",
                    authors="Curated Author",
                    description="Custom blurb",
                    series="Dune Saga",
                    series_index=1.0,
                    year=1965,
                ),
            )
        )
        new_b, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_epub_bytes("lossless-new"), "new.epub", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(
                    title="Extracted Garbage Title",
                    authors="",
                    description="",
                ),
            )
        )
        # Write a custom PNG cover on old_b and lock title + cover
        custom_cp = storage.cover_path(old_b["sha256"], "png")
        custom_cp.write_bytes(FAKE_PNG)
        with db.conn() as con:
            con.execute(
                "UPDATE books SET locked_fields=?, work_group_id=?, cover_ext='png', cover_color='#112233', cover_mtime=123 WHERE id=?",
                ('["title","cover"]', "grp-abc", old_b["id"]),
            )
            con.execute(
                "INSERT INTO reading_progress(user_id, book_id, cfi, pct, updated_at) VALUES(?, ?, 'epubcfi(/4)', 62, '2026-01-10 12:00:00')",
                (self.alice["id"], old_b["id"]),
            )
            con.execute(
                "INSERT INTO reading_sessions(user_id, book_id, pct_from, pct_to, minutes) VALUES(?, ?, 10, 62, 45.0)",
                (self.alice["id"], old_b["id"]),
            )
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?, ?, ?)",
                (old_b["id"], self.alice["id"], self.bob["id"]),
            )
            con.execute(
                "INSERT INTO public_links(token_hash, token_prefix, user_id, target_type, target_id, label) "
                "VALUES('hash-rep-1', 'pref', ?, 'book', ?, 'My Link')",
                (self.alice["id"], old_b["id"]),
            )
            unlinks, summary = ingestion.migrate_and_trash_replaced_book_with_summary(
                con, self.alice["id"], old_b["id"], new_b["id"]
            )
        for p in unlinks:
            p.unlink(missing_ok=True)

        self.assertGreaterEqual(summary["progress"], 1)
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["shares"], 1)
        self.assertEqual(summary["public_links"], 1)
        self.assertTrue(summary["cover"])
        self.assertTrue(summary["work_group"])

        with db.conn() as con:
            rp = con.execute(
                "SELECT * FROM reading_progress WHERE user_id=? AND book_id=?",
                (self.alice["id"], new_b["id"]),
            ).fetchone()
            self.assertEqual(rp["pct"], 62)
            self.assertEqual(rp["cfi"], "epubcfi(/4)")
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM reading_sessions WHERE user_id=? AND book_id=?", (self.alice["id"], new_b["id"])).fetchone()[0],
                1,
            )
            self.assertIsNotNone(
                con.execute("SELECT 1 FROM shares WHERE book_id=? AND from_user=? AND to_user=?", (new_b["id"], self.alice["id"], self.bob["id"])).fetchone()
            )
            self.assertIsNone(
                con.execute("SELECT 1 FROM shares WHERE book_id=? AND from_user=? AND to_user=?", (old_b["id"], self.alice["id"], self.bob["id"])).fetchone()
            )
            pl = con.execute("SELECT target_id FROM public_links WHERE token_hash='hash-rep-1'").fetchone()
            self.assertEqual(pl["target_id"], new_b["id"])
            nb = dict(con.execute("SELECT * FROM books WHERE id=?", (new_b["id"],)).fetchone())
            self.assertEqual(nb["title"], "Curated Title")
            self.assertEqual(nb["norm_title"], services.norm_title("Curated Title"))
            self.assertEqual(nb["authors"], "Curated Author")
            self.assertEqual(nb["description"], "Custom blurb")
            self.assertEqual(nb["series"], "Dune Saga")
            self.assertEqual(nb["series_index"], 1.0)
            self.assertEqual(nb["year"], 1965)
            self.assertEqual(nb["work_group_id"], "grp-abc")
            self.assertEqual(nb["cover_ext"], "png")
            self.assertEqual(set(services.parse_locked_fields(nb["locked_fields"])), {"title", "cover"})
            self.assertEqual(storage.cover_path(nb["sha256"], "png", mkdir=False).read_bytes(), FAKE_PNG)
            # Placeholder SVG on new_b was scheduled for unlink
            self.assertFalse(storage.cover_path(nb["sha256"], "svg", mkdir=False).exists())

    def test_replace_book_from_path_validates_ownership_and_replaces(self):
        from app import ingestion
        old_b, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes("rbp-old"), "old.pdf", "upload", self.alice["id"],
                metadata_builder=self._stub_meta(title="Rev 1"),
            )
        )
        new_tmp = _write_temp_file(self.work_dir, "rev2.epub", _make_epub_bytes("rbp-new"))
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(
                ingestion.replace_book_from_path(
                    self.bob["id"], old_b["id"], new_tmp, "rev2.epub",
                    metadata_builder=self._stub_meta(title="Rev 2"),
                )
            )
        # File must remain untouched after ownership rejection
        self.assertTrue(new_tmp.exists())

        res = asyncio.run(
            ingestion.replace_book_from_path(
                self.alice["id"], old_b["id"], new_tmp, "rev2.epub",
                metadata_builder=self._stub_meta(title="Rev 2"),
            )
        )
        self.assertFalse(res["duplicate"])
        self.assertEqual(res["replaced_book_id"], old_b["id"])
        self.assertEqual(res["book"]["own"], 1)
        self.assertIn("cover_v", res["book"])


class TestMetadataAndCoverMutations(IngestionTestCase):
    def _add_book(self, tag: str = "meta-1", user: dict | None = None, **meta_overrides) -> dict:
        from app import ingestion
        u = user or self.alice
        book, _ = asyncio.run(
            ingestion.ingest_bytes(
                _make_pdf_bytes(tag),
                f"{tag}.pdf",
                "upload",
                u["id"],
                metadata_builder=self._stub_meta(**meta_overrides),
            )
        )
        return book

    def test_patch_book_metadata_validates_bounds_and_permissions(self):
        from app import ingestion
        book = self._add_book("patch-1", title="Original", authors="Author A")

        with self.assertRaises(errors.ValidationError):
            ingestion.patch_book_metadata(self.alice, book["id"], {})
        with self.assertRaises(errors.ValidationError):
            ingestion.patch_book_metadata(self.alice, book["id"], {"series_index": float("nan")})
        with self.assertRaises(errors.ValidationError):
            ingestion.patch_book_metadata(self.alice, book["id"], {"series_index": float("inf")})
        with self.assertRaises(errors.ValidationError):
            ingestion.patch_book_metadata(self.alice, book["id"], {"year": 9999})
        with self.assertRaises(errors.ValidationError):
            ingestion.patch_book_metadata(self.alice, book["id"], {"unknown_col": "x"})

        with self.assertRaises(errors.NotFoundError):
            ingestion.patch_book_metadata(self.bob, book["id"], {"title": "Steal"})

        # Share with bob — still forbidden since bob is neither uploader nor admin
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?, ?, ?)",
                (book["id"], self.alice["id"], self.bob["id"]),
            )
        with self.assertRaises(errors.ForbiddenError):
            ingestion.patch_book_metadata(self.bob, book["id"], {"title": "No"})

        updated = ingestion.patch_book_metadata(
            self.alice,
            book["id"],
            {"title": "Revised (2nd)", "series": "Chronicles", "series_index": 2.5},
        )
        self.assertEqual(updated["title"], "Revised (2nd)")
        self.assertEqual(updated["norm_title"], "revised")
        self.assertEqual(updated["series"], "Chronicles")
        self.assertEqual(updated["series_index"], 2.5)
        self.assertIn("cover_v", updated)

        with self.assertRaises(errors.NotFoundError):
            ingestion.patch_book_metadata(self.admin, book["id"], {"authors": "Hidden Admin Edit"})
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?, ?, ?)",
                (book["id"], self.alice["id"], self.admin["id"]),
            )
        admin_upd = ingestion.patch_book_metadata(self.admin, book["id"], {"authors": "Admin Edit"})
        self.assertEqual(admin_upd["authors"], "Admin Edit")

    def test_remetadata_book_respects_locks_and_blank_preservation_and_force(self):
        from app import ingestion
        book = self._add_book(
            "remeta-1",
            title="Locked Title",
            authors="Original Author",
            description="Keep Me",
            cover=FAKE_JPG,
            cover_ext="jpg",
        )
        ingestion.update_book_locks(self.alice, book["id"], ["title", "cover", "bogus", "title"])
        with db.conn() as con:
            raw_locks = con.execute("SELECT locked_fields FROM books WHERE id=?", (book["id"],)).fetchone()[0]
        self.assertEqual(raw_locks, '["title", "cover"]')

        fresh_meta = self._stub_meta(
            title="New Title",
            authors="Fresh Author",
            description="",
            cover=FAKE_PNG,
            cover_ext="png",
        )
        res = asyncio.run(
            ingestion.remetadata_book(
                self.alice,
                book["id"],
                query="custom hint",
                force=False,
                metadata_builder=fresh_meta,
            )
        )
        self.assertEqual(res["after"]["title"], "Locked Title")
        self.assertEqual(res["after"]["authors"], "Fresh Author")
        self.assertEqual(res["after"]["description"], "Keep Me")
        self.assertEqual(res["changed"], ["authors"])
        self.assertTrue(storage.cover_path(book["sha256"], "jpg", mkdir=False).exists())
        self.assertFalse(storage.cover_path(book["sha256"], "png", mkdir=False).exists())

        res_force = asyncio.run(
            ingestion.remetadata_book(
                self.alice,
                book["id"],
                force=True,
                metadata_builder=fresh_meta,
            )
        )
        self.assertEqual(res_force["after"]["title"], "New Title")
        self.assertTrue(storage.cover_path(book["sha256"], "png", mkdir=False).exists())
        self.assertFalse(storage.cover_path(book["sha256"], "jpg", mkdir=False).exists())

    def test_mutations_handle_concurrent_delete_and_locks(self):
        from app import ingestion

        # 1. remetadata_book respects a lock added during await
        b1 = self._add_book("race-lock-remeta", title="Orig", authors="Auth1", cover=FAKE_JPG, cover_ext="jpg")

        async def lock_then_meta(_path, _orig):
            ingestion.update_book_locks(self.alice, b1["id"], ["title", "cover"])
            m = metadata.blank()
            m["title"] = "Should Not Overwrite"
            m["authors"] = "Auth2"
            m["cover"] = FAKE_PNG
            m["cover_ext"] = "png"
            return m

        res = asyncio.run(ingestion.remetadata_book(self.alice, b1["id"], metadata_builder=lock_then_meta))
        self.assertEqual(res["after"]["title"], "Orig")
        self.assertEqual(res["after"]["authors"], "Auth2")
        self.assertTrue(storage.cover_path(b1["sha256"], "jpg", mkdir=False).exists())
        self.assertFalse(storage.cover_path(b1["sha256"], "png", mkdir=False).exists())

        # 2. refetch_book_cover respects a cover lock added during await
        b2 = self._add_book("race-lock-refetch", title="Refetch", cover=FAKE_JPG, cover_ext="jpg")

        async def lock_cover_then_meta(_path, _orig):
            ingestion.update_book_locks(self.alice, b2["id"], ["cover"])
            m = metadata.blank()
            m["cover"] = FAKE_PNG
            m["cover_ext"] = "png"
            return m

        out = asyncio.run(ingestion.refetch_book_cover(self.alice, b2["id"], metadata_builder=lock_cover_then_meta))
        self.assertEqual(out, {"updated": False, "locked": True})
        self.assertTrue(storage.cover_path(b2["sha256"], "jpg", mkdir=False).exists())
        self.assertFalse(storage.cover_path(b2["sha256"], "png", mkdir=False).exists())

        # 3. apply_metadata_changes merges locks added during await
        b3 = self._add_book("race-lock-apply", title="Apply", authors="Old")

        async def lock_then_cover(_url):
            ingestion.update_book_locks(self.alice, b3["id"], ["description"])
            return FAKE_PNG, "png"

        upd = asyncio.run(
            ingestion.apply_metadata_changes(
                self.alice,
                b3["id"],
                fields={"title": "New"},
                cover_url="https://covers.example/new.png",
                lock_applied=True,
                cover_fetcher=lock_then_cover,
            )
        )
        self.assertEqual(set(upd["locked_fields_list"]), {"description", "title", "cover"})

        # 4. Concurrent delete during await raises NotFoundError instead of TypeError
        def _delete_book(bid: int) -> None:
            with db.conn() as con:
                con.execute("DELETE FROM books WHERE id=?", (bid,))

        b4 = self._add_book("race-del-remeta", title="Del1")
        async def del_remeta(_path, _orig):
            _delete_book(b4["id"])
            return metadata.blank()
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(ingestion.remetadata_book(self.alice, b4["id"], metadata_builder=del_remeta))

        b5 = self._add_book("race-del-refetch", title="Del2")
        async def del_refetch(_path, _orig):
            _delete_book(b5["id"])
            return metadata.blank()
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(ingestion.refetch_book_cover(self.alice, b5["id"], metadata_builder=del_refetch))

        b6 = self._add_book("race-del-upload", title="Del3")
        real_persist = ingestion.persist_cover_bytes
        def del_during_persist(*args, **kwargs):
            res_p = real_persist(*args, **kwargs)
            _delete_book(b6["id"])
            return res_p
        with mock.patch.object(ingestion, "persist_cover_bytes", side_effect=del_during_persist):
            with self.assertRaises(errors.NotFoundError):
                asyncio.run(ingestion.upload_book_cover(self.alice, b6["id"], FAKE_PNG))
        self.assertFalse(storage.cover_path(b6["sha256"], "png", mkdir=False).exists())

        b7 = self._add_book("race-del-apply", title="Del4")
        async def del_apply(_url):
            _delete_book(b7["id"])
            return FAKE_PNG, "png"
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(
                ingestion.apply_metadata_changes(
                    self.alice,
                    b7["id"],
                    fields={"title": "Ghost"},
                    cover_url="https://covers.example/ghost.png",
                    cover_fetcher=del_apply,
                )
            )

    def test_remetadata_book_default_chain_does_not_block_event_loop(self):
        import time
        from app import ingestion

        book = self._add_book("remeta-nonblock", title="Slow Book", authors="Slow Author")

        async def slow_build(path, orig):
            time.sleep(0.15)
            m = metadata.blank()
            m["title"] = orig
            m["authors"] = "Slow Author"
            m["description"] = "Finished off loop"
            return m

        ticks = 0

        async def run_check():
            nonlocal ticks
            task = asyncio.create_task(ingestion.remetadata_book(self.alice, book["id"]))
            while not task.done():
                ticks += 1
                await asyncio.sleep(0.02)
            return await task

        with mock.patch.object(metadata, "build_metadata", side_effect=slow_build):
            res = asyncio.run(run_check())
        self.assertEqual(res["after"]["description"], "Finished off loop")
        self.assertGreaterEqual(ticks, 2)

    def test_refetch_book_cover_respects_lock_preserves_existing_and_generates_placeholder(self):
        from app import ingestion
        book = self._add_book("refetch-1", title="Cover Book", cover=FAKE_JPG, cover_ext="jpg")
        ingestion.update_book_locks(self.alice, book["id"], ["cover"])

        # Locked without force -> returns locked=True without running builder
        called = False

        async def should_not_run(path, orig):
            nonlocal called
            called = True
            return metadata.blank()

        out_locked = asyncio.run(
            ingestion.refetch_book_cover(self.alice, book["id"], force=False, metadata_builder=should_not_run)
        )
        self.assertEqual(out_locked, {"updated": False, "locked": True})
        self.assertFalse(called)

        # Force with empty cover while existing cover file is present -> leaves existing cover
        out_keep = asyncio.run(
            ingestion.refetch_book_cover(self.alice, book["id"], force=True, metadata_builder=self._stub_meta())
        )
        self.assertEqual(out_keep, {"updated": False})
        self.assertTrue(storage.cover_path(book["sha256"], "jpg", mkdir=False).exists())

        # Remove cover file on disk -> generates deterministic SVG placeholder
        storage.cover_path(book["sha256"], "jpg", mkdir=False).unlink()
        out_gen = asyncio.run(
            ingestion.refetch_book_cover(self.alice, book["id"], force=True, metadata_builder=self._stub_meta())
        )
        self.assertTrue(out_gen["updated"])
        self.assertEqual(out_gen["cover_ext"], "svg")
        self.assertTrue(storage.cover_path(book["sha256"], "svg", mkdir=False).exists())

    def test_upload_book_cover_checks_size_format_and_replaces_old_ext(self):
        from app import ingestion
        book = self._add_book("upcov-1", title="Upload Cover", cover=FAKE_JPG, cover_ext="jpg")

        with self.assertRaises(errors.ValidationError):
            asyncio.run(ingestion.upload_book_cover(self.alice, book["id"], b"x" * 20, max_bytes=10))
        with self.assertRaises(errors.ValidationError):
            asyncio.run(ingestion.upload_book_cover(self.alice, book["id"], b"not an image"))

        res = asyncio.run(ingestion.upload_book_cover(self.alice, book["id"], FAKE_WEBP))
        self.assertTrue(res["ok"])
        self.assertEqual(res["cover_ext"], "webp")
        self.assertIsInstance(res["cover_v"], int)
        self.assertTrue(storage.cover_path(book["sha256"], "webp", mkdir=False).exists())
        self.assertFalse(storage.cover_path(book["sha256"], "jpg", mkdir=False).exists())

    def test_search_metadata_candidates_seeds_query_and_isbn(self):
        from app import ingestion
        book = self._add_book("cand-1", title="Neuromancer", authors="William Gibson", isbn="9780441569595")
        searcher = mock.AsyncMock(return_value=[{"source": "openlibrary", "title": "Neuromancer"}])

        out_default = asyncio.run(
            ingestion.search_metadata_candidates(self.alice, book["id"], candidate_searcher=searcher)
        )
        self.assertEqual(out_default, {"candidates": [{"source": "openlibrary", "title": "Neuromancer"}]})
        searcher.assert_awaited_once_with("Neuromancer William Gibson", isbn="9780441569595")

        searcher.reset_mock()
        asyncio.run(
            ingestion.search_metadata_candidates(
                self.alice, book["id"], query="Manual Query", candidate_searcher=searcher
            )
        )
        searcher.assert_awaited_once_with("Manual Query", isbn="")

        with self.assertRaises(errors.NotFoundError):
            asyncio.run(
                ingestion.search_metadata_candidates(self.bob, book["id"], candidate_searcher=searcher)
            )

    def test_apply_metadata_changes_fetches_cover_locks_fields_and_validates(self):
        from app import ingestion
        book = self._add_book("apply-1", title="Before", authors="Old", cover=FAKE_JPG, cover_ext="jpg")

        with self.assertRaises(errors.ValidationError):
            asyncio.run(ingestion.apply_metadata_changes(self.alice, book["id"]))
        with self.assertRaises(errors.ValidationError):
            asyncio.run(
                ingestion.apply_metadata_changes(
                    self.alice, book["id"], fields={"series_index": float("nan")}
                )
            )
        with self.assertRaises(errors.ValidationError):
            asyncio.run(
                ingestion.apply_metadata_changes(
                    self.alice,
                    book["id"],
                    cover_url="https://covers.example/bad",
                    cover_fetcher=mock.AsyncMock(return_value=None),
                )
            )

        fetcher = mock.AsyncMock(return_value=(FAKE_PNG, "png"))
        updated = asyncio.run(
            ingestion.apply_metadata_changes(
                self.alice,
                book["id"],
                fields={"title": "After (Ed)", "authors": "New"},
                cover_url="https://covers.example/good.png",
                lock_applied=True,
                cover_fetcher=fetcher,
            )
        )
        fetcher.assert_awaited_once_with("https://covers.example/good.png")
        self.assertEqual(updated["title"], "After (Ed)")
        self.assertEqual(updated["norm_title"], "after")
        self.assertEqual(updated["authors"], "New")
        self.assertEqual(updated["cover_ext"], "png")
        self.assertEqual(set(updated["locked_fields_list"]), {"title", "authors", "cover"})
        self.assertTrue(storage.cover_path(book["sha256"], "png", mkdir=False).exists())
        self.assertFalse(storage.cover_path(book["sha256"], "jpg", mkdir=False).exists())

    def test_mutations_handle_concurrent_delete_and_locks(self):
        from app import ingestion

        # 1. remetadata_book respects a lock added during await
        b1 = self._add_book("race-lock-remeta", title="Orig", authors="Auth1", cover=FAKE_JPG, cover_ext="jpg")

        async def lock_then_meta(_path, _orig):
            ingestion.update_book_locks(self.alice, b1["id"], ["title", "cover"])
            m = metadata.blank()
            m["title"] = "Should Not Overwrite"
            m["authors"] = "Auth2"
            m["cover"] = FAKE_PNG
            m["cover_ext"] = "png"
            return m

        res = asyncio.run(ingestion.remetadata_book(self.alice, b1["id"], metadata_builder=lock_then_meta))
        self.assertEqual(res["after"]["title"], "Orig")
        self.assertEqual(res["after"]["authors"], "Auth2")
        self.assertTrue(storage.cover_path(b1["sha256"], "jpg", mkdir=False).exists())
        self.assertFalse(storage.cover_path(b1["sha256"], "png", mkdir=False).exists())

        # 2. refetch_book_cover respects a cover lock added during await
        b2 = self._add_book("race-lock-refetch", title="Refetch", cover=FAKE_JPG, cover_ext="jpg")

        async def lock_cover_then_meta(_path, _orig):
            ingestion.update_book_locks(self.alice, b2["id"], ["cover"])
            m = metadata.blank()
            m["cover"] = FAKE_PNG
            m["cover_ext"] = "png"
            return m

        out = asyncio.run(ingestion.refetch_book_cover(self.alice, b2["id"], metadata_builder=lock_cover_then_meta))
        self.assertEqual(out, {"updated": False, "locked": True})
        self.assertTrue(storage.cover_path(b2["sha256"], "jpg", mkdir=False).exists())
        self.assertFalse(storage.cover_path(b2["sha256"], "png", mkdir=False).exists())

        # 3. apply_metadata_changes merges locks added during await
        b3 = self._add_book("race-lock-apply", title="Apply", authors="Old")

        async def lock_then_cover(_url):
            ingestion.update_book_locks(self.alice, b3["id"], ["description"])
            return FAKE_PNG, "png"

        upd = asyncio.run(
            ingestion.apply_metadata_changes(
                self.alice,
                b3["id"],
                fields={"title": "New"},
                cover_url="https://covers.example/new.png",
                lock_applied=True,
                cover_fetcher=lock_then_cover,
            )
        )
        self.assertEqual(set(upd["locked_fields_list"]), {"description", "title", "cover"})

        # 4. Concurrent delete during await raises NotFoundError instead of TypeError
        def _delete_book(bid: int) -> None:
            with db.conn() as con:
                con.execute("DELETE FROM books WHERE id=?", (bid,))

        b4 = self._add_book("race-del-remeta", title="Del1")
        async def del_remeta(_path, _orig):
            _delete_book(b4["id"])
            return metadata.blank()
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(ingestion.remetadata_book(self.alice, b4["id"], metadata_builder=del_remeta))

        b5 = self._add_book("race-del-refetch", title="Del2")
        async def del_refetch(_path, _orig):
            _delete_book(b5["id"])
            return metadata.blank()
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(ingestion.refetch_book_cover(self.alice, b5["id"], metadata_builder=del_refetch))

        b6 = self._add_book("race-del-upload", title="Del3")
        real_persist = ingestion.persist_cover_bytes
        def del_during_persist(*args, **kwargs):
            res_p = real_persist(*args, **kwargs)
            _delete_book(b6["id"])
            return res_p
        with mock.patch.object(ingestion, "persist_cover_bytes", side_effect=del_during_persist):
            with self.assertRaises(errors.NotFoundError):
                asyncio.run(ingestion.upload_book_cover(self.alice, b6["id"], FAKE_PNG))
        self.assertFalse(storage.cover_path(b6["sha256"], "png", mkdir=False).exists())

        b7 = self._add_book("race-del-apply", title="Del4")
        async def del_apply(_url):
            _delete_book(b7["id"])
            return FAKE_PNG, "png"
        with self.assertRaises(errors.NotFoundError):
            asyncio.run(
                ingestion.apply_metadata_changes(
                    self.alice,
                    b7["id"],
                    fields={"title": "Ghost"},
                    cover_url="https://covers.example/ghost.png",
                    cover_fetcher=del_apply,
                )
            )

    def test_cover_db_failure_rolls_back_new_file_and_preserves_old_cover(self):
        from app import ingestion
        # Upload_book_cover: DB failure must unlink newly created PNG and preserve existing JPG cover
        b1 = self._add_book("rollback-upload", title="RB1")
        old_jpg = storage.cover_path(b1["sha256"], "jpg")
        old_jpg.write_bytes(FAKE_JPG)
        with db.conn() as con:
            con.execute("UPDATE books SET cover_ext='jpg', cover_mtime=10 WHERE id=?", (b1["id"],))
        with mock.patch.object(ingestion, "_update_cover_columns", side_effect=RuntimeError("db boom")):
            with self.assertRaises(RuntimeError):
                asyncio.run(ingestion.upload_book_cover(self.alice, b1["id"], FAKE_PNG))
        self.assertTrue(old_jpg.exists(), "old cover must remain untouched when DB commit fails")
        self.assertFalse(storage.cover_path(b1["sha256"], "png", mkdir=False).exists(), "new cover must be rolled back")

        # Refetch_book_cover: concurrent cover lock leaves existing JPG intact and rolls back new PNG
        b2 = self._add_book("rollback-refetch-lock", title="RB2")
        old_jpg2 = storage.cover_path(b2["sha256"], "jpg")
        old_jpg2.write_bytes(FAKE_JPG)
        with db.conn() as con:
            con.execute("UPDATE books SET cover_ext='jpg', cover_mtime=10 WHERE id=?", (b2["id"],))

        async def builder_lock(_path, _orig):
            with db.conn() as con:
                con.execute("UPDATE books SET locked_fields='[\"cover\"]' WHERE id=?", (b2["id"],))
            meta = metadata.blank()
            meta["cover"] = FAKE_PNG
            meta["cover_ext"] = "png"
            return meta

        res = asyncio.run(ingestion.refetch_book_cover(self.alice, b2["id"], metadata_builder=builder_lock))
        self.assertEqual(res, {"updated": False, "locked": True})
        self.assertTrue(old_jpg2.exists())

        # Apply_metadata_changes: DB failure unlinks newly created PNG and preserves existing JPG
        b3 = self._add_book("rollback-apply", title="RB3")
        old_jpg3 = storage.cover_path(b3["sha256"], "jpg")
        old_jpg3.write_bytes(FAKE_JPG)
        with db.conn() as con:
            con.execute("UPDATE books SET cover_ext='jpg', cover_mtime=10 WHERE id=?", (b3["id"],))
        async def fetch_png(_url):
            return FAKE_PNG, "png"
        real_conn = db.conn
        from contextlib import contextmanager
        @contextmanager
        def fail_on_update():
            with real_conn() as con:
                class _ConProxy:
                    def execute(self, sql, *args):
                        if sql.lstrip().startswith("UPDATE books SET"):
                            raise RuntimeError("db update boom")
                        return con.execute(sql, *args)
                    def __getattr__(self, name):
                        return getattr(con, name)
                yield _ConProxy()
        calls = 0
        def maybe_fail_conn():
            nonlocal calls
            calls += 1
            return fail_on_update() if calls == 3 else real_conn()
        with mock.patch.object(db, "conn", side_effect=maybe_fail_conn):
            with self.assertRaises(RuntimeError):
                asyncio.run(
                    ingestion.apply_metadata_changes(
                        self.alice,
                        b3["id"],
                        cover_url="https://covers.example/new.png",
                        cover_fetcher=fetch_png,
                    )
                )
        self.assertTrue(old_jpg3.exists())
        self.assertFalse(storage.cover_path(b3["sha256"], "png", mkdir=False).exists())


if __name__ == "__main__":
    unittest.main()
