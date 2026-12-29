#!/usr/bin/env python3
"""Tests for EPUB fixer/write-back, FB2/TXT/MD converter, Hardcover/candidates search,
field locking, and Kindle/broadcast EPUB preparation.

Run: .venv/bin/python scripts/test_metadata_tools.py
"""
import asyncio
import base64
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-meta-tools-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from ebooklib import epub  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth, broadcast, epub_tools, kindle, main, metadata, settings, storage, webfetch  # noqa: E402


# Minimal valid 1x1 PNG
_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _broken_epub_bytes(title: str = "Raw Title") -> bytes:
    """Build a deliberately malformed EPUB: mimetype last + DEFLATED, missing
    dc:language, illegal XML control characters, missing META-INF/container.xml."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "OEBPS/chap1.xhtml",
            "<html xmlns=\"http://www.w3.org/1999/xhtml\"><body><p>Hello\x07 World</p></body></html>",
        )
        z.writestr(
            "OEBPS/content.opf",
            f"""<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0" unique-identifier="uid">
  <metadata>
    <dc:identifier id="uid">urn:uuid:11111111-1111-1111-1111-111111111111</dc:identifier>
    <dc:title>{title}\x08</dc:title>
    <dc:creator>Old Author</dc:creator>
  </metadata>
  <manifest>
    <item id="c1" href="chap1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="c1"/>
  </spine>
</package>""",
        )
        z.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def _sample_fb2_bytes(title: str = "Solaris", author_first: str = "Stanislaw", author_last: str = "Lem") -> bytes:
    b64 = base64.b64encode(_PNG_BYTES).decode("ascii")
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
  <description>
    <title-info>
      <genre>sf</genre>
      <author><first-name>{author_first}</first-name><last-name>{author_last}</last-name></author>
      <book-title>{title}</book-title>
      <annotation><p>Ocean planet mystery.</p></annotation>
      <coverpage><image l:href="#cover.png"/></coverpage>
      <lang>en</lang>
    </title-info>
  </description>
  <body>
    <section>
      <title><p>Arrival</p></title>
      <p>Kelvin landed on &amp; surveyed the station.</p>
    </section>
    <section>
      <title><p>The Ocean</p></title>
      <p>Waves moved across Solaris.</p>
    </section>
  </body>
  <binary id="cover.png" content-type="image/png">{b64}</binary>
</FictionBook>"""
    return xml.encode("utf-8")


class _FakeSMTP:
    def __init__(self, sent: list):
        self.sent = sent

    def send_message(self, msg):
        self.sent.append(msg)


class _MockResp:
    def __init__(self, status_code: int, data: dict):
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


class TestEpubToolsUnit(unittest.TestCase):
    def test_fix_epub_bytes_repairs_mimetype_xml_container_and_language(self):
        broken = _broken_epub_bytes("Broken\x07 Book")
        fixed = epub_tools.fix_epub_bytes(broken)
        with zipfile.ZipFile(io.BytesIO(fixed), "r") as z:
            infos = z.infolist()
            self.assertEqual(infos[0].filename, "mimetype")
            self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
            self.assertEqual(z.read("mimetype"), b"application/epub+zip")
            self.assertIn("META-INF/container.xml", z.namelist())
            opf_bytes = z.read("OEBPS/content.opf")
            self.assertTrue(opf_bytes.startswith(b"<?xml version=\"1.0\" encoding=\"utf-8\"?>"))
            self.assertNotIn(b"\x07", z.read("OEBPS/chap1.xhtml"))
            self.assertNotIn(b"\x08", opf_bytes)

        tmp_ep = _TMP / "unit_fixed.epub"
        tmp_ep.write_bytes(fixed)
        eb = epub.read_epub(str(tmp_ep))
        langs = eb.get_metadata("DC", "language")
        self.assertEqual(langs[0][0], "en")

    def test_embed_metadata_in_epub_roundtrip(self):
        src = _TMP / "unit_src.epub"
        src.write_bytes(_broken_epub_bytes("Original"))
        cov = _TMP / "unit_cov.png"
        cov.write_bytes(_PNG_BYTES)
        svg_cov = _TMP / "unit_cov.svg"
        svg_cov.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")

        out = epub_tools.embed_metadata_in_epub(
            src,
            {
                "title": "Dune Messiah",
                "authors": "Frank Herbert, Brian Herbert",
                "description": "Second volume of Dune.",
                "language": "en",
                "categories": "Science Fiction, Classic",
                "isbn": "978-0-441-17269-6",
                "series": "Dune",
                "series_index": 2.0,
            },
            cover_file=cov,
        )
        out_ep = _TMP / "unit_embedded.epub"
        out_ep.write_bytes(out)
        m = metadata.blank()
        metadata.from_epub(out_ep, m)
        self.assertEqual(m["title"], "Dune Messiah")
        self.assertEqual(m["authors"], "Frank Herbert, Brian Herbert")
        self.assertEqual(m["description"], "Second volume of Dune.")
        self.assertEqual(m["categories"], "Science Fiction, Classic")
        self.assertEqual(m["isbn"], "9780441172696")
        self.assertEqual(m["series"], "Dune")
        self.assertEqual(m["series_index"], 2.0)
        self.assertEqual(m["cover"], _PNG_BYTES)
        self.assertEqual(m["cover_ext"], "png")

        # SVG cover must be skipped
        out_no_svg = epub_tools.embed_metadata_in_epub(src, {"title": "No SVG"}, cover_file=svg_cov)
        out_svg_ep = _TMP / "unit_svg_skip.epub"
        out_svg_ep.write_bytes(out_no_svg)
        m2 = metadata.blank()
        metadata.from_epub(out_svg_ep, m2)
        self.assertIsNone(m2["cover"])

    def test_embed_metadata_writes_year_and_clears_emptied_fields(self):
        src = _TMP / "unit_clear_src.epub"
        src.write_bytes(_broken_epub_bytes("Original"))
        seeded = epub_tools.embed_metadata_in_epub(
            src,
            {
                "title": "Seeded Book",
                "authors": "Alice Author",
                "description": "Original synopsis",
                "language": "en",
                "categories": "Fiction, Drama",
                "isbn": "9780441172696",
                "year": 1998,
                "series": "Saga",
                "series_index": 3.0,
            },
        )
        m_seed = metadata.blank()
        seed_ep = _TMP / "unit_clear_seed.epub"
        seed_ep.write_bytes(seeded)
        metadata.from_epub(seed_ep, m_seed)
        self.assertEqual(m_seed["year"], 1998)
        self.assertEqual(m_seed["series"], "Saga")
        self.assertEqual(m_seed["series_index"], 3.0)

        # Now clear every optional field explicitly -> OPF must drop them cleanly
        cleared = epub_tools.embed_metadata_in_epub(
            seeded,
            {
                "title": "Cleared Book",
                "authors": "",
                "description": "",
                "language": "en",
                "categories": "",
                "isbn": "",
                "year": None,
                "series": "",
                "series_index": None,
            },
        )
        cleared_ep = _TMP / "unit_clear_out.epub"
        cleared_ep.write_bytes(cleared)
        m_clr = metadata.blank()
        metadata.from_epub(cleared_ep, m_clr)
        self.assertEqual(m_clr["title"], "Cleared Book")
        self.assertEqual(m_clr["authors"], "")
        self.assertEqual(m_clr["description"], "")
        self.assertEqual(m_clr["categories"], "")
        self.assertEqual(m_clr["isbn"], "")
        self.assertIsNone(m_clr["year"])
        self.assertEqual(m_clr["series"], "")
        self.assertIsNone(m_clr["series_index"])
        # Package unique-identifier must still remain intact
        with zipfile.ZipFile(io.BytesIO(cleared), "r") as z:
            opf_txt = z.read("OEBPS/content.opf").decode("utf-8")
            self.assertIn("urn:uuid:11111111-1111-1111-1111-111111111111", opf_txt)

    def test_convert_to_epub_bytes_fb2_txt_md(self):
        fb2_path = _TMP / "sample.fb2"
        fb2_path.write_bytes(_sample_fb2_bytes())
        ep_bytes = epub_tools.convert_to_epub_bytes(
            fb2_path,
            "fb2",
            {"title": "Solaris", "authors": "Stanislaw Lem", "series": "Lem Classics", "series_index": 1},
        )
        with zipfile.ZipFile(io.BytesIO(ep_bytes), "r") as z:
            infos = z.infolist()
            self.assertEqual(infos[0].filename, "mimetype")
            self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
            self.assertIn("OEBPS/chapter_001.xhtml", z.namelist())
            self.assertIn("OEBPS/chapter_002.xhtml", z.namelist())
            chap1 = z.read("OEBPS/chapter_001.xhtml").decode("utf-8")
            self.assertIn("Kelvin landed on &amp; surveyed the station.", chap1)

        ep_path = _TMP / "converted_fb2.epub"
        ep_path.write_bytes(ep_bytes)
        eb = epub.read_epub(str(ep_path))
        self.assertEqual(eb.get_metadata("DC", "title")[0][0], "Solaris")

        md_path = _TMP / "notes.md"
        md_path.write_text("# Part One\n\nHello **world** & <friends>.\n\n## Part Two\n\n- item 1\n", encoding="utf-8")
        md_ep = _TMP / "converted_md.epub"
        md_ep.write_bytes(epub_tools.convert_to_epub_bytes(md_path, "md", {"title": "Notes", "authors": "Tester"}))
        self.assertEqual(epub.read_epub(str(md_ep)).get_metadata("DC", "title")[0][0], "Notes")

        txt_path = _TMP / "plain.txt"
        txt_path.write_text("First paragraph.\n\nSecond paragraph.", encoding="utf-8")
        txt_ep = _TMP / "converted_txt.epub"
        txt_ep.write_bytes(epub_tools.convert_to_epub_bytes(txt_path, "txt", {"title": "Plain", "authors": "Tester"}))
        self.assertEqual(epub.read_epub(str(txt_ep)).get_metadata("DC", "title")[0][0], "Plain")

    def test_convert_non_utf8_fb2_encoding(self):
        fb2_cp1251 = (
            '<?xml version="1.0" encoding="windows-1251"?>\n'
            '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
            "<description><title-info>"
            "<author><first-name>Лев</first-name><last-name>Толстой</last-name></author>"
            "<book-title>Война и мир</book-title><lang>ru</lang>"
            "</title-info></description>"
            "<body><section><title><p>Глава 1</p></title>"
            "<p>Все смешалось в доме Облонских.</p></section></body>"
            "</FictionBook>"
        ).encode("windows-1251")
        fb2_path = _TMP / "cp1251.fb2"
        fb2_path.write_bytes(fb2_cp1251)
        ep_bytes = epub_tools.convert_to_epub_bytes(fb2_path, "fb2", {})
        with zipfile.ZipFile(io.BytesIO(ep_bytes), "r") as z:
            chap = z.read("OEBPS/chapter_001.xhtml").decode("utf-8")
            self.assertIn("Все смешалось в доме Облонских.", chap)
        ep_path = _TMP / "cp1251.epub"
        ep_path.write_bytes(ep_bytes)
        eb = epub.read_epub(str(ep_path))
        self.assertEqual(eb.get_metadata("DC", "title")[0][0], "Война и мир")


class TestCandidatesSearch(unittest.TestCase):
    def test_search_candidates_merges_hardcover_google_openlibrary(self):
        settings.set("hardcover.api_key", "Bearer hc_secret_token_1234")
        seen_headers = {}

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                seen_headers["auth"] = (headers or {}).get("Authorization")
                return _MockResp(
                    200,
                    {
                        "data": {
                            "search": {
                                "results": {
                                    "hits": [
                                        {
                                            "document": {
                                                "title": "Dune",
                                                "author_names": ["Frank Herbert"],
                                                "description": "<p>Arrakis desert epic.</p>",
                                                "release_year": 1965,
                                                "isbn_13": "9780441172719",
                                                "genres": ["Sci-Fi"],
                                                "tags": ["Classic"],
                                                "featured_series": {
                                                    "series": {"name": "Dune Chronicles"},
                                                    "position": 1,
                                                },
                                                "image": {"url": "https://assets.hardcover.app/dune.jpg"},
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    },
                )

            async def get(self, url, params=None):
                if "googleapis.com" in url:
                    return _MockResp(
                        200,
                        {
                            "items": [
                                {
                                    "volumeInfo": {
                                        "title": "Dune (Google)",
                                        "authors": ["Frank Herbert"],
                                        "publishedDate": "1965-08-01",
                                        "language": "en",
                                        "categories": ["Fiction"],
                                        "description": "Google Books desc",
                                        "industryIdentifiers": [
                                            {"type": "ISBN_13", "identifier": "9780441172719"}
                                        ],
                                        "imageLinks": {"thumbnail": "https://books.google.com/dune.jpg"},
                                    }
                                }
                            ]
                        },
                    )
                return _MockResp(
                    200,
                    {
                        "docs": [
                            {
                                "title": "Dune (OL)",
                                "author_name": ["Frank Herbert"],
                                "first_publish_year": 1965,
                                "subject": ["Space opera"],
                                "isbn": ["9780441172719"],
                                "cover_i": 12345,
                            }
                        ]
                    },
                )

        with patch("app.metadata.httpx.AsyncClient", FakeAsyncClient):
            res = asyncio.run(metadata.search_candidates("Dune", author="Frank Herbert"))

        self.assertEqual(seen_headers["auth"], "Bearer hc_secret_token_1234")
        sources = {c["source"]: c for c in res}
        self.assertEqual(set(sources.keys()), {"hardcover", "google", "openlibrary"})
        hc = sources["hardcover"]
        self.assertEqual(hc["series"], "Dune Chronicles")
        self.assertEqual(hc["series_index"], 1.0)
        self.assertEqual(hc["description"], "Arrakis desert epic.")
        self.assertEqual(hc["categories"], "Sci-Fi, Classic")
        self.assertEqual(sources["openlibrary"]["cover_url"], "https://covers.openlibrary.org/b/id/12345-L.jpg")

    def test_enrich_queries_hardcover_when_configured_and_fills_series(self):
        self.addCleanup(settings.set, "hardcover.api_key", "")
        settings.set("hardcover.api_key", "hc_configured_key")
        meta = metadata.blank()
        meta["title"] = "Dune"
        meta["authors"] = "Frank Herbert"
        hc_hit = [{
            "source": "hardcover",
            "title": "Dune",
            "authors": "Frank Herbert",
            "isbn": "9780441172719",
            "language": "en",
            "categories": "Sci-Fi, Classic",
            "description": "Arrakis desert epic.",
            "year": 1965,
            "series": "Dune Chronicles",
            "series_index": 1.0,
            "cover_url": "https://assets.hardcover.app/dune.jpg",
        }]
        with patch.object(metadata, "_hardcover_search", AsyncMock(return_value=hc_hit)) as mock_hc, \
                patch.object(metadata, "_google", AsyncMock(return_value=None)), \
                patch.object(metadata, "_openlibrary", AsyncMock(return_value=None)), \
                patch.object(metadata, "fetch_bytes", AsyncMock(return_value=_PNG_BYTES)):
            asyncio.run(metadata.enrich(meta))
        mock_hc.assert_awaited_once()
        self.assertEqual(meta["year"], 1965)
        self.assertEqual(meta["series"], "Dune Chronicles")
        self.assertEqual(meta["series_index"], 1.0)
        self.assertEqual(meta["cover"], _PNG_BYTES)
        self.assertEqual(meta["cover_ext"], "png")


class TestMetadataToolsAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        cls.client.__enter__()
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO users(username, email, password_hash, role, status) VALUES(?,?,?,?,?)",
                ("alice", "alice@example.com", auth.hash_password("secret6"), "admin", "active"),
            )
            cls.uid = cur.lastrowid
        tok = auth.make_token(cls.uid)
        cls.client.cookies.set("session", tok)

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def _upload(self, filename: str, raw: bytes, mime: str) -> dict:
        r = self.client.post(
            "/api/books",
            files={"file": (filename, raw, mime)},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["book"]

    def test_01_download_embed_meta_preserves_disk_file(self):
        with patch("app.metadata.enrich", AsyncMock(return_value=None)):
            book = self._upload("broken.epub", _broken_epub_bytes("Initial Title"), "application/epub+zip")
        disk_path = storage.book_path(book["sha256"], "epub", mkdir=False)
        before_bytes = disk_path.read_bytes()

        r_patch = self.client.patch(
            f"/api/books/{book['id']}",
            json={"title": "Edited Title", "authors": "Author One", "series": "MySeries", "series_index": 3.0},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.text)

        r_dl = self.client.get(f"/api/books/{book['id']}/file?dl=1&embed_meta=1")
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.headers["content-type"], "application/epub+zip")

        # Disk file untouched
        self.assertEqual(disk_path.read_bytes(), before_bytes)

        # Downloaded EPUB has updated metadata + mimetype first
        with zipfile.ZipFile(io.BytesIO(r_dl.content), "r") as z:
            self.assertEqual(z.infolist()[0].filename, "mimetype")
            self.assertEqual(z.infolist()[0].compress_type, zipfile.ZIP_STORED)
        tmp_dl = _TMP / "dl_embed.epub"
        tmp_dl.write_bytes(r_dl.content)
        m = metadata.blank()
        metadata.from_epub(tmp_dl, m)
        self.assertEqual(m["title"], "Edited Title")
        self.assertEqual(m["authors"], "Author One")
        self.assertEqual(m["series"], "MySeries")
        self.assertEqual(m["series_index"], 3.0)

    def test_02_apply_metadata_and_field_locking(self):
        with patch("app.metadata.enrich", AsyncMock(return_value=None)):
            book = self._upload("locktest.epub", _broken_epub_bytes("Original Name"), "application/epub+zip")

        # Apply selected candidate fields + cover with lock_applied=True
        with patch("app.webfetch.fetch_bytes", AsyncMock(return_value=_PNG_BYTES)):
            r_apply = self.client.post(
                f"/api/books/{book['id']}/metadata/apply",
                json={
                    "fields": {"title": "Locked Canonical Title", "authors": "Locked Author", "year": 2021},
                    "cover_url": "https://covers.example.com/1.png",
                    "lock_applied": True,
                },
                headers={"X-Requested-With": "fetch"},
            )
        self.assertEqual(r_apply.status_code, 200, r_apply.text)
        applied = r_apply.json()
        self.assertEqual(applied["title"], "Locked Canonical Title")
        self.assertEqual(applied["authors"], "Locked Author")
        self.assertEqual(applied["year"], 2021)
        self.assertEqual(applied["cover_ext"], "png")
        self.assertEqual(set(applied["locked_fields_list"]), {"title", "authors", "year", "cover"})

        # GET /api/books/{id} returns locked_fields_list
        r_get = self.client.get(f"/api/books/{book['id']}")
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(set(r_get.json()["locked_fields_list"]), {"title", "authors", "year", "cover"})

        # refetch_cover skips when cover locked and force=False
        r_cov_locked = self.client.post(
            f"/api/books/{book['id']}/cover",
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_cov_locked.status_code, 200)
        self.assertEqual(r_cov_locked.json(), {"updated": False, "locked": True})

        # remetadata respects locked fields unless force=True
        fake_fresh = {
            "title": "Overwritten Title",
            "authors": "Overwritten Author",
            "description": "Fresh unlocked description",
            "year": 1999,
            "categories": "Sci-Fi",
            "language": "en",
            "isbn": "",
            "series": "",
            "series_index": None,
            "cover": None,
            "cover_ext": None,
        }
        with patch("app.metadata.build_metadata", AsyncMock(return_value=fake_fresh)):
            r_re = self.client.post(
                f"/api/books/{book['id']}/remetadata",
                json={"query": "anything"},
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(r_re.status_code, 200, r_re.text)
            after = r_re.json()["after"]
            self.assertEqual(after["title"], "Locked Canonical Title")
            self.assertEqual(after["authors"], "Locked Author")
            self.assertEqual(after["year"], 2021)
            self.assertEqual(after["description"], "Fresh unlocked description")

            # With force=True, locked fields ARE overwritten
            r_force = self.client.post(
                f"/api/books/{book['id']}/remetadata",
                json={"query": "anything", "force": True},
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(r_force.status_code, 200)
            self.assertEqual(r_force.json()["after"]["title"], "Overwritten Title")

        # PUT /api/books/{id}/locks allowlists LOCKABLE_FIELDS
        r_locks = self.client.put(
            f"/api/books/{book['id']}/locks",
            json={"locked_fields": ["title", "bogus_field", "cover"]},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_locks.status_code, 200)
        self.assertEqual(r_locks.json(), {"locked_fields": ["title", "cover"]})

        # force=True on refetch_cover overrides cover lock
        with patch("app.metadata.build_metadata", AsyncMock(return_value={"cover": _PNG_BYTES, "cover_ext": "png"})):
            r_cov_force = self.client.post(
                f"/api/books/{book['id']}/cover?force=true",
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(r_cov_force.status_code, 200)
            self.assertTrue(r_cov_force.json()["updated"])

    def test_03_candidates_endpoint_and_hardcover_secret_setting(self):
        with patch("app.metadata.enrich", AsyncMock(return_value=None)):
            book = self._upload("cand.epub", _broken_epub_bytes("Foundation"), "application/epub+zip")
        fake_cands = [{"source": "hardcover", "title": "Foundation", "authors": "Isaac Asimov"}]
        with patch("app.metadata.search_candidates", AsyncMock(return_value=fake_cands)) as mock_sc:
            r = self.client.get(f"/api/books/{book['id']}/metadata/candidates?q=Foundation")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"candidates": fake_cands})
            mock_sc.assert_awaited_once()

        # Secret masking for hardcover.api_key
        r_put = self.client.put(
            "/api/admin/settings",
            json={"values": {"hardcover.api_key": "hc_super_secret_9876"}},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_put.status_code, 200)
        r_get = self.client.get("/api/admin/settings")
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(r_get.json()["hardcover.api_key"], {"set": True, "hint": "…9876"})

    def test_04_send_to_kindle_fixes_epub_and_converts_fb2(self):
        settings.set("kindle.smtp_host", "smtp.example.com")
        settings.set("kindle.smtp_security", "none")
        settings.set("kindle.from", "books@example.com")

        r_dev = self.client.post(
            "/api/kindle/devices",
            json={"label": "Paperwhite", "email": "reader@kindle.com"},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_dev.status_code, 200, r_dev.text)
        dev_id = r_dev.json()[0]["id"]

        with patch("app.metadata.enrich", AsyncMock(return_value=None)):
            epub_book = self._upload("broken_k.epub", _broken_epub_bytes("Kindle Broken"), "application/epub+zip")
            fb2_book = self._upload("solaris.fb2", _sample_fb2_bytes(), "application/x-fictionbook+xml")

        sent_msgs = []

        @contextmanager
        def fake_smtp(cfg=None):
            yield _FakeSMTP(sent_msgs)

        with patch("app.kindle.open_smtp", fake_smtp):
            r1 = self.client.post(
                f"/api/books/{epub_book['id']}/send-to-kindle",
                json={"device_id": dev_id},
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            r2 = self.client.post(
                f"/api/books/{fb2_book['id']}/send-to-kindle",
                json={"device_id": dev_id},
                headers={"X-Requested-With": "fetch"},
            )
            self.assertEqual(r2.status_code, 200, r2.text)

        self.assertEqual(len(sent_msgs), 2)
        for msg in sent_msgs:
            atts = list(msg.iter_attachments())
            self.assertEqual(len(atts), 1)
            att = atts[0]
            self.assertTrue(att.get_filename().endswith(".epub"))
            self.assertEqual(att.get_content_type(), "application/epub+zip")
            payload = att.get_payload(decode=True)
            with zipfile.ZipFile(io.BytesIO(payload), "r") as z:
                self.assertEqual(z.infolist()[0].filename, "mimetype")
                self.assertEqual(z.infolist()[0].compress_type, zipfile.ZIP_STORED)
                self.assertIn("META-INF/container.xml", z.namelist())

        # Also check broadcast preview marks FB2 as kindle_format_ok=True
        r_prev = self.client.get(f"/api/admin/books/{fb2_book['id']}/broadcast/preview?target=kindle")
        self.assertEqual(r_prev.status_code, 200)
        self.assertTrue(r_prev.json()["kindle_format_ok"])

    def test_05_embed_meta_fallback_on_corrupt_epub_and_blank_title_not_locked(self):
        # Corrupt EPUB (PK header only, invalid zip) falls back to original file on embed_meta=1
        corrupt_bytes = b"PK\x03\x04corrupt_not_a_real_zip"
        with patch("app.metadata.enrich", AsyncMock(return_value=None)):
            book = self._upload("corrupt.epub", corrupt_bytes, "application/epub+zip")
        r_dl = self.client.get(f"/api/books/{book['id']}/file?dl=1&embed_meta=1")
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, corrupt_bytes)

        # Applying blank title with lock_applied=True must not lock 'title'
        r_apply = self.client.post(
            f"/api/books/{book['id']}/metadata/apply",
            json={"fields": {"title": "   ", "authors": "Real Author"}, "lock_applied": True},
            headers={"X-Requested-With": "fetch"},
        )
        self.assertEqual(r_apply.status_code, 200, r_apply.text)
        self.assertEqual(r_apply.json()["locked_fields_list"], ["authors"])


if __name__ == "__main__":
    unittest.main()
