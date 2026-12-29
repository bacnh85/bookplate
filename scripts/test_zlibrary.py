#!/usr/bin/env python3
"""Interface-level behavioral tests for the deepened Z-Library BookSource.

Uses an in-memory FakeZlibTransport, isolated temp SQLite DB, and temp session
root directory — zero private monkeypatches on ZLibrarySource internals.

Run: .venv/bin/python scripts/test_zlibrary.py
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DATA = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-zlib-core-test-"))
import app.db as _db  # noqa: E402

_db.DATA_DIR = TMP_DATA
_db.DB_PATH = TMP_DATA / "ebook.db"
os.environ.setdefault("BOOKPLATE_ADMIN_PASS", "x")
_db.init()

from app import settings as _settings  # noqa: E402
from app.sources import (  # noqa: E402
    SourceConfigError,
    SourceQuotaExhausted,
    SourceUnavailable,
)
from app.sources.zlibrary import (  # noqa: E402
    AccountContext,
    CliZlibTransport,
    ZLibrarySource,
)


def run(coro):
    return asyncio.run(coro)


class FakeZlibTransport:
    """In-memory implementation of the ZlibTransport seam."""

    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.run_calls: list[tuple[AccountContext, tuple[str, ...]]] = []
        self.download_calls: list[tuple[AccountContext, str, pathlib.Path]] = []
        self.http_calls: list[dict] = []
        self._run_handler = None
        self._download_handler = None
        self._http_handler = None

    def is_available(self) -> bool:
        return self.available

    def on_run(self, fn) -> None:
        self._run_handler = fn

    def on_download(self, fn) -> None:
        self._download_handler = fn

    def on_http_get(self, fn) -> None:
        self._http_handler = fn

    async def run(
        self,
        account: AccountContext,
        *args: str,
        timeout: float = 90,
    ) -> tuple[int, str, str]:
        self.run_calls.append((account, args))
        if self._run_handler is not None:
            return await self._run_handler(account, *args, timeout=timeout)
        return 0, "", ""

    async def download(
        self,
        account: AccountContext,
        book_id: str,
        out_dir: pathlib.Path,
        on_progress=None,
        expected_size: int | None = None,
        timeout: float = 600,
    ) -> tuple[int, str, str]:
        self.download_calls.append((account, book_id, out_dir))
        if self._download_handler is not None:
            return await self._download_handler(
                account,
                book_id,
                out_dir,
                on_progress=on_progress,
                expected_size=expected_size,
                timeout=timeout,
            )
        (out_dir / f"{book_id}.epub").write_bytes(b"EPUBDATA")
        if on_progress:
            on_progress(8, expected_size or 8)
        return 0, "", ""

    async def http_get(
        self,
        url: str,
        *,
        params: dict | None = None,
        cookies: dict | None = None,
        headers: dict | None = None,
        timeout: float = 20.0,
    ) -> tuple[int, str]:
        self.http_calls.append(
            {
                "url": url,
                "params": params,
                "cookies": dict(cookies) if cookies is not None else None,
                "headers": dict(headers) if headers is not None else None,
                "timeout": timeout,
            }
        )
        if self._http_handler is not None:
            return await self._http_handler(
                url,
                params=params,
                cookies=cookies,
                headers=headers,
                timeout=timeout,
            )
        return 404, json.dumps({"success": 0, "error": "Requested page not found"})


class BaseZlibTest(unittest.TestCase):
    def setUp(self):
        self.tmp_sessions = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-zsess-"))
        self.fake_clock = 1000.0
        self.fake_utc = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        self.transport = FakeZlibTransport()
        self.src = ZLibrarySource(
            transport=self.transport,
            session_root=self.tmp_sessions,
            now_fn=lambda: self.fake_clock,
            utc_now_fn=lambda: self.fake_utc,
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        import shutil
        with _db.conn() as con:
            con.execute("DELETE FROM zlib_usage")
            con.execute("DELETE FROM zlib_accounts")
        _settings.set("zlib.email", "")
        _settings.set("zlib.password", "")
        _settings.set("zlib.domain", "")
        shutil.rmtree(self.tmp_sessions, ignore_errors=True)

    def _seed_session(
        self,
        account_id: int,
        domain: str = "https://z-lib.gd",
        cookies: dict | None = None,
    ) -> pathlib.Path:
        cfg = self.src.account_dir(account_id) / ".config" / "zlib"
        cfg.mkdir(parents=True, exist_ok=True)
        sess = cfg / "session.json"
        payload = {"domain": domain, "cookies": cookies if cookies is not None else {"remix_userid": "1"}}
        sess.write_text(json.dumps(payload))
        return sess


class TestAccountPoolCrud(BaseZlibTest):
    def test_crud_masking_and_password_stripping(self):
        self.assertFalse(self.src.configured())
        self.assertEqual(self.src.status_summary(), "Not configured")

        a = self.src.create_account("Primary", "Alice@Example.com", "super-secret", "https://mirror1.test")
        self.assertTrue(self.src.configured())
        self.assertTrue(self.src.enabled)
        self.assertEqual(self.src.status_summary(), "Connected · https://mirror1.test")

        # Duplicate email raises ConflictError (case-insensitive)
        from app import errors
        with self.assertRaises(errors.ConflictError):
            self.src.create_account("Dup", "alice@example.com", "other", "")

        # Public listing strips password and adds masked email + quota fields
        pub = self.src.list_accounts_public()
        self.assertEqual(len(pub), 1)
        self.assertNotIn("password", pub[0])
        self.assertEqual(pub[0]["email_masked"], "al…@example.com")
        self.assertIsNone(pub[0]["daily_remaining"])
        self.assertIsNone(pub[0]["daily_allowed"])
        self.assertEqual(pub[0]["reset_at"], "")

        # mask_email variants
        self.assertEqual(self.src.mask_email("someone@example.com"), "so…@example.com")
        self.assertEqual(self.src.mask_email("ab@x.io"), "ab…@x.io")
        self.assertEqual(self.src.mask_email("no-at-sign"), "no-at-sign")

        # Status falls back to "Connected" when domain is empty
        self.src.update_account(a["id"], domain="")
        self.assertEqual(self.src.status_summary(), "Connected")

    def test_update_account_rejects_unknown_columns(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://one.test")
        with self.assertRaises(ValueError):
            self.src.update_account(a["id"], **{"email = 'x', label": "bad"})
        with self.assertRaises(ValueError):
            self.src.update_account(a["id"], nonexistent="value")
        self.assertEqual(self.src.get_account(a["id"])["email"], "a@example.com")

    def test_patch_account_duplicate_email_raises_value_error(self):
        from app import errors
        self.src.create_account("A", "a@example.com", "pw", "https://one.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://one.test")
        sess = self._seed_session(b["id"], "https://one.test")
        with self.assertRaises(errors.ConflictError) as cm:
            run(self.src.patch_account(b["id"], email="a@example.com"))
        self.assertIn("email", str(cm.exception).lower())
        # Failed patch must not wipe existing session cache or modify email
        self.assertTrue(sess.exists())
        self.assertEqual(self.src.get_account(b["id"])["email"], "b@example.com")

    def test_remove_account_and_missing_account_guards(self):
        a = self.src.create_account("Gone", "gone@example.com", "pw", "https://one.test")
        self._seed_session(a["id"])
        acc_dir = self.src.account_dir(a["id"])
        run(self.src.remove_account(a["id"]))
        self.assertIsNone(self.src.get_account(a["id"]))
        self.assertFalse(acc_dir.exists())

        # Guards must not recreate quota entries, usage events, or raise on deleted rows
        self.src.note_failure(a["id"], "late failure")
        self.src.clear_error(a["id"])
        res = self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 4})
        self.assertEqual(res, {})
        self.assertIsNone(self.src.cached_quota(a["id"], ttl=None))
        self.assertEqual([u for u in self.src.usage() if u["account_id"] == a["id"]], [])

    def test_patch_invalidates_session_and_quota_cache(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://one.test")
        sess = self._seed_session(a["id"], "https://one.test")
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 4})
        self.assertTrue(sess.exists())
        self.assertIsNotNone(self.src.cached_quota(a["id"]))

        run(self.src.patch_account(a["id"], domain="https://two.test", password=""))
        row = self.src.get_account(a["id"])
        self.assertEqual(row["domain"], "https://two.test")
        self.assertEqual(row["password"], "pw")  # empty password ignored
        self.assertFalse(sess.exists())
        self.assertIsNone(self.src.cached_quota(a["id"]))

    def test_delete_removes_row_usage_session_dir_and_quota(self):
        a = self.src.create_account("Gone", "gone@example.com", "pw", "https://one.test")
        self._seed_session(a["id"])
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 5})
        self.src.record_event(a["id"], "download_ok", detail="book.epub")
        acc_dir = self.src.account_dir(a["id"])
        self.assertTrue(acc_dir.exists())

        self.src.delete_account(a["id"])
        self.assertIsNone(self.src.get_account(a["id"]))
        self.assertFalse(acc_dir.exists())
        self.assertIsNone(self.src.cached_quota(a["id"], ttl=None))
        self.assertEqual([u for u in self.src.usage() if u["account_id"] == a["id"]], [])

    def test_legacy_settings_seeding_compatibility(self):
        _settings.set("zlib.email", "legacy@example.com")
        _settings.set("zlib.password", "legacypw")
        _settings.set("zlib.domain", "https://legacy.test")
        with _db.conn() as con:
            _db._seed_zlib_accounts(con)
        accs = self.src.accounts()
        self.assertEqual(len(accs), 1)
        self.assertEqual(accs[0]["email"], "legacy@example.com")
        self.assertEqual(accs[0]["domain"], "https://legacy.test")
        # Idempotent
        with _db.conn() as con:
            _db._seed_zlib_accounts(con)
        self.assertEqual(len(self.src.accounts()), 1)

    def test_quota_summary_empty_and_populated(self):
        self.assertEqual(
            self.src.quota_summary(),
            {"total_remaining": 0, "total_allowed": 0, "accounts": []},
        )
        a = self.src.create_account("One", "one@example.com", "pw", "")
        b = self.src.create_account("Two", "two@example.com", "pw", "")
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 6})
        self.src.snapshot(b["id"], {"daily_allowed": 10, "daily_remaining": 2})
        summary = self.src.quota_summary()
        self.assertEqual(summary["total_remaining"], 8)
        self.assertEqual(summary["total_allowed"], 20)
        self.assertEqual(summary["accounts"][0]["email"], "on…@example.com")
        self.assertNotIn("password", summary["accounts"][0])
        self.src.note_failure(b["id"], "timeout")
        summary2 = self.src.quota_summary()
        self.assertEqual(summary2["accounts"][1]["error"], "timeout")


class TestRotationAndSnapshots(BaseZlibTest):
    def test_pick_next_round_robins_skips_disabled_exhausted_and_excluded(self):
        a = self.src.create_account("A", "a@example.com", "pw", "")
        b = self.src.create_account("B", "b@example.com", "pw", "")
        c = self.src.create_account("C", "c@example.com", "pw", "")
        d = self.src.create_account("D", "d@example.com", "pw", "")
        self.src.update_account(c["id"], enabled=0)
        self.src.snapshot(b["id"], {"daily_allowed": 10, "daily_remaining": 0})

        picks = [
            self.src.pick_next()["id"],
            self.src.pick_next()["id"],
            self.src.pick_next()["id"],
        ]
        self.assertEqual(picks, [a["id"], d["id"], a["id"]])

        self.assertEqual(self.src.pick_next(exclude={a["id"]})["id"], d["id"])
        self.assertIsNone(self.src.pick_next(exclude={a["id"], d["id"]}))

        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 0})
        self.src.snapshot(d["id"], {"daily_allowed": 10, "daily_remaining": 0})
        self.assertIsNone(self.src.pick_next())

    def test_snapshot_transitions_and_pool_exhausted(self):
        a = self.src.create_account("A", "a@example.com", "pw", "")
        b = self.src.create_account("B", "b@example.com", "pw", "")

        # First snapshot
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 10})
        self.assertEqual([r["event"] for r in self.src.usage()], ["snapshot"])

        # Exhausted
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 0, "daily_reset": "05:30"})
        events = [r["event"] for r in self.src.usage()]
        self.assertIn("exhausted", events)
        self.assertIsNone(self.src.pool_exhausted())  # b still has no cache

        # Exhaust b with a later reset time
        self.src.snapshot(b["id"], {"daily_allowed": 10, "daily_remaining": 0, "daily_reset": "23:59"})
        # fake_utc is 2026-06-15 12:00:00 -> 23:59 today < 05:30 tomorrow
        self.assertEqual(self.src.pool_exhausted(), "2026-06-15 23:59:00")

        # Remaining increase records reset
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 5})
        self.assertIn("reset", [r["event"] for r in self.src.usage()])
        self.assertIsNone(self.src.pool_exhausted())

        # Day roll records reset
        self.fake_utc = datetime(2026, 6, 16, 0, 5, 0, tzinfo=timezone.utc)
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 5})
        reset_details = [r["detail"] for r in self.src.usage() if r["event"] == "reset"]
        self.assertTrue(any("2026-06-15 -> 2026-06-16" in d for d in reset_details))

    def test_cached_quota_respects_ttl(self):
        a = self.src.create_account("A", "a@example.com", "pw", "")
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 7})
        self.assertIsNotNone(self.src.cached_quota(a["id"]))
        self.fake_clock += self.src.PROFILE_TTL + 1
        self.assertIsNone(self.src.cached_quota(a["id"]))
        self.assertIsNotNone(self.src.cached_quota(a["id"], ttl=None))

    def test_reset_at_parsing_and_month_year_rollover(self):
        jan31 = datetime(2026, 1, 31, 23, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(self.src.reset_at("", now=jan31), "2026-02-01 00:00:00")
        self.assertEqual(self.src.reset_at("01:15", now=jan31), "2026-02-01 01:15:00")
        self.assertEqual(self.src.reset_at("23:45", now=jan31), "2026-01-31 23:45:00")

        dec31 = datetime(2026, 12, 31, 23, 50, 0, tzinfo=timezone.utc)
        self.assertEqual(self.src.reset_at("", now=dec31), "2027-01-01 00:00:00")
        self.assertEqual(self.src.reset_at("00:30", now=dec31), "2027-01-01 00:30:00")

        # Via injected utc_now_fn
        self.fake_utc = dec31
        self.assertEqual(self.src.reset_at("invalid"), "2027-01-01 00:00:00")


class TestSessionLifecycleAndAutoHeal(BaseZlibTest):
    def test_initial_login_when_no_session_dir(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")

        async def on_run(account, *args, timeout=90):
            if args[0] == "login":
                return 0, "", ""
            if args[0] == "profile":
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 8}), ""
            return 0, "", ""

        self.transport.on_run(on_run)
        limits = run(self.src.account_limits(a["id"]))
        self.assertEqual(limits["daily_remaining"], 8)
        cmds = [args[0] for _, args in self.transport.run_calls]
        self.assertEqual(cmds, ["login", "profile"])
        # AccountContext explicitly passed
        self.assertEqual(self.transport.run_calls[0][0].id, a["id"])
        self.assertEqual(self.transport.run_calls[0][0].domain, "https://m.test")

    def test_skips_login_when_session_domain_matches(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://same.test")
        self._seed_session(a["id"], "https://same.test/")

        async def on_run(account, *args, timeout=90):
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 9}), ""

        self.transport.on_run(on_run)
        run(self.src.account_limits(a["id"]))
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["profile"])

    def test_relogins_when_domain_changed(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://new.test")
        self._seed_session(a["id"], "https://old.test")

        async def on_run(account, *args, timeout=90):
            if args[0] == "profile":
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 9}), ""
            return 0, "", ""

        self.transport.on_run(on_run)
        run(self.src.account_limits(a["id"]))
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["login", "profile"])
        login_args = self.transport.run_calls[0][1]
        self.assertEqual(login_args[login_args.index("--domain") + 1], "https://new.test")

    def test_single_auth_error_logout_relogin_retry(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        profile_attempts = {"n": 0}

        async def on_run(account, *args, timeout=90):
            if args[0] == "profile":
                profile_attempts["n"] += 1
                if profile_attempts["n"] == 1:
                    return 1, "", "401 session expired"
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 7}), ""
            return 0, "", ""

        self.transport.on_run(on_run)
        limits = run(self.src.account_limits(a["id"]))
        self.assertEqual(limits["daily_remaining"], 7)
        self.assertEqual(
            [args[0] for _, args in self.transport.run_calls],
            ["profile", "logout", "login", "profile"],
        )

    def test_no_relogin_on_transient_non_auth_error(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            return 1, "", "mirror said no"

        self.transport.on_run(on_run)
        with self.assertRaises(SourceUnavailable) as cm:
            run(self.src.account_limits(a["id"]))
        self.assertIn("mirror said no", str(cm.exception))
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["profile"])

    def test_mirror_doctor_auto_heal_persists_to_db_and_context(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://dead.test")
        seen_domains: list[str] = []

        async def on_run(account, *args, timeout=90):
            if args[0] == "login":
                dom = args[args.index("--domain") + 1]
                seen_domains.append(dom)
                if dom == "https://dead.test":
                    return 1, "", "https://dead.test is not usable for EAPI (http_error)"
                return 0, "", ""
            if args[0] == "doctor":
                return 0, json.dumps([
                    {"domain": "https://dead.test", "status": "network_error"},
                    {"domain": "https://good.test/", "status": "healthy"},
                ]), ""
            if args[0] == "profile":
                seen_domains.append(f"profile:{account.domain}")
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 6}), ""
            return 0, "", ""

        self.transport.on_run(on_run)
        limits = run(self.src.account_limits(a["id"]))
        self.assertEqual(limits["daily_remaining"], 6)
        self.assertEqual(
            seen_domains,
            ["https://dead.test", "https://good.test", "profile:https://good.test"],
        )
        self.assertEqual(self.src.get_account(a["id"])["domain"], "https://good.test")

    def test_doctor_no_alt_or_junk_leaves_domain_untouched(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://dead.test")

        async def on_run_junk(account, *args, timeout=90):
            if args[0] == "doctor":
                return 0, "<html>junk</html>", ""
            return 1, "", "not usable for EAPI"

        self.transport.on_run(on_run_junk)
        with self.assertRaises(SourceUnavailable):
            run(self.src.account_limits(a["id"]))
        self.assertEqual(self.src.get_account(a["id"])["domain"], "https://dead.test")

        # Second healthy mirror also fails -> reports second error
        self.transport.run_calls.clear()

        async def on_run_both_fail(account, *args, timeout=90):
            if args[0] == "doctor":
                return 0, json.dumps([{"domain": "https://alt.test", "status": "healthy"}]), ""
            if "--domain" in args and args[args.index("--domain") + 1] == "https://alt.test":
                return 1, "", "second mirror dead"
            return 1, "", "first mirror dead"

        self.transport.on_run(on_run_both_fail)
        with self.assertRaises(SourceUnavailable) as cm:
            run(self.src.account_limits(a["id"]))
        self.assertIn("second mirror dead", str(cm.exception))
        self.assertIn("healthy mirrors failed", str(cm.exception))
        self.assertEqual(self.src.get_account(a["id"])["domain"], "https://dead.test")


class TestSearchFailoverAndMapping(BaseZlibTest):
    def test_search_fails_over_on_account_auth_error(self):
        a = self.src.create_account("Broken", "broken@example.com", "badpw", "https://m.test")
        b = self.src.create_account("Good", "good@example.com", "okpw", "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            if account.id == a["id"]:
                if args[0] == "doctor":
                    return 0, "[]", ""
                return 1, "", "Incorrect email or password"
            if args[0] == "search":
                return 0, json.dumps({
                    "books": [{
                        "id": "12:ab",
                        "name": "Dune",
                        "authors": ["Frank Herbert"],
                        "extension": "EPUB",
                        "language": "English",
                        "description": "<p>Arrakis &amp; <b>spice</b></p>",
                    }, {
                        "id": "13:cd",
                        "name": "Bad Format",
                        "extension": "exe",
                        "language": "English",
                    }, {
                        "id": "14:ef",
                        "name": "Wrong Lang",
                        "extension": "pdf",
                        "language": "French",
                    }],
                    "page": 1,
                    "total_pages": 3,
                }), ""
            return 0, "", ""

        self.transport.on_run(on_run)
        res = run(self.src.search_page("-flag query", count=10, page=1, ext="epub", lang="en"))
        self.assertEqual(len(res["results"]), 1)
        row = res["results"][0]
        self.assertEqual(row["id"], "12:ab")
        self.assertEqual(row["source"], "zlibrary")
        self.assertEqual(row["extension"], "epub")
        self.assertEqual(row["description"], "Arrakis & spice")
        self.assertTrue(res["has_more"])
        self.assertEqual(res["total_pages"], 3)
        self.assertIn("Incorrect email", self.src.get_account(a["id"])["last_error"])

        # Verify `--` option terminator before query and --ext forwarded
        search_call = next(args for acc, args in self.transport.run_calls if acc.id == b["id"] and args[0] == "search")
        self.assertIn("--ext", search_call)
        self.assertEqual(search_call[search_call.index("--ext") + 1], "epub")
        sep_idx = search_call.index("--")
        self.assertEqual(search_call[sep_idx + 1], "-flag query")

    def test_search_fails_over_when_first_account_missing_creds(self):
        a = self.src.create_account("NoCreds", "nocreds@example.com", "", "https://m.test")
        b = self.src.create_account("Good", "good@example.com", "pw", "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            return 0, json.dumps({"books": [{"id": "1:aa", "name": "OK"}], "page": 1, "total_pages": 1}), ""

        self.transport.on_run(on_run)
        res = run(self.src.search_page("hello"))
        self.assertEqual(res["results"][0]["id"], "1:aa")
        self.assertFalse(res["has_more"])
        self.assertTrue(self.src.get_account(a["id"])["last_error"])

    def test_search_raises_when_all_accounts_fail_auth(self):
        a = self.src.create_account("A", "a@example.com", "bad", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "bad", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            if args[0] == "doctor":
                return 0, "[]", ""
            return 1, "", "401 unauthorized"

        self.transport.on_run(on_run)
        with self.assertRaises(SourceUnavailable):
            run(self.src.search_page("q"))
        self.assertTrue(self.src.get_account(a["id"])["last_error"])
        self.assertTrue(self.src.get_account(b["id"])["last_error"])

    def test_search_fails_over_on_source_unavailable_across_pool(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            if account.id == a["id"]:
                return 1, "", "mirror connection reset"
            return 0, json.dumps({"books": [{"id": "9:ok", "name": "Recovered"}], "page": 1, "total_pages": 1}), ""

        self.transport.on_run(on_run)
        res = run(self.src.search_page("q"))
        self.assertEqual(res["results"][0]["id"], "9:ok")
        self.assertEqual({acc.id for acc, _ in self.transport.run_calls}, {a["id"], b["id"]})
        self.assertIn("mirror connection reset", self.src.get_account(a["id"])["last_error"])

    def test_search_all_accounts_source_unavailable_raises(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            return 1, "", "HTTP 403 Forbidden (Cloudflare challenge)"

        self.transport.on_run(on_run)
        with self.assertRaises(SourceUnavailable) as cm:
            run(self.src.search_page("q"))
        self.assertIn("403", str(cm.exception))
        self.assertEqual({acc.id for acc, _ in self.transport.run_calls}, {a["id"], b["id"]})

    def test_search_junk_json_fails_over_and_raises_if_all_fail(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            return 0, "<html>not json</html>", ""

        self.transport.on_run(on_run)
        with self.assertRaises(SourceUnavailable):
            run(self.src.search_page("q"))
        self.assertEqual({acc.id for acc, _ in self.transport.run_calls}, {a["id"], b["id"]})

    def test_search_fails_over_on_account_ban_and_auth_with_mirror_word(self):
        for err_msg in (
            "account banned by administrator",
            "401 Unauthorized: mirror rejected credentials",
            "invalid session on mirror",
        ):
            with self.subTest(err_msg=err_msg):
                self._cleanup()
                self.transport.run_calls.clear()
                a = self.src.create_account("Bad", "bad@example.com", "pw", "https://m.test")
                b = self.src.create_account("Good", "good@example.com", "pw", "https://m.test")
                self._seed_session(a["id"], "https://m.test")
                self._seed_session(b["id"], "https://m.test")

                async def on_run(account, *args, timeout=90, _msg=err_msg):
                    if account.id == a["id"]:
                        if args[0] == "doctor":
                            return 0, "[]", ""
                        return 1, "", _msg
                    return 0, json.dumps({"books": [{"id": "7:ok", "name": "Found"}], "page": 1, "total_pages": 1}), ""

                self.transport.on_run(on_run)
                res = run(self.src.search_page("q"))
                self.assertEqual(res["results"][0]["id"], "7:ok")
                self.assertTrue(self.src.get_account(a["id"])["last_error"])

    def test_search_fails_over_on_cloudflare_403_across_pool(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            if account.id == a["id"]:
                return 1, "", "HTTP 403 Forbidden (Cloudflare challenge)"
            return 0, json.dumps({"books": [{"id": "10:ok", "name": "Bypassed"}], "page": 1, "total_pages": 1}), ""

        self.transport.on_run(on_run)
        res = run(self.src.search_page("q"))
        self.assertEqual(res["results"][0]["id"], "10:ok")
        self.assertEqual({acc.id for acc, _ in self.transport.run_calls}, {a["id"], b["id"]})

    def test_search_clears_last_error_on_success_and_propagates_missing_cli(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")
        self.src.note_failure(a["id"], "old transient error")

        async def on_ok(account, *args, timeout=90):
            return 0, json.dumps({"books": [{"id": "1:aa", "name": "OK"}], "page": 1, "total_pages": 1}), ""

        self.transport.on_run(on_ok)
        run(self.src.search_page("q"))
        self.assertEqual(self.src.get_account(a["id"])["last_error"], "")

        # CLI disappears right after first check (e.g., mid-loop) -> SourceConfigError propagates, no failover
        self.transport.run_calls.clear()

        async def on_cli_gone(account, *args, timeout=90):
            self.transport.available = False
            raise SourceConfigError("zlib CLI not installed")

        self.transport.on_run(on_cli_gone)
        with self.assertRaises(SourceConfigError):
            run(self.src.search_page("q"))
        self.assertEqual({acc.id for acc, _ in self.transport.run_calls}, {a["id"]})


class TestDownloadRotationAndPoolOnly(BaseZlibTest):
    def test_skips_dry_account_decrements_quota_logs_filename_and_clears_error(self):
        a = self.src.create_account("Dry", "dry@example.com", "pw", "https://m.test")
        b = self.src.create_account("Fresh", "fresh@example.com", "pw", "https://m.test")
        self._seed_session(b["id"], "https://m.test")
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 0})
        self.src.note_failure(b["id"], "stale error")

        async def on_run(account, *args, timeout=90):
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 4}), ""

        async def on_download(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            (out_dir / "Great Book.epub").write_bytes(b"DATA")
            return 0, "", ""

        self.transport.on_run(on_run)
        self.transport.on_download(on_download)
        data, meta = run(self.src.download("42:hash"))
        self.assertEqual(data, b"DATA")
        self.assertEqual(meta["_filename"], "Great Book.epub")
        self.assertEqual(self.src.cached_quota(b["id"])["remaining"], 3)
        self.assertEqual(self.src.get_account(b["id"])["last_error"], "")
        events = [(r["account_id"], r["event"], r["detail"]) for r in self.src.usage()]
        self.assertIn((b["id"], "download_ok", "Great Book.epub"), events)
        self.assertEqual([acc.id for acc, _, _ in self.transport.download_calls], [b["id"]])

    def test_rotates_on_no_file_link_and_exhausts_pool_with_earliest_reset(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            reset = "18:00" if account.id == a["id"] else "22:00"
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 3, "daily_reset": reset}), ""

        async def on_download(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            return 1, "", "zlibrary: download failed: EAPI returned no file link"

        self.transport.on_run(on_run)
        self.transport.on_download(on_download)
        with self.assertRaises(SourceQuotaExhausted) as cm:
            run(self.src.download("99:zz"))
        self.assertEqual(cm.exception.reset_at, "2026-06-15 18:00:00")
        self.assertEqual(self.src.cached_quota(a["id"])["remaining"], 0)
        self.assertEqual(self.src.cached_quota(b["id"])["remaining"], 0)
        events = [r["event"] for r in self.src.usage()]
        self.assertIn("cooldown", events)
        self.assertIn("exhausted", events)

    def test_quota_err_refreshes_checked_at_and_records_exhausted(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        # Seed a nearly-stale positive quota entry
        self.src.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 3, "daily_reset": "19:00"})
        old_checked = self.src.cached_quota(a["id"])["checked_at"]
        self.fake_clock += self.src.PROFILE_TTL - 5

        async def on_run(account, *args, timeout=90):
            # Profile returns non-numeric limits so snapshot won't overwrite checked_at
            return 0, json.dumps({}), ""

        async def on_download(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            return 1, "", "daily download limit exceeded"

        self.transport.on_run(on_run)
        self.transport.on_download(on_download)
        with self.assertRaises(SourceQuotaExhausted) as cm:
            run(self.src.download("55:aa"))
        self.assertEqual(cm.exception.reset_at, "2026-06-15 19:00:00")
        q = self.src.cached_quota(a["id"])
        self.assertIsNotNone(q)
        self.assertEqual(q["remaining"], 0)
        self.assertGreater(q["checked_at"], old_checked)
        self.assertEqual([r["event"] for r in self.src.usage() if r["event"] == "exhausted"], ["exhausted"])

    def test_download_refreshes_context_after_lock_gap(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://old.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://b.test")
        self._seed_session(a["id"], "https://old.test")
        self._seed_session(b["id"], "https://b.test")

        # Case 1: account updated while lock released between probe and download
        async def on_run_update(account, *args, timeout=90):
            if args[0] == "profile" and account.id == a["id"]:
                self.src.update_account(a["id"], domain="https://new.test")
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 5}), ""

        seen_dl_domains: list[tuple[int, str]] = []

        async def on_download_ok(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            seen_dl_domains.append((account.id, account.domain))
            (out_dir / "Book.epub").write_bytes(b"OK")
            return 0, "", ""

        self.transport.on_run(on_run_update)
        self.transport.on_download(on_download_ok)
        data, _ = run(self.src.download("11:aa"))
        self.assertEqual(data, b"OK")
        self.assertEqual(seen_dl_domains, [(a["id"], "https://new.test")])

        # Case 2: account disabled between probe and download -> skips to next account
        seen_dl_domains.clear()
        self.src.update_account(a["id"], enabled=1)
        self.src._rr_next = 0

        async def on_run_disable(account, *args, timeout=90):
            if args[0] == "profile" and account.id == a["id"]:
                self.src.update_account(a["id"], enabled=0)
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 5}), ""

        self.transport.on_run(on_run_disable)
        data, _ = run(self.src.download("12:bb"))
        self.assertEqual(data, b"OK")
        self.assertEqual(seen_dl_domains, [(b["id"], "https://b.test")])

    def test_download_transient_error_raises_immediately_without_rotating(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 5}), ""

        async def on_download(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            return 1, "", "connection reset by peer"

        self.transport.on_run(on_run)
        self.transport.on_download(on_download)
        with self.assertRaises(SourceUnavailable) as cm:
            run(self.src.download("42:ab"))
        self.assertNotIsInstance(cm.exception, SourceQuotaExhausted)
        self.assertEqual([acc.id for acc, _, _ in self.transport.download_calls], [a["id"]])
        self.assertIn("download_fail", [r["event"] for r in self.src.usage()])

    def test_download_auth_error_retries_once_and_clears_partial_files(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        attempts = {"n": 0}

        async def on_run(account, *args, timeout=90):
            if args[0] == "profile":
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 5}), ""
            return 0, "", ""

        async def on_download(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            attempts["n"] += 1
            if attempts["n"] == 1:
                (out_dir / "partial.part").write_bytes(b"junk")
                return 1, "", "session expired"
            # Partial file from failed attempt must have been removed before retry
            self.assertEqual(list(out_dir.iterdir()), [])
            (out_dir / "Clean.pdf").write_bytes(b"PDF")
            return 0, "", ""

        self.transport.on_run(on_run)
        self.transport.on_download(on_download)
        data, meta = run(self.src.download("42:ab"))
        self.assertEqual(data, b"PDF")
        self.assertEqual(meta["_filename"], "Clean.pdf")
        cmds = [args[0] for _, args in self.transport.run_calls]
        self.assertEqual(cmds, ["profile", "logout", "login"])

    def test_validate_id_rejects_flag_and_control_chars(self):
        for bad in ("", "   ", "-flag", "12 34", "12\x0034", "12\n34"):
            with self.assertRaises(SourceConfigError):
                run(self.src.download(bad))

    def test_pool_only_mode_errors_when_empty_or_cli_missing(self):
        # Empty pool -> search_page raises SourceUnavailable (503), download raises SourceConfigError (fail fast)
        with self.assertRaises(SourceUnavailable):
            run(self.src.search_page("q"))
        with self.assertRaises(SourceConfigError):
            run(self.src.download("42:ab"))

        # CLI unavailable -> SourceConfigError even with account configured
        self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self.transport.available = False
        self.assertFalse(self.src.cli_available)
        with self.assertRaises(SourceConfigError):
            run(self.src.search_page("q"))
        with self.assertRaises(SourceConfigError):
            run(self.src.download("42:ab"))

    def test_download_short_circuits_when_cli_disappears_mid_loop(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self.src.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")

        async def on_cli_gone(account, *args, timeout=90):
            self.transport.available = False
            raise SourceConfigError("zlib CLI not installed")

        self.transport.on_run(on_cli_gone)
        with self.assertRaises(SourceConfigError):
            run(self.src.download("42:ab"))
        self.assertEqual({acc.id for acc, _ in self.transport.run_calls}, {a["id"]})

    def test_lock_re_reads_account_state_after_waiting(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://old.test")
        self._seed_session(a["id"], "https://old.test")
        seen_domains: list[str] = []

        async def on_run(account, *args, timeout=90):
            seen_domains.append(account.domain)
            if args[0] == "search":
                return 0, json.dumps({"books": [], "page": 1, "total_pages": 1}), ""
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 5}), ""

        self.transport.on_run(on_run)

        async def scenario():
            await self.src._lock.acquire()
            task = asyncio.create_task(self.src.search_page("q"))
            await asyncio.sleep(0)
            self.src.update_account(a["id"], domain="https://new.test")
            self.src._lock.release()
            await task

            await self.src._lock.acquire()
            task2 = asyncio.create_task(self.src.account_limits(a["id"]))
            await asyncio.sleep(0)
            self.src.update_account(a["id"], domain="https://newer.test")
            self.src._lock.release()
            await task2

            await self.src._lock.acquire()
            task3 = asyncio.create_task(self.src.download("42:ab"))
            await asyncio.sleep(0)
            self.src.delete_account(a["id"])
            self.src._lock.release()
            with self.assertRaises(SourceUnavailable):
                await task3

        run(scenario())
        self.assertTrue(seen_domains)
        self.assertNotIn("https://old.test", seen_domains)
        self.assertEqual(dict.fromkeys(seen_domains).keys(), {"https://new.test", "https://newer.test"})

    def test_live_admin_helpers(self):
        # Empty pool -> SourceUnavailable
        with self.assertRaises(SourceUnavailable):
            run(self.src.account_limits())
        with self.assertRaises(SourceUnavailable):
            run(self.src.account_history())
        with self.assertRaises(SourceUnavailable):
            run(self.src.verify_account(999))

        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self.src.note_failure(a["id"], "old err")

        async def on_run(account, *args, timeout=90):
            if args[0] == "profile":
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 6}), ""
            if args[0] == "history":
                return 0, json.dumps({"items": [{"id": "1:a"}], "page": 2, "total_pages": 4}), ""
            return 0, "", ""

        self.transport.on_run(on_run)
        v = run(self.src.verify_account(a["id"]))
        self.assertEqual(v, {"ok": True, "daily_remaining": 6, "daily_allowed": 10})
        self.assertEqual(self.src.get_account(a["id"])["last_error"], "")

        h = run(self.src.account_history(page=2, fmt="epub"))
        self.assertEqual(h["page"], 2)
        self.assertEqual(h["total_pages"], 4)
        self.assertEqual(h["items"][0]["id"], "1:a")


class TestCliZlibTransport(unittest.TestCase):
    def test_env_sandboxing_and_omits_empty_domain(self):
        t = CliZlibTransport()
        captured = {}

        class _Proc:
            returncode = 0
            async def communicate(self):
                return b"ok", b""

        async def fake_exec(cmd, *args, stdout=None, stderr=None, env=None):
            captured["cmd"] = cmd
            captured["args"] = args
            captured["env"] = env
            return _Proc()

        ctx_with_domain = AccountContext(
            id=1, dir=pathlib.Path("/tmp/acc1"), domain="https://d.test", email="a@x", password="p"
        )
        ctx_no_domain = AccountContext(
            id=2, dir=pathlib.Path("/tmp/acc2"), domain="", email="b@x", password="p"
        )
        with mock.patch("app.sources.zlibrary.os.environ", {"PATH": "/usr/bin", "ZLIB_DOMAIN": "https://host.leak"}):
            with mock.patch("asyncio.create_subprocess_exec", fake_exec):
                rc, out, err = run(t.run(ctx_with_domain, "profile", "--json"))
                self.assertEqual((rc, out, err), (0, "ok", ""))
                self.assertEqual(captured["env"]["HOME"], "/tmp/acc1")
                self.assertEqual(captured["env"]["XDG_CONFIG_HOME"], "/tmp/acc1/.config")
                self.assertEqual(captured["env"]["ZLIB_DOMAIN"], "https://d.test")

                run(t.run(ctx_no_domain, "profile", "--json"))
                self.assertNotIn("ZLIB_DOMAIN", captured["env"])

    def test_run_cancel_and_timeout_kill_and_reap(self):
        t = CliZlibTransport()
        ctx = AccountContext(id=1, dir=pathlib.Path("/tmp/acc1"), domain="", email="a@x", password="p")

        class _HangingProc:
            def __init__(self):
                self.returncode = None
                self.killed = False
                self.waited = False
            async def communicate(self):
                await asyncio.sleep(30)
            def kill(self):
                self.killed = True
                self.returncode = -9
            async def wait(self):
                self.waited = True

        # CancelledError
        p1 = _HangingProc()
        async def exec_cancel(*a, **k):
            return p1
        async def run_cancel():
            with mock.patch("asyncio.create_subprocess_exec", exec_cancel):
                task = asyncio.create_task(t.run(ctx, "search", "q", timeout=30))
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        run(run_cancel())
        self.assertTrue(p1.killed and p1.waited)

        # TimeoutError
        p2 = _HangingProc()
        async def exec_timeout(*a, **k):
            return p2
        with mock.patch("asyncio.create_subprocess_exec", exec_timeout):
            with self.assertRaises(SourceUnavailable):
                run(t.run(ctx, "search", "q", timeout=0.05))
        self.assertTrue(p2.killed and p2.waited)

    def test_download_progress_polling_tolerates_oserror(self):
        t = CliZlibTransport()
        ctx = AccountContext(id=1, dir=pathlib.Path("/tmp/acc1"), domain="", email="a@x", password="p")
        out_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-dl-toctou-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(out_dir, ignore_errors=True))
        vanishing = out_dir / "temp.part"
        vanishing.write_bytes(b"123")
        progress_seen = []

        class _TwoTickProc:
            def __init__(self):
                self.returncode = None
                self._done = asyncio.Event()
            async def communicate(self):
                await asyncio.sleep(0.05)
                self.returncode = 0
                return b"", b""
            def kill(self):
                self.returncode = -9
            async def wait(self):
                pass

        orig_stat = pathlib.Path.stat
        calls = {"n": 0}
        def flaky_stat(self_path, *a, **k):
            if self_path == vanishing and calls["n"] == 0:
                calls["n"] += 1
                raise FileNotFoundError("renamed away")
            return orig_stat(self_path, *a, **k)

        async def fake_exec(*a, **k):
            return _TwoTickProc()

        async def fake_wait(futs, timeout=None):
            await asyncio.sleep(0.01)
            return set(), set(futs)

        with mock.patch("asyncio.create_subprocess_exec", fake_exec):
            with mock.patch("asyncio.wait", fake_wait):
                with mock.patch.object(pathlib.Path, "stat", flaky_stat):
                    rc, _, _ = run(t.download(
                        ctx,
                        "123",
                        out_dir,
                        on_progress=lambda d, tot: progress_seen.append(d),
                        timeout=5,
                    ))
        self.assertEqual(rc, 0)
        self.assertTrue(progress_seen)

    def test_download_on_progress_exception_kills_and_reaps(self):
        t = CliZlibTransport()
        ctx = AccountContext(id=1, dir=pathlib.Path("/tmp/acc1"), domain="", email="a@x", password="p")
        out_dir = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-dl-cleanup-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(out_dir, ignore_errors=True))

        class _SlowProc:
            def __init__(self):
                self.returncode = None
                self.killed = False
                self.waited = False
            async def communicate(self):
                await asyncio.sleep(30)
            def kill(self):
                self.killed = True
                self.returncode = -9
            async def wait(self):
                self.waited = True

        proc = _SlowProc()
        async def fake_exec(*a, **k):
            return proc
        with mock.patch("asyncio.create_subprocess_exec", fake_exec):
            with self.assertRaises(RuntimeError):
                run(t.download(
                    ctx,
                    "123",
                    out_dir,
                    on_progress=lambda d, tot: (_ for _ in ()).throw(RuntimeError("boom")),
                    timeout=5,
                ))
        self.assertTrue(proc.killed and proc.waited)

    def test_http_get_and_error_translation(self):
        import httpx

        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["params"] = dict(request.url.params)
            seen["cookie"] = request.headers.get("cookie")
            seen["ua"] = request.headers.get("user-agent")
            return httpx.Response(200, text='{"success": 1}')

        t = CliZlibTransport(http_transport=httpx.MockTransport(handler))
        status, body = run(
            t.http_get(
                "https://z-lib.gd/eapi/user/book/saved",
                params={"page": 2},
                cookies={"remix_userid": "1"},
                headers={"User-Agent": "bookplate-eapi"},
                timeout=15.0,
            )
        )
        self.assertEqual((status, body), (200, '{"success": 1}'))
        self.assertTrue(seen["url"].startswith("https://z-lib.gd/eapi/user/book/saved"))
        self.assertEqual(seen["params"], {"page": "2"})
        self.assertIn("remix_userid=1", seen["cookie"] or "")
        self.assertEqual(seen["ua"], "bookplate-eapi")

        def fail_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        t_fail = CliZlibTransport(http_transport=httpx.MockTransport(fail_handler))
        with self.assertRaises(SourceUnavailable) as cm:
            run(t_fail.http_get("https://z-lib.gd/eapi/user/book/saved"))
        self.assertIn("unreachable", str(cm.exception).lower())


class TestEapiProbing(BaseZlibTest):
    def test_empty_pool_and_missing_account_raise_unavailable(self):
        with self.assertRaises(SourceUnavailable):
            run(self.src.library())
        with self.assertRaises(SourceUnavailable):
            run(self.src.booklists())

        self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        with self.assertRaises(SourceUnavailable):
            run(self.src.library(account_id=999))
        with self.assertRaises(SourceUnavailable):
            run(self.src.booklists(account_id=999))

    def test_discovery_winner_caching_and_normalization(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test/", {"remix_userid": "11", "remix_userkey": "kk"})

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if url.endswith("/eapi/user/book/saved"):
                return 200, json.dumps({
                    "success": 1,
                    "books": [{
                        "book_id": 42,
                        "hashId": "ab12",
                        "title": "Dune",
                        "author": "Frank Herbert",
                        "year_of_book": 1965,
                        "format": "EPUB",
                        "file_size": "2 MB",
                        "cover_url": "https://img.test/dune.jpg",
                        "lang": "English",
                    }],
                    "pagination": {"current": params["page"] if params else 1, "total_pages": 3},
                })
            if url.endswith("/eapi/user/booklists"):
                return 200, json.dumps({
                    "success": 1,
                    "data": [{"id": 7, "name": "Sci-Fi"}],
                    "pagination": {"current": 1, "total_pages": 1},
                })
            return 404, json.dumps({"success": 0, "error": "Requested page not found"})

        self.transport.on_http_get(on_http)
        r1 = run(self.src.library(page=2))
        self.assertTrue(r1["available"])
        self.assertEqual(r1["pagination"], {"current": 2, "total_pages": 3})
        self.assertEqual(
            r1["items"],
            [{
                "id": "42",
                "hash": "ab12",
                "name": "Dune",
                "authors": "Frank Herbert",
                "year": "1965",
                "extension": "epub",
                "size": "2 MB",
                "cover": "https://img.test/dune.jpg",
                "language": "English",
            }],
        )

        # Second call goes directly to cached winner with no re-probe
        self.transport.http_calls.clear()
        r2 = run(self.src.library(page=3))
        self.assertTrue(r2["available"])
        self.assertEqual(len(self.transport.http_calls), 1)
        self.assertEqual(self.transport.http_calls[0]["url"], "https://m.test/eapi/user/book/saved")
        self.assertEqual(self.transport.http_calls[0]["params"], {"page": 3})
        self.assertEqual(self.transport.http_calls[0]["cookies"], {"remix_userid": "11", "remix_userkey": "kk"})

        # Booklists discovered independently
        bl = run(self.src.booklists())
        self.assertTrue(bl["available"])
        self.assertEqual(bl["items"][0]["id"], "7")
        self.assertEqual(bl["items"][0]["name"], "Sci-Fi")

    def test_eapi_winner_eviction_on_patch_and_remove_via_transport(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://a.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://b.test")
        self._seed_session(a["id"], "https://a.test/", {"remix_userid": "11", "remix_userkey": "ka"})
        self._seed_session(b["id"], "https://b.test/", {"remix_userid": "22", "remix_userkey": "kb"})

        winner_path = {"a": "/eapi/user/book/saved", "b": "/eapi/user/book/saved"}

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            who = "a" if url.startswith("https://a.test") else "b"
            if url.endswith(winner_path[who]):
                return 200, json.dumps({
                    "success": 1,
                    "books": [],
                    "pagination": {"current": 1, "total_pages": 1},
                })
            return 404, json.dumps({"success": 0, "error": "Requested page not found"})

        self.transport.on_http_get(on_http)
        self.assertTrue(run(self.src.library(account_id=a["id"]))["available"])
        self.assertTrue(run(self.src.library(account_id=b["id"]))["available"])

        # Switch account A's backend winner and patch A with the same domain -> must evict A's cache
        # while leaving B's cached winner intact (1 direct call with no re-probe).
        winner_path["a"] = self.src.LIBRARY_CANDIDATES[2]
        run(self.src.patch_account(a["id"], label="A updated"))
        self._seed_session(a["id"], "https://a.test/", {"remix_userid": "11", "remix_userkey": "ka"})

        self.transport.http_calls.clear()
        self.assertTrue(run(self.src.library(account_id=a["id"]))["available"])
        a_urls = [c["url"] for c in self.transport.http_calls]
        self.assertGreater(len(a_urls), 1, "patched account must re-probe EAPI candidates")
        self.assertTrue(a_urls[-1].endswith(self.src.LIBRARY_CANDIDATES[2]))

        self.transport.http_calls.clear()
        self.assertTrue(run(self.src.library(account_id=b["id"]))["available"])
        self.assertEqual(len(self.transport.http_calls), 1, "unpatched account must keep cached winner")

        # Removing account A clears its state and subsequent library() fails
        run(self.src.remove_account(a["id"]))
        with self.assertRaises(SourceUnavailable):
            run(self.src.library(account_id=a["id"]))

    def test_eapi_fetch_does_not_repopulate_stale_winner_after_concurrent_domain_patch(self):
        a = self.src.create_account("Race", "race@example.com", "pw", "https://old.test")
        self._seed_session(a["id"], "https://old.test/", {"remix_userid": "1", "remix_userkey": "k"})
        started = asyncio.Event()
        release = asyncio.Event()

        async def scenario_strict():
            self.src.update_account(a["id"], domain="https://old.test")
            self._seed_session(a["id"], "https://old.test/", {"remix_userid": "1", "remix_userkey": "k"})
            started.clear()
            release.clear()
            phase = {"second": False}

            async def on_http_strict(url, *, params=None, cookies=None, headers=None, timeout=20.0):
                if url.startswith("https://old.test") and url.endswith("/eapi/user/book/saved"):
                    if not phase["second"]:
                        started.set()
                        await release.wait()
                        return 200, json.dumps({"success": 1, "books": [], "pagination": {"current": 1, "total_pages": 1}})
                    return 404, json.dumps({"success": 0, "error": "gone"})
                if url.startswith("https://old.test") and url.endswith(self.src.LIBRARY_CANDIDATES[2]):
                    return 200, json.dumps({"success": 1, "books": [], "pagination": {"current": 1, "total_pages": 1}})
                return 404, json.dumps({"success": 0, "error": "not found"})

            self.transport.on_http_get(on_http_strict)
            task = asyncio.create_task(self.src.library(account_id=a["id"]))
            await asyncio.wait_for(started.wait(), timeout=2)
            await self.src.patch_account(a["id"], domain="https://new.test")
            release.set()
            await task
            # Restore DB domain directly (without calling patch_account/evict) so we observe
            # whether the racing task persisted a winner under (a.id, "https://old.test", "library").
            self.src.update_account(a["id"], domain="https://old.test")
            self._seed_session(a["id"], "https://old.test/", {"remix_userid": "1", "remix_userkey": "k"})
            phase["second"] = True
            self.transport.http_calls.clear()
            res = await self.src.library(account_id=a["id"])
            self.assertTrue(res["available"])
            urls = [c["url"] for c in self.transport.http_calls]
            self.assertGreater(len(urls), 1, "stale winner must not have been stored after domain patch")

        run(scenario_strict())

    def test_negative_probe_caches_with_ttl_and_scopes_per_account_domain(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m1.test")
        b = self.src.create_account("B", "b@example.com", "pw", "https://m2.test")
        self._seed_session(a["id"], "https://m1.test", {"remix_userid": "1"})
        self._seed_session(b["id"], "https://m2.test", {"remix_userid": "2"})

        r1 = run(self.src.booklists(account_id=a["id"]))
        self.assertEqual(r1, {"available": False})
        self.assertEqual(len(self.transport.http_calls), len(self.src.BOOKLIST_CANDIDATES))

        # Immediate second call for SAME account hits negative cache
        self.transport.http_calls.clear()
        r2 = run(self.src.booklists(account_id=a["id"]))
        self.assertEqual(r2, {"available": False})
        self.assertEqual(self.transport.http_calls, [])

        # Call for DIFFERENT account/domain probes independently
        self.transport.http_calls.clear()
        run(self.src.booklists(account_id=b["id"]))
        self.assertEqual(len(self.transport.http_calls), len(self.src.BOOKLIST_CANDIDATES))

        # After TTL expires, account A re-probes
        self.fake_clock += self.src.EAPI_FAIL_TTL + 1
        self.transport.http_calls.clear()
        run(self.src.booklists(account_id=a["id"]))
        self.assertEqual(len(self.transport.http_calls), len(self.src.BOOKLIST_CANDIDATES))

    def test_hydrate_quotas_loads_latest_today_usage_rows(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        today_ts = self.fake_utc.strftime("%Y-%m-%d %H:%M:%S")
        with _db.conn() as con:
            con.execute(
                "INSERT INTO zlib_usage(account_id, ts, event, daily_allowed, daily_remaining) "
                "VALUES(?,?,?,?,?)",
                (a["id"], today_ts, "snapshot", 10, 4),
            )
        # Fresh source instance has empty in-memory _quota until hydrate_quotas()
        self.assertEqual(self.src.quota_summary()["total_allowed"], 0)
        self.src.hydrate_quotas()
        summary = self.src.quota_summary()
        self.assertEqual(summary["total_allowed"], 10)
        self.assertEqual(summary["total_remaining"], 4)
        self.assertEqual(summary["accounts"][0]["daily_remaining"], 4)
        # Hydrated entry should still be treated as stale for live polling (ttl=PROFILE_TTL)
        self.assertIsNone(self.src.cached_quota(a["id"]))

    def test_missing_session_ensures_session_without_caching_failure(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")

        # Case 1: CLI login fails -> returns unavailable, NOT cached
        async def on_run_fail(account, *args, timeout=90):
            if args[0] == "doctor":
                return 0, "[]", ""
            return 1, "", "login boom"

        self.transport.on_run(on_run_fail)
        r1 = run(self.src.library())
        self.assertEqual(r1, {"available": False})
        self.assertEqual(self.transport.run_calls[0][1][0], "login")
        self.assertEqual(self.transport.http_calls, [])

        # Case 2: CLI succeeds but session.json is still missing/incomplete -> still NOT cached
        self.transport.run_calls.clear()

        async def on_run_empty(account, *args, timeout=90):
            return 0, "", ""

        self.transport.on_run(on_run_empty)
        r2 = run(self.src.library())
        self.assertEqual(r2, {"available": False})
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["login"])
        self.assertEqual(self.transport.http_calls, [])

        # Case 3: CLI writes session.json -> next call succeeds (proving negative was never cached)
        self.transport.run_calls.clear()

        async def on_run_write(account, *args, timeout=90):
            if args[0] == "login":
                self._seed_session(account.id, "https://m.test", {"remix_userid": "9"})
            return 0, "", ""

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if url.endswith("/eapi/user/book/saved") and cookies == {"remix_userid": "9"}:
                return 200, json.dumps({"success": 1, "books": [{"id": 1, "title": "Found"}]})
            return 404, json.dumps({"success": 0})

        self.transport.on_run(on_run_write)
        self.transport.on_http_get(on_http)
        r3 = run(self.src.library())
        self.assertTrue(r3["available"])
        self.assertEqual(r3["items"][0]["name"], "Found")
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["login"])

    def test_incomplete_session_triggers_ensure_session(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        # Case 1: session.json exists with matching domain, but empty cookies -> login runs & recovers
        self._seed_session(a["id"], "https://m.test", cookies={})

        async def on_run_write(account, *args, timeout=90):
            if args[0] == "login":
                self._seed_session(account.id, "https://m.test", {"remix_userid": "77"})
            return 0, "", ""

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if url.endswith("/eapi/user/book/saved") and cookies == {"remix_userid": "77"}:
                return 200, json.dumps({"success": 1, "books": [{"id": 7, "title": "Recovered"}]})
            return 404, json.dumps({"success": 0})

        self.transport.on_run(on_run_write)
        self.transport.on_http_get(on_http)
        r = run(self.src.library())
        self.assertTrue(r["available"])
        self.assertEqual(r["items"][0]["name"], "Recovered")
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["login"])

        # Case 2: corrupt session.json triggers login & recovers on cached winner too
        self.transport.run_calls.clear()
        sess_path = self.src.account_dir(a["id"]) / ".config" / "zlib" / "session.json"
        sess_path.write_text("{not valid json")
        r2 = run(self.src.library(page=2))
        self.assertTrue(r2["available"])
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["login"])

    def test_auth_error_during_probe_relogins_and_rereads_session_cookies(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test", {"remix_userid": "stale"})
        login_count = {"n": 0}

        async def on_run(account, *args, timeout=90):
            if args[0] == "login":
                login_count["n"] += 1
                self._seed_session(account.id, "https://m.test", {"remix_userid": "fresh"})
            return 0, "", ""

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if cookies == {"remix_userid": "stale"}:
                return 401, json.dumps({"success": 0, "error": "session expired"})
            if url.endswith("/eapi/user/book/saved") and cookies == {"remix_userid": "fresh"}:
                return 200, json.dumps({"success": 1, "books": [{"id": 5, "title": "Refreshed"}]})
            return 404, json.dumps({"success": 0, "error": "Requested page not found"})

        self.transport.on_run(on_run)
        self.transport.on_http_get(on_http)

        r = run(self.src.library(page=1))
        self.assertTrue(r["available"])
        self.assertEqual(r["items"][0]["name"], "Refreshed")
        self.assertEqual(login_count["n"], 1)
        # Ensure retry actually sent fresh cookies (regression guard for legacy stale `s` bug)
        self.assertTrue(any(c["cookies"] == {"remix_userid": "fresh"} for c in self.transport.http_calls))

    def test_auth_error_during_cached_eapi_call_relogins_once_and_retries(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test", {"remix_userid": "ok1"})

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if cookies == {"remix_userid": "expired"}:
                return 200, json.dumps({"success": 0, "error": "User not authorized"})
            if url.endswith("/eapi/user/book/saved"):
                return 200, json.dumps({"success": 1, "books": [{"id": 8, "title": "Again"}]})
            return 404, json.dumps({"success": 0})

        self.transport.on_http_get(on_http)
        # Prime winner cache
        r1 = run(self.src.library())
        self.assertTrue(r1["available"])

        # Now expire the session cookie on disk
        self._seed_session(a["id"], "https://m.test", {"remix_userid": "expired"})
        self.transport.run_calls.clear()
        self.transport.http_calls.clear()

        async def on_run(account, *args, timeout=90):
            if args[0] == "login":
                self._seed_session(account.id, "https://m.test", {"remix_userid": "ok2"})
            return 0, "", ""

        self.transport.on_run(on_run)
        r2 = run(self.src.library(page=2))
        self.assertTrue(r2["available"])
        self.assertEqual(r2["items"][0]["name"], "Again")
        self.assertEqual([args[0] for _, args in self.transport.run_calls], ["login"])
        self.assertEqual(
            [c["cookies"]["remix_userid"] for c in self.transport.http_calls],
            ["expired", "ok2"],
        )

    def test_auth_error_with_failed_relogin_does_not_cache_negative(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test", {"remix_userid": "stale"})

        async def on_run_fail(account, *args, timeout=90):
            if args[0] == "doctor":
                return 0, "[]", ""
            return 1, "", "bad password"

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if cookies == {"remix_userid": "stale"}:
                return 401, json.dumps({"error": "login required"})
            if url.endswith("/eapi/user/book/saved"):
                return 200, json.dumps({"success": 1, "books": [{"id": 9, "title": "Recovered"}]})
            return 404, json.dumps({"success": 0})

        self.transport.on_run(on_run_fail)
        self.transport.on_http_get(on_http)
        self.assertEqual(run(self.src.library()), {"available": False})

        # Now session is fixed -> probe must still run (negative wasn't cached)
        self._seed_session(a["id"], "https://m.test", {"remix_userid": "valid"})
        r2 = run(self.src.library())
        self.assertTrue(r2["available"])
        self.assertEqual(r2["items"][0]["name"], "Recovered")

    def test_network_error_propagates_without_caching_negative(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test", {"remix_userid": "valid"})
        fail = {"on": True}

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if fail["on"]:
                raise SourceUnavailable("Z-Library unreachable: connection reset")
            if url.endswith("/eapi/user/book/saved"):
                return 200, json.dumps({"success": 1, "books": [{"id": 3, "title": "Back"}]})
            return 404, json.dumps({"success": 0})

        self.transport.on_http_get(on_http)
        with self.assertRaises(SourceUnavailable) as cm:
            run(self.src.library())
        self.assertIn("unreachable", str(cm.exception).lower())

        fail["on"] = False
        r = run(self.src.library())
        self.assertTrue(r["available"])
        self.assertEqual(r["items"][0]["name"], "Back")


class TestQuotaPoller(BaseZlibTest):
    def test_poll_stale_quotas_skips_fresh_and_isolates_failures(self):
        fresh = self.src.create_account("Fresh", "fresh@example.com", "pw", "https://m.test")
        stale_ok = self.src.create_account("Ok", "ok@example.com", "pw", "https://m.test")
        stale_src_err = self.src.create_account("Err", "err@example.com", "pw", "https://m.test")
        stale_boom = self.src.create_account("Boom", "boom@example.com", "pw", "https://m.test")
        disabled = self.src.create_account("Off", "off@example.com", "pw", "https://m.test")
        self.src.update_account(disabled["id"], enabled=0)

        for row in (fresh, stale_ok, stale_src_err, stale_boom, disabled):
            self._seed_session(row["id"], "https://m.test")

        # Mark `fresh` within TTL
        self.src.snapshot(fresh["id"], {"daily_allowed": 10, "daily_remaining": 9})

        async def on_run(account, *args, timeout=90):
            if account.id == stale_ok["id"]:
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 4}), ""
            if account.id == stale_src_err["id"]:
                return 1, "", "mirror 503"
            if account.id == stale_boom["id"]:
                raise RuntimeError("unexpected crash")
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 10}), ""

        self.transport.on_run(on_run)
        run(self.src.poll_stale_quotas())

        probed = [acc.id for acc, _ in self.transport.run_calls]
        self.assertNotIn(fresh["id"], probed)
        self.assertNotIn(disabled["id"], probed)
        self.assertEqual(probed, [stale_ok["id"], stale_src_err["id"], stale_boom["id"]])
        self.assertEqual(self.src.cached_quota(stale_ok["id"])["remaining"], 4)
        self.assertIn("mirror 503", self.src.get_account(stale_src_err["id"])["last_error"])

    def test_run_quota_poller_polls_and_sleeps_profile_ttl(self):
        a = self.src.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        slept: list[float] = []

        async def on_run(account, *args, timeout=90):
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 6}), ""

        async def fake_sleep(seconds: float):
            slept.append(seconds)
            if len(slept) >= 2:
                raise asyncio.CancelledError()

        self.transport.on_run(on_run)
        with self.assertRaises(asyncio.CancelledError):
            run(self.src.run_quota_poller(sleep_fn=fake_sleep))

        self.assertEqual(slept, [self.src.PROFILE_TTL, self.src.PROFILE_TTL])
        # First iteration probed; second iteration skipped because quota is now fresh
        self.assertEqual(len(self.transport.run_calls), 1)


class TestRoutesAndWorker(unittest.TestCase):
    """Route-level and generic _run_job integration tests through zlib_source."""

    def setUp(self):
        from app import main as _main

        self.main = _main
        self.zsrc = _main.zlib_source
        self.transport = FakeZlibTransport()
        self.prev_transport = self.zsrc.set_transport(self.transport)
        self.admin = {"id": 1, "username": "admin", "role": "admin"}
        self.user = {"id": 1, "username": "alice", "role": "user"}
        self._clear_state()
        self.addCleanup(self._teardown)

    def _clear_state(self):
        for acc in self.zsrc.accounts():
            self.zsrc.delete_account(acc["id"])
        with _db.conn() as con:
            con.execute("DELETE FROM download_jobs")
            con.execute("DELETE FROM zlib_usage")
            con.execute("DELETE FROM audit_log")

    def _teardown(self):
        self._clear_state()
        self.zsrc.set_transport(self.prev_transport)

    def _seed_session(self, account_id: int, domain: str = "https://z-lib.gd", cookies=None):
        cfg = self.zsrc.account_dir(account_id) / ".config" / "zlib"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "session.json").write_text(
            json.dumps({"domain": domain, "cookies": cookies or {"remix_userid": "1"}})
        )

    def _insert_job(self, book_id: str = "12345", title: str = "Test Book", ext: str = "epub", source: str = "zlibrary") -> dict:
        with _db.conn() as con:
            cur = con.execute(
                "INSERT INTO download_jobs(user_id, zlib_id, title, authors, ext, size_text, source, status) "
                "VALUES(1, ?, ?, 'Author', ?, '100 B', ?, 'queued')",
                (book_id, title, ext, source),
            )
            row = con.execute("SELECT * FROM download_jobs WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def _get_job(self, jid: int) -> dict:
        with _db.conn() as con:
            return dict(con.execute("SELECT * FROM download_jobs WHERE id=?", (jid,)).fetchone())

    def test_limits_empty_returns_zero_aggregate_and_populated_masks_email(self):
        # Empty pool -> HTTP 200 zero-total aggregate (not 503)
        empty = run(self.main.zlib_limits(user=self.user))
        self.assertEqual(
            empty,
            {"total_remaining": 0, "total_allowed": 0, "accounts": []},
        )

        a = self.zsrc.create_account("Primary", "alice@example.com", "pw", "https://m.test")
        b = self.zsrc.create_account("Backup", "bob@example.com", "pw", "https://m.test")
        self.zsrc.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 6})
        self.zsrc.snapshot(b["id"], {"daily_allowed": 10, "daily_remaining": 2})

        pop = run(self.main.zlib_limits(user=self.user))
        self.assertEqual(pop["total_remaining"], 8)
        self.assertEqual(pop["total_allowed"], 20)
        self.assertEqual(len(pop["accounts"]), 2)
        self.assertEqual(pop["accounts"][0]["email"], "al…@example.com")
        self.assertNotIn("password", pop["accounts"][0])

    def test_search_route_success_and_error_mapping(self):
        from fastapi import HTTPException

        # Empty pool -> SourceUnavailable -> HTTP 503
        with self.assertRaises(HTTPException) as cm:
            run(self.main.zlib_search("dune", user=self.user))
        self.assertEqual(cm.exception.status_code, 503)

        a = self.zsrc.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")

        async def ok_run(account, *args, timeout=90):
            return 0, json.dumps({
                "books": [{"id": "42", "name": "Dune", "authors": ["Herbert"], "extension": "epub"}],
                "page": 1,
                "total_pages": 2,
            }), ""

        self.transport.on_run(ok_run)
        res = run(self.main.zlib_search("dune", page=1, user=self.user))
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["id"], "42")
        self.assertEqual(res["results"][0]["source"], "zlibrary")

        # Mirror/network failure -> SourceUnavailable -> HTTP 503
        async def fail_run(account, *args, timeout=90):
            return 1, "", "503 service unavailable"

        self.transport.on_run(fail_run)
        with self.assertRaises(HTTPException) as cm:
            run(self.main.zlib_search("dune", user=self.user))
        self.assertEqual(cm.exception.status_code, 503)

    def test_admin_account_crud_verify_and_usage(self):
        from fastapi import HTTPException

        # Add with CLI unavailable skips probe and strips password from list
        self.transport.available = False
        created = run(
            self.main.admin_zlib_account_add(
                self.main.ZlibAccountReq(
                    label="Main", email="User@Example.com", password="secret", domain="https://m.test"
                ),
                admin=self.admin,
            )
        )
        aid = created["id"]
        listed = self.main.admin_zlib_accounts(admin=self.admin)
        self.assertEqual(len(listed), 1)
        self.assertNotIn("password", listed[0])
        self.assertEqual(listed[0]["email_masked"], "us…@example.com")

        # Duplicate email on add -> ConflictError (mapped to 409 at HTTP edge)
        from app import errors
        with self.assertRaises(errors.ConflictError):
            run(
                self.main.admin_zlib_account_add(
                    self.main.ZlibAccountReq(email="user@example.com", password="pw"),
                    admin=self.admin,
                )
            )

        # Verify when CLI unavailable -> 503
        with self.assertRaises(HTTPException) as cm:
            run(self.main.admin_zlib_account_verify(aid, admin=self.admin))
        self.assertEqual(cm.exception.status_code, 503)

        # Empty password patch is a no-op (keeps secret & cached quota/session)
        self.transport.available = True
        self._seed_session(aid, "https://m.test")
        self.zsrc.snapshot(aid, {"daily_allowed": 10, "daily_remaining": 7})
        run(
            self.main.admin_zlib_account_patch(
                aid,
                self.main.ZlibAccountPatch(password=""),
                admin=self.admin,
            )
        )
        self.assertEqual(self.zsrc.get_account(aid)["password"], "secret")
        self.assertTrue((self.zsrc.account_dir(aid) / ".config" / "zlib" / "session.json").is_file())
        self.assertIsNotNone(self.zsrc.cached_quota(aid, ttl=None))

        # Non-empty patch invalidates session & quota cache
        run(
            self.main.admin_zlib_account_patch(
                aid,
                self.main.ZlibAccountPatch(domain="https://new.test"),
                admin=self.admin,
            )
        )
        self.assertEqual(self.zsrc.get_account(aid)["domain"], "https://new.test")
        self.assertFalse((self.zsrc.account_dir(aid) / ".config").exists())
        self.assertIsNone(self.zsrc.cached_quota(aid, ttl=None))

        # Duplicate email on patch -> ConflictError (mapped to 409 at HTTP edge)
        other = self.zsrc.create_account("Other", "other@example.com", "pw", "https://new.test")
        with self.assertRaises(errors.ConflictError):
            run(
                self.main.admin_zlib_account_patch(
                    other["id"],
                    self.main.ZlibAccountPatch(email="user@example.com"),
                    admin=self.admin,
                )
            )

        # Verify failure records last_error & returns 503
        self._seed_session(aid, "https://new.test")

        async def bad_profile(account, *args, timeout=90):
            return 1, "", "Incorrect email or password"

        self.transport.on_run(bad_profile)
        with self.assertRaises(HTTPException) as cm:
            run(self.main.admin_zlib_account_verify(aid, admin=self.admin))
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("Incorrect email", self.zsrc.get_account(aid)["last_error"])

        # Verify success clears last_error & logs ledger entry
        async def good_profile(account, *args, timeout=90):
            return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 9}), ""

        self.transport.on_run(good_profile)
        v = run(self.main.admin_zlib_account_verify(aid, admin=self.admin))
        self.assertEqual(v, {"ok": True, "daily_remaining": 9, "daily_allowed": 10})
        self.assertEqual(self.zsrc.get_account(aid)["last_error"], "")

        usage = self.main.admin_zlib_usage(limit=20, admin=self.admin)
        self.assertGreaterEqual(len(usage), 1)

        # Delete existing -> ok; delete missing -> 404
        run(self.main.admin_zlib_account_delete(aid, admin=self.admin))
        with self.assertRaises(HTTPException) as cm:
            run(self.main.admin_zlib_account_delete(aid, admin=self.admin))
        self.assertEqual(cm.exception.status_code, 404)

    def test_me_reports_pool_zlib_domain(self):
        from app import settings as _settings

        with _db.conn() as con:
            row = con.execute("SELECT * FROM users LIMIT 1").fetchone()
        _settings.set("zlib.domain", "https://legacy-ignored.test")
        m_empty = self.main.me(user=row)
        self.assertFalse(m_empty["sources"]["zlib"])
        self.assertEqual(m_empty["sources"]["zlib_domain"], "")

        a = self.zsrc.create_account("A", "a@example.com", "pw", "https://pool.test")
        m_pool = self.main.me(user=row)
        self.assertTrue(m_pool["sources"]["zlib"])
        self.assertEqual(m_pool["sources"]["zlib_domain"], "https://pool.test")
        self.zsrc.update_account(a["id"], enabled=0)
        m_off = self.main.me(user=row)
        self.assertFalse(m_off["sources"]["zlib"])
        self.assertEqual(m_off["sources"]["zlib_domain"], "")
        _settings.set("zlib.domain", "")

    def test_admin_live_probes_503_on_empty_or_missing_and_200_with_account(self):
        from fastapi import HTTPException

        for fn in (
            lambda: self.main.admin_zlib_limits(account_id=0, admin=self.admin),
            lambda: self.main.admin_zlib_history(page=1, fmt="", account_id=0, admin=self.admin),
            lambda: self.main.admin_zlib_library(page=1, account_id=0, admin=self.admin),
            lambda: self.main.admin_zlib_booklists(account_id=0, admin=self.admin),
            lambda: self.main.admin_zlib_limits(account_id=999, admin=self.admin),
            lambda: self.main.admin_zlib_history(page=1, fmt="", account_id=999, admin=self.admin),
            lambda: self.main.admin_zlib_library(page=1, account_id=999, admin=self.admin),
            lambda: self.main.admin_zlib_booklists(account_id=999, admin=self.admin),
        ):
            with self.assertRaises(HTTPException) as cm:
                run(fn())
            self.assertEqual(cm.exception.status_code, 503)

        a = self.zsrc.create_account("A", "a@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")

        async def on_run(account, *args, timeout=90):
            if args[0] == "profile":
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 5}), ""
            if args[0] == "history":
                return 0, json.dumps({"items": [{"id": "7"}], "page": 1, "total_pages": 1}), ""
            return 0, "", ""

        async def on_http(url, *, params=None, cookies=None, headers=None, timeout=20.0):
            if url.endswith("/eapi/user/book/bookmarks"):
                return 200, json.dumps({"success": 1, "books": [{"id": "11", "title": "Saved"}]})
            if url.endswith("/eapi/booklists"):
                return 200, json.dumps({"success": 1, "items": [{"id": "22", "title": "List"}]})
            return 404, json.dumps({"success": 0})

        self.transport.on_run(on_run)
        self.transport.on_http_get(on_http)

        lim = run(self.main.admin_zlib_limits(account_id=a["id"], admin=self.admin))
        self.assertEqual(lim["daily_remaining"], 5)
        hist = run(self.main.admin_zlib_history(page=1, fmt="", account_id=a["id"], admin=self.admin))
        self.assertEqual(hist["items"], [{"id": "7"}])
        lib = run(self.main.admin_zlib_library(page=1, account_id=a["id"], admin=self.admin))
        self.assertTrue(lib["available"])
        self.assertEqual(lib["items"][0]["name"], "Saved")
        bl = run(self.main.admin_zlib_booklists(account_id=a["id"], admin=self.admin))
        self.assertTrue(bl["available"])
        self.assertEqual(bl["items"][0]["name"], "List")

    def test_run_job_success_rotation_exhaustion_and_config_errors(self):
        # 1. Empty pool -> SourceConfigError -> failed
        j_empty = self._insert_job(book_id="100")
        run(self.main._run_job(j_empty))
        self.assertEqual(self._get_job(j_empty["id"])["status"], "failed")

        # 2. Bad ID -> SourceConfigError -> failed
        a = self.zsrc.create_account("A", "a@example.com", "pw", "https://m.test")
        b = self.zsrc.create_account("B", "b@example.com", "pw", "https://m.test")
        self._seed_session(a["id"], "https://m.test")
        self._seed_session(b["id"], "https://m.test")
        j_bad = self._insert_job(book_id="-flag")
        run(self.main._run_job(j_bad))
        self.assertEqual(self._get_job(j_bad["id"])["status"], "failed")

        # 3. Rotation on no-file-link failure + success decrements quota & logs download_ok
        async def on_run(account, *args, timeout=90):
            if args[0] == "profile":
                return 0, json.dumps({"daily_allowed": 10, "daily_remaining": 4, "daily_reset": "05:00"}), ""
            return 0, "", ""

        async def on_download(account, book_id, out_dir, on_progress=None, expected_size=None, timeout=600):
            if account.id == a["id"]:
                return 1, "", "no file link available"
            (out_dir / "RotatedBook.epub").write_bytes(b"PK\x03\x04epubdata")
            return 0, "", ""

        ingested = []

        async def fake_ingest_bytes(raw, orig_name, source, user_id, *, fallback=None, store_id=None, ext=None, **kw):
            ingested.append((source, orig_name, store_id))
            return {"id": 1}, False

        self.transport.on_run(on_run)
        self.transport.on_download(on_download)
        j_ok = self._insert_job(book_id="200", title="Rotated Book")
        with mock.patch("app.ingestion.ingest_bytes", fake_ingest_bytes):
            run(self.main._run_job(j_ok))

        self.assertEqual(self._get_job(j_ok["id"])["status"], "done")
        self.assertEqual(ingested, [("zlibrary", "RotatedBook.epub", "200")])
        self.assertEqual(self.zsrc.cached_quota(a["id"], ttl=None)["remaining"], 0)
        self.assertEqual(self.zsrc.cached_quota(b["id"], ttl=None)["remaining"], 3)
        ok_events = [u for u in self.zsrc.usage() if u["event"] == "download_ok"]
        self.assertEqual(ok_events[0]["account_id"], b["id"])
        self.assertEqual(ok_events[0]["detail"], "RotatedBook.epub")

        # 4. All accounts exhausted -> waiting_quota with earliest reset_at
        self.zsrc.snapshot(a["id"], {"daily_allowed": 10, "daily_remaining": 0, "daily_reset": "23:59"})
        self.zsrc.snapshot(b["id"], {"daily_allowed": 10, "daily_remaining": 0, "daily_reset": "23:30"})
        j_wait = self._insert_job(book_id="300")
        run(self.main._run_job(j_wait))
        jw = self._get_job(j_wait["id"])
        self.assertEqual(jw["status"], "waiting_quota")
        expected_reset = min(
            self.zsrc.cached_quota(a["id"], ttl=None)["reset_at"],
            self.zsrc.cached_quota(b["id"], ttl=None)["reset_at"],
        )
        self.assertEqual(jw["next_attempt_at"], expected_reset)


if __name__ == "__main__":
    unittest.main(verbosity=2)
