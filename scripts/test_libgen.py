#!/usr/bin/env python3
"""Offline unit + wiring tests for app/sources/ (registry, LibGen adapter, routes, ingest).

Run: .venv/bin/python scripts/test_libgen.py
"""
import asyncio
import hashlib
import importlib
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import httpx

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DATA = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-libgen-test-"))
os.environ["BOOKPLATE_DATA_DIR"] = str(TMP_DATA)

from app import db, metadata, settings  # noqa: E402
from app.sources import (  # noqa: E402
    LibGenSource,
    SourceConfigError,
    SourceRegistry,
    SourceUnavailable,
    matches_language,
)
from app.sources.libgen import parse_download_url, parse_search_results  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def md5of(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


SAMPLE_LIBGEN_HTML = """
<html><body>
<table id="tablelibgen">
  <thead>
    <tr>
      <th>Cover</th><th>Title</th><th>Author(s)</th><th>Publisher</th>
      <th>Year</th><th>Language</th><th>Pages</th><th>Size</th><th>Ext.</th><th>Mirrors</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><a href="/edition.php?id=1"><img src="/covers/1000/abc.jpg" alt="cover"></a></td>
      <td><a href="/edition.php?id=1">Dune</a><br><i>ISBN 978-0-441-17271-9</i></td>
      <td>Frank Herbert</td>
      <td>Ace Books</td>
      <td>1965</td>
      <td>English</td>
      <td>412</td>
      <td>1.4 MB</td>
      <td>epub</td>
      <td><a href="/ads.php?md5=0123456789abcdef0123456789abcdef">[1]</a></td>
    </tr>
    <tr>
      <td><img src="/img/blank.png"></td>
      <td><a href="/edition.php?id=2">Les Misérables</a></td>
      <td>Victor Hugo</td>
      <td>Gallimard</td>
      <td>1862</td>
      <td>French</td>
      <td>1200</td>
      <td>3.2 MB</td>
      <td>pdf</td>
      <td><a href="ads.php?md5=fedcba9876543210fedcba9876543210">[1]</a></td>
    </tr>
    <tr>
      <td></td>
      <td><a href="/edition.php?id=3">Unsupported Scan</a></td>
      <td>Some Author</td>
      <td>Press</td>
      <td>2001</td>
      <td>English</td>
      <td>200</td>
      <td>10 MB</td>
      <td>djvu</td>
      <td><a href="/ads.php?md5=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">[1]</a></td>
    </tr>
    <tr>
      <td></td>
      <td>Row Without MD5</td>
      <td>Nobody</td>
    </tr>
  </tbody>
</table>
<ul class="pagination">
  <li><a href="index.php?req=dune&page=1">1</a></li>
  <li><a href="index.php?req=dune&page=2">2</a></li>
  <li><a href="index.php?req=dune&page=4">4</a></li>
</ul>
</body></html>
"""

SAMPLE_NO_HEADER_HTML = """
<table>
  <tr>
    <td><img src="/covers/99/cover.jpg"></td>
    <td><a href="edition.php?id=9">Clean Code</a> <i>9780132350884</i></td>
    <td>Robert C. Martin</td>
    <td>Prentice Hall</td>
    <td>2008</td>
    <td>English</td>
    <td>464</td>
    <td>2.1 MB</td>
    <td>pdf</td>
    <td><a href="ads.php?md5=11111111111111111111111111111111">GET</a></td>
  </tr>
</table>
"""


def fake_response(status: int, text: str = "", headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, text=text, headers=headers or {"content-type": "text/html"})


class ParserTests(unittest.TestCase):
    def test_parses_header_table_and_pagination(self):
        rows, total_pages, has_more = parse_search_results(SAMPLE_LIBGEN_HTML, "https://libgen.li", cur_page=1)
        self.assertEqual(len(rows), 3)
        self.assertEqual(total_pages, 4)
        self.assertTrue(has_more)

        r0 = rows[0]
        self.assertEqual(r0["id"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(r0["name"], "Dune")
        self.assertEqual(r0["authors"], "Frank Herbert")
        self.assertEqual(r0["publisher"], "Ace Books")
        self.assertEqual(r0["year"], "1965")
        self.assertEqual(r0["language"], "English")
        self.assertEqual(r0["size"], "1.4 MB")
        self.assertEqual(r0["extension"], "epub")
        self.assertEqual(r0["isbn"], "9780441172719")
        self.assertEqual(r0["cover"], "https://libgen.li/covers/1000/abc.jpg")
        self.assertEqual(r0["description"], "412 pages")
        self.assertEqual(r0["source"], "libgen")
        # UI blank.png should be skipped as cover
        self.assertEqual(rows[1]["cover"], "")

    def test_parses_table_without_thead(self):
        rows, _, _ = parse_search_results(SAMPLE_NO_HEADER_HTML, "https://libgen.vg")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Clean Code")
        self.assertEqual(rows[0]["isbn"], "9780132350884")
        self.assertEqual(rows[0]["extension"], "pdf")
        self.assertEqual(rows[0]["cover"], "https://libgen.vg/covers/99/cover.jpg")

    def test_parse_download_url(self):
        ads = '<html><body><a href="get.php?md5=0123456789abcdef0123456789abcdef&amp;key=XYZ123">GET</a></body></html>'
        self.assertEqual(
            parse_download_url(ads, "https://libgen.li"),
            "https://libgen.li/get.php?md5=0123456789abcdef0123456789abcdef&key=XYZ123",
        )
        self.assertIsNone(parse_download_url("<html>no link</html>", "https://libgen.li"))

    def test_language_matching(self):
        self.assertTrue(matches_language("English", "en"))
        self.assertTrue(matches_language("eng", "English"))
        self.assertTrue(matches_language("English, French", "fr"))
        self.assertFalse(matches_language("Russian", "en"))
        self.assertTrue(matches_language("", ""))

    def test_paginator3000_ignores_lang_switcher_page_param(self):
        html_doc = """
        <html><body>
        <nav><a href="/index.php?req=python&amp;page=1&amp;lang=ru">RU</a></nav>
        <div class="paginator" id="paginator_example_top"></div>
        <script type="text/javascript">
          paginator_example_top = new Paginator("paginator_example_top", 80, 25, 1, "/index.php?req=python&page=");
        </script>
        <table id="tablelibgen">
          <tbody>
            <tr>
              <td><a href="edition.php?id=1">Fluent Python</a></td>
              <td>Luciano Ramalho</td>
              <td>O'Reilly</td>
              <td>2022</td>
              <td>English</td>
              <td>1014</td>
              <td>12 MB</td>
              <td>epub</td>
              <td><a href="ads.php?md5=0123456789abcdef0123456789abcdef">[1]</a></td>
            </tr>
          </tbody>
        </table>
        </body></html>
        """
        rows, total_pages, has_more = parse_search_results(html_doc, "https://libgen.li", cur_page=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(total_pages, 80)
        self.assertTrue(has_more)

        _, total_pages_last, has_more_last = parse_search_results(html_doc, "https://libgen.li", cur_page=80)
        self.assertEqual(total_pages_last, 80)
        self.assertFalse(has_more_last)

    def test_single_page_with_lang_switcher_reports_one_page(self):
        html_doc = """
        <html><body>
        <nav><a href="/index.php?req=rare&amp;page=1&amp;lang=ru">RU</a></nav>
        <table>
          <tr>
            <td><img src="/covers/99/cover.jpg"></td>
            <td><a href="edition.php?id=9">Rare Book</a></td>
            <td>Author</td>
            <td>Press</td>
            <td>2020</td>
            <td>English</td>
            <td>120</td>
            <td>1 MB</td>
            <td>epub</td>
            <td><a href="ads.php?md5=22222222222222222222222222222222">[1]</a></td>
          </tr>
        </table>
        </body></html>
        """
        rows, total_pages, has_more = parse_search_results(html_doc, "https://libgen.li", cur_page=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(total_pages, 1)
        self.assertFalse(has_more)

    def test_full_page_without_paginator_keeps_has_more(self):
        trs = []
        for i in range(25):
            md5 = f"{i:032x}"
            trs.append(f"""
            <tr>
              <td><a href="edition.php?id={i}">Book {i}</a></td>
              <td>Author {i}</td>
              <td>Press</td>
              <td>2021</td>
              <td>English</td>
              <td>200</td>
              <td>2 MB</td>
              <td>epub</td>
              <td><a href="ads.php?md5={md5}">[1]</a></td>
            </tr>""")
        html_doc = (
            '<html><body>'
            '<nav><a href="/index.php?req=many&amp;page=1&amp;lang=ru">RU</a></nav>'
            '<table>' + "".join(trs) + '</table></body></html>'
        )
        rows, total_pages, has_more = parse_search_results(html_doc, "https://libgen.li", cur_page=1)
        self.assertEqual(len(rows), 25)
        self.assertIsNone(total_pages)
        self.assertTrue(has_more)


class LibGenAdapterTests(unittest.TestCase):
    def setUp(self):
        db.init()
        with db.conn() as con:
            con.execute("DELETE FROM settings")
        settings.set("libgen.enabled", "1")
        settings.set("libgen.mirrors", "https://m1.example, https://m2.example")
        self.src = LibGenSource()

    def test_search_filters_and_mirror_failover_caches_healthy(self):
        calls = []

        async def fake_get(mirror, path, timeout=20.0):
            calls.append(mirror)
            if mirror == "https://m1.example":
                return fake_response(503, "cf", headers={"server": "cloudflare"})
            return fake_response(200, SAMPLE_LIBGEN_HTML)

        with mock.patch.object(self.src, "_get_mirror_page", fake_get):
            res = run(self.src.search_page("dune", ext="epub", lang="en"))
        self.assertEqual(calls, ["https://m1.example", "https://m2.example"])
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["name"], "Dune")
        self.assertEqual(res["total_pages"], 4)
        self.assertTrue(res["has_more"])

        # Second search hits cached healthy mirror m2 first!
        calls.clear()
        with mock.patch.object(self.src, "_get_mirror_page", fake_get):
            res2 = run(self.src.search_page("dune"))
        self.assertEqual(calls[0], "https://m2.example")
        # djvu filtered out automatically
        exts = {r["extension"] for r in res2["results"]}
        self.assertNotIn("djvu", exts)
        self.assertEqual(exts, {"epub", "pdf"})

    def test_download_verifies_md5_and_fails_over_on_mismatch(self):
        payload = b"PK\x03\x04fake-epub-book-bytes"
        good_md5 = md5of(payload)
        ads_html = f'<a href="get.php?md5={good_md5}&amp;key=K1">GET</a>'

        async def fake_get(mirror, path, timeout=20.0):
            return fake_response(200, ads_html)

        fetch_calls = []

        async def fake_fetch(url, max_bytes=0, on_progress=None, headers=None):
            fetch_calls.append((url, headers))
            if "m1.example" in url:
                return b"CORRUPTED_BYTES", {"url": url, "content_disposition": ""}
            if on_progress:
                on_progress(len(payload), len(payload))
            return payload, {
                "url": url,
                "content_disposition": 'attachment; filename="Dune (1965).epub"',
            }

        ticks = []
        with mock.patch.object(self.src, "_get_mirror_page", fake_get), \
             mock.patch("app.sources.libgen.fetch_bytes_with_meta", fake_fetch):
            data, meta = run(self.src.download(good_md5, on_progress=lambda d, t: ticks.append((d, t))))
        self.assertEqual(data, payload)
        self.assertEqual(meta["_filename"], "Dune (1965).epub")
        self.assertEqual(len(fetch_calls), 2)
        self.assertTrue(any("Referer" in (h or {}) for _, h in fetch_calls))
        self.assertTrue(ticks)

    def test_download_rejects_bad_md5(self):
        with self.assertRaises(SourceConfigError):
            run(self.src.download("../../etc/passwd"))

    def test_get_mirror_page_redirect_and_size_guards(self):
        from app.sources.libgen import MAX_PAGE_BYTES

        class _FakeStreamCtx:
            def __init__(self, status, headers=None, chunks=None):
                self._status = status
                self._headers = headers or {}
                self._chunks = chunks or []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            @property
            def status_code(self):
                return self._status

            @property
            def headers(self):
                return self._headers

            async def aiter_bytes(self, n):
                for c in self._chunks:
                    yield c

        class _FakeClient:
            response = None

            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, method, url, headers=None, extensions=None):
                return self.response

        async def pub_ip(_host):
            return "93.184.216.34"

        with mock.patch("app.sources.libgen.resolve_public_ip", pub_ip), \
             mock.patch("app.sources.libgen.httpx.AsyncClient", _FakeClient):
            # 1. Off-host redirect rejected
            _FakeClient.response = _FakeStreamCtx(302, {"location": "https://evil.example/x"})
            with self.assertRaises(SourceUnavailable):
                run(self.src._get_mirror_page("https://m1.example", "index.php"))

            # 2. HTTPS -> HTTP downgrade rejected
            _FakeClient.response = _FakeStreamCtx(302, {"location": "http://m1.example/index.php"})
            with self.assertRaises(SourceUnavailable):
                run(self.src._get_mirror_page("https://m1.example", "index.php"))

            # 3. Malformed redirect URL raises SourceUnavailable (not httpx.InvalidURL)
            _FakeClient.response = _FakeStreamCtx(302, {"location": "http://[invalid"})
            with self.assertRaises(SourceUnavailable):
                run(self.src._get_mirror_page("https://m1.example", "index.php"))

            # 4. Oversized body (> MAX_PAGE_BYTES) rejected
            _FakeClient.response = _FakeStreamCtx(
                200,
                {"content-length": str(MAX_PAGE_BYTES + 1)},
                chunks=[b"a" * 1024],
            )
            with self.assertRaises(SourceUnavailable):
                run(self.src._get_mirror_page("https://m1.example", "index.php"))

            # 5. Strips content-encoding after aiter_bytes() so already-decoded HTML won't fail br/gzip decode
            _FakeClient.response = _FakeStreamCtx(
                200,
                {"content-type": "text/html", "content-encoding": "br", "content-length": "5"},
                chunks=[b"<html><table id='tablelibgen'></table></html>"],
            )
            ok_r = run(self.src._get_mirror_page("https://m1.example", "index.php"))
            self.assertNotIn("content-encoding", ok_r.headers)
            self.assertIn("tablelibgen", ok_r.text)

    def test_test_mirrors_reports_health(self):
        async def fake_get(mirror, path, timeout=8.0):
            if "m1" in mirror:
                return fake_response(200, '<html><body><table id="tablelibgen"></table></body></html>')
            if "m3" in mirror:
                return fake_response(200, "<title>Welcome to nginx!</title>")
            if "m4" in mirror:
                return fake_response(500, "User 'libgen_read' has exceeded the 'max_user_connections'")
            if "m5" in mirror:
                return fake_response(200, "<html><body>Parked domain for sale</body></html>")
            raise SourceUnavailable("timeout")

        with mock.patch.object(self.src, "_get_mirror_page", fake_get):
            res = run(self.src.test_mirrors([
                "https://m1.example", "https://m2.example", "https://m3.example",
                "https://m4.example", "https://m5.example",
            ]))
        by_m = {r["mirror"]: r for r in res}
        self.assertTrue(by_m["https://m1.example"]["ok"])
        self.assertFalse(by_m["https://m2.example"]["ok"])
        self.assertIn("timeout", by_m["https://m2.example"]["error"])
        self.assertFalse(by_m["https://m3.example"]["ok"])
        self.assertIn("nginx", by_m["https://m3.example"]["error"])
        self.assertFalse(by_m["https://m4.example"]["ok"])
        self.assertIn("max_user_connections", by_m["https://m4.example"]["error"])
        self.assertFalse(by_m["https://m5.example"]["ok"])
        self.assertIn("not a LibGen", by_m["https://m5.example"]["error"])

    def test_fetch_cover_sends_referer_blocks_foreign_hosts_and_caches(self):
        fake_jpg = b"\xff\xd8\xff\xe0" + b"0" * 64
        self.assertTrue(self.src.is_mirror_url("https://m1.example/covers/1/a_small.jpg"))
        self.assertFalse(self.src.is_mirror_url("https://libgen.li/fictioncovers/1/a_small.jpg"))
        self.assertFalse(self.src.is_mirror_url("https://user:pass@m1.example/covers/1/a.jpg"))
        self.assertFalse(self.src.is_mirror_url("http://m1.example/covers/1/a.jpg"))
        self.assertFalse(self.src.is_mirror_url("https://m1.example/index.php"))
        self.assertFalse(self.src.is_mirror_url("https://evil.example/covers/1/a.jpg"))
        self.assertFalse(self.src.is_mirror_url("file:///etc/passwd"))

        calls = []

        async def fake_fetch(url, max_bytes=0, on_progress=None, headers=None, allowed_hosts=None):
            calls.append((url, headers, allowed_hosts))
            if url.endswith("/a.jpg"):
                return None  # simulate missing full cover across mirrors so _small fallback runs
            return fake_jpg, {"url": url, "content_disposition": ""}

        with mock.patch("app.sources.libgen.fetch_bytes_with_meta", fake_fetch):
            # Rejects non-mirror URL with zero network calls
            self.assertIsNone(run(self.src.fetch_cover("https://evil.example/x.jpg")))
            self.assertEqual(calls, [])

            # Sends Referer + allowed_hosts and caches normalized key (ignoring ?query)
            res1 = run(self.src.fetch_cover("https://m1.example/fictioncovers/1/a_small.jpg?1"))
            res2 = run(self.src.fetch_cover("https://m1.example/fictioncovers/1/a_small.jpg?2"))
            self.assertEqual(res1, (fake_jpg, "jpg"))
            self.assertEqual(res2, (fake_jpg, "jpg"))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["Referer"], "https://m1.example/")
            self.assertEqual(calls[0][2], {"m1.example", "m2.example"})

            # Kill-switch blocks cover fetching when LibGen disabled
            settings.set("libgen.enabled", "0")
            self.assertIsNone(run(self.src.fetch_cover("https://m1.example/fictioncovers/1/a_small.jpg")))
            settings.set("libgen.enabled", "1")

            # prefer_full tries full .jpg first, then falls back to _small.jpg
            calls.clear()
            res3 = run(self.src.fetch_cover("https://m1.example/fictioncovers/1/a_small.jpg", prefer_full=True))
            self.assertEqual(res3, (fake_jpg, "jpg"))
            self.assertEqual(calls[0][0], "https://m1.example/fictioncovers/1/a.jpg")
            self.assertTrue(any(u.endswith("/a_small.jpg") for u, _, _ in calls))


class RegistrySearchAllTests(unittest.TestCase):
    def test_search_all_interleaves_dedups_and_degrades_gracefully(self):
        reg = SourceRegistry()

        class FakeSrc:
            def __init__(self, sid, label, rows=None, err=None, total_pages=2, has_more=True):
                self.id = sid
                self.label = label
                self.badge = label
                self.book_source_tag = sid
                self.has_quota = False
                self._rows = rows or []
                self._err = err
                self._total_pages = total_pages
                self._has_more = has_more

            @property
            def enabled(self):
                return True

            def status_summary(self):
                return "ok"

            async def search_page(self, q, count=20, page=1, ext="", lang=""):
                if self._err:
                    raise self._err
                return {
                    "results": self._rows,
                    "page": page,
                    "total_pages": self._total_pages,
                    "has_more": self._has_more,
                }

        dup_md5 = "aa" * 16
        reg.register(FakeSrc("zlibrary", "Z-Library", rows=[
            {"id": dup_md5, "name": "Dune", "authors": "Frank Herbert", "extension": "epub", "source": "zlibrary"},
            {"id": "z2", "name": "Dune Messiah", "authors": "Frank Herbert", "extension": "epub", "source": "zlibrary"},
        ], total_pages=3, has_more=True))
        reg.register(FakeSrc("libgen", "LibGen", rows=[
            {"id": dup_md5, "name": "Dune", "authors": "Frank Herbert", "extension": "epub",
             "isbn": "9780441172719", "cover": "https://x/c.jpg", "source": "libgen"},
            {"id": "l2", "name": "Children of Dune", "authors": "Frank Herbert", "extension": "epub", "source": "libgen"},
        ], total_pages=80, has_more=True))

        out = run(reg.search_all("dune"))
        self.assertEqual(len(out["results"]), 3)
        # Richer LibGen row won the dedup for dup_md5
        self.assertEqual(out["results"][0]["isbn"], "9780441172719")
        self.assertEqual(out["errors"], {})
        self.assertEqual(out["total_pages"], 80)
        self.assertTrue(out["has_more"])

        # Unknown total_pages with has_more=True keeps aggregated total_pages as None
        reg_unk = SourceRegistry()
        reg_unk.register(FakeSrc("zlibrary", "Z-Library", rows=[
            {"id": "z1", "name": "Dune", "authors": "Frank Herbert", "extension": "epub", "source": "zlibrary"},
        ], total_pages=5, has_more=True))
        reg_unk.register(FakeSrc("libgen", "LibGen", rows=[
            {"id": "l1", "name": "Dune 2", "authors": "Frank Herbert", "extension": "epub", "source": "libgen"},
        ], total_pages=None, has_more=True))
        out_unk = run(reg_unk.search_all("dune"))
        self.assertIsNone(out_unk["total_pages"])
        self.assertTrue(out_unk["has_more"])

        # Graceful partial failure when one source errors
        reg2 = SourceRegistry()
        reg2.register(FakeSrc("zlibrary", "Z-Library", err=SourceUnavailable("quota expired")))
        reg2.register(FakeSrc("libgen", "LibGen", rows=[
            {"id": "l1", "name": "Dune", "authors": "Frank Herbert", "extension": "epub", "source": "libgen"},
        ]))
        out2 = run(reg2.search_all("dune"))
        self.assertEqual(len(out2["results"]), 1)
        self.assertIn("zlibrary", out2["errors"])


class MainWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init()
        import app.main as main_mod
        cls.main = importlib.reload(main_mod)
        cls.user = {"id": 777, "username": "reader", "role": "user", "status": "active"}
        with db.conn() as con:
            con.execute(
                "INSERT OR IGNORE INTO users(id, username, password_hash, role, status) "
                "VALUES(777, 'reader', 'x', 'user', 'active')"
            )

    def test_annas_routes_removed_and_sources_routes_present(self):
        paths = {r.path for r in self.main.app.routes if hasattr(r, "path")}
        self.assertNotIn("/api/annas/search", paths)
        self.assertNotIn("/api/annas/queue", paths)
        self.assertIn("/api/sources", paths)
        self.assertIn("/api/sources/search", paths)
        self.assertIn("/api/sources/{source_id}/search", paths)
        self.assertIn("/api/sources/{source_id}/queue", paths)
        self.assertIn("/api/sources/libgen/cover", paths)
        self.assertIn("/api/admin/sources/libgen/test", paths)

    def test_libgen_cover_proxy_rejects_foreign_url(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            run(self.main.libgen_cover_proxy("https://evil.example/a.jpg", user=self.user))
        self.assertEqual(cm.exception.status_code, 404)

    def test_enqueue_persists_meta_json_and_validates_md5(self):
        from app.errors import ValidationError
        with self.assertRaises(ValidationError):
            self.main.source_enqueue("libgen", self.main.ZlibQueueReq(id="not-md5"), user=self.user)

        md5 = "ab" * 16
        row = self.main.source_enqueue(
            "libgen",
            self.main.ZlibQueueReq(
                id=md5, name="Dune", authors="Frank Herbert",
                extension="epub", isbn="9780441172719", year="1965",
                language="English", publisher="Ace", description="412 pages",
            ),
            user=self.user,
        )
        self.assertEqual(row["source"], "libgen")
        meta = json.loads(row["meta_json"])
        self.assertEqual(meta["isbn"], "9780441172719")
        self.assertEqual(meta["year"], "1965")

    def test_md5_cross_source_in_library_marking(self):
        md5 = "cd" * 16
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO books(sha256, md5, ext, size, title, source) VALUES(?,?,?,?,?,?)",
                ("s" * 64, md5, "epub", 1234, "Uploaded Book", "upload"),
            )
            bid = cur.lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (777, bid))

        marked = self.main._mark_shelf_rows(777, [
            {"id": md5, "name": "Uploaded Book", "source": "libgen"},
            {"id": "ef" * 16, "name": "Other Book", "source": "libgen"},
        ])
        self.assertTrue(marked[0].get("in_library"))
        self.assertEqual(marked[0].get("book_id"), bid)
        self.assertFalse(marked[1].get("in_library"))

    def test_run_job_dispatches_libgen_and_fails_retired_annas_gracefully(self):
        # 1. Retired annas job fails cleanly without crashing
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, source, status) "
                "VALUES(777, ?, 'Old AA', 'annas', 'queued')",
                ("12" * 16,),
            )
            old_job = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone())
        run(self.main._run_job(old_job))
        with db.conn() as con:
            after = con.execute("SELECT status, error FROM download_jobs WHERE id=?", (old_job["id"],)).fetchone()
        self.assertEqual(after["status"], "failed")
        self.assertIn("no longer available", after["error"])

        # 2. LibGen job dispatches to libgen_source and passes enriched fallback meta into _ingest
        md5 = "34" * 16
        meta_json = json.dumps({"isbn": "9780441172719", "year": "1965", "language": "English"})
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, authors, ext, source, status, meta_json) "
                "VALUES(777, ?, 'Dune', 'Frank Herbert', 'epub', 'libgen', 'queued', ?)",
                (md5, meta_json),
            )
            lg_job = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone())

        ingested = []

        async def fake_download(book_id, on_progress=None, expected_size=None):
            return b"PK\x03\x04epub", {"_filename": "Dune.epub"}

        async def fake_ingest_bytes(raw, orig_name, source, user_id, *, fallback=None, store_id=None, ext=None, **kw):
            ingested.append((source, orig_name, fallback, store_id))
            return {"id": 1}, False

        async def fail_zlib(*a, **kw):
            raise AssertionError("zlib must never be called for libgen jobs")

        with mock.patch.object(self.main.libgen_source, "download", fake_download), \
             mock.patch("app.ingestion.ingest_bytes", fake_ingest_bytes), \
             mock.patch.object(self.main.zlib_source, "download", fail_zlib):
            run(self.main._run_job(lg_job))

        self.assertEqual(len(ingested), 1)
        src_tag, fname, fb, sid = ingested[0]
        self.assertEqual(src_tag, "libgen")
        self.assertEqual(fname, "Dune.epub")
        self.assertEqual(sid, md5)
        self.assertEqual(fb["isbn"], "9780441172719")
        self.assertEqual(fb["year"], "1965")
        self.assertEqual(fb["language"], "English")

    def test_security_and_edge_case_regressions(self):
        from fastapi import HTTPException
        from app.sources.libgen import (
            COVER_CACHE_MAX_BYTES,
            _is_blocked,
            validate_mirror_urls,
        )

        # 1. matches_language must not match 2-letter ISO codes as substrings
        self.assertFalse(matches_language("French", "en"))
        self.assertFalse(matches_language("Chinese", "es"))
        self.assertFalse(matches_language("Bulgarian", "ar"))
        self.assertTrue(matches_language("Tiếng Việt", "vi"))
        self.assertTrue(matches_language("English / French", "fr"))

        # 2. Cross-source dedup merges Z-Library numeric ID with LibGen MD5 ID
        reg = SourceRegistry()

        class _StaticSrc:
            def __init__(self, sid, rows):
                self.id = sid
                self.label = sid
                self.badge = sid
                self.book_source_tag = sid
                self.has_quota = False
                self._rows = rows

            @property
            def enabled(self):
                return True

            def status_summary(self):
                return "ok"

            async def search_page(self, q, count=20, page=1, ext="", lang=""):
                return {"results": self._rows, "page": page, "total_pages": 1, "has_more": False}

        reg.register(_StaticSrc("zlibrary", [
            {"id": "12345:abc", "name": "Dune", "authors": "Frank Herbert", "extension": "epub", "source": "zlibrary"},
        ]))
        reg.register(_StaticSrc("libgen", [
            {"id": "aa" * 16, "name": "Dune", "authors": "Frank Herbert", "extension": "epub",
             "isbn": "9780441172719", "source": "libgen"},
        ]))
        merged = run(reg.search_all("dune"))
        self.assertEqual(len(merged["results"]), 1)
        self.assertEqual(merged["results"][0]["isbn"], "9780441172719")

        # 3. validate_mirror_urls rejects userinfo, bad port, private IP, and >12 mirrors
        for bad in (
            "https://user:pass@libgen.li",
            "https://libgen.li:abc",
            "https://127.0.0.1",
            "https://10.0.0.1",
            ", ".join(f"https://m{i}.example" for i in range(13)),
        ):
            with self.assertRaises(ValueError, msg=f"should reject {bad}"):
                validate_mirror_urls(bad)

        # 4. _is_blocked does not false-positive on echoed search query "Just a Moment"
        ok_resp = fake_response(200, '<input name="req" value="Just a Moment"><table id="tablelibgen"></table>')
        self.assertFalse(_is_blocked(ok_resp))
        cf_resp = fake_response(200, "<title>Just a moment...</title><script>cdn-cgi/challenge-platform</script>")
        self.assertTrue(_is_blocked(cf_resp))

        # 5. Re-queueing a retired Anna's Archive MD5 via LibGen upgrades source & resets status
        retired_md5 = "56" * 16
        with db.conn() as con:
            con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, source, status, error) "
                "VALUES(777, ?, 'Old AA Book', 'annas', 'failed', 'retired')",
                (retired_md5,),
            )
        requeued = self.main.source_enqueue(
            "libgen",
            self.main.ZlibQueueReq(id=retired_md5, name="Fresh LibGen Book", extension="epub"),
            user=self.user,
        )
        self.assertEqual(requeued["source"], "libgen")
        self.assertEqual(requeued["status"], "queued")
        self.assertEqual(requeued["error"], "")

        # 6. _run_job rejects magic-byte mismatch and preserves unsupported CD filename (.djvu)
        bad_md5 = "78" * 16
        with db.conn() as con:
            cur = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, ext, source, status) "
                "VALUES(777, ?, 'Spoofed PDF', 'pdf', 'libgen', 'queued')",
                (bad_md5,),
            )
            bad_job = dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone())

        async def fake_bad_magic(book_id, on_progress=None, expected_size=None):
            return b"NOT-A-PDF-AT-ALL", {"_filename": "Spoofed.pdf"}

        with mock.patch.object(self.main.libgen_source, "download", fake_bad_magic):
            run(self.main._run_job(bad_job))
        with db.conn() as con:
            after = con.execute("SELECT status, error FROM download_jobs WHERE id=?", (bad_job["id"],)).fetchone()
        self.assertEqual(after["status"], "failed")
        self.assertIn("does not match expected format", after["error"])

        # LibGenSource.download keeps real Content-Disposition .djvu extension
        lg = LibGenSource()
        djvu_bytes = b"AT&TFORMdjvu"
        djvu_md5 = md5of(djvu_bytes)

        async def fake_ads(mirror, path, timeout=20.0):
            return fake_response(200, f'<a href="get.php?md5={djvu_md5}&amp;key=K">GET</a>')

        async def fake_djvu_fetch(url, max_bytes=0, on_progress=None, headers=None, allowed_hosts=None):
            return djvu_bytes, {"url": url, "content_disposition": 'attachment; filename="Scan.djvu"'}

        with mock.patch.object(lg, "_get_mirror_page", fake_ads), \
             mock.patch("app.sources.libgen.fetch_bytes_with_meta", fake_djvu_fetch):
            _, dmeta = run(lg.download(djvu_md5))
        self.assertEqual(dmeta["_filename"], "Scan.djvu")

        # 7. _cover_cache enforces COVER_CACHE_MAX_BYTES
        lg._cover_cache_set("k1", b"x" * (COVER_CACHE_MAX_BYTES // 2 + 100), "jpg")
        lg._cover_cache_set("k2", b"y" * (COVER_CACHE_MAX_BYTES // 2 + 100), "jpg")
        self.assertNotIn("k1", lg._cover_cache)
        self.assertIn("k2", lg._cover_cache)
        self.assertLessEqual(lg._cover_cache_bytes, COVER_CACHE_MAX_BYTES)

        # 8. libgen_cover_proxy 200 headers
        fake_jpg = b"\xff\xd8\xff\xe0" + b"0" * 16
        with mock.patch.object(self.main.libgen_source, "fetch_cover", mock.AsyncMock(return_value=(fake_jpg, "jpg"))):
            resp = run(self.main.libgen_cover_proxy("https://libgen.li/covers/1/a.jpg", user=self.user))
        self.assertEqual(resp.media_type, "image/jpeg")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("max-age=86400", resp.headers.get("Cache-Control", ""))

        # 9. zlib_queue returns a single row even when multiple books share the same md5
        dup_md5 = "9a" * 16
        with db.conn() as con:
            b1 = con.execute(
                "INSERT INTO books(sha256, md5, ext, size, title, source) VALUES(?,?,?,?,?,?)",
                ("1" * 64, dup_md5, "epub", 10, "Copy 1", "upload"),
            ).lastrowid
            b2 = con.execute(
                "INSERT INTO books(sha256, md5, ext, size, title, source) VALUES(?,?,?,?,?,?)",
                ("2" * 64, dup_md5, "epub", 10, "Copy 2", "upload"),
            ).lastrowid
            con.execute("INSERT INTO user_books(user_id, book_id) VALUES(777, ?), (777, ?)", (b1, b2))
            con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, source, status) VALUES(777, ?, 'Dup', 'libgen', 'done')",
                (dup_md5,),
            )
        q_rows = [j for j in self.main.zlib_queue(user=self.user)["jobs"] if j["zlib_id"] == dup_md5]
        self.assertEqual(len(q_rows), 1)
        self.assertEqual(q_rows[0]["in_library"], 1)

        # 10. admin_put_settings clears libgen_source cache on libgen.* updates
        admin = {"id": 1, "username": "admin", "role": "admin", "status": "active"}
        with mock.patch.object(self.main.libgen_source, "clear_cache") as mock_clear:
            self.main.admin_put_settings(self.main.SettingsReq(values={"libgen.enabled": "1"}), admin=admin)
        mock_clear.assert_called_once()

        # 11. /api/sources/{source_id}/search rejects unknown source & bad ext
        from app.errors import ValidationError
        with self.assertRaises(HTTPException) as cm_404:
            run(self.main.source_search("nope", q="dune", user=self.user))
        self.assertEqual(cm_404.exception.status_code, 404)
        with self.assertRaises(ValidationError):
            run(self.main.source_search("libgen", q="dune", ext="djvu", user=self.user))

    def test_search_all_preserves_zero_quota_libgen_alternative(self):
        reg = SourceRegistry()

        class FakeSrc:
            def __init__(self, sid, label, has_quota, rows):
                self.id = sid
                self.label = label
                self.badge = label
                self.book_source_tag = sid
                self.has_quota = has_quota
                self._rows = rows

            @property
            def enabled(self):
                return True

            async def search_page(self, q, count=20, page=1, ext="", lang=""):
                return {"results": self._rows, "page": 1, "total_pages": 1, "has_more": False}

        # Z-Library has richer metadata than LibGen for the same book
        reg.register(FakeSrc("zlibrary", "Z-Library", True, [
            {
                "id": "z1", "name": "Dune", "authors": "Frank Herbert", "extension": "epub",
                "isbn": "9780441172719", "cover": "https://img/c.jpg", "publisher": "Ace",
                "description": "Desert planet", "year": "1965", "language": "English",
                "size": "1.2 MB", "rating": "4.8", "source": "zlibrary",
            }
        ]))
        reg.register(FakeSrc("libgen", "LibGen", False, [
            {
                "id": "bb" * 16, "name": "Dune", "authors": "Frank Herbert", "extension": "epub",
                "size": "1.2 MB", "source": "libgen",
            }
        ]))
        out = run(reg.search_all("dune"))
        self.assertEqual(len(out["results"]), 1)
        winner = out["results"][0]
        self.assertEqual(winner["source"], "zlibrary")
        alts = winner.get("alternatives") or []
        self.assertEqual(len(alts), 1)
        self.assertEqual(alts[0]["source"], "libgen")
        self.assertEqual(alts[0]["id"], "bb" * 16)
        self.assertFalse(alts[0]["has_quota"])

    def test_test_mirrors_promotes_fastest_healthy_mirror(self):
        src = LibGenSource()
        with mock.patch("app.sources.libgen.settings.get", return_value="https://slow.example,https://fast.example,https://bad.example"):
            async def fake_get(mirror, path_and_query, timeout=20.0):
                if "bad.example" in mirror:
                    raise RuntimeError("timeout")
                if "slow.example" in mirror:
                    await asyncio.sleep(0.05)
                resp = mock.MagicMock()
                resp.status_code = 200
                resp.text = "<html><table><tr><td>ID</td><td>Author</td><td>Title</td></tr></table><a href='ads.php?md5=" + ("ab" * 16) + "'>1</a></html>"
                resp.headers = {}
                return resp

            with mock.patch.object(src, "_get_mirror_page", side_effect=fake_get):
                res = run(src.test_mirrors())
            self.assertIn("fast.example", src.status_summary())
        by_m = {r["mirror"]: r for r in res}
        self.assertTrue(by_m["https://fast.example"]["ok"])
        self.assertTrue(by_m["https://slow.example"]["ok"])
        self.assertFalse(by_m["https://bad.example"]["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
