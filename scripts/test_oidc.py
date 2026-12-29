#!/usr/bin/env python3
"""Offline tests for Pocket ID / OIDC SSO: discovery/JWKS caching, PKCE S256,
ID token verification (RS256, ES256, key rotation, rejection cases),
provisioning & auto-linking, group access/admin sync, lockout guard,
OPDS token Basic auth for SSO-only users, and session/logout lifecycle.

Run:
  PYTHONPATH=.venv/lib/python3.14/site-packages \
    /Users/bacnh/.local/share/uv/python/cpython-3.14-macos-aarch64-none/bin/python3.14 \
    scripts/test_oidc.py
"""
import base64
import hashlib
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

from cryptography.hazmat.primitives.asymmetric import ec, rsa
import jwt
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-oidc-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi import HTTPException, Response  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import auth, main, oidc, settings  # noqa: E402

ISSUER = "https://id.example.test"
CLIENT_ID = "bookplate-client"


def _gen_rsa(kid="rsa-1"):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return priv, jwk


def _gen_ec(kid="ec-1"):
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(priv.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "ES256"})
    return priv, jwk


RSA_PRIV, RSA_JWK = _gen_rsa("rsa-1")
RSA2_PRIV, RSA2_JWK = _gen_rsa("rsa-2")
EC_PRIV, EC_JWK = _gen_ec("ec-1")

DISCOVERY_DOC = {
    "issuer": ISSUER,
    "authorization_endpoint": f"{ISSUER}/authorize",
    "token_endpoint": f"{ISSUER}/api/oidc/token",
    "userinfo_endpoint": f"{ISSUER}/api/oidc/userinfo",
    "jwks_uri": f"{ISSUER}/.well-known/jwks.json",
    "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
    "id_token_signing_alg_values_supported": ["RS256", "ES256"],
}


def _make_request(
    url="http://localhost:8480/",
    headers=None,
    cookies=None,
):
    hdrs = [(b"host", b"localhost:8480")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode(), v.encode()))
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        hdrs.append((b"cookie", cookie_str.encode()))
    parsed = urlparse(url)
    return Request(scope={
        "type": "http",
        "scheme": parsed.scheme or "http",
        "server": (parsed.hostname or "localhost", parsed.port or 8480),
        "client": ("127.0.0.1", 12345),
        "path": parsed.path or "/",
        "query_string": (parsed.query or "").encode(),
        "headers": hdrs,
    })


def _fake_resp(status_code=200, data=None):
    r = mock.Mock()
    r.status_code = status_code
    r.json.return_value = data if data is not None else {}
    return r


def _fake_async_client(handler):
    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return handler("GET", url, kw)

        async def post(self, url, **kw):
            return handler("POST", url, kw)

    return _FakeClient


def _sign_id_token(claims, priv=RSA_PRIV, alg="RS256", kid="rsa-1"):
    base = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "exp": int(time.time()) + 300,
        "iat": int(time.time()),
        "sub": "sub-123",
    }
    base.update(claims)
    headers = {"kid": kid} if kid else {}
    return jwt.encode(base, priv, algorithm=alg, headers=headers)


def _reset_db():
    oidc.clear_cache()
    oidc._states.clear()
    with db.conn() as con:
        con.execute("DELETE FROM oidc_identities")
        con.execute("DELETE FROM api_tokens")
        con.execute("DELETE FROM users")
        con.execute("DELETE FROM settings")


def _enable_oidc(**extra):
    settings.set("oidc.enabled", "1")
    settings.set("oidc.issuer", ISSUER)
    settings.set("oidc.client_id", CLIENT_ID)
    for k, v in extra.items():
        settings.set(k, v)


def _mk_user(username, password="secret6", role="user", status="active"):
    pw_hash = auth.NO_PASSWORD_HASH if password is None else auth.hash_password(password)
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?,?,?)",
            (username, pw_hash, role, status),
        )
        return cur.lastrowid


class RedirectUriTests(unittest.TestCase):
    def setUp(self):
        _reset_db()

    def test_public_url_overrides_request(self):
        settings.set("oidc.public_url", "https://books.example.com/")
        req = _make_request("http://127.0.0.1:8480/")
        self.assertEqual(oidc.build_redirect_uri(req), "https://books.example.com/api/auth/oidc/callback")

    def test_forwarded_headers_used(self):
        req = _make_request(
            "http://127.0.0.1:8480/",
            headers={"X-Forwarded-Proto": "https, http", "X-Forwarded-Host": "shelf.lan, proxy"},
        )
        self.assertEqual(oidc.build_redirect_uri(req), "https://shelf.lan/api/auth/oidc/callback")
        self.assertTrue(oidc.is_https(req))

    def test_base_url_fallback(self):
        req = _make_request("http://localhost:8480/")
        self.assertEqual(oidc.build_redirect_uri(req), "http://localhost:8480/api/auth/oidc/callback")
        self.assertFalse(oidc.is_https(req))


class DiscoveryAndTokenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _reset_db()
        _enable_oidc(
            **{"oidc.client_secret": "top-secret"}
        )

    async def test_discovery_cache_and_invalidation(self):
        calls = []

        def handler(method, url, kw):
            calls.append(url)
            if url.endswith("/.well-known/openid-configuration"):
                return _fake_resp(200, DISCOVERY_DOC)
            if url.endswith("/.well-known/jwks.json"):
                return _fake_resp(200, {"keys": [RSA_JWK]})
            raise AssertionError(f"unexpected {url}")

        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(handler)):
            d1 = await oidc.fetch_discovery(ISSUER)
            d2 = await oidc.fetch_discovery(ISSUER)
            self.assertEqual(d1["issuer"], ISSUER)
            self.assertEqual(len(calls), 1)
            res = await oidc.test_connection()
            self.assertTrue(res["ok"])
            self.assertEqual(res["jwks_keys"], 1)

        admin_uid = _mk_user("admin", role="admin")
        with db.conn() as con:
            admin = con.execute("SELECT * FROM users WHERE id=?", (admin_uid,)).fetchone()
        main.admin_put_settings(
            main.SettingsReq(values={"oidc.display_name": "My Pocket ID"}),
            admin=admin,
        )
        self.assertEqual(oidc._discovery_cache, {})

    async def test_pkce_state_and_callback_rs256_and_userinfo(self):
        captured_token_post = {}

        def handler(method, url, kw):
            if url.endswith("/.well-known/openid-configuration"):
                return _fake_resp(200, DISCOVERY_DOC)
            if url.endswith("/.well-known/jwks.json"):
                return _fake_resp(200, {"keys": [RSA_JWK]})
            if url.endswith("/api/oidc/token"):
                captured_token_post.update(kw)
                st_entry = next(iter(oidc._states.values())) if oidc._states else None
                raise AssertionError("state should already be popped before exchange_code")
            raise AssertionError(f"unexpected {url}")

        req = _make_request("https://books.example.com/")
        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(handler)):
            auth_url, cookie_tok = await oidc.begin_auth(req)

        parsed = urlparse(auth_url)
        q = parse_qs(parsed.query)
        state = q["state"][0]
        nonce = q["nonce"][0]
        challenge = q["code_challenge"][0]
        self.assertEqual(q["code_challenge_method"][0], "S256")
        verifier = oidc._states[state]["code_verifier"]
        expected_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        self.assertEqual(challenge, expected_challenge)

        id_tok = _sign_id_token({"nonce": nonce, "preferred_username": "Alice"})

        def cb_handler(method, url, kw):
            if url.endswith("/.well-known/openid-configuration"):
                return _fake_resp(200, DISCOVERY_DOC)
            if url.endswith("/.well-known/jwks.json"):
                return _fake_resp(200, {"keys": [RSA_JWK]})
            if url.endswith("/api/oidc/token"):
                captured_token_post.update(kw)
                return _fake_resp(200, {"id_token": id_tok, "access_token": "at-1"})
            if url.endswith("/api/oidc/userinfo"):
                return _fake_resp(200, {"sub": "sub-123", "email": "alice@example.com", "email_verified": True, "groups": ["readers"]})
            raise AssertionError(f"unexpected {url}")

        cb_req = _make_request(
            "https://books.example.com/api/auth/oidc/callback",
            cookies={"oidc_state": cookie_tok},
        )
        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(cb_handler)):
            resp = await main.oidc_callback(cb_req, code="code-1", state=state)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"], "/?sso=1")
        self.assertEqual(captured_token_post["auth"], (CLIENT_ID, "top-secret"))
        self.assertEqual(captured_token_post["data"]["code_verifier"], verifier)
        # replay must fail
        with self.assertRaises(oidc.OidcError):
            oidc.consume_state(state, cookie_tok)

    async def test_self_service_oidc_link_callback_writes_audit(self):
        uid = _mk_user("linker", password="password1")
        link_req = _make_request("https://books.example.com/api/auth/oidc/link")
        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(
            lambda m, u, kw: _fake_resp(200, DISCOVERY_DOC) if u.endswith("openid-configuration") else _fake_resp(200, {"keys": [RSA_JWK]})
        )):
            auth_url, cookie_tok = await oidc.begin_auth(link_req, mode="link", link_user_id=uid)
        qs = parse_qs(urlparse(auth_url).query)
        state, nonce = qs["state"][0], qs["nonce"][0]
        id_tok = _sign_id_token({"sub": "sub-link-1", "nonce": nonce, "preferred_username": "linker"})

        def cb_handler(method, url, kw):
            if url.endswith("/.well-known/openid-configuration"):
                return _fake_resp(200, DISCOVERY_DOC)
            if url.endswith("/.well-known/jwks.json"):
                return _fake_resp(200, {"keys": [RSA_JWK]})
            if url.endswith("/api/oidc/token"):
                return _fake_resp(200, {"id_token": id_tok})
            raise AssertionError(f"unexpected {url}")

        cb_req = _make_request(
            "https://books.example.com/api/auth/oidc/callback",
            cookies={"oidc_state": cookie_tok},
        )
        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(cb_handler)):
            resp = await main.oidc_callback(cb_req, code="code-link", state=state)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"], "/?sso=linked")
        with db.conn() as con:
            actions = [r["action"] for r in con.execute("SELECT action FROM audit_log ORDER BY id").fetchall()]
        self.assertIn("user.oidc.link", actions)

    async def test_es256_and_kid_rotation_refresh(self):
        jwks_calls = 0

        def handler(method, url, kw):
            nonlocal jwks_calls
            if url.endswith("/.well-known/jwks.json"):
                jwks_calls += 1
                # first call only returns old key; second (forced refresh) includes new keys
                keys = [RSA_JWK] if jwks_calls == 1 else [RSA_JWK, EC_JWK, RSA2_JWK]
                return _fake_resp(200, {"keys": keys})
            raise AssertionError(f"unexpected {url}")

        tok = _sign_id_token({"nonce": "n1"}, priv=EC_PRIV, alg="ES256", kid="ec-1")
        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(handler)):
            claims = await oidc.verify_id_token(tok, DISCOVERY_DOC, CLIENT_ID, "n1")
        self.assertEqual(claims["sub"], "sub-123")
        self.assertEqual(jwks_calls, 2)

    async def test_id_token_rejection_cases(self):
        def handler(method, url, kw):
            if url.endswith("/.well-known/jwks.json"):
                return _fake_resp(200, {"keys": [RSA_JWK]})
            raise AssertionError(f"unexpected {url}")

        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(handler)):
            # alg=none rejected
            none_tok = jwt.encode({"sub": "s", "iss": ISSUER, "aud": CLIENT_ID, "exp": int(time.time()) + 60, "nonce": "n"}, None, algorithm="none")
            with self.assertRaises(oidc.OidcError):
                await oidc.verify_id_token(none_tok, DISCOVERY_DOC, CLIENT_ID, "n")

            # wrong nonce
            bad_nonce = _sign_id_token({"nonce": "other"})
            with self.assertRaises(oidc.OidcError):
                await oidc.verify_id_token(bad_nonce, DISCOVERY_DOC, CLIENT_ID, "expected")

            # wrong aud
            bad_aud = _sign_id_token({"nonce": "n", "aud": "someone-else"})
            with self.assertRaises(oidc.OidcError):
                await oidc.verify_id_token(bad_aud, DISCOVERY_DOC, CLIENT_ID, "n")

            # wrong iss
            bad_iss = _sign_id_token({"nonce": "n", "iss": "https://evil.test"})
            with self.assertRaises(oidc.OidcError):
                await oidc.verify_id_token(bad_iss, DISCOVERY_DOC, CLIENT_ID, "n")

            # expired beyond leeway
            expired = _sign_id_token({"nonce": "n", "exp": int(time.time()) - 300})
            with self.assertRaises(oidc.OidcError):
                await oidc.verify_id_token(expired, DISCOVERY_DOC, CLIENT_ID, "n")

    async def test_userinfo_sub_mismatch_rejected(self):
        def handler(method, url, kw):
            return _fake_resp(200, {"sub": "different-sub"})

        with mock.patch.object(oidc.httpx, "AsyncClient", _fake_async_client(handler)):
            with self.assertRaises(oidc.OidcError):
                await oidc.fetch_userinfo(DISCOVERY_DOC, "at", "sub-123")

    def test_state_cookie_mismatch_rejected(self):
        oidc._states["st1"] = {
            "exp": time.monotonic() + 60,
            "nonce": "n",
            "code_verifier": "v",
            "redirect_uri": "http://x/cb",
            "mode": "login",
            "link_user_id": None,
            "cookie_token": "expected-hash",
        }
        with self.assertRaises(oidc.OidcError):
            oidc.consume_state("st1", "wrong-hash")


class ProvisioningAndAccessTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        _enable_oidc()

    def test_auto_provision_and_returning_user(self):
        with db.conn() as con:
            u1 = oidc.resolve_user(con, ISSUER, {"sub": "s1", "preferred_username": "Bob", "email": "bob@x.io"})
            self.assertEqual(u1["username"], "bob")
            self.assertEqual(u1["status"], "active")
            self.assertEqual(u1["password_hash"], auth.NO_PASSWORD_HASH)
            u2 = oidc.resolve_user(con, ISSUER, {"sub": "s1", "preferred_username": "Bob", "email": "bob2@x.io"})
            self.assertEqual(u2["id"], u1["id"])

    def test_approval_provision_mode_raises_pending(self):
        settings.set("oidc.provision_mode", "approval")
        with db.conn() as con:
            with self.assertRaises(oidc.OidcPendingError):
                oidc.resolve_user(con, ISSUER, {"sub": "s2", "preferred_username": "carol"})
            row = con.execute("SELECT * FROM users WHERE username='carol'").fetchone()
            self.assertEqual(row["status"], "pending")
        with db.conn() as con:
            with self.assertRaises(oidc.OidcPendingError):
                oidc.resolve_user(con, ISSUER, {"sub": "s2"})

    def test_existing_only_rejects_unknown_user(self):
        settings.set("oidc.provision_mode", "existing_only")
        with db.conn() as con:
            with self.assertRaises(oidc.OidcError):
                oidc.resolve_user(con, ISSUER, {"sub": "s3", "preferred_username": "stranger"})

    def test_auto_link_modes(self):
        uid = _mk_user("dan@x.io", password="password1")
        # default off -> username collision error
        with db.conn() as con:
            with self.assertRaises(oidc.OidcError):
                oidc.resolve_user(con, ISSUER, {"sub": "s4", "email": "dan@x.io", "email_verified": True})

        # email auto-link requires email_verified=True
        settings.set("oidc.auto_link", "email")
        with db.conn() as con:
            with self.assertRaises(oidc.OidcError):
                oidc.resolve_user(con, ISSUER, {"sub": "s4", "email": "dan@x.io", "email_verified": False})
            linked = oidc.resolve_user(con, ISSUER, {"sub": "s4", "email": "dan@x.io", "email_verified": True})
            self.assertEqual(linked["id"], uid)

        # email auto-link matches users.email (case-insensitive) even when username differs
        uid_em = _mk_user("nonemail_user", password="password1")
        with db.conn() as con:
            con.execute("UPDATE users SET email=? WHERE id=?", ("Reader@Example.IO", uid_em))
            linked_em = oidc.resolve_user(
                con, ISSUER, {"sub": "s4b", "email": "reader@example.io", "email_verified": True}
            )
            self.assertEqual(linked_em["id"], uid_em)

        # ambiguous duplicate emails refuse auto-link
        uid_dup1 = _mk_user("dup1", password="password1")
        uid_dup2 = _mk_user("dup2", password="password1")
        with db.conn() as con:
            con.execute("UPDATE users SET email=? WHERE id IN (?, ?)", ("shared@example.io", uid_dup1, uid_dup2))
            with self.assertRaises(oidc.OidcError):
                oidc.resolve_user(
                    con, ISSUER, {"sub": "s4c", "email": "shared@example.io", "email_verified": True}
                )

        # username auto-link
        uid2 = _mk_user("erin", password="password1")
        settings.set("oidc.auto_link", "username")
        with db.conn() as con:
            linked2 = oidc.resolve_user(con, ISSUER, {"sub": "s5", "preferred_username": "Erin"})
            self.assertEqual(linked2["id"], uid2)

    def test_explicit_link_and_unlink_guards(self):
        uid = _mk_user("frank", password="password1")
        other = _mk_user("grace", password="password1")
        with db.conn() as con:
            oidc.resolve_user(con, ISSUER, {"sub": "s6", "email": "f@x"}, mode="link", link_user_id=uid)
            # linking same sub to another user fails without leaking the existing owner's username
            with self.assertRaises(oidc.OidcError) as cm_dup:
                oidc.resolve_user(con, ISSUER, {"sub": "s6"}, mode="link", link_user_id=other)
            self.assertNotIn("frank", str(cm_dup.exception))
            self.assertIn("already linked", str(cm_dup.exception))
            row = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        self.assertEqual(main.oidc_unlink_self(user=row), {"ok": True})
        with db.conn() as con:
            actions = [r["action"] for r in con.execute("SELECT action FROM audit_log ORDER BY id").fetchall()]
        self.assertIn("user.oidc.unlink", actions)

        # passwordless user cannot self-unlink
        sso_uid = _mk_user("ssoonly", password=None)
        with db.conn() as con:
            oidc.resolve_user(con, ISSUER, {"sub": "s7"}, mode="link", link_user_id=sso_uid)
            sso_row = con.execute("SELECT * FROM users WHERE id=?", (sso_uid,)).fetchone()
        with self.assertRaises(HTTPException) as cm:
            main.oidc_unlink_self(user=sso_row)
        self.assertEqual(cm.exception.status_code, 409)

        # admin can unlink a passwordless non-admin user and reassign the SSO identity
        admin_uid = _mk_user("admin", password="password1", role="admin")
        with db.conn() as con:
            admin_row = con.execute("SELECT * FROM users WHERE id=?", (admin_uid,)).fetchone()
        self.assertEqual(main.admin_unlink_oidc(sso_uid, admin=admin_row), {"ok": True})
        with db.conn() as con:
            reassigned = oidc.resolve_user(con, ISSUER, {"sub": "s7"}, mode="link", link_user_id=admin_uid)
            self.assertEqual(reassigned["id"], admin_uid)

    def test_admin_unlink_refuses_last_passwordless_admin(self):
        sole_admin_uid = _mk_user("soleadmin", password=None, role="admin")
        with db.conn() as con:
            oidc.resolve_user(con, ISSUER, {"sub": "s-admin"}, mode="link", link_user_id=sole_admin_uid)
            sole_admin = con.execute("SELECT * FROM users WHERE id=?", (sole_admin_uid,)).fetchone()
        with self.assertRaises(HTTPException) as cm:
            main.admin_unlink_oidc(sole_admin_uid, admin=sole_admin)
        self.assertEqual(cm.exception.status_code, 409)

    def test_allowed_group_and_admin_group_sync(self):
        _mk_user("fallback_admin", role="admin")
        settings.set("oidc.allowed_group", "library, admins")
        settings.set("oidc.admin_group", "admins")
        with db.conn() as con:
            with self.assertRaises(oidc.OidcError):
                oidc.resolve_user(con, ISSUER, {"sub": "s8", "preferred_username": "u8", "groups": ["guests"]})
            u = oidc.resolve_user(con, ISSUER, {"sub": "s8", "preferred_username": "u8", "groups": ["admins"]})
            self.assertEqual(u["role"], "admin")
            # removed from admin group -> demoted because fallback_admin exists
            u = oidc.resolve_user(con, ISSUER, {"sub": "s8", "groups": ["library"]})
            self.assertEqual(u["role"], "user")

    def test_last_admin_not_demoted_by_group_sync(self):
        settings.set("oidc.admin_group", "admins")
        with db.conn() as con:
            u = oidc.resolve_user(con, ISSUER, {"sub": "s9", "preferred_username": "sole", "groups": ["admins"]})
            self.assertEqual(u["role"], "admin")
            u2 = oidc.resolve_user(con, ISSUER, {"sub": "s9", "groups": []})
            self.assertEqual(u2["role"], "admin")


class LockoutAndSessionTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        _enable_oidc()

    def test_disable_local_login_lockout_guard_and_escape_hatch(self):
        admin_uid = _mk_user("boss", password="password1", role="admin")
        with db.conn() as con:
            admin = con.execute("SELECT * FROM users WHERE id=?", (admin_uid,)).fetchone()

        # cannot disable local login until an active admin is SSO-linked
        with self.assertRaises(HTTPException) as cm:
            main.admin_put_settings(
                main.SettingsReq(values={"oidc.disable_local_login": "1"}),
                admin=admin,
            )
        self.assertEqual(cm.exception.status_code, 409)

        with db.conn() as con:
            oidc.resolve_user(con, ISSUER, {"sub": "admin-sub"}, mode="link", link_user_id=admin_uid)

        main.admin_put_settings(
            main.SettingsReq(values={"oidc.disable_local_login": "1"}),
            admin=admin,
        )
        with self.assertRaises(HTTPException) as cm2:
            main.login(main.Credentials(username="boss", password="password1"), Response())
        self.assertEqual(cm2.exception.status_code, 403)

        with mock.patch.dict(os.environ, {"BOOKPLATE_ALLOW_LOCAL_LOGIN": "1"}):
            out = main.login(main.Credentials(username="boss", password="password1"), Response())
            self.assertIn("token", out)

    def test_opds_basic_auth_with_api_token_for_sso_and_password_users(self):
        sso_uid = _mk_user("sso_reader", password=None)
        pw_uid = _mk_user("pw_reader", password="password1")

        tok_sso = main.token_create(main.TokenReq(label="opds"), user={"id": sso_uid})["token"]
        tok_pw = main.token_create(main.TokenReq(label="opds"), user={"id": pw_uid})["token"]

        def basic_req(user, pw):
            cred = base64.b64encode(f"{user}:{pw}".encode()).decode()
            return _make_request(headers={"Authorization": f"Basic {cred}"})

        # SSO-only user works with their own bp_ token (case-insensitive username)
        row = auth._user_from_basic(basic_req("SSO_Reader", tok_sso))
        self.assertEqual(row["id"], sso_uid)
        # rejected with normal password or other user's token
        self.assertIsNone(auth._user_from_basic(basic_req("sso_reader", "anypass")))
        self.assertIsNone(auth._user_from_basic(basic_req("sso_reader", tok_pw)))
        # local-password user ALSO accepts their own bp_ token via Basic auth (OPDS clients)
        pw_row = auth._user_from_basic(basic_req("pw_reader", tok_pw))
        self.assertEqual(pw_row["id"], pw_uid)
        # password user still rejects another user's bp_ token
        self.assertIsNone(auth._user_from_basic(basic_req("pw_reader", tok_sso)))
        # revoked token fails
        tok_id = main.token_list(user={"id": sso_uid})[0]["id"]
        main.token_delete(tok_id, user={"id": sso_uid})
        self.assertIsNone(auth._user_from_basic(basic_req("sso_reader", tok_sso)))

    def test_session_exchange_and_logout_cookie(self):
        uid = _mk_user("cookie_user", password="password1")
        tok = auth.make_token(uid)
        req = _make_request(cookies={"session": tok})
        self.assertEqual(main.auth_session(req), {"authenticated": True})
        self.assertEqual(main.auth_session(_make_request()), {"authenticated": False})

        resp = Response()
        self.assertEqual(main.auth_logout(resp), {"ok": True})
        self.assertIn("session=", resp.headers.get("set-cookie", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
