#!/usr/bin/env python3
"""Direct domain-layer tests for app.download_queue and app.kindle (zero FastAPI dependency).

Run: .venv/bin/python scripts/test_queue_and_kindle_domain.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-queue-kindle-domain-test-"))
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
            "download_jobs",
            "kindle_devices",
            "user_books",
            "books",
            "users",
        ):
            con.execute(f"DELETE FROM {tbl}")


def _mk_user(username: str) -> dict:
    with db.conn() as con:
        uid = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, services.hash_password("secret6"), "user", "active"),
        ).lastrowid
    return {"id": uid, "username": username, "role": "user", "status": "active"}


class DownloadQueueDomainImportTest(unittest.TestCase):
    def test_no_fastapi_imported_by_download_queue(self):
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        code = (
            "import sys; "
            f"sys.path.insert(0, {repo!r}); "
            "import app.download_queue; "
            "assert 'fastapi' not in sys.modules, 'fastapi was imported!'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class DownloadQueueDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")

    def tearDown(self):
        _reset()

    def test_check_queue_ext_and_pack_job_meta(self):
        from app import download_queue

        self.assertEqual(download_queue.check_queue_ext(""), "")
        self.assertEqual(download_queue.check_queue_ext("  EPUB "), "epub")
        with self.assertRaises(errors.ValidationError):
            download_queue.check_queue_ext("exe")

        self.assertEqual(download_queue.pack_job_meta(), "")
        packed = download_queue.pack_job_meta(
            isbn=" 9780441172719 ",
            year="1965",
            language="English",
            publisher="Ace",
            description="x" * 1200,
        )
        meta = json.loads(packed)
        self.assertEqual(meta["isbn"], "9780441172719")
        self.assertEqual(meta["year"], "1965")
        self.assertEqual(meta["language"], "English")
        self.assertEqual(meta["publisher"], "Ace")
        self.assertEqual(len(meta["description"]), 1000)

    def test_enqueue_list_retry_remove_and_isolation(self):
        from app import download_queue

        # Unknown source -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            download_queue.enqueue_for_source(self.alice["id"], "nope", book_id="123")

        # Invalid id / ext -> ValidationError
        with self.assertRaises(errors.ValidationError):
            download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id="not-md5")
        with self.assertRaises(errors.ValidationError):
            download_queue.enqueue_for_source(self.alice["id"], "zlibrary", book_id="-flag")
        md5 = "ab" * 16
        with self.assertRaises(errors.ValidationError):
            download_queue.enqueue_for_source(self.alice["id"], "libgen", book_id=md5, extension="djvu")

        # Enqueue persists job and meta_json
        job = download_queue.enqueue_for_source(
            self.alice["id"],
            "libgen",
            book_id=md5,
            name="Dune",
            authors="Frank Herbert",
            extension="EPUB",
            isbn="9780441172719",
            year="1965",
        )
        self.assertEqual(job["source"], "libgen")
        self.assertEqual(job["ext"], "epub")
        self.assertEqual(json.loads(job["meta_json"])["isbn"], "9780441172719")

        # Duplicate enqueue returns existing job without overwriting active job
        dup = download_queue.enqueue_for_source(
            self.alice["id"], "libgen", book_id=md5, name="Changed"
        )
        self.assertEqual(dup["id"], job["id"])
        self.assertEqual(dup["title"], "Dune")

        # Enqueueing same id with a different registered source updates non-active job
        requeued = download_queue.enqueue_for_source(
            self.alice["id"], "zlibrary", book_id="42", name="ZBook"
        )
        self.assertEqual(requeued["source"], "zlibrary")

        # Force-mark libgen job as from an unknown retired source and re-enqueue -> resets to queued
        with db.conn() as con:
            con.execute(
                "UPDATE download_jobs SET source='annas', status='failed', error='boom', attempts=3 WHERE id=?",
                (job["id"],),
            )
        repaired = download_queue.enqueue_for_source(
            self.alice["id"], "libgen", book_id=md5, name="Dune Fixed", extension="epub"
        )
        self.assertEqual(repaired["source"], "libgen")
        self.assertEqual(repaired["status"], "queued")
        self.assertEqual(repaired["attempts"], 0)
        self.assertEqual(repaired["title"], "Dune Fixed")

        # in_library cross-check by md5 (only visible non-trashed books)
        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, md5, added_by) VALUES(?,?,?,?,?,?)",
                ("s" * 64, "epub", 100, "Dune", md5, self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], bid))

        alice_jobs = download_queue.list_queue(self.alice["id"])
        self.assertEqual(len(alice_jobs), 2)
        libgen_row = next(j for j in alice_jobs if j["id"] == job["id"])
        self.assertEqual(libgen_row["in_library"], 1)
        self.assertEqual(libgen_row["book_id"], bid)
        self.assertEqual(download_queue.list_queue(self.bob["id"]), [])

        # Retry rules: only failed jobs can be retried; user isolation enforced
        with self.assertRaises(errors.ValidationError):
            download_queue.retry_queue_job(self.alice["id"], job["id"])
        with self.assertRaises(errors.NotFoundError):
            download_queue.retry_queue_job(self.bob["id"], job["id"])

        with db.conn() as con:
            con.execute(
                "UPDATE download_jobs SET status='failed', error='timeout', attempts=3 WHERE id=?",
                (job["id"],),
            )
        self.assertEqual(download_queue.retry_queue_job(self.alice["id"], job["id"]), {"ok": True})
        after_retry = next(j for j in download_queue.list_queue(self.alice["id"]) if j["id"] == job["id"])
        self.assertEqual(after_retry["status"], "queued")
        self.assertEqual(after_retry["attempts"], 0)
        self.assertEqual(after_retry["error"], "")

        # Remove rules: cannot remove downloading/processing; user isolation enforced
        with db.conn() as con:
            con.execute("UPDATE download_jobs SET status='downloading' WHERE id=?", (job["id"],))
        with self.assertRaises(errors.ConflictError) as cm:
            download_queue.remove_queue_job(self.alice["id"], job["id"])
        self.assertEqual(cm.exception.detail, "download in progress")
        with self.assertRaises(errors.NotFoundError):
            download_queue.remove_queue_job(self.bob["id"], job["id"])

        with db.conn() as con:
            con.execute("UPDATE download_jobs SET status='queued' WHERE id=?", (job["id"],))
        self.assertEqual(download_queue.remove_queue_job(self.alice["id"], job["id"]), {"ok": True})
        with self.assertRaises(errors.NotFoundError):
            download_queue.remove_queue_job(self.alice["id"], job["id"])


class KindleDomainImportTest(unittest.TestCase):
    def test_no_fastapi_imported_by_kindle(self):
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        code = (
            "import sys; "
            f"sys.path.insert(0, {repo!r}); "
            "import app.kindle; "
            "assert 'fastapi' not in sys.modules, 'fastapi was imported!'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class KindleDomainTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.alice = _mk_user("alice")
        self.bob = _mk_user("bob")

    def tearDown(self):
        _reset()

    def test_device_crud_validation_conflicts_and_isolation(self):
        from app import kindle

        self.assertEqual(kindle.list_devices(self.alice["id"]), [])

        # Reject non-@kindle.com and malformed addresses
        with self.assertRaises(errors.ValidationError):
            kindle.add_device(self.alice["id"], "reader@gmail.com")
        with self.assertRaises(errors.ValidationError):
            kindle.add_device(self.alice["id"], "not-an-email@kindle.com@bad")

        # Label defaults to stripped email
        devs = kindle.add_device(self.alice["id"], "  alice@kindle.com  ")
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0]["email"], "alice@kindle.com")
        self.assertEqual(devs[0]["label"], "alice@kindle.com")
        dev_id = devs[0]["id"]

        # Duplicate for same user -> ConflictError
        with self.assertRaises(errors.ConflictError):
            kindle.add_device(self.alice["id"], "alice@kindle.com", label="Dup")

        # Same email allowed for another user; cross-user delete -> NotFoundError
        bob_devs = kindle.add_device(self.bob["id"], "alice@kindle.com", label="Bob's")
        self.assertEqual(len(bob_devs), 1)
        self.assertEqual(bob_devs[0]["label"], "Bob's")

        with self.assertRaises(errors.NotFoundError) as cm:
            kindle.delete_device(self.bob["id"], dev_id)
        self.assertEqual(cm.exception.detail, "no such device")

        self.assertEqual(kindle.delete_device(self.alice["id"], dev_id), {"ok": True})
        self.assertEqual(kindle.list_devices(self.alice["id"]), [])
        with self.assertRaises(errors.NotFoundError):
            kindle.delete_device(self.alice["id"], dev_id)

    def test_send_book_to_device_checks_visibility_and_uses_injected_sender(self):
        from app import kindle

        devs = kindle.add_device(self.alice["id"], "alice@kindle.com", label="PW")
        dev_id = devs[0]["id"]
        bob_devs = kindle.add_device(self.bob["id"], "bob@kindle.com", label="Bob PW")
        bob_dev_id = bob_devs[0]["id"]

        sha = "c" * 64
        bp = book_path(sha, "epub")
        bp.write_bytes(b"PK\x03\x04test-epub")
        cp = cover_path(sha, "jpg")
        cp.write_bytes(b"\xff\xd8\xff\xe0cover")

        with db.conn() as con:
            bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, cover_ext, added_by) "
                "VALUES(?,?,?,?,?,?,?)",
                (sha, "epub", 16, "Send Me", "Author A", "jpg", self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], bid))

            missing_sha = "d" * 64
            missing_bid = con.execute(
                "INSERT INTO books(sha256, ext, size, title, authors, added_by) VALUES(?,?,?,?,?,?)",
                (missing_sha, "epub", 16, "No File", "Author B", self.alice["id"]),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (self.alice["id"], missing_bid))

        sent = []

        def fake_sender(path, title, authors, to, *, book=None, cover_file=None):
            sent.append((path, title, authors, to, book, cover_file))

        # Bob cannot see Alice's book or use Alice's device
        with self.assertRaises(errors.NotFoundError):
            kindle.send_book_to_device(self.bob["id"], bid, bob_dev_id, sender=fake_sender)
        with self.assertRaises(errors.NotFoundError):
            kindle.send_book_to_device(self.alice["id"], bid, bob_dev_id, sender=fake_sender)
        # Missing file on disk -> NotFoundError
        with self.assertRaises(errors.NotFoundError):
            kindle.send_book_to_device(self.alice["id"], missing_bid, dev_id, sender=fake_sender)

        # Happy path calls injected sender with book dict and cover_file
        res = kindle.send_book_to_device(self.alice["id"], bid, dev_id, sender=fake_sender)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(sent), 1)
        path, title, authors, to, book, cover_file = sent[0]
        self.assertEqual(path, bp)
        self.assertEqual(title, "Send Me")
        self.assertEqual(authors, "Author A")
        self.assertEqual(to, "alice@kindle.com")
        self.assertEqual(book["id"], bid)
        self.assertEqual(cover_file, cp)

        # KindleError propagates cleanly (HTTP translates to 502)
        def failing_sender(*_args, **_kwargs):
            raise kindle.KindleError("smtp down")

        with self.assertRaises(kindle.KindleError):
            kindle.send_book_to_device(self.alice["id"], bid, dev_id, sender=failing_sender)


if __name__ == "__main__":
    unittest.main(verbosity=2)
