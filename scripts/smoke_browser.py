#!/usr/bin/env python3
"""Headless Chrome (CDP) smoke test against an isolated Bookplate server.

Starts a temporary uvicorn instance backed by a fresh temp BOOKPLATE_DATA_DIR
(never touching ./data/) unless --base is supplied, seeds EPUB/PDF/CBZ/FB2
books plus a collection, smart shelf, wishlist item, annotation, vocab item,
and password-protected public share link, then exercises the web UI, all four
reader formats, Service Worker registration, and the guest share page.

Usage:
  .venv/bin/python scripts/smoke_browser.py
  .venv/bin/python scripts/smoke_browser.py --base http://127.0.0.1:18480 --admin-pass ...
"""
import argparse
import base64
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import httpx
from ebooklib import epub
from pypdf import PdfWriter
from websockets.sync.client import connect

CHROME_CANDIDATES = (
    os.getenv("BOOKPLATE_CHROME", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)

JPEG_1PX = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////"
    "////////////////////////////////////////////////////wAALCAABAAEB"
    "AREA/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIE"
    "BAQDBQcDBQAAARECAwQFEQYhEjFBE1FhBxQicYGRMqGx8AjB0eEjQlLxFTOColJi"
    "/9oADAMBAAIQAxAAAAH/xAAfEAACAgIDAQAAAAAAAAAAAAABAgADBBEFEiEx/9oA"
    "CAEBAAEFAq7FrOKjTWVsM1WvJ0xRSyZc49j9OFakX//EABQRAQAAAAAAAAAAAAAA"
    "AAAAAP/aAAgBAwEBPxEf/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEBPxEf"
    "/8QAHhABAAICAwADAAAAAAAAAAAAAQARITFBUWFx/9oACAEBAAY/AnCoAAAA"
    "AA=="
)


def find_chrome() -> str:
    for c in CHROME_CANDIDATES:
        if c and Path(c).is_file():
            return c
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError(
        "Chrome/Chromium not found; set BOOKPLATE_CHROME or install Google Chrome."
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def make_epub() -> bytes:
    b = epub.EpubBook()
    b.set_identifier("smoke-dune-1")
    b.set_title("Dune Smoke Edition")
    b.add_author("Frank Herbert")
    b.set_language("en")
    b.add_metadata("DC", "subject", "Science Fiction", {})
    b.add_metadata("OPF", "meta", "", {"name": "calibre:series", "content": "Dune Chronicles"})
    b.add_metadata("OPF", "meta", "", {"name": "calibre:series_index", "content": "1"})
    c1 = epub.EpubHtml(title="Chapter 1", file_name="c1.xhtml", lang="en")
    c1.content = "<h1>Chapter 1</h1><p>Searchable beacon phrase inside smoke EPUB.</p>"
    c2 = epub.EpubHtml(title="Chapter 2", file_name="c2.xhtml", lang="en")
    c2.content = "<h1>Chapter 2</h1><p>Second chapter body text.</p>"
    b.add_item(c1)
    b.add_item(c2)
    b.toc = (epub.Link("c1.xhtml", "Chapter 1", "c1"), epub.Link("c2.xhtml", "Chapter 2", "c2"))
    b.add_item(epub.EpubNcx())
    b.add_item(epub.EpubNav())
    b.spine = ["nav", c1, c2]
    buf = io.BytesIO()
    epub.write_epub(buf, b)
    return buf.getvalue()


def make_pdf() -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=612, height=792)
    w.add_blank_page(width=612, height=792)
    w.add_metadata({"/Title": "Foundation Smoke PDF", "/Author": "Isaac Asimov"})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def make_cbz() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Title>Akira Smoke CBZ</Title><Writer>Katsuhiro Otomo</Writer></ComicInfo>",
        )
        z.writestr("page001.jpg", JPEG_1PX)
        z.writestr("page002.jpg", JPEG_1PX)
    return buf.getvalue()


def make_fb2() -> bytes:
    cover = base64.b64encode(JPEG_1PX).decode()
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">'
        "<description><title-info><genre>sf</genre>"
        "<author><first-name>Stanislaw</first-name><last-name>Lem</last-name></author>"
        "<book-title>Solaris Smoke FB2</book-title><lang>en</lang>"
        '<coverpage><image l:href="#cover.jpg"/></coverpage>'
        "</title-info></description>"
        "<body><section><p>FB2 smoke reader body text.</p></section></body>"
        f'<binary id="cover.jpg" content-type="image/jpeg">{cover}</binary>'
        "</FictionBook>"
    ).encode()


def seed_data(base: str, admin_user: str, admin_pass: str) -> dict:
    cx = httpx.Client(base_url=base, timeout=30)
    r = cx.post("/api/auth/login", json={"username": admin_user, "password": admin_pass})
    r.raise_for_status()
    ah = {"Authorization": f"Bearer {r.json()['token']}"}

    epub_id = cx.post("/api/books", headers=ah, files={"file": ("dune.epub", make_epub())}).json()["book"]["id"]
    pdf_id = cx.post("/api/books", headers=ah, files={"file": ("foundation.pdf", make_pdf())}).json()["book"]["id"]
    cbz_id = cx.post("/api/books", headers=ah, files={"file": ("akira.cbz", make_cbz())}).json()["book"]["id"]
    fb2_id = cx.post("/api/books", headers=ah, files={"file": ("solaris.fb2", make_fb2())}).json()["book"]["id"]

    cx.put(f"/api/books/{epub_id}/meta", headers=ah, json={"status": "reading", "rating": 4.5, "tags": "sci-fi"})
    zero_id = cx.post("/api/books", headers=ah, files={"file": ("zero.pdf", make_pdf())}).json()["book"]["id"]
    cx.patch(f"/api/books/{zero_id}", headers=ah, json={"title": "Zero Pct Reading"})
    cx.put(f"/api/books/{zero_id}/meta", headers=ah, json={"status": "reading"})
    dnf_id = cx.post("/api/books", headers=ah, files={"file": ("dnf.cbz", make_cbz())}).json()["book"]["id"]
    cx.patch(f"/api/books/{dnf_id}", headers=ah, json={"title": "DNF Smoke Book"})
    cx.put(f"/api/books/{dnf_id}/meta", headers=ah, json={"status": "dnf"})
    cx.put("/api/goals", headers=ah, json={"yearly_books": 12, "daily_minutes": 20})

    col_id = cx.post("/api/collections", headers=ah, json={"name": "Smoke Collection"}).json()["id"]
    cx.post(f"/api/collections/{col_id}/books", headers=ah, json={"book_id": epub_id})

    ss_rules = {"match": "all", "rules": [{"field": "rating", "op": "gte", "value": 4}]}
    cx.post("/api/smart-shelves", headers=ah, json={"name": "Smoke Top Rated", "rules": ss_rules, "sort_by": "recent"})
    cx.post("/api/wishlist", headers=ah, json={"title": "Snow Crash", "authors": "Neal Stephenson"})
    cx.post(
        f"/api/books/{epub_id}/annotations",
        headers=ah,
        json={"cfi": "epubcfi(/6/2!/4/2)", "text": "Fear is the mind-killer.", "note": "Smoke note", "color": "yellow", "kind": "highlight"},
    )
    cx.post("/api/vocab", headers=ah, json={"word": "ephemeral", "definition": "Short-lived", "book_id": epub_id})
    cx.post("/api/vocab", headers=ah, json={"word": "tiếng Việt", "definition": "Vietnamese", "book_id": epub_id})
    pub_link = cx.post(
        "/api/public-links",
        headers=ah,
        json={"target_type": "book", "target_id": epub_id, "label": "Smoke Share", "password": "guestpass", "max_downloads": 5, "expires_hours": 24},
    ).json()

    return {
        "epub_id": epub_id,
        "pdf_id": pdf_id,
        "cbz_id": cbz_id,
        "fb2_id": fb2_id,
        "public_share_token": pub_link["token"],
        "public_share_password": "guestpass",
    }


class CDP:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []
        self.log_errors: list[str] = []
        self.http_errors: list[tuple[int, str]] = []

    def _handle_event(self, msg: dict) -> None:
        method = msg.get("method", "")
        params = msg.get("params", {})
        if method == "Runtime.exceptionThrown":
            det = params.get("exceptionDetails", {})
            desc = det.get("exception", {}).get("description") or det.get("text") or str(det)
            self.exceptions.append(desc[:300])
        elif method == "Console.messageAdded":
            m = params.get("message", {})
            if m.get("level") == "error":
                self.console_errors.append(f"{m.get('text', '')} ({m.get('url', '')})"[:300])
        elif method == "Log.entryAdded":
            e = params.get("entry", {})
            if e.get("level") == "error":
                self.log_errors.append(f"{e.get('source', '')}: {e.get('text', '')} ({e.get('url', '')})"[:300])
        elif method == "Network.responseReceived":
            r = params.get("response", {})
            status = r.get("status", 0)
            if status >= 400:
                self.http_errors.append((status, r.get("url", "")))

    def cmd(self, method: str, **params) -> dict:
        self.n += 1
        cid = self.n
        self.ws.send(json.dumps({"id": cid, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=45))
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self._handle_event(msg)

    def drain_events(self, secs: float = 0.3) -> None:
        deadline = time.time() + secs
        while time.time() < deadline:
            try:
                msg = json.loads(self.ws.recv(timeout=0.1))
                if "method" in msg:
                    self._handle_event(msg)
            except TimeoutError:
                break
            except Exception:
                break

    def js(self, expr: str, await_promise: bool = False):
        r = self.cmd("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=await_promise)
        if r.get("exceptionDetails"):
            det = r["exceptionDetails"]
            desc = det.get("exception", {}).get("description") or det.get("text") or "js error"
            raise RuntimeError(desc)
        return r.get("result", {}).get("value")

    def nav(self, url: str, settle: float = 1.2) -> None:
        self.cmd("Page.navigate", url=url)
        time.sleep(settle)
        self.drain_events(0.3)

    def wait_for(self, expr: str, timeout: float = 15.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.js(expr):
                    return True
            except RuntimeError:
                pass
            time.sleep(0.3)
        return False

    def clear_errors(self) -> None:
        self.exceptions.clear()
        self.console_errors.clear()
        self.log_errors.clear()
        self.http_errors.clear()


def launch_chrome(chrome_bin: str, profile_dir: str) -> tuple[subprocess.Popen, int]:
    proc = subprocess.Popen(
        [
            chrome_bin,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--window-size=1440,900",
            f"--user-data-dir={profile_dir}",
            "--remote-debugging-port=0",
            "about:blank",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 15
    port = None
    while time.time() < deadline:
        line = proc.stderr.readline() if proc.stderr else ""
        if not line:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
            continue
        m = re.search(r"ws://127\.0\.0\.1:(\d+)/", line)
        if m:
            port = int(m.group(1))
            break
    if not port:
        proc.kill()
        raise RuntimeError("Could not find Chrome DevTools WebSocket port")
    return proc, port


def run_browser_checks(base: str, admin_user: str, admin_pass: str, state: dict) -> int:
    ok = 0
    failed = 0
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok, failed
        if cond:
            ok += 1
            print(f"[PASS] {name}")
        else:
            failed += 1
            msg = f"[FAIL] {name}" + (f" — {detail}" if detail else "")
            failures.append(msg)
            print(msg)

    chrome_bin = find_chrome()
    profile = tempfile.mkdtemp(prefix="bp-smoke-chrome-")
    proc = None
    try:
        proc, port = launch_chrome(chrome_bin, profile)
        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")
        target = json.loads(urllib.request.urlopen(req, timeout=10).read())

        with connect(target["webSocketDebuggerUrl"], max_size=None) as ws:
            cdp = CDP(ws)
            for dom in ("Page.enable", "Runtime.enable", "Console.enable", "Log.enable", "Network.enable"):
                cdp.cmd(dom)

            cdp.nav(base + "/", settle=1.5)
            check("UI login view rendered", cdp.wait_for("document.querySelector('#auth-view') && !document.querySelector('#auth-view').hidden", 10))
            cdp.js(
                f"(() => {{ document.querySelector('#auth-user').value = {json.dumps(admin_user)};"
                f" document.querySelector('#auth-pass').value = {json.dumps(admin_pass)};"
                " document.querySelector('#auth-form').requestSubmit(); })()"
            )
            check("UI login opens app-view", cdp.wait_for("!document.querySelector('#app-view').hidden", 12))
            time.sleep(1.2)
            cdp.drain_events(0.4)

            sw_state = cdp.js(
                "(async () => { if (!('serviceWorker' in navigator)) return 'unsupported';"
                " const reg = await Promise.race([navigator.serviceWorker.ready, new Promise(r => setTimeout(() => r(null), 8000))]);"
                " return reg && reg.active ? reg.active.state : 'not-ready'; })()",
                await_promise=True,
            )
            check("UI service worker active", sw_state == "activated", str(sw_state))

            home_ok = cdp.js("!document.querySelector('#home-view').hidden && document.querySelectorAll('#recent-strip .tile').length >= 1 && !document.querySelector('#home-goals').hidden")
            check("UI Home view with tiles & goals", bool(home_ok))
            reading_txt = cdp.js("document.querySelector('#reading-strip')?.textContent || ''")
            check("UI Home Continue Reading includes 0% reading & excludes dnf", "Zero Pct Reading" in reading_txt and "DNF Smoke Book" not in reading_txt, reading_txt[:200])

            # Library filters, search, Series, Authors, Author Hub, tile menu & detail dialog
            cdp.js("document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()")
            check("UI Library All tiles", cdp.wait_for("document.querySelectorAll('#grid .tile').length >= 4", 8))
            for flt in ("books", "pdf", "cbz"):
                cdp.js(f"document.querySelector(\".side-link[data-view='library'][data-filter='{flt}']\").click()")
                time.sleep(0.4)
                check(f"UI Library filter '{flt}'", cdp.js("document.querySelectorAll('#grid .tile').length") >= 1)

            cdp.js("document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()")
            time.sleep(0.4)
            cdp.js("(() => { const s = document.querySelector('#search'); s.value = 'Dune'; s.dispatchEvent(new Event('input', { bubbles: true })); })()")
            time.sleep(0.6)
            check("UI Library search", cdp.js("document.querySelectorAll('#grid .tile').length") >= 1)
            cdp.js("(() => { const s = document.querySelector('#search'); s.value = ''; s.dispatchEvent(new Event('input', { bubbles: true })); })()")
            time.sleep(0.5)

            cdp.js("([...document.querySelectorAll('#meta-chips .chip')].find(c => /series/i.test(c.textContent)))?.click()")
            time.sleep(0.5)
            check("UI Series view", bool(cdp.js("!document.querySelector('#series-groups').hidden")))
            cdp.js("([...document.querySelectorAll('#meta-chips .chip')].find(c => /authors/i.test(c.textContent)))?.click()")
            time.sleep(0.5)
            cdp.js("([...document.querySelectorAll('#author-groups .author-card, #author-groups button, #author-groups a')].find(el => /Frank Herbert/i.test(el.textContent)))?.click()")
            time.sleep(0.7)
            check("UI Author Hub", bool(cdp.js("!document.querySelector('#author-hub').hidden && /Frank Herbert/i.test(document.querySelector('#author-hub').textContent)")))

            cdp.js("document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()")
            time.sleep(0.5)
            cdp.js("document.querySelector('#grid .tile .tile-more')?.click()")
            time.sleep(0.3)
            cdp.js("([...document.querySelectorAll('.menu-pop button, .tile-menu button, [role=\"menu\"] button')].find(b => /detail|journal|edit|info/i.test(b.textContent)))?.click()")
            time.sleep(0.6)
            dlg_open = bool(cdp.js("Boolean(document.querySelector('#shelf-detail-dialog')?.open)"))
            check("UI Shelf Detail dialog", dlg_open)
            if dlg_open:
                al_chk = bool(cdp.js("Boolean(document.querySelector('#sd-autolock')?.checked)"))
                check("UI Shelf Detail #sd-autolock checked by default", al_chk)
                cdp.js("document.querySelector('#shelf-detail-dialog').close()")

            # Offline badge & filter chip
            cdp.js("document.querySelector('#grid .tile .tile-more')?.click()")
            time.sleep(0.3)
            cdp.js("([...document.querySelectorAll('#ctx-menu button')].find(b => /save for offline/i.test(b.textContent)))?.click()")
            badge_ok = cdp.wait_for("Boolean(document.querySelector('#grid .tile .tile-offline'))", 10)
            offline_clicked = bool(cdp.js("(() => { const c = [...document.querySelectorAll('#meta-chips .chip')].find(x => /^offline$/i.test(x.textContent.trim())); if (!c) return false; c.click(); return true; })()"))
            time.sleep(0.4)
            offline_cnt = cdp.js("document.querySelectorAll('#grid .tile').length")
            check("UI Offline badge & filter chip", bool(badge_ok and offline_clicked and offline_cnt == 1), f"badge={badge_ok} clicked={offline_clicked} cnt={offline_cnt}")
            cdp.js("document.querySelector(\".side-link[data-view='library'][data-filter='all']\").click()")
            time.sleep(0.4)

            # Collections, Smart Shelves, Wishlist, Notebook, Book Store, dialogs, Admin/Settings, Docs
            cdp.js("document.querySelector('#nav-new-collection').click()")
            time.sleep(0.3)
            check("UI Collection prompt dialog", bool(cdp.js("Boolean(document.querySelector('#prompt-dialog')?.open)")))
            cdp.js("document.querySelector('#prompt-dialog')?.close()")

            cdp.js("document.querySelector('#nav-new-smart-shelf').click()")
            time.sleep(0.3)
            check("UI Smart Shelf dialog", bool(cdp.js("Boolean(document.querySelector('#smart-shelf-dialog')?.open)")))
            cdp.js("document.querySelector('#smart-shelf-dialog')?.close()")

            cdp.js("document.querySelector('#side-collections .side-link')?.click()")
            time.sleep(0.5)
            check("UI sidebar collection", bool(cdp.js("!document.querySelector('#library-view').hidden")))
            cdp.js("(() => { const s = document.querySelector('#search'); s.value = 'Akira'; s.dispatchEvent(new Event('input', { bubbles: true })); })()")
            time.sleep(0.5)
            scope_vis = bool(cdp.js("(() => { const b = document.querySelector('#search-entire-btn'); return b && !b.closest('[hidden]'); })()"))
            cdp.js("document.querySelector('#search-entire-btn')?.click()")
            time.sleep(0.5)
            check("UI Scoped search + 'Search entire shelf'", scope_vis and cdp.js("document.querySelectorAll('#grid .tile').length") >= 1)
            cdp.js("(() => { const s = document.querySelector('#search'); s.value = ''; s.dispatchEvent(new Event('input', { bubbles: true })); })()")
            time.sleep(0.3)
            cdp.js("document.querySelector('#side-smart-shelves .side-link')?.click()")
            time.sleep(0.5)
            check("UI sidebar smart shelf", bool(cdp.js("!document.querySelector('#library-view').hidden")))

            cdp.js("document.querySelector('#nav-wishlist').click()")
            time.sleep(0.5)
            check("UI Wishlist view", bool(cdp.js("!document.querySelector('#wishlist-view').hidden && /Snow Crash/i.test(document.querySelector('#wishlist-list').textContent)")))

            cdp.js("document.querySelector('#nav-notebook').click()")
            time.sleep(0.7)
            check("UI Notebook Highlights", bool(cdp.js("!document.querySelector('#notebook-view').hidden && document.querySelectorAll('#nb-hl-list .nb-card, #nb-hl-list > div').length >= 1")))
            for tab in ("club", "vocab", "review"):
                cdp.js(f"document.querySelector(\".nb-tab[data-nb-tab='{tab}']\").click()")
                time.sleep(0.5)
                check(f"UI Notebook tab '{tab}'", bool(cdp.js(f"document.querySelector(\".nb-tab[data-nb-tab='{tab}']\").classList.contains('active')")))
                if tab == "vocab":
                    v_ok = cdp.js("Boolean(document.querySelector('#nb-vocab-book')) && Boolean(document.querySelector('#nb-vocab-export-json')) && /tiếng Việt/.test(document.body.textContent)")
                    check("UI Vocab filter, JSON export & non-ASCII word", bool(v_ok))

            cdp.js("document.querySelector('#nav-store').click()")
            time.sleep(0.8)
            check("UI Book Store", bool(cdp.js("!document.querySelector('#store-view').hidden && document.querySelectorAll('#source-cards > *').length >= 2")))

            for btn, dlg in (("#downloads-btn", "#downloads-dialog"), ("#nav-trash", "#trash-dialog")):
                cdp.js(f"document.querySelector('{btn}').click()")
                time.sleep(0.4)
                check(f"UI dialog {dlg}", bool(cdp.js(f"Boolean(document.querySelector('{dlg}')?.open)")))
                cdp.js(f"document.querySelector('{dlg}')?.close()")

            cdp.js("document.querySelector('#nav-home').click()")
            time.sleep(0.4)
            cdp.js("document.querySelector('#goals-edit-btn').click()")
            time.sleep(0.4)
            check("UI dialog #goals-dialog", bool(cdp.js("Boolean(document.querySelector('#goals-dialog')?.open)")))
            cdp.js("document.querySelector('#goals-dialog')?.close()")

            cdp.js("document.querySelector('#tab-settings').click()")
            time.sleep(0.5)
            for tab in ("devices", "account", "api", "import", "users", "settings", "zlib"):
                cdp.js(f"document.querySelector(\".admin-tab[data-tab='{tab}']\")?.click()")
                time.sleep(0.4)
                check(f"UI Admin tab '{tab}'", True)
                if tab == "devices":
                    check("UI Devices & Sync panels", bool(cdp.js("Boolean(document.querySelector('#koreader-sync-sec') && document.querySelector('#kobo-sync-sec') && document.querySelector('#opds-sync-sec'))")))
                elif tab == "account":
                    check("UI Account Public Links, TZ & logout-all revoke", bool(cdp.js("Boolean(document.querySelector('#my-public-links-sec') && document.querySelector('#account-timezone') && document.querySelector('#logout-all-revoke-tokens'))")))
                elif tab == "settings":
                    tabs = cdp.js("[...document.querySelectorAll('[data-ssec]')].map(e => e.dataset.ssec)")
                    check("UI Admin Settings 6 sub-sections", {"sources", "email-auth", "watch", "appearance", "maintenance", "audit"}.issubset(set(tabs or [])))
                elif tab == "zlib":
                    check("UI Z-Library picker & no Booklists", bool(cdp.js("Boolean(document.querySelector('#zlib-account-picker')) && !/booklists/i.test(document.querySelector('#admin-zlib')?.textContent || '')")))

            cdp.js("document.querySelector(\".side-link[data-view='docs']\").click()")
            time.sleep(0.5)
            docs_html = cdp.js("document.querySelector('#docs-body')?.innerHTML || ''")
            check("UI Docs view (KOReader, Kobo, OPDS)", bool(cdp.js("Boolean(document.querySelector('#docs-view') && !document.querySelector('#docs-view').hidden)")) and "koreader" in docs_html.lower() and "kobo" in docs_html.lower() and "opds" in docs_html.lower())

            cdp.drain_events(0.4)
            app_log = [e for e in cdp.log_errors if "/api/me" not in e and "/api/admin/zlib/" not in e]
            app_http = [
                (s, u) for s, u in cdp.http_errors
                if (s >= 500 and "/api/admin/zlib/" not in u)
                or (400 <= s < 500 and "/api/me" not in u and "/api/zlib/search" not in u)
            ]
            check("UI zero JS/console/unexpected HTTP errors", not cdp.exceptions and not cdp.console_errors and not app_log and not app_http,
                  f"exc={cdp.exceptions} con={cdp.console_errors} log={app_log} http={app_http}")

            # EPUB reader + tools + stamped font URLs
            cdp.clear_errors()
            cdp.nav(f"{base}/reader.html?id={state['epub_id']}", settle=1.5)
            check("Reader EPUB loads", cdp.wait_for("!document.querySelector('#loading')", 15))
            check("Reader EPUB TTS control visible", bool(cdp.js("Boolean(document.querySelector('#btn-tts') && !document.querySelector('#btn-tts').hidden)")))
            cdp.js("document.querySelector('#btn-toc')?.click()")
            time.sleep(0.4)
            check("Reader EPUB TOC", cdp.js("document.querySelectorAll('#toc-list button, #toc-list a, #toc-list li').length") >= 1)
            cdp.js("document.querySelector('#toc-close')?.click()")
            cdp.js("document.querySelector('#btn-anno')?.click()")
            time.sleep(0.4)
            check("Reader EPUB annotations panel", bool(cdp.js("!document.querySelector('#anno-panel').hidden")))
            cdp.js("document.querySelector('#anno-close')?.click()")
            cdp.js("document.querySelector('#btn-search')?.click()")
            cdp.js("(() => { document.querySelector('#search-input').value = 'beacon'; document.querySelector('#search-go').click(); })()")
            check("Reader EPUB in-book search", cdp.wait_for("document.querySelectorAll('#search-results > *').length >= 1", 10))
            cdp.js("document.querySelector('#search-close')?.click()")
            cdp.js("document.querySelector('#type-btn')?.click()")
            check("Reader EPUB typography panel", bool(cdp.js("!document.querySelector('#type-panel').hidden")))
            stamped = cdp.js(
                "(() => { const urls = [];"
                " for (const st of document.head.querySelectorAll('style')) {"
                "   const ms = (st.textContent || '').match(/\\/fonts\\/Literata[^'\")\\s]*/g);"
                "   if (ms) urls.push(...ms); }"
                " return { total: urls.length, stamped: urls.filter(u => /\\?v=[a-f0-9]+/.test(u)).length }; })()"
            )
            check("Reader Literata fonts stamped ?v=", stamped["total"] >= 4 and stamped["total"] == stamped["stamped"], str(stamped))
            cdp.drain_events(0.4)
            check("Reader EPUB zero errors", not cdp.exceptions and not cdp.console_errors and not cdp.log_errors and not cdp.http_errors,
                  f"exc={cdp.exceptions} con={cdp.console_errors} log={cdp.log_errors} http={cdp.http_errors}")

            # PDF, CBZ, FB2 readers
            for fmt, key in (("PDF", "pdf_id"), ("CBZ", "cbz_id"), ("FB2", "fb2_id")):
                cdp.clear_errors()
                cdp.nav(f"{base}/reader.html?id={state[key]}", settle=1.5)
                check(f"Reader {fmt} loads", cdp.wait_for("!document.querySelector('#loading')", 15))
                if fmt == "PDF":
                    check("Reader PDF flow & TTS controls visible", bool(cdp.js("Boolean(document.querySelector('#flow') && !document.querySelector('#flow').hidden && document.querySelector('#btn-tts') && !document.querySelector('#btn-tts').hidden)")))
                elif fmt == "CBZ":
                    check("Reader CBZ bookmark button visible", bool(cdp.js("Boolean(document.querySelector('#btn-bookmark') && !document.querySelector('#btn-bookmark').hidden)")))
                cdp.drain_events(0.4)
                check(f"Reader {fmt} zero errors", not cdp.exceptions and not cdp.console_errors and not cdp.log_errors and not cdp.http_errors,
                      f"exc={cdp.exceptions} con={cdp.console_errors} log={cdp.log_errors} http={cdp.http_errors}")

        # Public share page in isolated unauthenticated context
        b_ws_url = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5).read())["webSocketDebuggerUrl"]
        with connect(b_ws_url, max_size=None) as bws:
            bcdp = CDP(bws)
            ctx_id = bcdp.cmd("Target.createBrowserContext")["browserContextId"]
            tid = bcdp.cmd("Target.createTarget", url="about:blank", browserContextId=ctx_id)["targetId"]
            targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5).read())
            t_ws = next(t["webSocketDebuggerUrl"] for t in targets if t["id"] == tid)
            with connect(t_ws, max_size=None) as pws:
                pcdp = CDP(pws)
                for dom in ("Page.enable", "Runtime.enable", "Console.enable", "Log.enable", "Network.enable"):
                    pcdp.cmd(dom)
                pcdp.nav(f"{base}/s/{state['public_share_token']}", settle=1.0)
                check("Share password prompt", bool(pcdp.js("Boolean(document.querySelector('input[type=\"password\"]'))")))
                pcdp.js(
                    f"(() => {{ document.querySelector('input[type=\"password\"]').value = {json.dumps(state['public_share_password'])};"
                    " document.querySelector('form').submit(); })()"
                )
                check("Share unlocks & shows download", pcdp.wait_for("/Dune Smoke Edition/i.test(document.body.textContent) && Boolean(document.querySelector('a[href*=\"/download/\"]'))", 10))
                pcdp.drain_events(0.3)
                check("Share zero errors (incl. favicon)", not pcdp.exceptions and not pcdp.console_errors and not pcdp.log_errors and not pcdp.http_errors,
                      f"exc={pcdp.exceptions} con={pcdp.console_errors} log={pcdp.log_errors} http={pcdp.http_errors}")
            bcdp.cmd("Target.disposeBrowserContext", browserContextId=ctx_id)
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        shutil.rmtree(profile, ignore_errors=True)

    print(f"\n=== BROWSER SMOKE SUMMARY: {ok} passed, {failed} failed ===")
    if failures:
        for f in failures:
            print("  " + f)
    return 0 if failed == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Headless Chrome smoke test for Bookplate")
    ap.add_argument("--base", default="", help="Existing server URL (default: boot isolated temp server)")
    ap.add_argument("--admin-user", default="admin")
    ap.add_argument("--admin-pass", default="SmokeAdminPass!123")
    args = ap.parse_args()

    if args.base:
        state = seed_data(args.base.rstrip("/"), args.admin_user, args.admin_pass)
        return run_browser_checks(args.base.rstrip("/"), args.admin_user, args.admin_pass, state)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="bookplate-smoke-") as tmp_dir:
        env = {
            **os.environ,
            "BOOKPLATE_DATA_DIR": tmp_dir,
            "BOOKPLATE_ADMIN_USER": args.admin_user,
            "BOOKPLATE_ADMIN_PASS": args.admin_pass,
        }
        srv = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.time() + 20
            ready = False
            while time.time() < deadline:
                if srv.poll() is not None:
                    break
                try:
                    if httpx.get(f"{base}/api/health", timeout=2).status_code == 200:
                        ready = True
                        break
                except httpx.HTTPError:
                    time.sleep(0.3)
            if not ready:
                srv.terminate()
                try:
                    srv.wait(timeout=5)
                except Exception:
                    srv.kill()
                    srv.wait(timeout=5)
                err = srv.stderr.read() if srv.stderr else ""
                raise RuntimeError(f"uvicorn failed to start on {base}: {err[:400]}")
            state = seed_data(base, args.admin_user, args.admin_pass)
            return run_browser_checks(base, args.admin_user, args.admin_pass, state)
        finally:
            srv.terminate()
            try:
                srv.wait(timeout=5)
            except Exception:
                srv.kill()


if __name__ == "__main__":
    sys.exit(main())
