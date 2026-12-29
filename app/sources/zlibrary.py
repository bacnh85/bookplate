"""Deepened Z-Library BookSource: Account Pool, quota cache, CLI transport seam."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from typing import Protocol

import httpx

from .. import db, errors, metadata
from . import (
    BookSource,
    SourceConfigError,
    SourceError,
    SourceQuotaExhausted,
    SourceUnavailable,
    matches_language,
)


@dataclass
class AccountContext:
    """Explicit per-account runtime context (no ambient globals/contextvars)."""

    id: int
    dir: Path
    domain: str
    email: str
    password: str


class ZlibTransport(Protocol):
    """Internal transport seam for Z-Library CLI subprocess operations."""

    def __init__(self, *, http_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http_transport = http_transport

    def is_available(self) -> bool:
        ...

    async def run(
        self,
        account: AccountContext,
        *args: str,
        timeout: float = 90,
    ) -> tuple[int, str, str]:
        ...

    async def download(
        self,
        account: AccountContext,
        book_id: str,
        out_dir: Path,
        on_progress=None,
        expected_size: int | None = None,
        timeout: float = 600,
    ) -> tuple[int, str, str]:
        ...

    async def http_get(
        self,
        url: str,
        *,
        params: dict | None = None,
        cookies: dict | None = None,
        headers: dict | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, str]:
        ...


class CliZlibTransport:
    """Production CLI transport spawning the `zlib` binary per account."""

    def __init__(self, *, http_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http_transport = http_transport

    def is_available(self) -> bool:
        return shutil.which("zlib") is not None

    def _env(self, account: AccountContext) -> dict[str, str]:
        env = {
            **os.environ,
            "HOME": str(account.dir),
            "XDG_CONFIG_HOME": str(account.dir / ".config"),
        }
        if account.domain:
            env["ZLIB_DOMAIN"] = account.domain
        else:
            env.pop("ZLIB_DOMAIN", None)
        return env

    async def run(
        self,
        account: AccountContext,
        *args: str,
        timeout: float = 90,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "zlib",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(account),
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            cmd = args[0] if args else "cli"
            raise SourceUnavailable(f"zlib {cmd} timed out after {int(timeout)}s")
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        return (
            proc.returncode or 0,
            out.decode(errors="replace"),
            err.decode(errors="replace"),
        )

    async def download(
        self,
        account: AccountContext,
        book_id: str,
        out_dir: Path,
        on_progress=None,
        expected_size: int | None = None,
        timeout: float = 600,
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "zlib",
            "download",
            "--dir",
            str(out_dir),
            "--",
            book_id,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(account),
        )
        comm = asyncio.ensure_future(proc.communicate())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while not comm.done():
                if loop.time() > deadline:
                    raise SourceUnavailable(f"zlib download timed out after {int(timeout)}s")
                await asyncio.wait({comm}, timeout=1.0)
                if on_progress:
                    done = 0
                    for f in out_dir.iterdir():
                        try:
                            if f.is_file():
                                done += f.stat().st_size
                        except OSError:
                            continue
                    on_progress(done, expected_size)
            out, err = comm.result()
            return (
                proc.returncode or 0,
                out.decode(errors="replace"),
                err.decode(errors="replace"),
            )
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

    async def http_get(
        self,
        url: str,
        *,
        params: dict | None = None,
        cookies: dict | None = None,
        headers: dict | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, str]:
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                transport=self._http_transport,
            ) as cx:
                r = await cx.get(url, params=params, cookies=cookies, headers=headers)
        except httpx.HTTPError as e:
            raise SourceUnavailable(f"Z-Library unreachable: {e}") from e
        return r.status_code, r.text


def _clean_desc(s: str) -> str:
    """Reduce third-party HTML descriptions to plain text."""
    text = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


_ACCOUNT_UPDATE_COLS = frozenset(
    {"label", "email", "password", "domain", "enabled", "ord", "last_error", "updated_at"}
)
_STRONG_AUTH_ERR = re.compile(
    r"\b401\b|incorrect|invalid password|invalid email|invalid session|"
    r"invalid account|session expired|login required|unauthorized|"
    r"banned|suspended|credential",
    re.I,
)
_AUTH_ACCOUNT_ERR = re.compile(
    r"session|login|auth|password|creds|invalid|email|account",
    re.I,
)
_MIRROR_ERR = re.compile(
    r"network|timeout|timed out|connection|http_error|dns|unreachable|"
    r"reset by peer|mirror|502|503|504|403|forbidden|cloudflare|"
    r"bad gateway|service unavailable",
    re.I,
)


def _classify_auth_error(raw_err: str) -> bool:
    if _STRONG_AUTH_ERR.search(raw_err):
        return True
    if _MIRROR_ERR.search(raw_err):
        return False
    return bool(_AUTH_ACCOUNT_ERR.search(raw_err))


class _AccountAuthError(SourceUnavailable):
    """Per-account credential/session/auth failure eligible for pool failover."""


class ZLibrarySource(BookSource):
    id = "zlibrary"
    label = "Z-Library"
    badge = "z-lib"
    book_source_tag = "zlibrary"
    has_quota = True

    PROFILE_TTL = 600.0
    DEFAULT_DOMAIN = "https://z-lib.gd"
    QUOTA_ERR = re.compile(r"limit|quota|exceeded|daily|no file link", re.I)
    EAPI_FAIL_TTL = 600.0
    LIBRARY_CANDIDATES = [
        "/eapi/user/book/bookmarks",
        "/eapi/user/book/saved",
        "/eapi/user/savedbooks",
        "/eapi/bookmarks",
        "/eapi/user/book/library",
    ]
    BOOKLIST_CANDIDATES = [
        "/eapi/booklists",
        "/eapi/user/booklists",
        "/eapi/booklists/user",
    ]

    def __init__(
        self,
        transport: ZlibTransport | None = None,
        session_root: Path | None = None,
        now_fn=None,
        utc_now_fn=None,
    ) -> None:
        self._transport: ZlibTransport = transport if transport is not None else CliZlibTransport()
        self._session_root = Path(session_root) if session_root is not None else None
        self._now = now_fn or time.monotonic
        self._utc_now = utc_now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = asyncio.Lock()
        self._quota: dict[int, dict] = {}
        self._eapi_winners: dict[tuple[int, str, str], tuple[str | None, float | None]] = {}
        self._rr_next = 0

    def set_transport(self, transport: ZlibTransport) -> ZlibTransport:
        """Swap the CLI/EAPI transport adapter (e.g. for route-level tests)."""
        prev = self._transport
        self._transport = transport
        return prev

    @property
    def cli_available(self) -> bool:
        return bool(self._transport.is_available())

    @property
    def enabled(self) -> bool:
        return self.configured()

    def status_summary(self) -> str:
        accs = self.enabled_accounts()
        if not accs:
            return "Not configured"
        domain = str(accs[0]["domain"] or "").strip()
        return f"Connected · {domain}" if domain else "Connected"

    def validate_id(self, book_id: str) -> str:
        bid = str(book_id or "").strip()
        if not bid or bid.startswith("-") or re.search(r"[\s\x00-\x1f]", bid):
            raise ValueError("invalid z-lib book id")
        return bid

    # ---------- Account Pool CRUD & helpers ----------

    @staticmethod
    def mask_email(e: str) -> str:
        name, _, host = e.partition("@")
        if not host:
            return e
        return (name[:2] + "…" if len(name) > 2 else name + "…") + "@" + host

    def _session_base(self) -> Path:
        if self._session_root is not None:
            return self._session_root
        return db.DATA_DIR / "zlib_accounts"

    def account_dir(self, account_id: int) -> Path:
        return self._session_base() / str(account_id)

    def _cfg_dir(self, account: AccountContext) -> Path:
        return account.dir / ".config" / "zlib"

    def account_context(self, row: sqlite3.Row | dict) -> AccountContext:
        return AccountContext(
            id=int(row["id"]),
            dir=self.account_dir(int(row["id"])),
            domain=str(row["domain"] or ""),
            email=str(row["email"] or ""),
            password=str(row["password"] or ""),
        )

    def accounts(self) -> list[sqlite3.Row]:
        with db.conn() as con:
            return con.execute("SELECT * FROM zlib_accounts ORDER BY ord, id").fetchall()

    def enabled_accounts(self) -> list[sqlite3.Row]:
        with db.conn() as con:
            return con.execute(
                "SELECT * FROM zlib_accounts WHERE enabled=1 ORDER BY ord, id"
            ).fetchall()

    def configured(self) -> bool:
        with db.conn() as con:
            return bool(
                con.execute("SELECT 1 FROM zlib_accounts WHERE enabled=1 LIMIT 1").fetchone()
            )

    def get_account(self, account_id: int) -> sqlite3.Row | None:
        with db.conn() as con:
            return con.execute(
                "SELECT * FROM zlib_accounts WHERE id=?", (account_id,)
            ).fetchone()

    def create_account(
        self,
        label: str,
        email: str,
        password: str,
        domain: str = "",
    ) -> sqlite3.Row:
        norm_email = (email or "").strip().lower()
        norm_label = (label or "").strip()
        norm_domain = (domain or "").strip()
        with db.conn() as con:
            try:
                cur = con.execute(
                    "INSERT INTO zlib_accounts(label, email, password, domain) VALUES(?,?,?,?)",
                    (norm_label, norm_email, password, norm_domain),
                )
            except sqlite3.IntegrityError:
                raise errors.ConflictError(f"account {norm_email} already exists")
            return con.execute(
                "SELECT * FROM zlib_accounts WHERE id=?", (cur.lastrowid,)
            ).fetchone()

    def update_account(self, account_id: int, **fields) -> None:
        if not fields:
            return
        unknown = set(fields) - _ACCOUNT_UPDATE_COLS
        if unknown:
            raise ValueError(
                f"unknown zlib_accounts column(s): {', '.join(sorted(unknown))}"
            )
        fields["updated_at"] = self._utc_now().strftime("%Y-%m-%d %H:%M:%S")
        cols = ", ".join(f"{k}=?" for k in fields)
        with db.conn() as con:
            con.execute(
                f"UPDATE zlib_accounts SET {cols} WHERE id=?",
                (*fields.values(), account_id),
            )

    async def patch_account(self, account_id: int, **fields) -> None:
        clean = {k: v for k, v in fields.items() if v is not None}
        if "email" in clean:
            clean["email"] = str(clean["email"]).strip().lower()
        if "domain" in clean:
            clean["domain"] = str(clean["domain"]).strip()
        if "label" in clean:
            clean["label"] = str(clean["label"]).strip()
        if "password" in clean and not clean["password"]:
            del clean["password"]
        if not clean:
            return
        async with self._lock:
            try:
                self.update_account(account_id, **clean)
            except sqlite3.IntegrityError as e:
                raise errors.ConflictError("email already configured in pool") from e
            self.delete_session_cache(account_id)

    def _evict_eapi_winners(self, account_id: int) -> None:
        for k in [key for key in self._eapi_winners if key[0] == account_id]:
            self._eapi_winners.pop(k, None)

    def delete_account(self, account_id: int) -> None:
        with db.conn() as con:
            con.execute("DELETE FROM zlib_accounts WHERE id=?", (account_id,))
            con.execute("DELETE FROM zlib_usage WHERE account_id=?", (account_id,))
        shutil.rmtree(self.account_dir(account_id), ignore_errors=True)
        self._quota.pop(account_id, None)
        self._evict_eapi_winners(account_id)

    async def remove_account(self, account_id: int) -> None:
        async with self._lock:
            self.delete_account(account_id)

    def list_accounts_public(self) -> list[dict]:
        out: list[dict] = []
        for a in self.accounts():
            d = dict(a)
            d.pop("password", None)
            d["email_masked"] = self.mask_email(str(a["email"] or ""))
            q = self.cached_quota(a["id"], ttl=None)
            d["daily_remaining"] = q["remaining"] if q else None
            d["daily_allowed"] = q["allowed"] if q else None
            d["reset_at"] = q["reset_at"] if q else ""
            out.append(d)
        return out

    def record_event(
        self,
        account_id: int,
        event: str,
        limits: dict | None = None,
        detail: str = "",
    ) -> None:
        with db.conn() as con:
            con.execute(
                "INSERT INTO zlib_usage(account_id, event, daily_amount, daily_allowed,"
                " daily_remaining, detail) VALUES(?,?,?,?,?,?)",
                (
                    account_id,
                    event,
                    (limits or {}).get("daily_amount"),
                    (limits or {}).get("daily_allowed"),
                    (limits or {}).get("daily_remaining"),
                    detail[:300],
                ),
            )

    def usage(self, limit: int = 100) -> list[dict]:
        with db.conn() as con:
            rows = con.execute(
                "SELECT u.*, COALESCE(a.label, a.email) AS account"
                " FROM zlib_usage u LEFT JOIN zlib_accounts a ON a.id=u.account_id"
                " ORDER BY u.id DESC LIMIT ?",
                (max(1, min(500, limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def reset_at(self, parsed: str, now: datetime | None = None) -> str:
        cur = now if now is not None else self._utc_now()
        if parsed:
            m = re.match(r"(\d{2}):(\d{2})", parsed.strip())
            if m:
                hh, mm = int(m.group(1)), int(m.group(2))
                if 0 <= hh < 24 and 0 <= mm < 60:
                    nxt = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    if nxt <= cur:
                        nxt += timedelta(days=1)
                    return nxt.strftime("%Y-%m-%d %H:%M:%S")
        nxt = cur.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        return nxt.strftime("%Y-%m-%d %H:%M:%S")

    def _build_quota_entry(
        self,
        allowed: int,
        remaining: int,
        reset_raw: str = "",
        amount=None,
        now: datetime | None = None,
    ) -> dict:
        cur = now if now is not None else self._utc_now()
        return {
            "allowed": allowed,
            "remaining": remaining,
            "reset_at": self.reset_at(reset_raw, now=cur),
            "checked_at": self._now(),
            "day": cur.strftime("%Y-%m-%d"),
            "amount": amount,
        }

    def snapshot(self, account_id: int, limits: dict) -> dict:
        if self.get_account(account_id) is None:
            return {}
        try:
            allowed = int(limits.get("daily_allowed"))
            remaining = int(limits.get("daily_remaining"))
        except (TypeError, ValueError):
            return self._quota.get(account_id, {})
        prev = self._quota.get(account_id, {})
        now = self._utc_now()
        day = now.strftime("%Y-%m-%d")
        if prev.get("day") != day and prev:
            self.record_event(account_id, "reset", limits, f"day rolled {prev.get('day')} -> {day}")
        elif remaining > prev.get("remaining", remaining) and prev:
            self.record_event(account_id, "reset", limits)
        elif remaining == 0 and prev.get("remaining", 1) > 0:
            self.record_event(account_id, "exhausted", limits)
        self._quota[account_id] = self._build_quota_entry(
            allowed,
            remaining,
            reset_raw=str(limits.get("daily_reset") or ""),
            amount=limits.get("daily_amount"),
            now=now,
        )
        if not prev:
            self.record_event(account_id, "snapshot", limits)
        return self._quota[account_id]

    def cached_quota(self, account_id: int, ttl: float | None = PROFILE_TTL) -> dict | None:
        q = self._quota.get(account_id)
        if q and (ttl is None or self._now() - q["checked_at"] < ttl):
            return q
        return None

    def hydrate_quotas(self) -> int:
        """Warm in-memory ``_quota`` from today's latest ``zlib_usage`` rows so
        restarts never display '0 of 0' before the first live CLI poll completes.
        Entries are marked stale for ``PROFILE_TTL`` so the poller still refreshes them."""
        today = self._utc_now().strftime("%Y-%m-%d")
        hydrated = 0
        accs = self.enabled_accounts()
        if not accs:
            return 0
        with db.conn() as con:
            for a in accs:
                aid = int(a["id"])
                if aid in self._quota:
                    continue
                row = con.execute(
                    """SELECT ts, daily_allowed, daily_remaining, daily_amount
                       FROM zlib_usage
                       WHERE account_id=? AND daily_allowed IS NOT NULL AND daily_remaining IS NOT NULL
                         AND substr(ts, 1, 10) = ?
                       ORDER BY id DESC LIMIT 1""",
                    (aid, today),
                ).fetchone()
                if not row:
                    continue
                entry = self._build_quota_entry(
                    int(row["daily_allowed"]),
                    int(row["daily_remaining"]),
                    amount=row["daily_amount"],
                    now=self._utc_now(),
                )
                entry["checked_at"] = self._now() - self.PROFILE_TTL - 1.0
                self._quota[aid] = entry
                hydrated += 1
        return hydrated

    def pool_exhausted(self) -> str | None:
        accs = self.enabled_accounts()
        if not accs:
            return None
        resets: list[str] = []
        for a in accs:
            q = self.cached_quota(a["id"])
            if not q or q["remaining"] > 0:
                return None
            resets.append(q["reset_at"])
        return min(resets) if resets else None

    def pick_next(self, exclude: set[int] | tuple[int, ...] = ()) -> sqlite3.Row | None:
        excluded = set(exclude)
        accs = [a for a in self.enabled_accounts() if a["id"] not in excluded]
        if not accs:
            return None
        n = len(accs)
        for i in range(n):
            a = accs[(self._rr_next + i) % n]
            q = self.cached_quota(a["id"])
            if not q or q["remaining"] > 0:
                self._rr_next = (self._rr_next + i + 1) % n
                return a
        return None

    def note_failure(self, account_id: int, err: str) -> None:
        if self.get_account(account_id) is None:
            return
        self.update_account(account_id, last_error=err[:300])

    def clear_error(self, account_id: int) -> None:
        row = self.get_account(account_id)
        if row and row["last_error"]:
            self.update_account(account_id, last_error="")

    def delete_session_cache(self, account_id: int) -> None:
        shutil.rmtree(self.account_dir(account_id) / ".config", ignore_errors=True)
        self._quota.pop(account_id, None)
        self._evict_eapi_winners(account_id)

    def quota_summary(self) -> dict:
        total_remaining = 0
        total_allowed = 0
        accounts: list[dict] = []
        for a in self.enabled_accounts():
            q = self.cached_quota(a["id"], ttl=None)
            remaining = q["remaining"] if q else None
            allowed = q["allowed"] if q else None
            accounts.append(
                {
                    "id": a["id"],
                    "label": a["label"],
                    "email": self.mask_email(str(a["email"] or "")),
                    "daily_remaining": remaining,
                    "daily_allowed": allowed,
                    "reset_at": q["reset_at"] if q else "",
                    "error": a["last_error"],
                }
            )
            if isinstance(remaining, int):
                total_remaining += remaining
            if isinstance(allowed, int):
                total_allowed += allowed
        return {
            "total_remaining": total_remaining,
            "total_allowed": total_allowed,
            "accounts": accounts,
        }

    # ---------- CLI session lifecycle ----------

    def _require_cli(self) -> None:
        if not self._transport.is_available():
            raise SourceConfigError(
                "zlib CLI not installed — brew install heartleo/tap/zlib, then "
                "configure an account in Settings → Z-Library"
            )

    def _has_creds(self, ctx: AccountContext) -> bool:
        return bool(ctx.email and ctx.password)

    def _effective_domain(self, ctx: AccountContext) -> str:
        return ctx.domain or self.DEFAULT_DOMAIN

    @staticmethod
    def _is_auth_error(out: str, err: str) -> bool:
        return any(s in (err + out).lower() for s in ("session", "login", "auth", "401"))

    async def _healthy_domain(self, ctx: AccountContext, exclude: str) -> str | None:
        try:
            rc, out, _ = await self._transport.run(
                ctx, "doctor", "--eapi", "--json", timeout=90
            )
            if rc != 0:
                return None
            for d in json.loads(out):
                if d.get("status") == "healthy" and d.get("domain", "").rstrip("/") != exclude:
                    return d["domain"].rstrip("/")
        except (ValueError, TypeError, AttributeError, SourceUnavailable):
            return None
        return None

    async def _login(self, ctx: AccountContext) -> None:
        if not self._has_creds(ctx):
            raise SourceConfigError(
                "Z-Library account not configured — missing email or password"
            )
        domain = self._effective_domain(ctx)
        rc, out, err = await self._transport.run(
            ctx,
            "login",
            "--eapi",
            "--email",
            ctx.email,
            "--password",
            ctx.password,
            "--domain",
            domain,
            timeout=120,
        )
        if rc != 0:
            alt = await self._healthy_domain(ctx, exclude=domain.rstrip("/"))
            if alt:
                rc, out, err = await self._transport.run(
                    ctx,
                    "login",
                    "--eapi",
                    "--email",
                    ctx.email,
                    "--password",
                    ctx.password,
                    "--domain",
                    alt,
                    timeout=120,
                )
                if rc == 0:
                    self.update_account(ctx.id, domain=alt)
                    ctx.domain = alt
                    return
            raw_err = (err or out).strip()
            msg = (
                f"Z-Library login failed: {raw_err[:200]}"
                + (
                    " — all doctor-reported healthy mirrors failed too"
                    if alt
                    else " — run `zlib doctor --eapi` and set a healthy mirror in Settings → Z-Library"
                )
            )
            if _classify_auth_error(raw_err):
                raise _AccountAuthError(msg)
            raise SourceUnavailable(msg)

    async def _ensure_session(self, ctx: AccountContext) -> None:
        self._require_cli()
        cfg = self._cfg_dir(ctx)
        if cfg.is_dir() and any(cfg.iterdir()):
            if self._has_creds(ctx):
                try:
                    sess = json.loads((cfg / "session.json").read_text())
                except (OSError, ValueError):
                    sess = {}
                want = self._effective_domain(ctx).rstrip("/")
                have = str(sess.get("domain", "")).rstrip("/")
                if have and want and have != want:
                    await self._login(ctx)
            return
        if self._has_creds(ctx):
            await self._login(ctx)
        else:
            raise SourceConfigError(
                "Z-Library account not configured — missing email or password"
            )

    async def _relogin(self, ctx: AccountContext) -> None:
        try:
            await self._transport.run(ctx, "logout", timeout=30)
        except SourceUnavailable:
            pass
        await self._login(ctx)

    async def _run_authed(
        self,
        ctx: AccountContext,
        *args: str,
        timeout: float = 90,
    ) -> tuple[int, str, str]:
        rc, out, err = await self._transport.run(ctx, *args, timeout=timeout)
        if rc == 0 or not self._has_creds(ctx) or not self._is_auth_error(out, err):
            return rc, out, err
        await self._relogin(ctx)
        return await self._transport.run(ctx, *args, timeout=timeout)

    async def _limits_for(self, ctx: AccountContext) -> dict:
        await self._ensure_session(ctx)
        rc, out, err = await self._run_authed(ctx, "profile", "--json", timeout=60)
        if rc != 0:
            raise SourceUnavailable(f"Z-Library profile failed: {(err or out).strip()[:200]}")
        try:
            parsed = json.loads(out)
            if not isinstance(parsed, dict):
                raise ValueError("unexpected JSON shape")
            return parsed
        except (json.JSONDecodeError, ValueError) as e:
            raise SourceUnavailable(f"Z-Library profile returned junk: {e}") from e

    async def _history_for(
        self,
        ctx: AccountContext,
        page: int = 1,
        fmt: str = "",
    ) -> dict:
        await self._ensure_session(ctx)
        args = ["history", "--json", "-p", str(max(1, page))]
        if fmt:
            args += ["-f", fmt]
        rc, out, err = await self._run_authed(ctx, *args, timeout=60)
        if rc != 0:
            raise SourceUnavailable(f"Z-Library history failed: {(err or out).strip()[:200]}")
        try:
            parsed = json.loads(out)
            items = parsed.get("items") if isinstance(parsed, dict) else None
            if items is None:
                raise ValueError("unexpected JSON shape")
        except (json.JSONDecodeError, ValueError) as e:
            raise SourceUnavailable(f"Z-Library history returned junk: {e}") from e
        return {
            "items": items,
            "page": parsed.get("page", page),
            "total_pages": parsed.get("total_pages", 1),
        }

    async def _search_for(
        self,
        ctx: AccountContext,
        q: str,
        count: int = 20,
        page: int = 1,
        ext: str = "",
    ) -> dict:
        await self._ensure_session(ctx)
        rc, out, err = await self._run_authed(
            ctx,
            "search",
            "--json",
            "-n",
            str(count),
            "-p",
            str(max(1, page)),
            *(("--ext", ext) if ext else ()),
            "--",
            q,
            timeout=90,
        )
        if rc != 0:
            raw_err = (err or out).strip()
            msg = f"Z-Library search failed: {raw_err[:200]}"
            if _classify_auth_error(raw_err):
                raise _AccountAuthError(msg)
            raise SourceUnavailable(msg)
        try:
            parsed = json.loads(out)
            books = parsed.get("books", []) if isinstance(parsed, dict) else None
            if books is None:
                raise ValueError("unexpected JSON shape")
        except (json.JSONDecodeError, ValueError) as e:
            raise SourceUnavailable(f"Z-Library search returned junk: {e}") from e
        rows = [
            {
                "id": str(b.get("id", "")),
                "name": b.get("name", ""),
                "authors": ", ".join(b.get("authors") or []),
                "year": str(b.get("year") or ""),
                "extension": (b.get("extension") or "").lower(),
                "size": b.get("size", ""),
                "cover": b.get("cover", ""),
                "language": b.get("language", ""),
                "rating": str(b.get("rating", "")),
                "publisher": b.get("publisher", ""),
                "isbn": b.get("isbn", ""),
                "quality": str(b.get("quality", "")),
                "url": b.get("url", ""),
                "description": _clean_desc(b.get("description", "")),
            }
            for b in books[:count]
        ]
        return {
            "results": [r for r in rows if not r["extension"] or r["extension"] in metadata.EXTS],
            "page": parsed.get("page", page),
            "total_pages": parsed.get("total_pages", 1),
        }

    async def _download_for(
        self,
        ctx: AccountContext,
        book_id: str,
        on_progress=None,
        expected_size: int | None = None,
    ) -> tuple[bytes, dict]:
        await self._ensure_session(ctx)
        tmp = db.DATA_DIR / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        out_dir = Path(tempfile.mkdtemp(dir=tmp))
        try:
            rc, out, err = await self._transport.download(
                ctx,
                book_id,
                out_dir,
                on_progress=on_progress,
                expected_size=expected_size,
                timeout=600,
            )
            if rc != 0 and self._has_creds(ctx) and self._is_auth_error(out, err):
                await self._relogin(ctx)
                for f in out_dir.iterdir():
                    if f.is_file():
                        f.unlink()
                rc, out, err = await self._transport.download(
                    ctx,
                    book_id,
                    out_dir,
                    on_progress=on_progress,
                    expected_size=expected_size,
                    timeout=600,
                )
            files = [p for p in out_dir.iterdir() if p.is_file()]
            if rc != 0 or not files:
                hint = (err or out).strip()[:200]
                raise SourceUnavailable(
                    f"Z-Library download failed: {hint or 'no file produced'}"
                )
            f = max(files, key=lambda p: p.stat().st_mtime)
            if on_progress:
                on_progress(f.stat().st_size, f.stat().st_size)
            return f.read_bytes(), {"_filename": f.name}
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)

    # ---------- Live admin helpers ----------

    def _resolve_account(self, account_id: int | None = None) -> sqlite3.Row:
        if account_id:
            row = self.get_account(account_id)
            if row is None:
                raise SourceUnavailable(f"Z-Library account {account_id} not found")
            return row
        accs = self.enabled_accounts()
        if not accs:
            raise SourceUnavailable("No enabled Z-Library account in pool")
        return accs[0]

    async def account_limits(self, account_id: int | None = None) -> dict:
        row = self._resolve_account(account_id)
        async with self._lock:
            fresh = self.get_account(row["id"])
            if fresh is None or (account_id is None and not fresh["enabled"]):
                raise SourceUnavailable(f"Z-Library account {row['id']} not available")
            ctx = self.account_context(fresh)
            limits = await self._limits_for(ctx)
        self.snapshot(fresh["id"], limits)
        return limits

    async def verify_account(self, account_id: int) -> dict:
        row = self.get_account(account_id)
        if row is None:
            raise SourceUnavailable(f"Z-Library account {account_id} not found")
        self._require_cli()
        try:
            limits = await self.account_limits(account_id)
            self.clear_error(account_id)
            return {
                "ok": True,
                "daily_remaining": limits.get("daily_remaining"),
                "daily_allowed": limits.get("daily_allowed"),
            }
        except SourceError as e:
            self.note_failure(account_id, str(e))
            raise

    async def account_history(
        self,
        page: int = 1,
        fmt: str = "",
        account_id: int | None = None,
    ) -> dict:
        row = self._resolve_account(account_id)
        async with self._lock:
            fresh = self.get_account(row["id"])
            if fresh is None or (account_id is None and not fresh["enabled"]):
                raise SourceUnavailable(f"Z-Library account {row['id']} not available")
            ctx = self.account_context(fresh)
            return await self._history_for(ctx, page=page, fmt=fmt)

    # ---------- EAPI probing (My Library / Booklists) ----------

    @staticmethod
    def _looks_auth_error(body: str, status: int) -> bool:
        if status in (401, 403):
            return True
        return bool(
            re.search(
                r"\"(?:error|message)\"?\s*:?\s*\"?[^\"]*(?:auth|login|session|authorized)",
                body,
                re.I,
            )
        )

    @staticmethod
    def _normalize_eapi_book(b: dict) -> dict:
        """Best-effort map of an unknown-shape EAPI book object onto search-row shape."""
        get = lambda *keys: next((b[k] for k in keys if b.get(k) not in (None, "")), "")
        return {
            "id": str(get("id", "book_id", "documentId")),
            "hash": str(get("hash", "hashId")),
            "name": get("name", "title", "book_title"),
            "authors": get("author", "authors"),
            "year": str(get("year", "year_of_book")),
            "extension": str(get("extension", "format", "file_type")).lower(),
            "size": str(get("size", "file_size")),
            "cover": get("cover", "image", "cover_url"),
            "language": get("language", "lang"),
        }

    def _read_session(self, ctx: AccountContext) -> dict | None:
        try:
            data = json.loads((self._cfg_dir(ctx) / "session.json").read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def _ensure_eapi_session(self, ctx: AccountContext) -> dict | None:
        s = self._read_session(ctx)
        if s and s.get("domain") and s.get("cookies"):
            return s
        try:
            async with self._lock:
                self._require_cli()
                await self._login(ctx)
        except SourceError:
            return None
        s = self._read_session(ctx)
        if not s or not s.get("domain") or not s.get("cookies"):
            return None
        return s

    async def _eapi_call(self, ctx: AccountContext, endpoint: str, page: int) -> dict:
        for attempt in (1, 2):
            s = (
                await self._ensure_eapi_session(ctx)
                if attempt == 1
                else self._read_session(ctx)
            )
            if not s or not s.get("domain") or not s.get("cookies"):
                return {"available": False}
            status, text = await self._transport.http_get(
                s["domain"].rstrip("/") + endpoint,
                params={"page": max(1, page)},
                cookies=s["cookies"],
                headers={"User-Agent": "bookplate-eapi"},
                timeout=20.0,
            )
            if status == 200 and not self._looks_auth_error(text, status):
                try:
                    body = json.loads(text)
                except ValueError:
                    return {"available": False}
                if isinstance(body, dict) and body.get("success") == 1:
                    raw = body.get("items") or body.get("books") or body.get("data") or []
                    return {
                        "available": True,
                        "items": [self._normalize_eapi_book(b) for b in raw if isinstance(b, dict)],
                        "pagination": body.get("pagination") or {},
                    }
                return {"available": False}
            if attempt == 1 and self._looks_auth_error(text, status):
                try:
                    self._require_cli()
                    async with self._lock:
                        await self._login(ctx)
                except SourceError:
                    return {"available": False}
                continue
            return {"available": False}
        return {"available": False}

    async def _store_eapi_winner(
        self,
        account_id: int,
        cache_key: tuple[int, str, str],
        value: tuple[str | None, float | None],
    ) -> None:
        async with self._lock:
            cur = self.get_account(account_id)
            if cur is None:
                return
            if self._effective_domain(self.account_context(cur)).rstrip("/") != cache_key[1]:
                return
            self._eapi_winners[cache_key] = value

    async def _eapi_fetch(
        self,
        kind: str,
        candidates: list[str],
        page: int = 1,
        account_id: int | None = None,
    ) -> dict:
        row = self._resolve_account(account_id)
        ctx = self.account_context(row)
        cache_key = (ctx.id, self._effective_domain(ctx).rstrip("/"), kind)
        cached = self._eapi_winners.get(cache_key)
        if cached is not None:
            winner, expires_at = cached
            if expires_at is None or self._now() < expires_at:
                if winner:
                    return await self._eapi_call(ctx, winner, page)
                return {"available": False}
            self._eapi_winners.pop(cache_key, None)
        s = await self._ensure_eapi_session(ctx)
        if not s:
            return {"available": False}
        for attempt in (1, 2):
            if attempt == 2:
                s = self._read_session(ctx)
                if not s or not s.get("domain") or not s.get("cookies"):
                    return {"available": False}
            winner, auth_err = None, False
            for path in candidates:
                status, text = await self._transport.http_get(
                    s["domain"].rstrip("/") + path,
                    cookies=s["cookies"],
                    headers={"User-Agent": "bookplate-eapi"},
                    timeout=20.0,
                )
                if status == 200 and not self._looks_auth_error(text, status):
                    try:
                        body = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(body, dict) and body.get("success") == 1:
                        winner = path
                        break
                elif self._looks_auth_error(text, status):
                    auth_err = True
            if winner:
                await self._store_eapi_winner(ctx.id, cache_key, (winner, None))
                return await self._eapi_call(ctx, winner, page)
            if auth_err and attempt == 1:
                try:
                    self._require_cli()
                    async with self._lock:
                        await self._login(ctx)
                except SourceError:
                    return {"available": False}
                continue
            break
        await self._store_eapi_winner(ctx.id, cache_key, (None, self._now() + self.EAPI_FAIL_TTL))
        return {"available": False}

    async def library(self, page: int = 1, account_id: int | None = None) -> dict:
        return await self._eapi_fetch("library", self.LIBRARY_CANDIDATES, page, account_id)

    async def booklists(self, account_id: int | None = None) -> dict:
        return await self._eapi_fetch("booklists", self.BOOKLIST_CANDIDATES, 1, account_id)

    # ---------- Background quota poller ----------

    async def poll_stale_quotas(self) -> None:
        """Probe enabled accounts whose cached quota is missing or past PROFILE_TTL."""
        for a in self.enabled_accounts():
            if self.cached_quota(a["id"]):
                continue
            try:
                await self.account_limits(a["id"])
            except SourceError as e:
                self.note_failure(a["id"], str(e))
            except Exception:
                pass  # never let one account kill the loop

    async def run_quota_poller(self, sleep_fn=asyncio.sleep) -> None:
        """Keep the pool quota cache warm every PROFILE_TTL seconds."""
        while True:
            await self.poll_stale_quotas()
            await sleep_fn(self.PROFILE_TTL)

    # ---------- BookSource interface ----------

    async def search_page(
        self,
        q: str,
        count: int = 20,
        page: int = 1,
        ext: str = "",
        lang: str = "",
    ) -> dict:
        self._require_cli()
        accs = self.enabled_accounts()
        if not accs:
            raise SourceUnavailable("No Z-Library account configured in pool")
        res = None
        last_err: Exception | None = None
        for acc in accs:
            try:
                async with self._lock:
                    fresh = self.get_account(acc["id"])
                    if fresh is None or not fresh["enabled"]:
                        continue
                    ctx = self.account_context(fresh)
                    res = await self._search_for(
                        ctx, q, count=count, page=page, ext=ext
                    )
                self.clear_error(fresh["id"])
                break
            except (_AccountAuthError, SourceConfigError, SourceUnavailable) as e:
                if isinstance(e, SourceConfigError) and not self._transport.is_available():
                    raise
                last_err = e
                self.note_failure(acc["id"], str(e))
                continue
        if res is None:
            raise SourceUnavailable(
                f"All Z-Library accounts failed search: {last_err}"
            )

        rows = []
        for r in res.get("results") or []:
            row = dict(r)
            row["source"] = self.id
            if lang and not matches_language(str(row.get("language") or ""), lang):
                continue
            rows.append(row)
        cur_page = int(res.get("page") or max(1, page))
        total_pages = res.get("total_pages")
        has_more = cur_page < (total_pages or 1)
        return {
            "results": rows,
            "page": cur_page,
            "total_pages": total_pages,
            "has_more": has_more,
        }

    async def download(
        self,
        book_id: str,
        on_progress=None,
        expected_size: int | None = None,
    ) -> tuple[bytes, dict]:
        try:
            bid = self.validate_id(book_id)
        except ValueError as e:
            raise SourceConfigError(str(e)) from e
        self._require_cli()
        if not self.enabled_accounts():
            raise SourceConfigError("No Z-Library account configured in pool")

        tried: set[int] = set()
        last_err: Exception | None = None
        while True:
            acc = self.pick_next(exclude=tried)
            if acc is None:
                break
            tried.add(acc["id"])
            try:
                async with self._lock:
                    fresh = self.get_account(acc["id"])
                    if fresh is None or not fresh["enabled"]:
                        continue
                    ctx = self.account_context(fresh)
                    limits = await self._limits_for(ctx)
                self.snapshot(fresh["id"], limits)
                if (
                    isinstance(limits.get("daily_remaining"), int)
                    and limits["daily_remaining"] <= 0
                ):
                    continue
                async with self._lock:
                    fresh = self.get_account(acc["id"])
                    if fresh is None or not fresh["enabled"]:
                        continue
                    ctx = self.account_context(fresh)
                    data, meta = await self._download_for(
                        ctx,
                        bid,
                        on_progress=on_progress,
                        expected_size=expected_size,
                    )
                q = self.cached_quota(fresh["id"], ttl=None)
                if q and isinstance(q.get("remaining"), int) and q["remaining"] > 0:
                    q["remaining"] -= 1
                self.record_event(
                    fresh["id"],
                    "download_ok",
                    detail=(meta.get("_filename") or bid)[:200],
                )
                self.clear_error(fresh["id"])
                return data, meta
            except SourceConfigError as e:
                if not self._transport.is_available():
                    raise
                last_err = e
                self.note_failure(acc["id"], str(e))
                self.record_event(acc["id"], "download_fail", detail=str(e))
                continue
            except SourceUnavailable as e:
                last_err = e
                self.note_failure(acc["id"], str(e))
                self.record_event(acc["id"], "download_fail", detail=str(e))
                if self.QUOTA_ERR.search(str(e)):
                    prev = self._quota.get(acc["id"])
                    if prev is not None:
                        was_positive = prev.get("remaining", 1) > 0
                        allowed = prev.get("allowed", 0)
                        amount = prev.get("amount")
                        self._quota[acc["id"]] = {
                            **self._build_quota_entry(allowed, 0, amount=amount),
                            "reset_at": prev.get("reset_at", self.reset_at("")),
                            "day": prev.get("day", self._utc_now().strftime("%Y-%m-%d")),
                        }
                        if was_positive:
                            self.record_event(
                                acc["id"],
                                "exhausted",
                                {
                                    "daily_allowed": allowed,
                                    "daily_remaining": 0,
                                    "daily_amount": amount,
                                },
                                detail=str(e),
                            )
                    else:
                        self._quota[acc["id"]] = self._build_quota_entry(0, 0)
                        self.record_event(
                            acc["id"],
                            "exhausted",
                            {"daily_allowed": 0, "daily_remaining": 0},
                            detail=str(e),
                        )
                    continue
                raise

        reset = self.pool_exhausted()
        if reset:
            self.record_event(0, "cooldown", detail=f"pool exhausted, resume {reset}")
            raise SourceQuotaExhausted(
                f"all Z-Library accounts exhausted — waiting for the daily reset ({reset})",
                reset_at=reset,
            )
        if tried:
            raise last_err or SourceUnavailable("no usable Z-Library account")
        raise SourceConfigError("No Z-Library account configured in pool")


zlib_source = ZLibrarySource()
