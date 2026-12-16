"""Z-Library adapter over the `zlib` CLI (brew: heartleo/tap/zlib, EAPI mobile-app API).

Why the CLI: z-lib's clearnet mirrors wall raw HTTP clients behind DiamWall
(JS proof-of-work) and the onion host sits behind Cloudflare — see plan Finding 2.
The CLI solves both automatically and exposes --json for search/profile.

One-time setup on the host:
  brew install heartleo/tap/zlib
  zlib login --eapi --email you@x --password ... --domain https://z-lib.gd
Session persists in ~/.config/zlib (host default) or per-account in
`data/zlib_accounts/<id>/` when the account pool is used. If a call fails
because the session is missing
or expired and zlib.email/zlib.password are configured (Admin → Settings), this
adapter re-logins
and retries once. NOTE: the CLI has no stdin/env password input, so the password
transits argv for the duration of a login (ps-visible on multi-user hosts).
"""
import asyncio
import contextvars
import html
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from .db import DATA_DIR
from . import metadata, settings

# Active account context (set by main.py's worker/endpoints while POOL_LOCK is
# held). Empty = legacy mode: the plain host ~/.config/zlib session and the
# zlib.* settings keys — search/limits still work that way when no pool exists.
_active: dict | None = None
_ACTIVE_CTX: contextvars.ContextVar[dict | None] = contextvars.ContextVar("zlib_active", default=None)


def _current_active() -> dict | None:
    return _ACTIVE_CTX.get() or _active


def _cfg_dir() -> Path:
    """The CLI session dir for the active account (or the host default)."""
    act = _current_active()
    if act:
        return Path(act["dir"]) / ".config" / "zlib"
    return Path.home() / ".config" / "zlib"


class ZlibUnavailable(Exception):
    pass


class ZlibConfigError(ZlibUnavailable):
    """Permanent configuration problem (CLI missing, no credentials) — retries can't help."""


def _clean_desc(s: str) -> str:
    """z-lib descriptions are third-party HTML — reduce to plain text.
    Tags are stripped before entity decoding; the frontend renders this as
    textContent, so nothing here can execute."""
    text = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_size(s: str) -> int | None:
    """'1.8 MB' -> bytes (approximate; display strings round). None if unparseable."""
    try:
        m = re.match(r"([\d.]+)\s*(B|kB|MB|GB|TB)", (s or "").strip(), re.I)
        if not m:
            return None
        mult = {"b": 1, "kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12}[m.group(2).lower()]
        return int(float(m.group(1)) * mult)
    except ValueError:  # e.g. "1.2.3 MB" — malformed input must not crash the worker
        return None


class Zlib:
    async def _spawn(self, *args: str):
        """Process seam (unit tests patch this): one zlib CLI invocation.
        With an active account, the child runs in that account's env: HOME +
        XDG_CONFIG_HOME sandbox its session dir (the CLI hardcodes
        ~/.config/zlib relative to the config dir — no config-dir flag), and
        ZLIB_DOMAIN pins the mirror from DB truth (host env/workdir .env would
        otherwise override everything, per the CLI's domain-resolution order)."""
        env = None
        act = _current_active()
        if act:
            d = Path(act["dir"])
            env = {**os.environ,
                   "HOME": str(d), "XDG_CONFIG_HOME": str(d / ".config"),
                   "ZLIB_DOMAIN": act.get("domain") or ""}
            if not env["ZLIB_DOMAIN"]:
                del env["ZLIB_DOMAIN"]
        return await asyncio.create_subprocess_exec(
            "zlib", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=env)

    async def _run(self, *args: str, timeout: float = 90) -> tuple[int, str, str]:
        proc = await self._spawn(*args)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()  # reap the killed process (else it lingers as a zombie)
            raise ZlibUnavailable(f"zlib {args[0]} timed out after {int(timeout)}s")
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        return (proc.returncode or 0,
                out.decode(errors="replace"),
                err.decode(errors="replace"))

    def _require_cli(self) -> None:
        if not shutil.which("zlib"):
            raise ZlibConfigError(
                "zlib CLI not installed — brew install heartleo/tap/zlib, then "
                "zlib login --eapi --email ... --password ... --domain https://z-lib.gd")

    @property
    def enabled(self) -> bool:
        return shutil.which("zlib") is not None

    def _creds(self) -> tuple[str, str] | None:
        act = _current_active()
        if act:
            c = act["creds"]
            return (c[0], c[1]) if c[0] and c[1] else None
        email, password = settings.get("zlib.email"), settings.get("zlib.password")
        return (email, password) if email and password else None

    def _domain(self) -> str:
        act = _current_active()
        if act:
            return act.get("domain") or "https://z-lib.gd"
        return settings.get("zlib.domain", "https://z-lib.gd")

    async def _healthy_domain(self, exclude: str) -> str | None:
        """First 'healthy' EAPI domain from `zlib doctor --eapi --json`, skipping
        `exclude`. None when doctor finds nothing / fails (caller keeps the error)."""
        try:
            rc, out, err = await self._run("doctor", "--eapi", "--json", timeout=90)
            if rc != 0:
                return None
            for d in json.loads(out):
                if d.get("status") == "healthy" and d.get("domain", "").rstrip("/") != exclude:
                    return d["domain"].rstrip("/")
        except (ValueError, TypeError, AttributeError):
            return None  # junk doctor output — never mask the original login error
        return None

    async def _login(self) -> None:
        """Fresh login, overwriting any stale session. If the configured mirror
        rejects the login, auto-heal: probe candidates with `zlib doctor --eapi`,
        retry once on a different healthy one, and persist it to settings
        (_ensure_session re-logins whenever session.json's domain differs from
        settings, so an unpersisted switch would flap back to the dead mirror)."""
        creds = self._creds()
        if not creds:
            raise ZlibConfigError("Z-Library account not configured — set it in Admin → Settings")
        domain = self._domain()
        rc, out, err = await self._run(
            "login", "--eapi", "--email", creds[0], "--password", creds[1],
            "--domain", domain, timeout=120)
        if rc != 0:
            alt = await self._healthy_domain(exclude=domain.rstrip("/"))
            if alt:
                rc, out, err = await self._run(
                    "login", "--eapi", "--email", creds[0], "--password", creds[1],
                    "--domain", alt, timeout=120)
                if rc == 0:
                    act = _current_active()
                    if act:
                        from . import zlib_accounts
                        zlib_accounts.update(act["id"], domain=alt)
                        act["domain"] = alt
                    else:
                        settings.set("zlib.domain", alt)
                    return
            raise ZlibUnavailable(
                f"Z-Library login failed: {(err or out).strip()[:200]}"
                + (" — all doctor-reported healthy mirrors failed too" if alt else
                   " — run `zlib doctor --eapi` and set a healthy mirror in Admin → Settings"))

    async def _ensure_session(self) -> None:
        """Login from env/DB creds when the CLI has no session, and RE-login when
        the configured domain changed since the stored session (the CLI pins the
        domain inside session.json — a Settings change alone would be ignored).
        Session expiry is handled by the re-login+retry in _run_authed."""
        self._require_cli()
        cfg = _cfg_dir()
        if cfg.is_dir() and any(cfg.iterdir()):
            if self._creds():
                try:
                    sess = json.loads((cfg / "session.json").read_text())
                except (OSError, ValueError):
                    sess = {}
                want = self._domain().rstrip("/")
                have = str(sess.get("domain", "")).rstrip("/")
                if have and want and have != want:
                    await self._login()
            return
        if self._creds():
            await self._login()

    async def _run_authed(self, *args: str, timeout: float = 90):
        """Run a session-requiring command; on failure, force one re-login and retry
        when the failure looks like an auth/session problem (covers sessions that
        expired on disk — _ensure_session can't see that). Other failures return
        unchanged: no re-auth on transient mirror errors (a logout would wipe a
        still-valid session). Exactly one retry: the follow-up runs via plain
        _run, not recursively."""
        rc, out, err = await self._run(*args, timeout=timeout)
        if rc == 0 or not self._creds():
            return rc, out, err
        if not any(s in (err + out).lower() for s in ("session", "login", "auth", "401")):
            return rc, out, err
        await self._run("logout", timeout=30)  # best effort: drop the stale session
        await self._login()
        return await self._run(*args, timeout=timeout)

    async def search_page(self, q: str, count: int = 20, page: int = 1,
                          ext: str = "") -> dict:
        """One page of search results: {results, page, total_pages}. The store
        UI pages with these; total_pages is the CLI's own count. ext narrows
        results server-side via the CLI's --ext flag."""
        await self._ensure_session()
        rc, out, err = await self._run_authed(
            "search", "--json", "-n", str(count), "-p", str(max(1, page)),
            *(("--ext", ext) if ext else ()), "--", q, timeout=90)
        if rc != 0:
            raise ZlibUnavailable(f"Z-Library search failed: {(err or out).strip()[:200]}")
        try:
            parsed = json.loads(out)
            books = parsed.get("books", []) if isinstance(parsed, dict) else None
            if books is None:
                raise ValueError("unexpected JSON shape")
        except (json.JSONDecodeError, ValueError) as e:
            raise ZlibUnavailable(f"Z-Library search returned junk: {e}") from e
        rows = [{
            "id": str(b.get("id", "")), "name": b.get("name", ""),
            "authors": ", ".join(b.get("authors") or []),
            "year": str(b.get("year") or ""),
            "extension": (b.get("extension") or "").lower(),
            "size": b.get("size", ""), "cover": b.get("cover", ""),
            "language": b.get("language", ""), "rating": str(b.get("rating", "")),
            "publisher": b.get("publisher", ""), "isbn": b.get("isbn", ""),
            "quality": str(b.get("quality", "")), "url": b.get("url", ""),
            "description": _clean_desc(b.get("description", "")),
        } for b in books[:count]]
        # only formats the reader can open — an unusable extension is hidden
        # rather than queued and stranded (empty = store didn't say: keep it)
        return {"results": [r for r in rows if not r["extension"] or r["extension"] in metadata.EXTS],
                "page": parsed.get("page", page),
                "total_pages": parsed.get("total_pages", 1)}

    async def search(self, q: str, count: int = 20, page: int = 1,
                     ext: str = "") -> list[dict]:
        return (await self.search_page(q, count, page, ext))["results"]

    async def limits(self) -> dict:
        await self._ensure_session()
        rc, out, err = await self._run_authed("profile", "--json", timeout=60)
        if rc != 0:
            raise ZlibUnavailable(f"Z-Library profile failed: {(err or out).strip()[:200]}")
        try:
            parsed = json.loads(out)
            if not isinstance(parsed, dict):
                raise ValueError("unexpected JSON shape")
            return parsed
        except (json.JSONDecodeError, ValueError) as e:
            raise ZlibUnavailable(f"Z-Library profile returned junk: {e}") from e

    async def history(self, page: int = 1, fmt: str = "") -> dict:
        """Account download history (CLI: /eapi/user/book/downloaded).
        Items carry id in 'id:hash' EAPI form — directly queueable via zlib.download."""
        await self._ensure_session()
        args = ["history", "--json", "-p", str(max(1, page))]
        if fmt:
            args += ["-f", fmt]
        rc, out, err = await self._run_authed(*args, timeout=60)
        if rc != 0:
            raise ZlibUnavailable(f"Z-Library history failed: {(err or out).strip()[:200]}")
        try:
            parsed = json.loads(out)
            items = parsed.get("items") if isinstance(parsed, dict) else None
            if items is None:
                raise ValueError("unexpected JSON shape")
        except (json.JSONDecodeError, ValueError) as e:
            raise ZlibUnavailable(f"Z-Library history returned junk: {e}") from e
        return {"items": items, "page": parsed.get("page", page),
                "total_pages": parsed.get("total_pages", 1)}

    async def download(self, book_id: str,
                       on_progress=None, expected_size: int | None = None) -> tuple[bytes, dict]:
        """Returns (file_bytes, meta) — meta['_filename'] is the CLI's own filename.
        The CLI emits no progress output; on_progress(done, total) polls the file
        growing in the download dir each second (total is the approximate size
        parsed from the search row, may be None). Auth failures re-login and
        retry once, same contract as _run_authed."""
        bid = str(book_id or "").strip()
        if not bid or bid.startswith("-") or re.search(r"[\s\x00-\x1f]", bid):
            raise ZlibUnavailable("invalid z-lib book id")
        await self._ensure_session()
        tmp = DATA_DIR / "tmp"
        tmp.mkdir(exist_ok=True)
        out_dir = Path(tempfile.mkdtemp(dir=tmp))

        async def once() -> tuple[int, str, str]:
            proc = await self._spawn("download", "--dir", str(out_dir), "--", bid)
            comm = asyncio.ensure_future(proc.communicate())
            loop = asyncio.get_event_loop()
            deadline = loop.time() + 600
            try:
                while not comm.done():
                    if loop.time() > deadline:
                        raise ZlibUnavailable("zlib download timed out after 600s")
                    await asyncio.wait({comm}, timeout=1.0)
                    if on_progress:
                        done = sum(f.stat().st_size for f in out_dir.iterdir() if f.is_file())
                        on_progress(done, expected_size)
                out, err = comm.result()
                return (proc.returncode or 0,
                        out.decode(errors="replace"), err.decode(errors="replace"))
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                if not comm.done():
                    comm.cancel()
                    try:
                        await comm
                    except BaseException:
                        pass

        try:
            rc, out, err = await once()
            if rc != 0 and self._creds() and any(
                    s in (err + out).lower() for s in ("session", "login", "auth", "401")):
                await self._run("logout", timeout=30)  # best effort: drop the stale session
                await self._login()
                for f in out_dir.iterdir():  # drop partial files from the failed attempt
                    if f.is_file():
                        f.unlink()
                rc, out, err = await once()
            files = list(out_dir.iterdir())
            if rc != 0 or not files:
                hint = (err or out).strip()[:200]
                raise ZlibUnavailable(f"Z-Library download failed: {hint or 'no file produced'}")
            f = max(files, key=lambda p: p.stat().st_mtime)  # newest = the delivered file
            if on_progress:
                on_progress(f.stat().st_size, f.stat().st_size)
            return f.read_bytes(), {"_filename": f.name}
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)


async def with_account(account: dict, coro_fn, *args, **kwargs):
    """Run coro_fn(*args, **kwargs) with `account` as the active account ctx.
    account: {id, dir, domain, creds:(email,password)}."""
    tok = _ACTIVE_CTX.set(account)
    try:
        return await coro_fn(*args, **kwargs)
    finally:
        _ACTIVE_CTX.reset(tok)


zlib = Zlib()
