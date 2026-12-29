#!/usr/bin/env python3
"""Behavioral tests for server-side AssetDelivery."""
import base64
import hashlib
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.assets import AssetDelivery


def _make_app(web_dir: pathlib.Path) -> FastAPI:
    app = FastAPI()
    app.mount("/", AssetDelivery(web_dir), name="web")
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


def _inline_script_hashes(html: str) -> list[str]:
    hashes = []
    for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I):
        digest = hashlib.sha256(m.group(1).encode("utf-8")).digest()
        hashes.append(base64.b64encode(digest).decode("ascii"))
    return hashes


def _parse_sw(text: str) -> tuple[str, list[str]]:
    vm = re.search(r'const\s+VERSION\s*=\s*"([^"]+)";', text)
    sm = re.search(r"const\s+SHELL\s*=\s*(\[.*?\]);", text, re.S)
    assert vm and sm
    return vm.group(1), json.loads(sm.group(1))


def _bump_mtime(path: pathlib.Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


class AssetDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_html_stamping_preserves_inline_scripts_and_csp_hashes(self):
        inline_body = 'const s = `<link rel="stylesheet" href="/app.css">`;\nwindow.__ok = true;'
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "app.css").write_text("body { color: #111; }\n", encoding="utf-8")
            (root / "app.js").write_text("export const x = 1;\n", encoding="utf-8")
            (root / "manifest.webmanifest").write_text('{"name":"Test"}', encoding="utf-8")
            (root / "index.html").write_text(
                "<!DOCTYPE html><html><head>"
                '<link rel="manifest" href="/manifest.webmanifest">'
                '<link rel="stylesheet" href="/app.css?v=99">'
                "</head><body>"
                f"<script>{inline_body}</script>"
                '<script type="module" src="/app.js?v=42"></script>'
                "</body></html>",
                encoding="utf-8",
            )
            expected_hashes = _inline_script_hashes((root / "index.html").read_text(encoding="utf-8"))
            css_hash = hashlib.sha256((root / "app.css").read_bytes()).hexdigest()[:12]
            js_hash = hashlib.sha256((root / "app.js").read_bytes()).hexdigest()[:12]
            mf_hash = hashlib.sha256((root / "manifest.webmanifest").read_bytes()).hexdigest()[:12]

            async with _client(_make_app(root)) as cx:
                r = await cx.get("/")
                self.assertEqual(r.status_code, 200)
                self.assertIn("text/html", r.headers.get("content-type", ""))
                body = r.text
                self.assertIn(f'href="/app.css?v={css_hash}"', body)
                self.assertIn(f'href="/manifest.webmanifest?v={mf_hash}"', body)
                self.assertIn(f'src="/app.js?v={js_hash}"', body)
                self.assertNotIn("?v=99", body)
                self.assertNotIn("?v=42", body)
                # Inline script body untouched byte-for-byte
                self.assertIn(f"<script>{inline_body}</script>", body)
                self.assertEqual(_inline_script_hashes(body), expected_hashes)

    async def test_inline_style_font_face_urls_match_preload_and_sw_and_roll_hash(self):
        inline_script = 'const css = "url(/fonts/a.woff2)";\nwindow.__fontOk = true;'
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "fonts").mkdir()
            font_a = root / "fonts" / "a.woff2"
            font_b = root / "fonts" / "b.woff2"
            font_c = root / "fonts" / "c.woff2"
            font_a.write_bytes(b"wOF2-a-v1")
            font_b.write_bytes(b"wOF2-b-v1")
            font_c.write_bytes(b"wOF2-c-v1")
            (root / "reader.html").write_text(
                "<!DOCTYPE html><html><head>"
                '<link rel="preload" href="/fonts/a.woff2" as="font" type="font/woff2" crossorigin>'
                "<style>"
                "/* url('/fonts/a.woff2') */"
                "@font-face { font-family: A; src: url('/fonts/a.woff2?v=7') format('woff2'); }"
                '@font-face { font-family: B; src: url("/fonts/b.woff2") format("woff2"); }'
                "@font-face { font-family: C; src: url(/fonts/c.woff2) format('woff2'); }"
                "@font-face { font-family: X; src: url('https://example.com/ext.woff2') format('woff2'); }"
                "@font-face { font-family: M; src: url('/fonts/missing.woff2') format('woff2'); }"
                "@font-face { font-family: Api; src: url('/api/fonts/custom.woff2') format('woff2'); }"
                "</style>"
                "</head><body>"
                f"<script>{inline_script}</script>"
                "</body></html>",
                encoding="utf-8",
            )
            (root / "sw.js").write_text(
                'const VERSION = "bookplate-dev";\n'
                'const SHELL = ["/reader.html", "/fonts/a.woff2", "/fonts/b.woff2", "/fonts/c.woff2"];\n',
                encoding="utf-8",
            )
            expected_script_hashes = _inline_script_hashes((root / "reader.html").read_text(encoding="utf-8"))

            app = _make_app(root)
            async with _client(app) as cx:
                a_h1 = hashlib.sha256(font_a.read_bytes()).hexdigest()[:12]
                b_h1 = hashlib.sha256(font_b.read_bytes()).hexdigest()[:12]
                c_h1 = hashlib.sha256(font_c.read_bytes()).hexdigest()[:12]
                r_rdr1 = await cx.get("/reader.html")
                r_sw1 = await cx.get("/sw.js")
                self.assertEqual(r_rdr1.status_code, 200)
                ver1, shell1 = _parse_sw(r_sw1.text)
                etag1 = r_rdr1.headers["etag"]

                self.assertIn(f'href="/fonts/a.woff2?v={a_h1}"', r_rdr1.text)
                self.assertIn(f"url('/fonts/a.woff2?v={a_h1}')", r_rdr1.text)
                self.assertIn(f'url("/fonts/b.woff2?v={b_h1}")', r_rdr1.text)
                self.assertIn(f"url(/fonts/c.woff2?v={c_h1})", r_rdr1.text)
                self.assertIn(f"/fonts/a.woff2?v={a_h1}", shell1)
                self.assertIn(f"/fonts/b.woff2?v={b_h1}", shell1)
                self.assertIn(f"/fonts/c.woff2?v={c_h1}", shell1)
                self.assertNotIn("?v=7", r_rdr1.text)
                # Comments, external, missing, /api/, and inline <script> untouched
                self.assertIn("/* url('/fonts/a.woff2') */", r_rdr1.text)
                self.assertIn("url('https://example.com/ext.woff2')", r_rdr1.text)
                self.assertIn("url('/fonts/missing.woff2')", r_rdr1.text)
                self.assertIn("url('/api/fonts/custom.woff2')", r_rdr1.text)
                self.assertIn(f"<script>{inline_script}</script>", r_rdr1.text)
                self.assertEqual(_inline_script_hashes(r_rdr1.text), expected_script_hashes)

                # Mutating the font file rolls HTML hash and SW version
                font_a.write_bytes(b"wOF2-a-v2")
                _bump_mtime(font_a)
                a_h2 = hashlib.sha256(font_a.read_bytes()).hexdigest()[:12]
                r_rdr2 = await cx.get("/reader.html")
                r_sw2 = await cx.get("/sw.js")
                ver2, shell2 = _parse_sw(r_sw2.text)

                self.assertNotEqual(a_h1, a_h2)
                self.assertNotEqual(r_rdr2.headers["etag"], etag1)
                self.assertNotEqual(ver2, ver1)
                self.assertIn(f'href="/fonts/a.woff2?v={a_h2}"', r_rdr2.text)
                self.assertIn(f"url('/fonts/a.woff2?v={a_h2}')", r_rdr2.text)
                self.assertIn(f"/fonts/a.woff2?v={a_h2}", shell2)

    async def test_js_import_rewriting_and_transitive_hashing(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "js").mkdir()
            (root / "foliate-js").mkdir()
            (root / "vendor").mkdir()

            leaf = root / "js" / "leaf.js"
            leaf.write_text("export const val = 1;\n", encoding="utf-8")
            side = root / "js" / "side.js"
            side.write_text("globalThis.side = true;\n", encoding="utf-8")
            pdf_mjs = root / "vendor" / "pdf.mjs"
            pdf_mjs.write_text("export const pdf = 'v1';\n", encoding="utf-8")
            view_js = root / "foliate-js" / "view.js"
            view_js.write_text(
                "import {\n  val,\n} from '../js/leaf.js?foo=1&v=7';\n"
                "import '../js/side.js';\n"
                "import '../vendor/pdf.mjs';\n"
                "// import '../js/commented.js';\n"
                "/* import('../js/block_comment.js') */\n"
                "export const url = 'https://example.com/x.js';\n"
                "export const api = () => import('/api/books');\n"
                "export const bare = () => import('lodash');\n"
                "export const txt = \"from '../js/leaf.js'\";\n"
                "export const view = val;\n",
                encoding="utf-8",
            )
            (root / "js" / "commented.js").write_text("export const c = 1;\n", encoding="utf-8")
            (root / "js" / "block_comment.js").write_text("export const b = 1;\n", encoding="utf-8")
            (root / "app.js").write_text(
                "export async function load() {\n"
                '  await import("/foliate-js/view.js?v=5");\n'
                "}\n",
                encoding="utf-8",
            )
            (root / "index.html").write_text(
                '<!DOCTYPE html><html><body><script type="module" src="/app.js"></script></body></html>',
                encoding="utf-8",
            )

            app = _make_app(root)
            async with _client(app) as cx:
                r_view_1 = await cx.get("/foliate-js/view.js")
                self.assertEqual(r_view_1.status_code, 200)
                self.assertIn("text/javascript", r_view_1.headers.get("content-type", ""))
                leaf_h1 = hashlib.sha256(leaf.read_bytes()).hexdigest()[:12]
                side_h1 = hashlib.sha256(side.read_bytes()).hexdigest()[:12]
                pdf_h1 = hashlib.sha256(pdf_mjs.read_bytes()).hexdigest()[:12]
                self.assertIn(f"from '../js/leaf.js?foo=1&v={leaf_h1}'", r_view_1.text)
                self.assertIn(f"import '../js/side.js?v={side_h1}'", r_view_1.text)
                self.assertIn(f"import '../vendor/pdf.mjs?v={pdf_h1}'", r_view_1.text)
                # Comments, external URLs, /api/, bare specifiers, and strings untouched
                self.assertIn("// import '../js/commented.js';", r_view_1.text)
                self.assertIn("/* import('../js/block_comment.js') */", r_view_1.text)
                self.assertIn("'https://example.com/x.js'", r_view_1.text)
                self.assertIn("import('/api/books')", r_view_1.text)
                self.assertIn("import('lodash')", r_view_1.text)
                self.assertIn("txt = \"from '../js/leaf.js'\"", r_view_1.text)

                view_h1 = hashlib.sha256(r_view_1.content).hexdigest()[:12]
                r_app_1 = await cx.get("/app.js")
                self.assertIn(f'import("/foliate-js/view.js?v={view_h1}")', r_app_1.text)
                app_h1 = hashlib.sha256(r_app_1.content).hexdigest()[:12]
                r_idx_1 = await cx.get("/")
                self.assertIn(f'src="/app.js?v={app_h1}"', r_idx_1.text)

                # Mutate leaf in place (bump mtime_ns even if size were same)
                new_leaf = b"export const val = 2;\n"
                leaf.write_bytes(new_leaf)
                _bump_mtime(leaf)

                r_view_2 = await cx.get("/foliate-js/view.js")
                leaf_h2 = hashlib.sha256(new_leaf).hexdigest()[:12]
                self.assertNotEqual(leaf_h1, leaf_h2)
                self.assertIn(f"from '../js/leaf.js?foo=1&v={leaf_h2}'", r_view_2.text)

                view_h2 = hashlib.sha256(r_view_2.content).hexdigest()[:12]
                self.assertNotEqual(view_h1, view_h2)
                r_app_2 = await cx.get("/app.js")
                self.assertIn(f'import("/foliate-js/view.js?v={view_h2}")', r_app_2.text)
                app_h2 = hashlib.sha256(r_app_2.content).hexdigest()[:12]
                self.assertNotEqual(app_h1, app_h2)
                r_idx_2 = await cx.get("/")
                self.assertIn(f'src="/app.js?v={app_h2}"', r_idx_2.text)

    async def test_cyclic_js_imports_terminate_and_roll_on_edit(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            a = root / "a.js"
            b = root / "b.js"
            a.write_text("import { bb } from './b.js'; export const aa = () => bb + 1;\n", encoding="utf-8")
            b.write_text("import { aa } from './a.js'; export const bb = 1; export { aa };\n", encoding="utf-8")

            app = _make_app(root)
            async with _client(app) as cx:
                ra1 = await cx.get("/a.js")
                rb1 = await cx.get("/b.js")
                self.assertEqual(ra1.status_code, 200)
                self.assertEqual(rb1.status_code, 200)
                self.assertRegex(ra1.text, r"from '\./b\.js\?v=[0-9a-f]{12}'")
                self.assertRegex(rb1.text, r"from '\./a\.js\?v=[0-9a-f]{12}'")
                etag_a1 = ra1.headers["etag"]
                etag_b1 = rb1.headers["etag"]

                a.write_text("import { bb } from './b.js'; export const aa = () => bb + 2;\n", encoding="utf-8")
                _bump_mtime(a)
                ra2 = await cx.get("/a.js")
                rb2 = await cx.get("/b.js")
                self.assertNotEqual(ra2.headers["etag"], etag_a1)
                self.assertNotEqual(rb2.headers["etag"], etag_b1)

    async def test_sw_dynamic_shell_discovery_and_version_rolling(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "js").mkdir()
            (root / "app.css").write_text("body{}\n", encoding="utf-8")
            (root / "js" / "utils.js").write_text("export const u = 1;\n", encoding="utf-8")
            (root / "js" / "extra.js").write_text("export const e = 2;\n", encoding="utf-8")
            (root / "app.js").write_text("import { u } from './js/utils.js'; console.log(u);\n", encoding="utf-8")
            (root / "index.html").write_text(
                '<!DOCTYPE html><html><head><link rel="stylesheet" href="/app.css"></head>'
                '<body><script type="module" src="/app.js"></script></body></html>',
                encoding="utf-8",
            )
            (root / "reader.html").write_text("<!DOCTYPE html><html><body>reader</body></html>", encoding="utf-8")
            (root / "sw.js").write_text(
                'const VERSION = "bookplate-dev";\n'
                "const SHELL = [\n"
                '  "/", "/index.html", "/reader.html", "/app.css", "/app.js",\n'
                '  "/js/utils.js", "/js/removed.js",\n'
                "];\n"
                "// cache handler v1\n",
                encoding="utf-8",
            )

            app = _make_app(root)
            async with _client(app) as cx:
                r_app = await cx.get("/app.js")
                r_css = await cx.get("/app.css")
                r_utils = await cx.get("/js/utils.js")
                r_extra = await cx.get("/js/extra.js")
                r_sw1 = await cx.get("/sw.js")
                self.assertEqual(r_sw1.status_code, 200)
                self.assertIn("text/javascript", r_sw1.headers.get("content-type", ""))
                self.assertEqual(r_sw1.headers.get("cache-control"), "no-cache")

                ver1, shell1 = _parse_sw(r_sw1.text)
                self.assertRegex(ver1, r"^bookplate-[0-9a-f]{12}$")
                # HTML entrypoints stay unstamped
                self.assertIn("/", shell1)
                self.assertIn("/index.html", shell1)
                self.assertIn("/reader.html", shell1)
                # Deleted /js/ entry omitted
                self.assertFalse(any("removed.js" in s for s in shell1))
                # Deduplicated and stamped identically to served asset digests
                app_h = r_app.headers["etag"].strip('"')
                css_h = r_css.headers["etag"].strip('"')
                utils_h = r_utils.headers["etag"].strip('"')
                extra_h = r_extra.headers["etag"].strip('"')
                self.assertIn(f"/app.js?v={app_h}", shell1)
                self.assertIn(f"/app.css?v={css_h}", shell1)
                self.assertEqual(shell1.count(f"/js/utils.js?v={utils_h}"), 1)
                self.assertIn(f"/js/extra.js?v={extra_h}", shell1)

                # Adding a new helper module rolls shell & version
                added = root / "js" / "new_mod.js"
                added.write_text("export const n = 3;\n", encoding="utf-8")
                r_sw2 = await cx.get("/sw.js")
                ver2, shell2 = _parse_sw(r_sw2.text)
                self.assertNotEqual(ver1, ver2)
                added_h = hashlib.sha256(added.read_bytes()).hexdigest()[:12]
                self.assertIn(f"/js/new_mod.js?v={added_h}", shell2)

                # Deleting it drops it and rolls version back (distinct from ver2)
                added.unlink()
                r_sw3 = await cx.get("/sw.js")
                ver3, shell3 = _parse_sw(r_sw3.text)
                self.assertNotEqual(ver2, ver3)
                self.assertEqual(ver1, ver3)
                self.assertFalse(any("new_mod.js" in s for s in shell3))

                # Editing an HTML entrypoint rolls SW version
                idx = root / "index.html"
                idx.write_text(idx.read_text(encoding="utf-8") + "<!-- edit -->", encoding="utf-8")
                _bump_mtime(idx)
                r_sw4 = await cx.get("/sw.js")
                ver4, _ = _parse_sw(r_sw4.text)
                self.assertNotEqual(ver3, ver4)

                # Editing a leaf JS rolls both utils & app hashes in shell and SW version
                utils = root / "js" / "utils.js"
                utils.write_text("export const u = 99;\n", encoding="utf-8")
                _bump_mtime(utils)
                r_sw5 = await cx.get("/sw.js")
                ver5, shell5 = _parse_sw(r_sw5.text)
                self.assertNotEqual(ver4, ver5)
                r_app5 = await cx.get("/app.js")
                self.assertIn(f"/app.js?v={r_app5.headers['etag'].strip('\"')}", shell5)

                # Editing SW body template rolls version
                sw = root / "sw.js"
                sw.write_text(sw.read_text(encoding="utf-8").replace("v1", "v2"), encoding="utf-8")
                _bump_mtime(sw)
                r_sw6 = await cx.get("/sw.js")
                ver6, _ = _parse_sw(r_sw6.text)
                self.assertNotEqual(ver5, ver6)

    async def test_headers_etag_304_head_methods_mjs_and_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            outer = pathlib.Path(td)
            root = outer / "web"
            root.mkdir()
            (outer / "secret.txt").write_text("top-secret", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "index.html").write_text("<h1>sub</h1>", encoding="utf-8")
            (root / "app.css").write_text("body { margin: 0; }\n", encoding="utf-8")
            (root / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
            (root / "sw.js").write_text('const VERSION = "dev"; const SHELL = ["/"];\n', encoding="utf-8")
            (root / "raw.mjs").write_text("import './app.css';\nexport const raw = 1;\n", encoding="utf-8")

            app = _make_app(root)
            async with _client(app) as cx:
                # Unstamped static asset -> no-cache
                r_css = await cx.get("/app.css")
                self.assertEqual(r_css.status_code, 200)
                self.assertEqual(r_css.headers.get("cache-control"), "no-cache")
                css_etag = r_css.headers["etag"]
                css_hash = css_etag.strip('"')

                # Matching ?v= -> immutable
                r_imm = await cx.get(f"/app.css?v={css_hash}")
                self.assertEqual(r_imm.status_code, 200)
                self.assertEqual(r_imm.headers.get("cache-control"), "public, max-age=31536000, immutable")
                self.assertEqual(r_imm.headers.get("etag"), css_etag)

                # Mismatched ?v= -> no-cache
                r_bad = await cx.get("/app.css?v=000000000000")
                self.assertEqual(r_bad.status_code, 200)
                self.assertEqual(r_bad.headers.get("cache-control"), "no-cache")

                # ETag / 304 preserves ETag and Cache-Control
                r_304 = await cx.get(f"/app.css?v={css_hash}", headers={"If-None-Match": css_etag})
                self.assertEqual(r_304.status_code, 304)
                self.assertEqual(r_304.headers.get("etag"), css_etag)
                self.assertEqual(r_304.headers.get("cache-control"), "public, max-age=31536000, immutable")
                self.assertEqual(r_304.content, b"")

                # HTML & sw.js are ALWAYS no-cache even with matching ?v=
                idx_hash = (await cx.get("/")).headers["etag"].strip('"')
                self.assertEqual((await cx.get(f"/?v={idx_hash}")).headers.get("cache-control"), "no-cache")
                self.assertEqual((await cx.get(f"/index.html?v={idx_hash}")).headers.get("cache-control"), "no-cache")
                sw_hash = (await cx.get("/sw.js")).headers["etag"].strip('"')
                self.assertEqual((await cx.get(f"/sw.js?v={sw_hash}")).headers.get("cache-control"), "no-cache")

                # HEAD returns empty body with matching headers
                r_head = await cx.head(f"/app.css?v={css_hash}")
                self.assertEqual(r_head.status_code, 200)
                self.assertEqual(r_head.content, b"")
                self.assertEqual(r_head.headers.get("etag"), css_etag)
                self.assertEqual(r_head.headers.get("cache-control"), "public, max-age=31536000, immutable")
                self.assertEqual(int(r_head.headers["content-length"]), len(r_css.content))

                # Subdirectory index resolution
                r_sub = await cx.get("/sub/")
                self.assertEqual(r_sub.status_code, 200)
                self.assertEqual(r_sub.text, "<h1>sub</h1>")

                # .mjs is served as raw JS without import rewriting
                r_mjs = await cx.get("/raw.mjs")
                self.assertEqual(r_mjs.status_code, 200)
                self.assertIn("text/javascript", r_mjs.headers.get("content-type", ""))
                self.assertEqual(r_mjs.text, "import './app.css';\nexport const raw = 1;\n")

                # Unsupported method -> 405
                r_post = await cx.post("/app.css")
                self.assertEqual(r_post.status_code, 405)
                self.assertEqual(r_post.headers.get("allow"), "GET, HEAD")

                # Path traversal -> 404
                self.assertEqual((await cx.get("/../secret.txt")).status_code, 404)
                self.assertEqual((await cx.get("/%2e%2e/secret.txt")).status_code, 404)
                self.assertEqual((await cx.get("/missing.js")).status_code, 404)


class MainAppAssetSmokeTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="bookplate-assets-smoke-")
        tmp_path = pathlib.Path(cls._tmp.name)
        import app.db as db

        db.DATA_DIR = tmp_path
        db.DB_PATH = tmp_path / "ebook.db"
        os.environ.setdefault("BOOKPLATE_ADMIN_USER", "rootadmin")
        os.environ.setdefault("BOOKPLATE_ADMIN_PASS", "bootpass1")
        from app import main

        cls.main = main

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    async def test_main_app_csp_hashes_and_sw_parity(self):
        async with _client(self.main.app) as cx:
            for path in ("/", "/index.html"):
                r = await cx.get(path)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers.get("cache-control"), "no-cache")
                csp = r.headers.get("content-security-policy", "")
                for h in _inline_script_hashes(r.text):
                    self.assertIn(f"'sha256-{h}'", csp)

            r_idx = await cx.get("/")
            r_app = await cx.get("/app.js")
            r_css = await cx.get("/app.css")
            r_rdr = await cx.get("/reader.js")
            app_h = r_app.headers["etag"].strip('"')
            css_h = r_css.headers["etag"].strip('"')
            rdr_h = r_rdr.headers["etag"].strip('"')
            self.assertIn(f'href="/app.css?v={css_h}"', r_idx.text)
            self.assertIn(f'src="/app.js?v={app_h}"', r_idx.text)

            r_sw = await cx.get("/sw.js")
            self.assertEqual(r_sw.status_code, 200)
            self.assertEqual(r_sw.headers.get("cache-control"), "no-cache")
            ver, shell = _parse_sw(r_sw.text)
            self.assertRegex(ver, r"^bookplate-[0-9a-f]{12}$")
            self.assertIn("/", shell)
            self.assertIn("/index.html", shell)
            self.assertIn("/reader.html", shell)
            self.assertIn(f"/app.css?v={css_h}", shell)
            self.assertIn(f"/app.js?v={app_h}", shell)
            self.assertIn(f"/reader.js?v={rdr_h}", shell)
            for js_file in sorted((self.main.WEB_DIR / "js").glob("*.js")):
                rj = await cx.get(f"/js/{js_file.name}")
                jh = rj.headers["etag"].strip('"')
                self.assertIn(f"/js/{js_file.name}?v={jh}", shell)

            r_rdr_html = await cx.get("/reader.html")
            self.assertEqual(r_rdr_html.status_code, 200)
            for font_name in ("Literata-VF.woff2", "Literata-Italic-VF.woff2"):
                r_font = await cx.get(f"/fonts/{font_name}")
                fh = r_font.headers["etag"].strip('"')
                self.assertIn(f"url('/fonts/{font_name}?v={fh}')", r_rdr_html.text)
                self.assertIn(f"/fonts/{font_name}?v={fh}", shell)
            for viet_font in ("Literata-VF-viet.woff2", "Literata-Italic-VF-viet.woff2"):
                r_vfont = await cx.get(f"/fonts/{viet_font}")
                vfh = r_vfont.headers["etag"].strip('"')
                self.assertIn(f"/fonts/{viet_font}?v={vfh}", shell)
                # Vietnamese subsets must NOT be eagerly preloaded in reader.html
                self.assertNotIn(f'rel="preload" href="/fonts/{viet_font}', r_rdr_html.text)
            for fol_path in (
                "/foliate-js/view.js",
                "/foliate-js/epub.js",
                "/foliate-js/epubcfi.js",
                "/foliate-js/pdf.js",
                "/foliate-js/comic-book.js",
                "/foliate-js/mobi.js",
                "/foliate-js/fb2.js",
                "/foliate-js/fixed-layout.js",
                "/foliate-js/paginator.js",
                "/foliate-js/progress.js",
                "/foliate-js/overlayer.js",
                "/foliate-js/text-walker.js",
                "/foliate-js/search.js",
                "/foliate-js/tts.js",
                "/foliate-js/footnotes.js",
                "/foliate-js/sanitize.js",
                "/foliate-js/vendor/fflate.js",
                "/foliate-js/vendor/zip.js",
                "/foliate-js/vendor/pdfjs/pdf.mjs",
                "/foliate-js/vendor/pdfjs/pdf.worker.mjs",
                "/foliate-js/vendor/pdfjs/text_layer_builder.css",
                "/foliate-js/vendor/pdfjs/annotation_layer_builder.css",
            ):
                rf = await cx.get(fol_path)
                self.assertEqual(rf.status_code, 200, fol_path)
                fh = rf.headers["etag"].strip('"')
                self.assertIn(f"{fol_path}?v={fh}", shell)
            r_vf = await cx.get("/fonts/Literata-VF.woff2")
            vf_h = r_vf.headers["etag"].strip('"')
            self.assertIn(f'rel="preload" href="/fonts/Literata-VF.woff2?v={vf_h}"', r_rdr_html.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
