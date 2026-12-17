#!/usr/bin/env python3
"""Regenerate the README screenshots (docs/images/*.png) from a running server.

Launches headless Chrome over CDP, signs in with the bootstrap admin, and
captures: Home, Library (context menu open), Book Store, and the book-detail
dialog (from a live z-lib search — skipped when the search returns nothing).

Pass `--demo-features` to spin up an isolated temporary showcase server with
seeded demo data and capture screenshots for the competitive feature expansion
(`smart-shelves.png`, `author-hub.png`, `book-journal.png`, `kobo-sync.png`,
`reader-powerups.png`, `public-share.png`).

Usage:
  .venv/bin/python scripts/capture_shots.py [--base http://127.0.0.1:8480]
  .venv/bin/python scripts/capture_shots.py --demo-features
Admin password: BOOKPLATE_ADMIN_PASS env, or data/initial_admin_password.
"""
import argparse
import base64
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import textwrap
import time
import urllib.request

from websockets.sync.client import connect

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SHOTS = [  # (filename, js to reach the state, settle seconds, extra js or None)
    ("home.png", "", 2.5, None),
    ("library.png", "document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()", 1.5,
     "document.querySelector('#grid .tile .tile-more').click()"),
    ("book-store.png", "document.querySelector('#nav-store').click()", 2.0, None),
]


def admin_token(base):
    pw = pathlib.Path(ROOT / "data/initial_admin_password")
    password = os.environ.get("BOOKPLATE_ADMIN_PASS") or pw.read_text().strip()
    req = urllib.request.Request(
        f"{base}/api/auth/login", method="POST",
        data=json.dumps({"username": "admin", "password": password}).encode(),
        headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req))["token"]


class CDP:
    def __init__(self, url):
        self.ws = connect(url, max_size=None)
        self.n = 0

    def cmd(self, method, **params):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=60))
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    def js(self, expr, await_promise=False):
        r = self.cmd("Runtime.evaluate", expression=expr, returnByValue=True,
                     awaitPromise=await_promise)
        if r.get("exceptionDetails"):
            raise RuntimeError(r["exceptionDetails"].get("exception", {}).get("description", "js error"))
        return r.get("result", {}).get("value")

    def shot(self, path):
        data = self.cmd("Page.captureScreenshot", format="png")["data"]
        pathlib.Path(path).write_bytes(base64.b64decode(data))
        print(f"  {path}")


def wait_for(cdp, expr, timeout, ok=lambda v: v):
    """Poll a js expression until ok(value) is truthy."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if ok(cdp.js(expr)):
                return True
        except RuntimeError:
            pass
        time.sleep(0.5)
    return False


def _make_demo_epub(title: str, author: str, *, series: str = "", series_idx: float | None = None,
                    categories: str = "", description: str = "", year: int = 1972,
                    body_paras: list[str] | None = None) -> bytes:
    from ebooklib import epub
    book = epub.EpubBook()
    book.set_identifier(f"demo-{title}-{author}")
    book.set_title(title)
    book.set_language("en")
    book.add_author(author)
    if description:
        book.add_metadata("DC", "description", description)
    for cat in [c.strip() for c in categories.split(",") if c.strip()]:
        book.add_metadata("DC", "subject", cat)
    if series:
        book.add_metadata("OPF", "meta", "", {"name": "calibre:series", "content": series})
        if series_idx is not None:
            book.add_metadata("OPF", "meta", "", {"name": "calibre:series_index", "content": str(series_idx)})
    paras = body_paras or [
        "Only in silence the word, only in dark the light, only in dying life: bright the hawk's flight on the empty sky.",
        "To light a candle is to cast a shadow. Across the archipelago of Earthsea, names carry weight and memory.",
        "He stood at the prow as the wind rose off Gont, watching the mist clear along the dark ridge of the island.",
    ]
    html_body = f"<h1>{title}</h1>" + "".join(f"<p>{p}</p>" for p in paras)
    c1 = epub.EpubHtml(title="Chapter I — The Edge of Gont", file_name="chap1.xhtml", lang="en")
    c1.content = html_body
    book.add_item(c1)
    book.toc = (epub.Link("chap1.xhtml", "Chapter I — The Edge of Gont", "c1"),)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", c1]
    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()


def _make_demo_pdf(title: str, author: str) -> bytes:
    from pypdf import PdfWriter
    w = PdfWriter()
    w.add_blank_page(width=400, height=600)
    w.add_metadata({"/Title": title, "/Author": author})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _make_demo_cover_png(title: str, author: str, bg: str = "#7C2D2D", accent: str = "#E3DDD0") -> bytes:
    import pymupdf
    lines = textwrap.wrap(title, width=15, max_lines=4, placeholder="…")
    title_svg = ""
    y = 230
    for ln in lines:
        title_svg += f'<text x="56" y="{y}" font-family="Georgia, serif" font-size="38" font-weight="bold" fill="#F6F3EC">{ln}</text>'
        y += 48
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="720" viewBox="0 0 480 720">'
        f'<rect width="480" height="720" fill="{bg}"/>'
        f'<rect x="28" y="28" width="424" height="664" fill="none" stroke="{accent}" stroke-opacity="0.45" stroke-width="2"/>'
        f'<line x1="56" y1="160" x2="136" y2="160" stroke="{accent}" stroke-width="3"/>'
        f'{title_svg}'
        f'<text x="56" y="616" font-family="sans-serif" font-size="22" fill="#F6F3EC" fill-opacity="0.88">{author}</text>'
        f'</svg>'
    )
    doc = pymupdf.open(stream=svg.encode(), filetype="svg")
    pix = doc[0].get_pixmap(dpi=144)
    out = pix.tobytes("png")
    doc.close()
    return out


def _capture_demo_features(out: pathlib.Path):
    import httpx
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-shots-demo-"))
    port = 8482
    base = f"http://127.0.0.1:{port}"
    password = "demo-shots-password"
    env = os.environ.copy()
    env["BOOKPLATE_DATA_DIR"] = str(tmp)
    env["BOOKPLATE_ADMIN_USER"] = "admin"
    env["BOOKPLATE_ADMIN_PASS"] = password
    uv = str(ROOT / ".venv" / "bin" / "uvicorn")

    proc = subprocess.Popen(
        [uv, "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )
    prof = f"/tmp/bookplate-shots-demo-profile-{time.time_ns()}"
    chrome = None
    try:
        for _ in range(40):
            try:
                r = httpx.get(f"{base}/api/health", timeout=2.0)
                if r.status_code == 200 and r.json().get("db") == "ok":
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("Demo server never started on 8482")

        cx = httpx.Client(base_url=base, timeout=15.0)
        tok = cx.post("/api/auth/login", json={"username": "admin", "password": password}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}

        # Create a household reader for Book Club notes
        u_res = cx.post("/api/admin/users", headers=h, json={
            "username": "clara", "email": "clara@example.com", "password": "secret6", "role": "user"
        })
        assert u_res.status_code == 200, u_res.text
        clara_tok = cx.post("/api/auth/login", json={"username": "clara", "password": "secret6"}).json()["token"]
        ch = {"Authorization": f"Bearer {clara_tok}"}

        # Upload showcase books
        specs = [
            ("A Wizard of Earthsea", "Ursula K. Le Guin", "Earthsea Cycle", 1, "Fantasy, Classic",
             "Ged was the greatest sorcerer in all Earthsea, yet once he was called Sparrowhawk, a reckless boy hungry for power and knowledge.", 1968, "#7C2D2D"),
            ("The Tombs of Atuan", "Ursula K. Le Guin", "Earthsea Cycle", 2, "Fantasy, Classic",
             "Tenar, priestess of the Nameless Ones, guards the labyrinthine tombs until a stranger enters seeking the broken Ring.", 1971, "#35513D"),
            ("The Farthest Shore", "Ursula K. Le Guin", "Earthsea Cycle", 3, "Fantasy, Classic",
             "Magic is draining from the Archipelago, and Archmage Ged sails with young Prince Arren to the edge of the world.", 1972, "#26221C"),
            ("The Left Hand of Darkness", "Ursula K. Le Guin", "", None, "Science Fiction, Classic",
             "A lone human emissary is sent to Winter, an icy alien world where inhabitants have no fixed gender.", 1969, "#485E70"),
            ("Dune", "Frank Herbert", "Dune Chronicles", 1, "Science Fiction, Classic",
             "On the desert planet Arrakis, Paul Atreides navigates prophecy, politics, and the giant sandworms guarding spice.", 1965, "#8A6A2F"),
        ]
        books = []
        for title, author, series, idx, cats, desc, year, bg in specs:
            eb = _make_demo_epub(title, author, series=series, series_idx=idx, categories=cats, description=desc, year=year)
            r = cx.post("/api/books", headers=h, files={"file": (f"{title}.epub", eb, "application/epub+zip")})
            assert r.status_code == 200, r.text
            bk = r.json()["book"]
            cx.patch(f"/api/books/{bk['id']}", headers=h, json={
                "title": title, "authors": author, "series": series or None, "series_index": idx,
                "categories": cats, "description": desc, "year": year, "language": "en",
            })
            png = _make_demo_cover_png(title, author, bg=bg)
            cx.put(f"/api/books/{bk['id']}/cover", headers=h, files={"file": ("cover.png", png, "image/png")})
            books.append(bk)

        # Upload PDF edition of A Wizard of Earthsea and link formats
        pdf_bytes = _make_demo_pdf("A Wizard of Earthsea", "Ursula K. Le Guin")
        pdf_bk = cx.post("/api/books", headers=h, files={"file": ("A Wizard of Earthsea.pdf", pdf_bytes, "application/pdf")}).json()["book"]
        cx.put(f"/api/books/{pdf_bk['id']}/cover", headers=h, files={"file": ("cover.png", _make_demo_cover_png("A Wizard of Earthsea", "Ursula K. Le Guin", bg="#7C2D2D"), "image/png")})
        cx.post(f"/api/books/{books[0]['id']}/group", headers=h, json={"other_book_id": pdf_bk["id"]})

        # Reading journal, ratings, locks, re-reads, progress
        cx.put(f"/api/books/{books[0]['id']}/meta", headers=h, json={
            "status": "read", "rating": 4.5, "started_at": "2026-10-02", "finished_at": "2026-10-14",
            "tags": "fantasy, classic, earthsea, favorite",
            "review": "Luminous prose about shadow, balance, and coming of age. Even better on a second read.",
            "reread_count": 1,
        })
        cx.post(f"/api/books/{books[0]['id']}/reads", headers=h, json={
            "started_at": "2024-03-10", "finished_at": "2024-03-19", "rating": 4.5, "notes": "First read in paperback"
        })
        cx.put(f"/api/books/{books[0]['id']}/locks", headers=h, json={"locked_fields": ["title", "authors", "series"]})
        cx.put(f"/api/books/{books[1]['id']}/meta", headers=h, json={"status": "reading", "rating": 4.5, "tags": "fantasy, earthsea"})
        cx.put(f"/api/books/{books[1]['id']}/progress", headers=h, json={"cfi": "epubcfi(/6/4!/4/2/2)", "pct": 42})
        cx.put(f"/api/books/{books[3]['id']}/meta", headers=h, json={"status": "read", "rating": 5.0, "tags": "sci-fi, classic"})
        cx.put(f"/api/books/{books[4]['id']}/meta", headers=h, json={"status": "want", "rating": 4.5, "tags": "sci-fi, epic"})

        # Smart Shelves
        ss = cx.post("/api/smart-shelves", headers=h, json={
            "name": "Top Rated Classics",
            "rules": {
                "match": "all",
                "rules": [
                    {"field": "categories", "op": "contains", "value": "Classic"},
                    {"field": "rating", "op": "gte", "value": 4},
                    {"field": "ext", "op": "eq", "value": "epub"},
                ],
            },
            "sort_by": "rating",
        }).json()
        cx.post("/api/smart-shelves", headers=h, json={
            "name": "Currently Reading",
            "rules": {"match": "all", "rules": [{"field": "status", "op": "eq", "value": "reading"}]},
            "sort_by": "recent",
        })

        # Wishlist
        cx.post("/api/wishlist", headers=h, json={
            "title": "The Dispossessed", "authors": "Ursula K. Le Guin", "notes": "Next up after Earthsea"
        })

        # Kindle device + Kobo sync token
        cx.post("/api/kindle/devices", headers=h, json={"label": "Kindle Paperwhite", "email": "reader_pw@kindle.com"})
        cx.post("/api/kobo/token", headers=h)

        # Share book[0] with Clara + Book Club annotations
        cx.post(f"/api/books/{books[0]['id']}/share", headers=h, json={"username": "clara"})
        cx.post(f"/api/books/{books[0]['id']}/annotations", headers=h, json={
            "cfi": "epubcfi(/6/4!/4/2/2,/1:0,/1:55)",
            "text": "Only in silence the word, only in dark the light, only in dying life.",
            "note": "Core theme of equilibrium in the archipelago.",
            "color": "yellow", "kind": "highlight", "shared": True,
        })
        cx.post(f"/api/books/{books[0]['id']}/annotations", headers=ch, json={
            "cfi": "epubcfi(/6/4!/4/2/4,/1:0,/1:42)",
            "text": "To light a candle is to cast a shadow.",
            "note": "Love how concise Le Guin's aphorisms are here.",
            "color": "blue", "kind": "highlight", "shared": True,
        })

        # Public share link
        pub = cx.post("/api/public-links", headers=h, json={
            "target_type": "book", "target_id": books[0]["id"],
            "label": "Book club copy", "max_downloads": 5, "expires_hours": 168,
        }).json()
        pub_url = pub["url"]

        # Launch Chrome CDP
        subprocess.run(["pkill", "-f", "remote-debugging-port=9224"], capture_output=True)
        chrome = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=9224",
             f"--user-data-dir={prof}", "--hide-scrollbars", "--window-size=1280,960",
             "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ws_url = None
        for _ in range(30):
            try:
                targets = json.load(urllib.request.urlopen("http://127.0.0.1:9224/json"))
                ws_url = next((t["webSocketDebuggerUrl"] for t in targets if t["type"] == "page"), None)
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not ws_url:
            raise RuntimeError("chrome devtools endpoint never came up")

        with connect(ws_url, max_size=None) as raw:
            cdp = CDP.__new__(CDP)
            cdp.ws, cdp.n = raw, 0
            cdp.cmd("Page.enable")
            cdp.cmd("Runtime.enable")
            print(f"capturing demo feature shots from {base}")
            cdp.cmd("Page.navigate", url=f"{base}/")
            assert wait_for(cdp, "!!document.querySelector('#auth-user') && !document.querySelector('#auth-view')?.hidden", 10), (
                f"auth view never appeared: booted={cdp.js('window.__booted')} text={cdp.js('document.body?.innerText?.slice(0,200)')}"
            )
            cdp.js("document.querySelector('#auth-user').value = 'admin'")
            cdp.js(f"document.querySelector('#auth-pass').value = {json.dumps(password)}")
            cdp.js("document.querySelector('#auth-submit').click()")
            if not wait_for(cdp, "!!document.querySelector('#home-stats .stat')", 15):
                err_txt = cdp.js("document.querySelector('#auth-error')?.textContent")
                booted = cdp.js("window.__booted")
                body_txt = cdp.js("document.body?.innerText?.slice(0, 400)")
                raise AssertionError(f"home never rendered (booted={booted}, auth_err={err_txt!r}, body={body_txt!r})")
            time.sleep(1.2)

            # 1. Smart Shelves builder over active Smart Shelf
            cdp.js(f"location.hash = '#smart-shelf/{ss['id']}'")
            assert wait_for(cdp, "document.querySelectorAll('#grid .tile').length > 0", 10), "smart shelf grid empty"
            cdp.js("document.querySelectorAll('.cover img[loading=lazy]').forEach(i => i.loading = 'eager')")
            time.sleep(0.8)
            cdp.js("document.querySelector('#smart-shelf-edit').click()")
            assert wait_for(cdp, "document.querySelector('#smart-shelf-dialog')?.open", 5), "smart shelf dialog didn't open"
            time.sleep(0.8)
            cdp.shot(out / "smart-shelves.png")
            cdp.js("document.querySelector('#ss-close').click()")

            # 2. Author Hub page
            cdp.js("location.hash = '#author/Ursula%20K.%20Le%20Guin'")
            assert wait_for(cdp, "document.querySelectorAll('#author-hub .tile').length >= 3", 10), "author hub didn't render"
            cdp.js("document.querySelectorAll('.cover img[loading=lazy]').forEach(i => i.loading = 'eager')")
            time.sleep(1.0)
            cdp.shot(out / "author-hub.png")

            # 3. Book Detail modal with Journal, half-stars, linked formats, locks
            cdp.js("location.hash = '#library'")
            assert wait_for(cdp, "document.querySelectorAll('#grid .tile').length >= 4", 10), "library grid empty"
            cdp.js("document.querySelectorAll('.cover img[loading=lazy]').forEach(i => i.loading = 'eager')")
            time.sleep(0.8)
            cdp.js("document.querySelector('#grid .tile .tile-more').click()")
            time.sleep(0.3)
            cdp.js("[...document.querySelectorAll('#ctx-menu button')].find(b => b.textContent.includes('Details'))?.click()")
            assert wait_for(cdp, "document.querySelector('#shelf-detail-dialog')?.open", 5), "detail dialog didn't open"
            time.sleep(0.5)
            cdp.js("[...document.querySelectorAll('#sd-formats-list button')].find(b => b.textContent.includes('EPUB'))?.click()")
            assert wait_for(cdp, "document.querySelectorAll('#sd-rereads-list > *').length >= 1", 8), "EPUB journal didn't populate"
            time.sleep(0.8)
            cdp.shot(out / "book-journal.png")
            cdp.js("document.querySelector('#sd-close').click()")

            # 4. Kobo Sync + Kindle devices panel
            cdp.js("location.hash = '#settings/devices'")
            assert wait_for(cdp, "!!document.querySelector('#kobo-sync-sec') && !document.querySelector('#admin-devices').hidden", 10), "devices tab didn't open"
            time.sleep(0.8)
            cdp.js("""(() => {
              const box = document.querySelector('#kobo-token-shown');
              if (box) {
                box.hidden = false;
                box.innerHTML = '<div><strong>Sync URL (shown once — save now):</strong></div><code>api_endpoint=http://127.0.0.1:8480/kobo/kobo_xxxxxxxxxxxxxxxxxxxxxxxx</code>';
              }
            })()""")
            time.sleep(0.5)
            cdp.shot(out / "kobo-sync.png")

            # 5. Web Reader with Book Club annotations + Shareable Quote Card
            cdp.cmd("Page.navigate", url=f"{base}/reader.html?id={books[0]['id']}")
            assert wait_for(cdp, "!!document.querySelector('foliate-view')", 15), "reader never loaded"
            time.sleep(1.5)
            # Advance from nav TOC onto Chapter I prose so real book text shows behind overlays
            cdp.js("document.querySelector('#next')?.click()")
            time.sleep(1.2)
            cdp.js("document.body.classList.remove('chrome-hidden')")
            cdp.js("if (document.querySelector('#anno-include-shared')) { document.querySelector('#anno-include-shared').checked = true; document.querySelector('#anno-include-shared').dispatchEvent(new Event('change')); }")
            cdp.js("document.querySelector('#btn-anno').click()")
            assert wait_for(cdp, "document.querySelectorAll('#anno-list .anno-row').length >= 2", 10), "annotations didn't load"
            # Render quote card preview in #quote-pop over the book page
            cdp.js("""(() => {
              const c = document.createElement('canvas'); c.width = 720; c.height = 720;
              const ctx = c.getContext('2d');
              ctx.fillStyle = '#F6F3EC'; ctx.fillRect(0, 0, 720, 720);
              ctx.strokeStyle = '#D8CFC0'; ctx.lineWidth = 2; ctx.strokeRect(30, 30, 660, 660);
              ctx.fillStyle = '#7C2D2D'; ctx.fillRect(64, 62, 54, 3);
              ctx.font = 'bold 64px Georgia, serif'; ctx.fillText('“', 60, 134);
              ctx.fillStyle = '#26221C'; ctx.font = '28px Georgia, serif';
              ctx.fillText('Only in silence the word,', 64, 230);
              ctx.fillText('only in dark the light,', 64, 274);
              ctx.fillText('only in dying life.', 64, 318);
              ctx.fillStyle = '#7C2D2D'; ctx.fillRect(64, 545, 42, 3);
              ctx.fillStyle = '#26221C'; ctx.font = 'bold 22px Georgia, serif';
              ctx.fillText('A Wizard of Earthsea', 64, 590);
              ctx.fillStyle = '#5C5549'; ctx.font = '18px system-ui, sans-serif';
              ctx.fillText('Ursula K. Le Guin', 64, 622);
              document.querySelector('#quote-preview').src = c.toDataURL('image/png');
              document.querySelector('#quote-pop').hidden = false;
            })()""")
            time.sleep(0.8)
            cdp.shot(out / "reader-powerups.png")

            # 6. Public Share guest page
            cdp.cmd("Page.navigate", url=f"{base}{pub_url}")
            assert wait_for(cdp, "document.body && document.body.innerText.includes('Wizard of Earthsea')", 10), "public share didn't render"
            time.sleep(0.8)
            cdp.shot(out / "public-share.png")
    finally:
        if chrome:
            chrome.terminate()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(prof, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8480")
    ap.add_argument("--demo-features", action="store_true",
                    help="Spin up a temp showcase server and capture screenshots for new features")
    args = ap.parse_args()
    out = ROOT / "docs/images"
    out.mkdir(exist_ok=True)
    if args.demo_features:
        _capture_demo_features(out)
        return
    base = args.base.rstrip("/")
    password = os.environ.get("BOOKPLATE_ADMIN_PASS") or (
        ROOT / "data/initial_admin_password").read_text().strip()
    token = admin_token(base)

    prof = f"/tmp/bookplate-shots-profile-{time.time_ns()}"  # fresh: stale profiles break image fetches
    subprocess.run(["pkill", "-f", "remote-debugging-port=9223"], capture_output=True)
    chrome = subprocess.Popen(
        [CHROME, "--headless=new", "--remote-debugging-port=9223",
         f"--user-data-dir={prof}", "--hide-scrollbars", "--window-size=1280,960",
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = None
        for _ in range(30):
            try:
                targets = json.load(urllib.request.urlopen("http://127.0.0.1:9223/json"))
                ws_url = next((t["webSocketDebuggerUrl"] for t in targets if t["type"] == "page"), None)
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not ws_url:
            raise RuntimeError("chrome devtools endpoint never came up")

        with connect(ws_url, max_size=None) as raw:
            cdp = CDP.__new__(CDP)
            cdp.ws, cdp.n = raw, 0
            cdp.cmd("Page.enable")
            cdp.cmd("Runtime.enable")
            print(f"capturing from {base}")
            cdp.cmd("Page.navigate", url=f"{base}/")
            time.sleep(1.5)
            # log in through the real form: the session cookie it sets is what
            # later authenticates <img> cover requests (a localStorage token
            # alone does not ride along on image fetches)
            cdp.js("document.querySelector('#auth-user').value = 'admin'")
            cdp.js(f"document.querySelector('#auth-pass').value = {json.dumps(password)}")
            cdp.js("document.querySelector('#auth-submit').click()")
            assert wait_for(cdp, "!!document.querySelector('#home-stats .stat')", 15), "home never rendered"
            time.sleep(2.0)
            # headless Chrome can defer lazy images past the screenshot —
            # force the covers eager so tiles render with real art
            cdp.js("document.querySelectorAll('.cover img[loading=lazy]')"
                   ".forEach(i => { i.loading = 'eager'; });")
            time.sleep(1.5)
            for name, nav_js, settle, extra in SHOTS:
                if nav_js:
                    cdp.js(nav_js)
                time.sleep(settle)
                if extra:
                    cdp.js(extra)
                    time.sleep(0.5)
                cdp.shot(out / name)

            # Ask AI: a real store-search turn → queue action card
            cdp.js("document.querySelector('#ai-btn').click()")
            time.sleep(0.5)
            cdp.js("document.querySelector('#ai-input').value = "
                   "'Search Z-Library for \\u201cthe pragmatic programmer\\u201d "
                   "and propose one edition to queue.'")
            cdp.js("document.querySelector('#ai-send').click()")
            if wait_for(cdp, "document.querySelectorAll('.ai-action').length > 0", 75):
                time.sleep(1.0)
                cdp.shot(out / "ai-chat.png")   # replaced only on a healthy turn
            else:
                print("  ai-chat.png SKIPPED — no action card; previous shot kept")
            cdp.js("document.querySelector('#ai-close').click()")

            # Settings → API: token created, shown-once box visible
            cdp.js("document.querySelector('#tab-settings').click()")
            cdp.js("document.querySelector('.admin-tab[data-tab=\"api\"]').click()")
            time.sleep(1.0)
            cdp.js("document.querySelector('#token-label').value = 'Claude Desktop'")
            cdp.js("document.querySelector('#token-form .btn-primary').click()")
            if wait_for(cdp, "!!document.querySelector('#token-shown code')", 10):
                time.sleep(0.5)
                # redact: never publish a live token in a committed screenshot
                cdp.js("document.querySelector('#token-shown code').textContent = "
                       "'bp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx  (copied)'")
            cdp.shot(out / "api-tokens.png")
            # cleanup: revoke the screenshot token so no live credential lingers
            token = admin_token(base)
            req = urllib.request.Request(f"{base}/api/tokens", headers={
                "Authorization": f"Bearer {token}"})
            for t in json.load(urllib.request.urlopen(req)):
                if t["label"] == "Claude Desktop":
                    urllib.request.urlopen(urllib.request.Request(
                        f"{base}/api/tokens/{t['id']}", method="DELETE",
                        headers={"Authorization": f"Bearer {token}"}))

            # book detail: live z-lib search -> first result row (skipped when none)
            cdp.js("document.querySelector('#nav-store').click()")
            time.sleep(1.0)
            cdp.js("const i = document.querySelector('#zlib-search'); i.value = 'python'; i.dispatchEvent(new Event('input'))")
            if wait_for(cdp, "document.querySelectorAll('.result-row').length", 30,
                        lambda n: n > 0):
                cdp.js("document.querySelector('.result-row').click()")
                time.sleep(3.0)
                cdp.shot(out / "book-detail.png")
            else:
                print("  book-detail.png skipped (z-lib search returned nothing)")
    finally:
        chrome.terminate()


if __name__ == "__main__":
    main()
