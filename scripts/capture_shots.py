#!/usr/bin/env python3
"""Regenerate the README screenshots (docs/images/*.png) from a running server.

Launches headless Chrome over CDP, signs in with the bootstrap admin, and
captures: Home, Library (context menu open), Book Store, and the book-detail
dialog (from a live z-lib search — skipped when the search returns nothing).

Pass `--demo-features` to spin up an isolated temporary showcase server with
seeded demo data and capture all 14 README showcase screenshots:
  home.png, library.png, book-store.png, book-detail.png, ai-chat.png,
  smart-shelves.png, author-hub.png, book-journal.png, notebook.png,
  daily-review.png, reader-powerups.png, kobo-sync.png, api-tokens.png,
  public-share.png

Usage:
  .venv/bin/python scripts/capture_shots.py [--base http://127.0.0.1:8480]
  .venv/bin/python scripts/capture_shots.py --demo-features
Admin password: BOOKPLATE_ADMIN_PASS env, or data/initial_admin_password.
"""
import argparse
import base64
import datetime
import io
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import textwrap
import time
import urllib.request
from xml.sax.saxutils import escape as xml_escape

from websockets.sync.client import connect

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SHOTS = [  # (filename, js to reach the state, settle seconds, extra js or None)
    ("home.png", "", 2.5, None),
    ("library.png", "document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()", 1.5,
     "document.querySelector('#grid .tile .tile-more').click()"),
    ("book-store.png", "document.querySelector('#nav-store').click()", 2.0, None),
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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

    def set_viewport(self, width: int, height: int):
        self.cmd(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=1,
            mobile=False,
        )

    def clear_viewport(self):
        self.cmd("Emulation.clearDeviceMetricsOverride")


def wait_for(cdp, expr, timeout, ok=lambda v: v):
    """Poll a js expression until ok(value) is truthy."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if ok(cdp.js(expr)):
                return True
        except RuntimeError:
            pass
        time.sleep(0.35)
    return False


def wait_images_loaded(cdp, timeout: float = 8.0):
    """Force lazy cover images eager and wait for all visible <img> elements."""
    cdp.js("document.querySelectorAll('img[loading=lazy]').forEach(i => { i.loading = 'eager'; });")
    wait_for(
        cdp,
        """(() => {
          const imgs = [...document.querySelectorAll('img')].filter(i => {
            if (!i.getAttribute('src') || i.hidden) return false;
            const r = i.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          });
          return imgs.every(i => i.complete);
        })()""",
        timeout,
    )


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


def _make_demo_cover_png(
    title: str,
    author: str,
    *,
    bg: str = "#7C2D2D",
    accent: str = "#E3DDD0",
    fg: str = "#F6F3EC",
    sub: str = "",
    style: str = "framed",
) -> bytes:
    """Render an editorial bookcloth cover PNG using one of four distinct layouts."""
    import pymupdf

    e_author = xml_escape(author.upper() if style in ("band", "minimal") else author)
    e_sub = xml_escape(sub)
    wrap_w = 13 if len(title) < 22 else 16
    lines = textwrap.wrap(title, width=wrap_w, max_lines=4, placeholder="…")
    font_size = 44 if len(lines) <= 2 and max((len(x) for x in lines), default=0) <= 13 else 36
    line_h = int(font_size * 1.2)

    if style == "framed":
        y0 = 235 if len(lines) <= 2 else 210
        title_svg = "".join(
            f'<text x="58" y="{y0 + i * line_h}" font-family="Georgia, serif" font-size="{font_size}" '
            f'font-weight="bold" fill="{fg}">{xml_escape(ln)}</text>'
            for i, ln in enumerate(lines)
        )
        sub_svg = (
            f'<text x="58" y="{y0 + len(lines) * line_h + 18}" font-family="Georgia, serif" '
            f'font-style="italic" font-size="19" fill="{accent}" fill-opacity="0.85">{e_sub}</text>'
            if sub else ""
        )
        inner = (
            f'<rect width="480" height="720" fill="{bg}"/>'
            f'<rect x="28" y="28" width="424" height="664" fill="none" stroke="{accent}" stroke-opacity="0.48" stroke-width="2"/>'
            f'<rect x="38" y="38" width="404" height="644" fill="none" stroke="{accent}" stroke-opacity="0.2" stroke-width="1"/>'
            f'<circle cx="240" cy="112" r="24" fill="none" stroke="{accent}" stroke-opacity="0.55" stroke-width="1.5"/>'
            f'<path d="M240 82 L240 142 M210 112 L270 112" stroke="{accent}" stroke-opacity="0.45" stroke-width="1"/>'
            f'<line x1="58" y1="168" x2="148" y2="168" stroke="{accent}" stroke-width="3"/>'
            f'{title_svg}{sub_svg}'
            f'<line x1="58" y1="572" x2="422" y2="572" stroke="{accent}" stroke-opacity="0.35" stroke-width="1"/>'
            f'<text x="58" y="616" font-family="sans-serif" font-size="22" letter-spacing="1" fill="{fg}" fill-opacity="0.92">{e_author}</text>'
        )
    elif style == "band":
        # Light paper cover with bold geometric cloth band at bottom and centered serif title
        y0 = 158 if len(lines) <= 2 else 138
        title_svg = "".join(
            f'<text x="240" y="{y0 + i * line_h}" text-anchor="middle" font-family="Georgia, serif" '
            f'font-size="{font_size}" font-weight="bold" fill="#231F1A">{xml_escape(ln)}</text>'
            for i, ln in enumerate(lines)
        )
        sub_svg = (
            f'<text x="240" y="646" text-anchor="middle" font-family="sans-serif" font-size="15" '
            f'letter-spacing="2" fill="#F4EFE6" fill-opacity="0.88">{e_sub}</text>'
            if sub else ""
        )
        inner = (
            f'<rect width="480" height="720" fill="#F4EFE6"/>'
            f'<rect x="0" y="0" width="480" height="22" fill="{bg}"/>'
            f'<rect x="0" y="420" width="480" height="300" fill="{bg}"/>'
            f'<circle cx="240" cy="420" r="118" fill="{accent}" fill-opacity="0.92"/>'
            f'<circle cx="240" cy="420" r="88" fill="{bg}" fill-opacity="0.22"/>'
            f'<path d="M168 446 Q240 368 312 446" fill="none" stroke="#F4EFE6" stroke-width="4" stroke-opacity="0.8"/>'
            f'<text x="240" y="88" text-anchor="middle" font-family="sans-serif" font-size="14" letter-spacing="3.5" fill="{bg}">{e_author}</text>'
            f'{title_svg}{sub_svg}'
        )
    elif style == "arch":
        # Deep jacket with central sunlit arch motif
        y0 = 136 if len(lines) <= 2 else 118
        title_svg = "".join(
            f'<text x="240" y="{y0 + i * line_h}" text-anchor="middle" font-family="Georgia, serif" '
            f'font-size="{font_size}" font-weight="bold" fill="{fg}">{xml_escape(ln)}</text>'
            for i, ln in enumerate(lines)
        )
        inner = (
            f'<rect width="480" height="720" fill="{bg}"/>'
            f'<path d="M98 598 L98 418 A142 142 0 0 1 382 418 L382 598 Z" fill="{accent}" fill-opacity="0.24"/>'
            f'<path d="M138 598 L138 430 A102 102 0 0 1 342 430 L342 598 Z" fill="{accent}" fill-opacity="0.44"/>'
            f'<circle cx="240" cy="402" r="46" fill="{fg}" fill-opacity="0.88"/>'
            f'<line x1="98" y1="598" x2="382" y2="598" stroke="{accent}" stroke-opacity="0.7" stroke-width="2"/>'
            f'{title_svg}'
            f'<text x="240" y="646" text-anchor="middle" font-family="sans-serif" font-size="18" letter-spacing="2" fill="{fg}" fill-opacity="0.9">{e_author}</text>'
        )
    else:
        # "minimal" — Swiss technical / modern typography grid
        y0 = 186 if len(lines) <= 2 else 166
        title_svg = "".join(
            f'<text x="48" y="{y0 + i * line_h}" font-family="sans-serif" font-size="{font_size - 2}" '
            f'font-weight="bold" fill="{fg}">{xml_escape(ln)}</text>'
            for i, ln in enumerate(lines)
        )
        grid_lines = "".join(
            f'<line x1="48" y1="{y}" x2="432" y2="{y}" stroke="{accent}" stroke-opacity="0.2" stroke-width="1"/>'
            for y in range(430, 560, 26)
        )
        inner = (
            f'<rect width="480" height="720" fill="{bg}"/>'
            f'<rect x="48" y="56" width="84" height="10" fill="{accent}"/>'
            f'<text x="48" y="102" font-family="sans-serif" font-size="15" font-weight="bold" letter-spacing="2.2" fill="{accent}">{e_sub or "EDITION"}</text>'
            f'{title_svg}'
            f'{grid_lines}'
            f'<rect x="48" y="456" width="128" height="24" fill="{accent}" fill-opacity="0.88"/>'
            f'<rect x="192" y="482" width="184" height="24" fill="{fg}" fill-opacity="0.26"/>'
            f'<rect x="96" y="508" width="220" height="24" fill="{accent}" fill-opacity="0.48"/>'
            f'<text x="48" y="624" font-family="sans-serif" font-size="18" font-weight="bold" letter-spacing="1.6" fill="{fg}" fill-opacity="0.92">{e_author}</text>'
            f'<line x1="48" y1="646" x2="432" y2="646" stroke="{fg}" stroke-opacity="0.3" stroke-width="1.5"/>'
        )

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="720" viewBox="0 0 480 720">'
        f'{inner}'
        f'</svg>'
    )
    doc = pymupdf.open(stream=svg.encode(), filetype="svg")
    pix = doc[0].get_pixmap(dpi=120)
    out = pix.tobytes("png")
    doc.close()
    return out


def _png_data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _capture_demo_features(out: pathlib.Path):
    import httpx
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-shots-demo-"))
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    password = "demo-shots-password"
    year_now = datetime.date.today().year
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
        for _ in range(50):
            try:
                r = httpx.get(f"{base}/api/health", timeout=2.0)
                if r.status_code == 200 and r.json().get("db") == "ok":
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError(f"Demo server never started on {port}")

        cx = httpx.Client(base_url=base, timeout=15.0)
        tok = cx.post("/api/auth/login", json={"username": "admin", "password": password}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}

        # Enable AI button & LibGen in isolated demo DB
        sr = cx.put("/api/admin/settings", headers=h, json={
            "values": {
                "ai.enabled": "1",
                "ai.api_key": "demo-key",
                "ai.model": "gpt-4o",
                "libgen.enabled": "1",
            }
        })
        assert sr.status_code == 200, sr.text

        # Household reader for Book Club notes and shared collections
        u_res = cx.post("/api/admin/users", headers=h, json={
            "username": "clara", "email": "clara@example.com", "password": "secret6", "role": "user"
        })
        assert u_res.status_code == 200, u_res.text
        clara_tok = cx.post("/api/auth/login", json={"username": "clara", "password": "secret6"}).json()["token"]
        ch = {"Authorization": f"Bearer {clara_tok}"}

        # Upload 8 editorial showcase EPUBs with varied bookcloth cover designs
        specs = [
            ("A Wizard of Earthsea", "Ursula K. Le Guin", "Earthsea Cycle", 1, "Fantasy, Classic",
             "Ged was the greatest sorcerer in all Earthsea, yet once he was called Sparrowhawk, a reckless boy hungry for power and knowledge.",
             1968, {"bg": "#7C2D2D", "accent": "#E8D7B9", "sub": "Earthsea Cycle · I", "style": "framed"}),
            ("The Tombs of Atuan", "Ursula K. Le Guin", "Earthsea Cycle", 2, "Fantasy, Classic",
             "Tenar, priestess of the Nameless Ones, guards the labyrinthine tombs until a stranger enters seeking the broken Ring.",
             1971, {"bg": "#2E4A3A", "accent": "#D8C9A6", "sub": "Earthsea Cycle · II", "style": "arch"}),
            ("The Farthest Shore", "Ursula K. Le Guin", "Earthsea Cycle", 3, "Fantasy, Classic",
             "Magic is draining from the Archipelago, and Archmage Ged sails with young Prince Arren to the edge of the world.",
             1972, {"bg": "#1F2630", "accent": "#CFA86E", "sub": "EARTHSEA CYCLE", "style": "band"}),
            ("The Left Hand of Darkness", "Ursula K. Le Guin", "", None, "Science Fiction, Classic",
             "A lone human emissary is sent to Winter, an icy alien world where inhabitants have no fixed gender.",
             1969, {"bg": "#3A5468", "accent": "#DCE7EE", "sub": "HAINISH CYCLE", "style": "arch"}),
            ("Dune", "Frank Herbert", "Dune Chronicles", 1, "Science Fiction, Classic",
             "On the desert planet Arrakis, Paul Atreides navigates prophecy, politics, and the giant sandworms guarding spice.",
             1965, {"bg": "#8C6229", "accent": "#F2DFB6", "sub": "ARRAKIS", "style": "band"}),
            ("Designing Data-Intensive Applications", "Martin Kleppmann", "", None, "Technology, Systems",
             "The big ideas behind reliable, scalable, and maintainable distributed systems, storage engines, and data pipelines.",
             2017, {"bg": "#223447", "accent": "#E07A5F", "sub": "SYSTEMS ARCHITECTURE", "style": "minimal"}),
            ("The Pragmatic Programmer", "David Thomas, Andrew Hunt", "", None, "Technology, Craft",
             "From journeyman to master: timeless practices for software craftsmanship, adaptability, and pragmatic engineering.",
             2019, {"bg": "#3B322C", "accent": "#D9A441", "sub": "20TH ANNIVERSARY", "style": "minimal"}),
            ("Piranesi", "Susanna Clarke", "", None, "Fantasy, Mystery",
             "Within the infinite marble halls of the House, tides rise up the staircases and Piranesi keeps careful journals of the statues.",
             2020, {"bg": "#4D465E", "accent": "#E6DCEB", "sub": "A Novel", "style": "framed"}),
        ]
        books = []
        cover_uris: dict[str, str] = {}
        for title, author, series, idx, cats, desc, year, ckw in specs:
            eb = _make_demo_epub(title, author, series=series, series_idx=idx, categories=cats, description=desc, year=year)
            r = cx.post("/api/books", headers=h, files={"file": (f"{title}.epub", eb, "application/epub+zip")})
            assert r.status_code == 200, r.text
            bk = r.json()["book"]
            cx.patch(f"/api/books/{bk['id']}", headers=h, json={
                "title": title, "authors": author, "series": series or None, "series_index": idx,
                "categories": cats, "description": desc, "year": year, "language": "en",
            })
            png = _make_demo_cover_png(title, author, **ckw)
            cx.put(f"/api/books/{bk['id']}/cover", headers=h, files={"file": ("cover.png", png, "image/png")})
            cover_uris[title] = _png_data_uri(png)
            books.append(bk)

        # Extra covers solely for Book Store & Book Detail mock entries (not on shelf)
        store_only_covers = {
            "The Dispossessed": _png_data_uri(_make_demo_cover_png(
                "The Dispossessed", "Ursula K. Le Guin", bg="#5C3A2E", accent="#E7C998", sub="AN AMBIGUOUS UTOPIA", style="band")),
            "The Lathe of Heaven": _png_data_uri(_make_demo_cover_png(
                "The Lathe of Heaven", "Ursula K. Le Guin", bg="#334B52", accent="#B8D4CC", sub="", style="arch")),
            "The Word for World Is Forest": _png_data_uri(_make_demo_cover_png(
                "The Word for World Is Forest", "Ursula K. Le Guin", bg="#2F4A36", accent="#D5E3C8", sub="", style="framed")),
            "The Ones Who Walk Away from Omelas": _png_data_uri(_make_demo_cover_png(
                "The Ones Who Walk Away from Omelas", "Ursula K. Le Guin", bg="#6B4D57", accent="#EFE0E5", sub="STORIES", style="minimal")),
        }

        # Upload PDF edition of A Wizard of Earthsea and link formats (Work Group)
        pdf_bytes = _make_demo_pdf("A Wizard of Earthsea", "Ursula K. Le Guin")
        pdf_bk = cx.post("/api/books", headers=h, files={"file": ("A Wizard of Earthsea.pdf", pdf_bytes, "application/pdf")}).json()["book"]
        cx.put(f"/api/books/{pdf_bk['id']}/cover", headers=h, files={
            "file": ("cover.png", _make_demo_cover_png(
                "A Wizard of Earthsea", "Ursula K. Le Guin", bg="#7C2D2D", accent="#E8D7B9", sub="PDF Edition", style="framed"), "image/png")
        })
        cx.post(f"/api/books/{books[0]['id']}/group", headers=h, json={"other_book_id": pdf_bk["id"]})

        # Reading journal, ratings, locks, re-reads, progress (finished dates in current year)
        cx.put(f"/api/books/{books[0]['id']}/meta", headers=h, json={
            "status": "read", "rating": 4.5,
            "started_at": f"{year_now}-02-04", "finished_at": f"{year_now}-02-18",
            "tags": "fantasy, classic, earthsea, favorite",
            "review": "Luminous prose about shadow, balance, and coming of age. Even better on a second read.",
            "reread_count": 1,
        })
        cx.post(f"/api/books/{books[0]['id']}/reads", headers=h, json={
            "started_at": f"{year_now - 2}-03-10", "finished_at": f"{year_now - 2}-03-19",
            "rating": 4.5, "notes": "First read in paperback",
        })
        cx.put(f"/api/books/{books[0]['id']}/locks", headers=h, json={"locked_fields": ["title", "authors", "series"]})

        cx.put(f"/api/books/{books[1]['id']}/meta", headers=h, json={"status": "reading", "rating": 4.5, "tags": "fantasy, earthsea"})
        cx.put(f"/api/books/{books[1]['id']}/progress", headers=h, json={"cfi": "epubcfi(/6/4!/4/2/2)", "pct": 42})

        cx.put(f"/api/books/{books[2]['id']}/meta", headers=h, json={"status": "want", "tags": "fantasy, earthsea"})

        cx.put(f"/api/books/{books[3]['id']}/meta", headers=h, json={
            "status": "read", "rating": 5.0,
            "started_at": f"{year_now}-04-02", "finished_at": f"{year_now}-04-16",
            "tags": "sci-fi, classic, favorite",
        })

        cx.put(f"/api/books/{books[4]['id']}/meta", headers=h, json={"status": "reading", "rating": 5.0, "tags": "sci-fi, epic, classic"})
        cx.put(f"/api/books/{books[4]['id']}/progress", headers=h, json={"cfi": "epubcfi(/6/6!/4/2/4)", "pct": 68})

        cx.put(f"/api/books/{books[5]['id']}/meta", headers=h, json={"status": "reading", "rating": 5.0, "tags": "tech, systems"})
        cx.put(f"/api/books/{books[5]['id']}/progress", headers=h, json={"cfi": "epubcfi(/6/8!/4/2/2)", "pct": 24})

        cx.put(f"/api/books/{books[6]['id']}/meta", headers=h, json={
            "status": "read", "rating": 4.5,
            "started_at": f"{year_now}-07-01", "finished_at": f"{year_now}-07-15",
            "tags": "tech, craft",
        })
        cx.put(f"/api/books/{books[7]['id']}/meta", headers=h, json={"status": "want", "tags": "fantasy, comfort-read"})

        # Reading goals + 16 days of active reading sessions in the temp DB
        cx.put("/api/goals", headers=h, json={"yearly_books": 24, "daily_minutes": 30})
        db_path = tmp / "ebook.db"
        now_utc = datetime.datetime.now(datetime.UTC)
        con = sqlite3.connect(db_path)
        try:
            admin_id = con.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            session_plan = [
                (0, books[1]["id"], 38, 42, 34),
                (1, books[4]["id"], 62, 68, 46),
                (2, books[5]["id"], 18, 24, 38),
                (3, books[1]["id"], 32, 38, 29),
                (4, books[4]["id"], 54, 62, 52),
                (5, books[5]["id"], 12, 18, 31),
                (6, books[1]["id"], 26, 32, 24),
                (7, books[4]["id"], 46, 54, 41),
                (8, books[0]["id"], 88, 100, 35),
                (9, books[3]["id"], 80, 100, 48),
                (10, books[4]["id"], 38, 46, 32),
                (11, books[5]["id"], 6, 12, 22),
                (12, books[1]["id"], 15, 26, 44),
                (13, books[0]["id"], 72, 88, 37),
                (14, books[6]["id"], 82, 100, 28),
                (15, books[4]["id"], 24, 38, 55),
            ]
            for days_ago, bid, p_from, p_to, mins in session_plan:
                ts = (now_utc - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
                con.execute(
                    "INSERT INTO reading_sessions(user_id, book_id, ts, pct_from, pct_to, minutes) VALUES (?,?,?,?,?,?)",
                    (admin_id, bid, ts, p_from, p_to, mins),
                )
            con.commit()
        finally:
            con.close()

        # Collections (including a shared Book Club collection)
        c1 = cx.post("/api/collections", headers=h, json={"name": "Sci-Fi & Fantasy"}).json()
        for b in (books[0], books[1], books[2], books[3], books[4]):
            cx.post(f"/api/collections/{c1['id']}/books", headers=h, json={"book_id": b["id"]})
        c2 = cx.post("/api/collections", headers=h, json={"name": "Systems & Craft"}).json()
        for b in (books[5], books[6]):
            cx.post(f"/api/collections/{c2['id']}/books", headers=h, json={"book_id": b["id"]})
        c3 = cx.post("/api/collections", headers=h, json={"name": "Book Club Picks"}).json()
        for b in (books[0], books[4], books[7]):
            cx.post(f"/api/collections/{c3['id']}/books", headers=h, json={"book_id": b["id"]})
        cx.post(f"/api/collections/{c3['id']}/shares", headers=h, json={"username": "clara", "can_edit": True})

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
        cx.post("/api/wishlist", headers=h, json={
            "title": "Project Hail Mary", "authors": "Andy Weir", "notes": "Recommended by book club"
        })

        # Devices & Sync: Kindle + Kobo token + KOReader password
        cx.post("/api/kindle/devices", headers=h, json={"label": "Kindle Paperwhite", "email": "reader_pw@kindle.com"})
        cx.post("/api/kobo/token", headers=h)
        cx.put("/api/koreader/config", headers=h, json={"sync_key": "demo-koreader-pass"})

        # Shared book + highlights & Book Club notes
        cx.post(f"/api/books/{books[0]['id']}/share", headers=h, json={"username": "clara"})
        a1 = cx.post(f"/api/books/{books[0]['id']}/annotations", headers=h, json={
            "cfi": "epubcfi(/6/4!/4/2/2,/1:0,/1:55)",
            "text": "Only in silence the word, only in dark the light, only in dying life: bright the hawk's flight on the empty sky.",
            "note": "Core theme of equilibrium in the archipelago.",
            "color": "yellow", "kind": "highlight", "shared": True,
            "tags": "equilibrium, quotes",
        })
        assert a1.status_code == 201, a1.text
        cx.patch(f"/api/annotations/{a1.json()['id']}", headers=h, json={"favorited": True})
        cx.post(f"/api/books/{books[0]['id']}/annotations", headers=ch, json={
            "cfi": "epubcfi(/6/4!/4/2/4,/1:0,/1:42)",
            "text": "To light a candle is to cast a shadow.",
            "note": "Love how concise Le Guin's aphorisms are here.",
            "color": "blue", "kind": "highlight", "shared": True,
            "tags": "book-club",
        })
        cx.post(f"/api/books/{books[4]['id']}/annotations", headers=h, json={
            "cfi": "epubcfi(/6/6!/4/2/4,/1:0,/1:64)",
            "text": "I must not fear. Fear is the mind-killer. Fear is the little-death that brings total obliteration.",
            "note": "Bene Gesserit litany — anchors Paul's arc across Arrakis.",
            "color": "green", "kind": "highlight", "shared": False,
            "tags": "philosophy, worldbuilding",
        })
        cx.post(f"/api/books/{books[5]['id']}/annotations", headers=h, json={
            "cfi": "epubcfi(/6/8!/4/2/2,/1:0,/1:78)",
            "text": "Reliability means continuing to work correctly, even when things go wrong.",
            "note": "Great framing for distinguishing faults from failures.",
            "color": "blue", "kind": "highlight", "shared": False,
            "tags": "systems, design",
        })

        # Vocabulary cards (feeds Notebook + Daily Review)
        vocab_items = [
            {
                "word": "archipelago",
                "definition": "A chain, cluster, or collection of islands scattered across a body of water.",
                "translation": "quần đảo",
                "target_lang": "Vietnamese",
                "context_sentence": "Across the archipelago of Earthsea, names carry weight and memory.",
                "notes": "From Italian arcipelago — 'chief sea'.",
                "tags": "geography, earthsea",
                "book_id": books[0]["id"],
                "cfi": "epubcfi(/6/4!/4/2/4)",
            },
            {
                "word": "equilibrium",
                "definition": "A state in which opposing forces, influences, or tendencies are balanced.",
                "translation": "trạng thái cân bằng",
                "target_lang": "Vietnamese",
                "context_sentence": "The Master Hand taught that magic depends on keeping the Equilibrium.",
                "tags": "philosophy, earthsea",
                "book_id": books[0]["id"],
            },
            {
                "word": "prescience",
                "definition": "The fact of knowing something before it takes place; foreknowledge.",
                "translation": "tiên tri, thấy trước",
                "target_lang": "Vietnamese",
                "context_sentence": "Spice granted glimpses of possible futures, yet prescience carried its own trap.",
                "tags": "dune, sci-fi",
                "book_id": books[4]["id"],
            },
            {
                "word": "ephemeral",
                "definition": "Lasting for a very short time; fleeting.",
                "translation": "phù du, ngắn ngủi",
                "target_lang": "Vietnamese",
                "context_sentence": "An ephemeral bloom across the dry basin of Arrakis.",
                "tags": "literary",
                "book_id": books[4]["id"],
            },
        ]
        for vi in vocab_items:
            vr = cx.post("/api/vocab", headers=h, json=vi)
            assert vr.status_code == 200, vr.text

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
            cdp.set_viewport(1280, 960)
            # Match Bookplate's warm cream paper theme across every screenshot
            cdp.cmd("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": "light"}])
            print(f"capturing 14 showcase shots from {base}")
            cdp.cmd("Page.navigate", url=f"{base}/")
            assert wait_for(cdp, "!!document.querySelector('#auth-user') && !document.querySelector('#auth-view')?.hidden", 10), (
                f"auth view never appeared: booted={cdp.js('window.__booted')} text={cdp.js('document.body?.innerText?.slice(0,200)')}"
            )
            cdp.js("localStorage.setItem('theme', 'day'); document.body.dataset.theme = 'day';")
            cdp.js("document.querySelector('#auth-user').value = 'admin'")
            cdp.js(f"document.querySelector('#auth-pass').value = {json.dumps(password)}")
            cdp.js("document.querySelector('#auth-submit').click()")
            if not wait_for(cdp, "!!document.querySelector('#home-stats .stat')", 15):
                err_txt = cdp.js("document.querySelector('#auth-error')?.textContent")
                booted = cdp.js("window.__booted")
                body_txt = cdp.js("document.body?.innerText?.slice(0, 400)")
                raise AssertionError(f"home never rendered (booted={booted}, auth_err={err_txt!r}, body={body_txt!r})")
            wait_images_loaded(cdp)
            time.sleep(0.8)

            # 1. Home (slightly taller viewport so stats, goals, review card, Continue & Recent all frame cleanly)
            cdp.set_viewport(1280, 1080)
            wait_images_loaded(cdp)
            time.sleep(0.5)
            cdp.shot(out / "home.png")
            cdp.set_viewport(1280, 960)

            # 2. Library (with Personal Tag chips, Group editions, ratings, and ⋯ menu open on rightmost row-1 tile)
            cdp.js("document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()")
            assert wait_for(cdp, "document.querySelectorAll('#grid .tile').length >= 6", 10), "library grid empty"
            wait_images_loaded(cdp)
            time.sleep(0.6)
            cdp.js("const tiles = document.querySelectorAll('#grid .tile'); (tiles[5] || tiles[0]).querySelector('.tile-more').click();")
            time.sleep(0.35)
            cdp.shot(out / "library.png")
            # Close context menu
            cdp.js("document.body.click()")

            # 3 & 4. Book Store + Book Detail (federated Z-Library + LibGen mock)
            earthsea_cover_url = f"{base}/api/books/{books[0]['id']}/cover"
            left_hand_cover_url = f"{base}/api/books/{books[3]['id']}/cover"
            store_rows = [
                {
                    "id": "demo-dispossessed",
                    "source": "zlibrary",
                    "name": "The Dispossessed: An Ambiguous Utopia",
                    "authors": "Ursula K. Le Guin",
                    "publisher": "Harper Voyager",
                    "year": "1974",
                    "language": "English",
                    "extension": "epub",
                    "size": "1.8 MB",
                    "rating": "4.8",
                    "quality": "5.0",
                    "isbn": "9780061054884",
                    "description": "A brilliant physicist from the anarchist moon Anarres travels to the wealthy capitalist world of Urras, risking exile to bridge two divided societies.",
                    "cover": earthsea_cover_url,
                    "url": "https://z-lib.gd/book/demo-dispossessed",
                    "alternatives": [
                        {
                            "id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
                            "source": "libgen",
                            "label": "LibGen",
                            "badge": "LibGen",
                            "has_quota": False,
                            "name": "The Dispossessed: An Ambiguous Utopia",
                            "authors": "Ursula K. Le Guin",
                            "extension": "epub",
                            "size": "1.7 MB",
                        }
                    ],
                },
                {
                    "id": "b1c2d3e4f5061728394a5b6c7d8e9f01",
                    "source": "libgen",
                    "name": "The Lathe of Heaven",
                    "authors": "Ursula K. Le Guin",
                    "publisher": "Scribner",
                    "year": "1971",
                    "language": "English",
                    "extension": "epub",
                    "size": "1.1 MB",
                    "rating": "4.6",
                    "isbn": "9781416556961",
                    "description": "George Orr discovers his dreams can literally reshape reality — until an ambitious psychiatrist tries to guide them.",
                    "cover": "",
                },
                {
                    "id": "demo-earthsea",
                    "source": "zlibrary",
                    "name": "A Wizard of Earthsea",
                    "authors": "Ursula K. Le Guin",
                    "publisher": "Parnassus Press",
                    "year": "1968",
                    "language": "English",
                    "extension": "epub",
                    "size": "2.4 MB",
                    "rating": "4.9",
                    "isbn": "9780547773742",
                    "in_library": True,
                    "book_id": books[0]["id"],
                    "cover": earthsea_cover_url,
                },
                {
                    "id": "c2d3e4f5061728394a5b6c7d8e9f0123",
                    "source": "libgen",
                    "name": "The Word for World Is Forest",
                    "authors": "Ursula K. Le Guin",
                    "publisher": "Tor Books",
                    "year": "1976",
                    "language": "English",
                    "extension": "epub",
                    "size": "0.9 MB",
                    "rating": "4.5",
                    "isbn": "9780765324641",
                    "cover": "",
                },
                {
                    "id": "demo-omelas",
                    "source": "zlibrary",
                    "name": "The Ones Who Walk Away from Omelas",
                    "authors": "Ursula K. Le Guin",
                    "publisher": "Harper Perennial",
                    "year": "1973",
                    "language": "English",
                    "extension": "pdf",
                    "size": "0.6 MB",
                    "rating": "4.7",
                    "cover": left_hand_cover_url,
                },
            ]
            store_mock_sources = {
                "sources": [
                    {"id": "zlibrary", "label": "Z-Library", "badge": "z-lib", "enabled": True, "has_quota": True, "status": "Connected"},
                    {"id": "libgen", "label": "LibGen", "badge": "LibGen", "enabled": True, "has_quota": False, "status": "Ready"},
                ],
                "default": "zlibrary",
            }
            store_mock_limits = {
                "total_remaining": 18,
                "total_allowed": 20,
                "accounts": [
                    {"id": 1, "label": "Primary", "email": "a***@example.com", "daily_remaining": 8, "daily_allowed": 10, "reset_at": "2026-12-30 00:00:00", "error": ""},
                    {"id": 2, "label": "Backup", "email": "b***@example.com", "daily_remaining": 10, "daily_allowed": 10, "reset_at": "2026-12-30 00:00:00", "error": ""},
                ],
            }
            mock_payload = json.dumps({
                "sources": store_mock_sources,
                "limits": store_mock_limits,
                "rows": store_rows,
            })
            cdp.cmd("Page.addScriptToEvaluateOnNewDocument", source=f"""(() => {{
              if (window.__storeMockInstalled) return;
              window.__storeMockInstalled = true;
              const mock = {mock_payload};
              const orig = window.fetch.bind(window);
              const jsonRes = (obj) => Promise.resolve(new Response(JSON.stringify(obj), {{
                status: 200, headers: {{ "Content-Type": "application/json" }},
              }}));
              window.fetch = (input, init) => {{
                if (sessionStorage.getItem('__useStoreMock') !== '1') return orig(input, init);
                const url = typeof input === "string" ? input : input?.url || "";
                if (url.includes("/api/sources/search") || url.includes("/api/sources/zlibrary/search") || url.includes("/api/sources/libgen/search")) {{
                  return jsonRes({{ results: mock.rows, page: 1, total_pages: 3, has_more: true }});
                }}
                if (/\\/api\\/sources(\\?|$)/.test(url)) {{
                  return jsonRes(mock.sources);
                }}
                if (url.includes("/api/zlib/limits")) {{
                  return jsonRes(mock.limits);
                }}
                if (/\\/api\\/me(\\?|$)/.test(url)) {{
                  return orig(input, init).then(r => r.json().then(me => {{
                    me.sources = Object.assign({{}}, me.sources || {{}}, {{
                      zlib: true,
                      libgen: true,
                      zlib_domain: "https://z-lib.gd",
                      items: mock.sources.sources,
                    }});
                    return new Response(JSON.stringify(me), {{
                      status: 200, headers: {{ "Content-Type": "application/json" }},
                    }});
                  }}));
                }}
                return orig(input, init);
              }};
            }})()""")
            cdp.js("sessionStorage.setItem('__useStoreMock', '1'); location.hash = '#store';")
            cdp.cmd("Page.reload", ignoreCache=False)
            assert wait_for(cdp, "document.querySelectorAll('#source-cards .source-card').length >= 2 && document.querySelector('#source-cards').innerText.includes('18 of 20')", 10), "source cards missing quota"
            cdp.js("const i = document.querySelector('#zlib-search'); i.value = 'Le Guin'; i.dispatchEvent(new Event('input'));")
            assert wait_for(cdp, "document.querySelectorAll('.result-row').length >= 4", 10), "store results missing"
            time.sleep(0.5)
            # Patch store-only covers with crisp local PNG data URIs
            cover_map = {**store_only_covers, "A Wizard of Earthsea": cover_uris["A Wizard of Earthsea"]}
            cdp.js(f"""(() => {{
              const cmap = {json.dumps(cover_map)};
              document.querySelectorAll('.result-row').forEach(row => {{
                const title = row.querySelector('.result-title')?.textContent || '';
                const key = Object.keys(cmap).find(k => title.includes(k));
                if (!key) return;
                let img = row.querySelector('img');
                if (!img) {{
                  const slot = row.querySelector('.result-cover') || row;
                  img = document.createElement('img');
                  img.alt = '';
                  slot.prepend(img);
                }}
                img.src = cmap[key];
                img.hidden = false;
              }});
            }})()""")
            wait_images_loaded(cdp)
            time.sleep(0.4)
            cdp.shot(out / "book-store.png")

            # 4. Book Detail dialog (from Store result with zero-quota LibGen alternative + Related strip)
            cdp.js("document.querySelector('.result-row').click()")
            assert wait_for(cdp, "document.querySelector('#detail-dialog')?.open && document.querySelectorAll('.related-item').length >= 2", 10), "book detail dialog didn't populate"
            time.sleep(0.4)
            cdp.js(f"""(() => {{
              const cmap = {json.dumps(cover_map)};
              const dc = document.querySelector('#detail-cover');
              if (dc) {{ dc.src = cmap['The Dispossessed']; dc.hidden = false; }}
              document.querySelectorAll('.related-item').forEach(item => {{
                const title = item.querySelector('.related-name')?.textContent || '';
                const key = Object.keys(cmap).find(k => title.includes(k));
                if (!key) return;
                let img = item.querySelector('img');
                if (!img) {{
                  img = document.createElement('img');
                  img.alt = '';
                  item.prepend(img);
                }}
                img.src = cmap[key];
                img.hidden = false;
              }});
            }})()""")
            wait_images_loaded(cdp)
            time.sleep(0.35)
            cdp.shot(out / "book-detail.png")
            cdp.js("document.querySelector('#detail-close').click()")
            cdp.js("sessionStorage.removeItem('__useStoreMock');")

            # 5. Ask AI (persisted Action Cards — multi-card queue + wishlist + Apply all)
            ai_history = [
                {"role": "user", "content": "Find me The Dispossessed by Ursula K. Le Guin and suggest a follow-up."},
                {
                    "role": "assistant",
                    "content": (
                        "I checked your shelf and both stores. You own **4 Le Guin books** already, and "
                        "*The Dispossessed* is on your **Wishlist**. Here are a zero-quota **LibGen** EPUB "
                        "and a follow-up to track:"
                    ),
                    "actions": [
                        {
                            "action": {
                                "type": "queue",
                                "id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
                                "source": "libgen",
                                "name": "The Dispossessed: An Ambiguous Utopia",
                                "authors": "Ursula K. Le Guin",
                                "extension": "epub",
                                "size": "1.7 MB",
                                "in_library": False,
                            },
                            "status": "idle",
                            "resolved": False,
                            "dismissed": False,
                            "detail": "",
                            "reused": False,
                            "applyLabel": "Add to queue",
                        },
                        {
                            "action": {
                                "type": "wishlist_add",
                                "title": "The Lathe of Heaven",
                                "authors": "Ursula K. Le Guin",
                                "notes": "Next Hainish/standalone pick",
                            },
                            "status": "idle",
                            "resolved": False,
                            "dismissed": False,
                            "detail": "",
                            "reused": False,
                            "applyLabel": "Add to Wishlist",
                        },
                    ],
                },
            ]
            cdp.js(f"localStorage.setItem('ai-history', {json.dumps(json.dumps(ai_history))})")
            cdp.cmd("Page.navigate", url=f"{base}/")
            assert wait_for(cdp, "!!document.querySelector('#ai-btn') && !document.querySelector('#ai-btn').hidden", 15), "AI button hidden after reload"
            time.sleep(0.6)
            cdp.js("document.querySelector('#ai-btn').click()")
            assert wait_for(cdp, "document.querySelectorAll('.ai-action').length >= 2", 8), "AI action cards missing"
            cdp.js("document.querySelector('#ai-messages').scrollTop = 0;")
            time.sleep(0.5)
            cdp.shot(out / "ai-chat.png")
            cdp.js("document.querySelector('#ai-close').click()")
            cdp.js("localStorage.removeItem('ai-history')")

            # 6. Smart Shelves builder over active Smart Shelf (with live matching preview)
            cdp.js(f"location.hash = '#smart-shelf/{ss['id']}'")
            assert wait_for(cdp, "document.querySelectorAll('#grid .tile').length > 0", 10), "smart shelf grid empty"
            wait_images_loaded(cdp)
            cdp.js("document.querySelector('#smart-shelf-edit').click()")
            assert wait_for(cdp, "document.querySelector('#smart-shelf-dialog')?.open && document.querySelectorAll('#ss-preview-list > *').length > 0", 8), "smart shelf preview didn't render"
            time.sleep(0.5)
            cdp.shot(out / "smart-shelves.png")
            cdp.js("document.querySelector('#ss-close').click()")

            # 7. Author Hub page (deduplicated editions & series)
            cdp.js("location.hash = '#author/Ursula%20K.%20Le%20Guin'")
            assert wait_for(cdp, "document.querySelectorAll('#author-hub .tile').length >= 4", 10), "author hub didn't render"
            wait_images_loaded(cdp)
            time.sleep(0.6)
            cdp.shot(out / "author-hub.png")

            # 8. Book Detail modal with Journal, half-stars, linked formats, locks
            cdp.set_viewport(1280, 1080)
            cdp.js("location.hash = '#library'")
            assert wait_for(cdp, "document.querySelectorAll('#grid .tile').length >= 6", 10), "library grid empty"
            wait_images_loaded(cdp)
            # Open A Wizard of Earthsea specifically
            cdp.js("""(() => {
              const tiles = [...document.querySelectorAll('#grid .tile')];
              const target = tiles.find(t => (t.textContent || '').includes('Wizard of Earthsea')) || tiles[0];
              target.querySelector('.tile-more').click();
            })()""")
            time.sleep(0.3)
            cdp.js("[...document.querySelectorAll('#ctx-menu button')].find(b => b.textContent.includes('Details'))?.click()")
            assert wait_for(cdp, "document.querySelector('#shelf-detail-dialog')?.open", 5), "detail dialog didn't open"
            time.sleep(0.4)
            cdp.js("[...document.querySelectorAll('#sd-formats-list button')].find(b => b.textContent.includes('EPUB'))?.click()")
            assert wait_for(cdp, "document.querySelectorAll('#sd-rereads-list > *').length >= 1", 8), "EPUB journal didn't populate"
            wait_images_loaded(cdp)
            time.sleep(0.5)
            cdp.shot(out / "book-journal.png")
            cdp.js("document.querySelector('#sd-close').click()")
            cdp.set_viewport(1280, 960)

            # 9. Unified Notebook (Highlights tab)
            cdp.js("document.querySelector('#nav-notebook').click()")
            assert wait_for(cdp, "document.querySelectorAll('#nb-hl-list .nb-card, #nb-hl-list article').length >= 3", 10), "notebook highlights empty"
            time.sleep(0.6)
            cdp.shot(out / "notebook.png")

            # 10. Daily Review (SM-2 Vocabulary flashcard revealed)
            cdp.js("document.querySelector('.nb-tab[data-nb-tab=\"review\"]').click()")
            assert wait_for(cdp, "!!document.querySelector('#nb-review-stage article, #nb-review-stage .nb-review-card')", 10), "daily review stage empty"
            cdp.js("document.querySelector('[data-rv-filter=\"vocab\"]')?.click()")
            assert wait_for(cdp, "!!document.querySelector('#nb-rv-reveal')", 8), "vocab reveal button missing"
            cdp.js("document.querySelector('#nb-rv-reveal').click()")
            assert wait_for(cdp, "document.querySelectorAll('#nb-review-stage [data-rv]').length >= 4", 5), "SM-2 buttons missing"
            time.sleep(0.5)
            cdp.shot(out / "daily-review.png")

            # 11. Web Reader with Book Club annotations + Shareable Quote Card
            cdp.cmd("Page.navigate", url=f"{base}/reader.html?id={books[0]['id']}")
            assert wait_for(cdp, "!!document.querySelector('foliate-view')", 15), "reader never loaded"
            time.sleep(1.5)
            cdp.js("document.querySelector('#next')?.click()")
            time.sleep(1.2)
            cdp.js("document.body.classList.remove('chrome-hidden')")
            cdp.js("if (document.querySelector('#anno-include-shared')) { document.querySelector('#anno-include-shared').checked = true; document.querySelector('#anno-include-shared').dispatchEvent(new Event('change')); }")
            cdp.js("document.querySelector('#btn-anno').click()")
            assert wait_for(cdp, "document.querySelectorAll('#anno-list .anno-row').length >= 2", 10), "annotations didn't load"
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
            time.sleep(0.6)
            cdp.shot(out / "reader-powerups.png")

            # 12. Settings → Devices & Sync (Kindle, Kobo Sync, KOReader Sync, OPDS)
            cdp.cmd("Page.navigate", url=f"{base}/#settings/devices")
            assert wait_for(cdp, "!!document.querySelector('#kobo-sync-sec') && !!document.querySelector('#admin-devices') && !document.querySelector('#admin-devices').hidden", 12), "devices tab didn't open"
            cdp.set_viewport(1280, 1280)
            time.sleep(0.7)
            cdp.js("""(() => {
              const box = document.querySelector('#kobo-token-shown');
              if (box) {
                box.hidden = false;
                box.innerHTML = '<div><strong>Sync URL (shown once — save now):</strong></div><code>api_endpoint=http://127.0.0.1:8480/kobo/kobo_xxxxxxxxxxxxxxxxxxxxxxxx</code>';
              }
              const kstat = document.querySelector('#kobo-status-line');
              if (kstat) kstat.textContent = kstat.textContent.replace(/kobo_[A-Za-z0-9_-]+/, 'kobo_xxxxxxxx');
              const kurl = document.querySelector('#koreader-sync-url');
              if (kurl) kurl.textContent = 'http://127.0.0.1:8480/api/koreader';
            })()""")
            time.sleep(0.4)
            cdp.shot(out / "kobo-sync.png")
            cdp.set_viewport(1280, 960)

            # 13. Settings → API (redacted shown-once token & row prefix)
            cdp.js("document.querySelector('.admin-tab[data-tab=\"api\"]').click()")
            assert wait_for(cdp, "!!document.querySelector('#token-label') && !document.querySelector('#admin-api').hidden", 8), "api tab didn't open"
            time.sleep(0.5)
            cdp.js("document.querySelector('#token-label').value = 'Claude Desktop'")
            cdp.js("document.querySelector('#token-form .btn-primary').click()")
            assert wait_for(cdp, "!!document.querySelector('#token-shown code')", 10), "token box didn't render"
            time.sleep(0.4)
            cdp.js("""(() => {
              document.querySelector('#token-shown code').textContent = 'bp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx  (copied)';
              document.querySelectorAll('#token-list *').forEach(el => {
                if (el.children.length === 0 && /bp_[A-Za-z0-9_-]+/.test(el.textContent || '')) {
                  el.textContent = el.textContent.replace(/bp_[A-Za-z0-9_-]+/, 'bp_xxxxxx');
                }
              });
            })()""")
            cdp.shot(out / "api-tokens.png")
            # Revoke the screenshot token
            for t in cx.get("/api/tokens", headers=h).json():
                if t.get("label") == "Claude Desktop":
                    cx.delete(f"/api/tokens/{t['id']}", headers=h)

            # 14. Public Share guest page
            cdp.cmd("Page.navigate", url=f"{base}{pub_url}")
            assert wait_for(cdp, "document.body && document.body.innerText.includes('Wizard of Earthsea')", 10), "public share didn't render"
            wait_images_loaded(cdp)
            time.sleep(0.6)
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
                    help="Spin up a temp showcase server and capture all 14 README screenshots")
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
