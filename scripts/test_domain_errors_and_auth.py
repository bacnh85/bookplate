#!/usr/bin/env python3
"""Offline tests for Ticket 01: domain error hierarchy, FastAPI edge mapping,
pure services (zero FastAPI imports), password hashing, and unified API token resolver.

Run: .venv/bin/python scripts/test_domain_errors_and_auth.py
"""
import asyncio
import base64
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-domain-err-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import auth, errors, main, mcp_server, services  # noqa: E402
from app.routers import koreader  # noqa: E402


def _mk_user(username: str, status: str = "active", role: str = "user") -> int:
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, auth.hash_password("secret6"), role, status),
        )
        return cur.lastrowid


def _mk_book(title: str, owner_id: int) -> int:
    sha = f"sha-{title}-{owner_id}-{os.urandom(4).hex()}"
    with db.conn() as con:
        bid = con.execute(
            "INSERT INTO books(sha256, ext, size, title, authors, added_by) VALUES(?,?,?,?,?,?)",
            (sha, "epub", 123, title, "Author", owner_id),
        ).lastrowid
        con.execute("INSERT INTO user_books(user_id, book_id) VALUES(?,?)", (owner_id, bid))
        return bid


class DomainErrorMappingTests(unittest.TestCase):
    def test_exception_handler_maps_all_subclasses_and_base(self):
        cases = [
            (errors.NotFoundError, "missing item", 404),
            (errors.ForbiddenError, "nope", 403),
            (errors.ValidationError, "bad input", 400),
            (errors.ConflictError, "duplicate", 409),
            (errors.GoneError, "expired", 410),
            (errors.UnavailableError, "down", 503),
            (errors.DomainError, "generic", 400),
        ]
        # Insert ahead of the catch-all static mount at "/"
        added = []
        for idx, (exc_cls, msg, _) in enumerate(cases):
            path = f"/_test_domain_err/{idx}"

            def _make_handler(cls, detail):
                def _handler():
                    raise cls(detail)
                return _handler

            main.app.add_api_route(path, _make_handler(exc_cls, msg), methods=["GET"])
            route = main.app.router.routes.pop()
            main.app.router.routes.insert(0, route)
            added.append(route)

        try:
            client = TestClient(main.app, raise_server_exceptions=False)
            for idx, (exc_cls, msg, expected_status) in enumerate(cases):
                with self.subTest(exc=exc_cls.__name__):
                    resp = client.get(f"/_test_domain_err/{idx}")
                    self.assertEqual(resp.status_code, expected_status)
                    self.assertEqual(resp.json(), {"detail": msg})
        finally:
            main.app.router.routes = [
                r for r in main.app.router.routes if r not in added
            ]


class PureServicesTests(unittest.TestCase):
    def tearDown(self):
        with db.conn() as con:
            con.execute("DELETE FROM shares")
            con.execute("DELETE FROM user_books")
            con.execute("DELETE FROM books")
            con.execute("DELETE FROM users WHERE id>1")

    def test_no_fastapi_imported_by_errors_or_services(self):
        repo = str(pathlib.Path(__file__).resolve().parent.parent)
        code = (
            "import sys; "
            f"sys.path.insert(0, {repo!r}); "
            "import app.errors, app.services; "
            "assert 'fastapi' not in sys.modules, 'fastapi was imported!'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_password_helpers_live_in_services_and_reexported_by_auth(self):
        self.assertIs(auth.hash_password, services.hash_password)
        self.assertIs(auth.verify_password, services.verify_password)
        hashed = services.hash_password("hunter2")
        self.assertTrue(services.verify_password("hunter2", hashed))
        self.assertFalse(services.verify_password("wrong", hashed))
        self.assertFalse(services.verify_password("hunter2", "not-a-hash"))

    def test_editable_book_raises_domain_errors(self):
        owner = _mk_user("svc_owner")
        mate = _mk_user("svc_mate")
        outsider = _mk_user("svc_outsider")
        bid = _mk_book("SvcBook", owner)
        with db.conn() as con:
            con.execute(
                "INSERT INTO shares(book_id, from_user, to_user) VALUES(?,?,?)",
                (bid, owner, mate),
            )
            with self.assertRaises(errors.NotFoundError):
                services.editable_book(con, 999999, {"id": owner, "role": "user"})
            with self.assertRaises(errors.NotFoundError):
                services.editable_book(con, bid, {"id": outsider, "role": "user"})
            with self.assertRaises(errors.ForbiddenError):
                services.editable_book(con, bid, {"id": mate, "role": "user"})
            row = services.editable_book(con, bid, {"id": owner, "role": "user"})
            self.assertEqual(row["id"], bid)

    def test_normalize_book_fields_raises_validation_error(self):
        for bad in (
            {"bogus": "x"},
            {"year": True},
            {"year": "nope"},
            {"year": 9999},
            {"series_index": False},
            {"series_index": "abc"},
            {"series_index": float("inf")},
            {"series_index": float("nan")},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(errors.ValidationError):
                    services.normalize_book_fields(bad)

    def test_soft_or_hard_remove_book_raises_not_found(self):
        owner = _mk_user("svc_rm_owner")
        with db.conn() as con:
            with self.assertRaises(errors.NotFoundError):
                services.soft_or_hard_remove_book(con, 999999, owner, trash=True)


def _mk_token(user_id: int) -> tuple[int, str]:
    raw, h = auth.make_api_token()
    with db.conn() as con:
        tid = con.execute(
            "INSERT INTO api_tokens(user_id, token_hash, label) VALUES(?,?,?)",
            (user_id, h, "test"),
        ).lastrowid
    return tid, raw


def _make_req(headers: list[tuple[bytes, bytes]]) -> Request:
    return Request(scope={"type": "http", "headers": headers, "client": ("127.0.0.1", 12345)})


def _basic_header(username: str, password: str) -> bytes:
    creds = base64.b64encode(f"{username}:{password}".encode())
    return b"Basic " + creds


class UnifiedApiTokenTests(unittest.TestCase):
    def setUp(self):
        auth.reset_rate_limits()

    def tearDown(self):
        auth.reset_rate_limits()
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens")
            con.execute("DELETE FROM users WHERE id>1")

    def _mk_sso_user(self, username: str, status: str = "active") -> int:
        with db.conn() as con:
            return con.execute(
                "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
                (username, auth.NO_PASSWORD_HASH, "user", status),
            ).lastrowid

    def test_resolve_api_token_variants(self):
        active_id = _mk_user("tok_active", status="active")
        other_id = _mk_user("tok_other", status="active")
        pending_id = _mk_user("tok_pending", status="pending")
        disabled_id = _mk_user("tok_disabled", status="disabled")

        _, active_tok = _mk_token(active_id)
        revoked_tid, revoked_tok = _mk_token(active_id)
        _, pending_tok = _mk_token(pending_id)
        _, disabled_tok = _mk_token(disabled_id)
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens WHERE id=?", (revoked_tid,))

        # empty / non-bp_ / garbage / revoked
        self.assertIsNone(auth.resolve_api_token(""))
        self.assertIsNone(auth.resolve_api_token("not-a-bp-token"))
        self.assertIsNone(auth.resolve_api_token("bp_nonexistent"))
        self.assertIsNone(auth.resolve_api_token(revoked_tok))

        # valid active + user_id scoping + explicit con
        row = auth.resolve_api_token(active_tok)
        self.assertIsNotNone(row)
        self.assertEqual(row["id"], active_id)
        self.assertIsNone(auth.resolve_api_token(active_tok, user_id=other_id))
        with db.conn() as con:
            scoped = auth.resolve_api_token(active_tok, user_id=active_id, con=con)
            self.assertEqual(scoped["id"], active_id)

        # pending / disabled respect active_only
        for tok, expected_uid in ((pending_tok, pending_id), (disabled_tok, disabled_id)):
            self.assertIsNone(auth.resolve_api_token(tok, active_only=True))
            inactive_row = auth.resolve_api_token(tok, active_only=False)
            self.assertIsNotNone(inactive_row)
            self.assertEqual(inactive_row["id"], expected_uid)

    def test_current_user_bearer_token_preserves_401_and_403(self):
        active_id = _mk_user("cu_active", status="active")
        pending_id = _mk_user("cu_pending", status="pending")
        disabled_id = _mk_user("cu_disabled", status="disabled")
        _, active_tok = _mk_token(active_id)
        revoked_tid, revoked_tok = _mk_token(active_id)
        _, pending_tok = _mk_token(pending_id)
        _, disabled_tok = _mk_token(disabled_id)
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens WHERE id=?", (revoked_tid,))

        user = auth.current_user(_make_req([(b"authorization", b"Bearer " + active_tok.encode())]))
        self.assertEqual(user["id"], active_id)

        for bad in ("bp_nope", revoked_tok):
            with self.assertRaises(HTTPException) as cm:
                auth.current_user(_make_req([(b"authorization", b"Bearer " + bad.encode())]))
            self.assertEqual(cm.exception.status_code, 401)

        for inactive in (pending_tok, disabled_tok):
            with self.assertRaises(HTTPException) as cm:
                auth.current_user(_make_req([(b"authorization", b"Bearer " + inactive.encode())]))
            self.assertEqual(cm.exception.status_code, 403)

    def test_basic_sso_fallback_preserves_403_and_scoping(self):
        active_id = self._mk_sso_user("sso_active", status="active")
        other_id = self._mk_sso_user("sso_other", status="active")
        pending_id = self._mk_sso_user("sso_pending", status="pending")
        disabled_id = self._mk_sso_user("sso_disabled", status="disabled")
        _, active_tok = _mk_token(active_id)
        revoked_tid, revoked_tok = _mk_token(active_id)
        _, other_tok = _mk_token(other_id)
        _, pending_tok = _mk_token(pending_id)
        _, disabled_tok = _mk_token(disabled_id)
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens WHERE id=?", (revoked_tid,))

        user = auth._user_from_basic(_make_req([(b"authorization", _basic_header("sso_active", active_tok))]))
        self.assertEqual(user["id"], active_id)

        # invalid / revoked / another user's token -> None (caller returns 401)
        self.assertIsNone(auth._user_from_basic(_make_req([(b"authorization", _basic_header("sso_active", "bp_nope"))])))
        self.assertIsNone(auth._user_from_basic(_make_req([(b"authorization", _basic_header("sso_active", revoked_tok))])))
        self.assertIsNone(auth._user_from_basic(_make_req([(b"authorization", _basic_header("sso_active", other_tok))])))

        # pending / disabled -> 403
        for uname, tok in (("sso_pending", pending_tok), ("sso_disabled", disabled_tok)):
            with self.assertRaises(HTTPException) as cm:
                auth._user_from_basic(_make_req([(b"authorization", _basic_header(uname, tok))]))
            self.assertEqual(cm.exception.status_code, 403)

    def test_mcp_middleware_and_tool_user_reject_inactive_with_401(self):
        active_id = _mk_user("mcp_active", status="active")
        pending_id = _mk_user("mcp_pending", status="pending")
        disabled_id = _mk_user("mcp_disabled", status="disabled")
        _, active_tok = _mk_token(active_id)
        revoked_tid, revoked_tok = _mk_token(active_id)
        _, pending_tok = _mk_token(pending_id)
        _, disabled_tok = _mk_token(disabled_id)
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens WHERE id=?", (revoked_tid,))

        async def ok_app(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        mw = mcp_server.TokenMiddleware(ok_app)

        async def call_mw(auth_value: str | None) -> int:
            hdrs = [] if auth_value is None else [(b"authorization", auth_value.encode())]
            scope = {"type": "http", "headers": hdrs}
            status = 0

            async def send(msg):
                nonlocal status
                if msg["type"] == "http.response.start":
                    status = msg["status"]

            async def receive():
                return {"type": "http.request", "body": b""}

            await mw(scope, receive, send)
            return status

        self.assertEqual(asyncio.run(call_mw(f"Bearer {active_tok}")), 200)
        for bad in (None, "Bearer notbp", "Bearer bp_nope", f"Bearer {revoked_tok}",
                    f"Bearer {pending_tok}", f"Bearer {disabled_tok}"):
            with self.subTest(mw_auth=bad):
                self.assertEqual(asyncio.run(call_mw(bad)), 401)

        # _tool_user
        ctx_ok = SimpleNamespace(
            request_context=SimpleNamespace(request=_make_req([(b"authorization", f"Bearer {active_tok}".encode())]))
        )
        self.assertEqual(mcp_server._tool_user(ctx_ok)["id"], active_id)

        for bad in ("Bearer bp_nope", f"Bearer {revoked_tok}", f"Bearer {pending_tok}", f"Bearer {disabled_tok}"):
            ctx_bad = SimpleNamespace(
                request_context=SimpleNamespace(request=_make_req([(b"authorization", bad.encode())]))
            )
            with self.subTest(tool_auth=bad):
                with self.assertRaises(PermissionError):
                    mcp_server._tool_user(ctx_bad)

    def test_koreader_user_rejects_inactive_and_mismatch_with_401(self):
        active_id = _mk_user("ko_active", status="active")
        pending_id = _mk_user("ko_pending", status="pending")
        disabled_id = _mk_user("ko_disabled", status="disabled")
        _, active_tok = _mk_token(active_id)
        revoked_tid, revoked_tok = _mk_token(active_id)
        _, pending_tok = _mk_token(pending_id)
        _, disabled_tok = _mk_token(disabled_id)
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens WHERE id=?", (revoked_tid,))

        # Matching username (case-insensitive) and omitted username both pass
        u1 = koreader._koreader_user(_make_req([(b"x-auth-user", b"KO_ACTIVE"), (b"x-auth-key", active_tok.encode())]))
        self.assertEqual(u1["id"], active_id)
        u2 = koreader._koreader_user(_make_req([(b"x-auth-key", active_tok.encode())]))
        self.assertEqual(u2["id"], active_id)

        # Mismatched username / invalid / revoked / pending / disabled -> 401
        bad_cases = [
            [(b"x-auth-user", b"someone_else"), (b"x-auth-key", active_tok.encode())],
            [(b"x-auth-user", b"ko_active"), (b"x-auth-key", b"bp_nope")],
            [(b"x-auth-user", b"ko_active"), (b"x-auth-key", revoked_tok.encode())],
            [(b"x-auth-user", b"ko_pending"), (b"x-auth-key", pending_tok.encode())],
            [(b"x-auth-user", b"ko_disabled"), (b"x-auth-key", disabled_tok.encode())],
        ]
        for hdrs in bad_cases:
            auth.reset_rate_limits()
            with self.subTest(hdrs=hdrs):
                with self.assertRaises(HTTPException) as cm:
                    koreader._koreader_user(_make_req(hdrs))
                self.assertEqual(cm.exception.status_code, 401)

    def test_basic_auth_takes_precedence_over_session_cookie(self):
        auth.reset_rate_limits()
        alice_id = _mk_user("basic_alice", status="active")
        disabled_id = _mk_user("cookie_disabled", status="disabled")
        _, alice_tok = _mk_token(alice_id)
        disabled_jwt = auth.make_token(disabled_id, 1)
        alice_jwt = auth.make_token(alice_id, 1)

        def _req(headers, cookies=None):
            hdrs = list(headers)
            if cookies:
                cookie_val = "; ".join(f"{k}={v}" for k, v in cookies.items())
                hdrs.append((b"cookie", cookie_val.encode()))
            return _make_req(hdrs)

        # Valid Basic (password) beats a disabled user's session cookie
        u_pw = auth.current_user(
            _req([(b"authorization", _basic_header("basic_alice", "secret6"))], {"session": disabled_jwt})
        )
        self.assertEqual(u_pw["id"], alice_id)

        # Valid Basic (bp_ token) beats a disabled user's session cookie
        u_bp = auth.current_user(
            _req([(b"authorization", _basic_header("basic_alice", alice_tok))], {"session": disabled_jwt})
        )
        self.assertEqual(u_bp["id"], alice_id)

        # Invalid Basic raises 401 instead of silently falling back to an active cookie
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(
                _req([(b"authorization", _basic_header("basic_alice", "wrongpw"))], {"session": alice_jwt})
            )
        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(cm.exception.headers, {"WWW-Authenticate": "Basic"})

        # x-requested-with suppresses WWW-Authenticate on invalid Basic
        with self.assertRaises(HTTPException) as cm_xrw:
            auth.current_user(
                _req(
                    [(b"authorization", _basic_header("basic_alice", "wrongpw")), (b"x-requested-with", b"fetch")],
                    {"session": alice_jwt},
                )
            )
        self.assertEqual(cm_xrw.exception.status_code, 401)
        self.assertIsNone(cm_xrw.exception.headers)

        # Missing Authorization header still authenticates via valid session cookie
        u_cookie = auth.current_user(_req([], {"session": alice_jwt}))
        self.assertEqual(u_cookie["id"], alice_id)


if __name__ == "__main__":
    unittest.main()
