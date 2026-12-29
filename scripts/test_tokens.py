#!/usr/bin/env python3
"""Offline tests for per-user API tokens: CRUD, hash-only storage, and the
`bp_` bearer path through current_user (auth gating incl. pending users).

Run: .venv/bin/python scripts/test_tokens.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="bookplate-token-test-"))
import app.db as db  # noqa: E402

db.DATA_DIR = _TMP
db.DB_PATH = _TMP / "ebook.db"
os.environ["BOOKPLATE_ADMIN_USER"] = "rootadmin"
os.environ["BOOKPLATE_ADMIN_PASS"] = "bootpass1"

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import auth, db as _db, main, settings  # noqa: E402  (runs db.init)


def mk_user(username, status="active"):
    with db.conn() as con:
        cur = con.execute(
            "INSERT INTO users(username, password_hash, role, status) VALUES(?,?, 'user', ?)",
            (username, auth.hash_password("secret6"), status))
        return cur.lastrowid


def bearer_request(raw):
    return Request(scope={"type": "http", "headers": [
        (b"authorization", b"Bearer " + raw.encode())]})


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.uid = mk_user("eve")

    def tearDown(self):
        with db.conn() as con:
            con.execute("DELETE FROM api_tokens")
            con.execute("DELETE FROM users WHERE id>1")

    def test_create_list_delete(self):
        out = main.token_create(main.TokenReq(label=" Claude "), user={"id": self.uid})
        self.assertTrue(out["token"].startswith("bp_"))
        toks = main.token_list(user={"id": self.uid})
        self.assertEqual(len(toks), 1)
        self.assertEqual(toks[0]["label"], "Claude")
        self.assertNotIn("token", toks[0])  # never listed
        main.token_delete(toks[0]["id"], user={"id": self.uid})
        self.assertEqual(main.token_list(user={"id": self.uid}), [])

    def test_hash_only_at_rest(self):
        out = main.token_create(main.TokenReq(label="x"), user={"id": self.uid})
        with db.conn() as con:
            row = con.execute("SELECT token_hash FROM api_tokens").fetchone()
        self.assertNotIn(out["token"], row["token_hash"])
        self.assertNotEqual(out["token"], row["token_hash"])
        import hashlib
        self.assertEqual(row["token_hash"],
                         hashlib.sha256(out["token"].encode()).hexdigest())

    def test_bearer_token_authenticates_as_owner(self):
        out = main.token_create(main.TokenReq(label="agent"), user={"id": self.uid})
        req = bearer_request(out["token"])
        user = auth.current_user(req)
        self.assertEqual(user["id"], self.uid)

    def test_revoked_token_rejected(self):
        out = main.token_create(main.TokenReq(label="agent"), user={"id": self.uid})
        main.token_delete(out["id"], user={"id": self.uid})
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(bearer_request(out["token"]))
        self.assertEqual(cm.exception.status_code, 401)

    def test_garbage_token_rejected(self):
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(bearer_request("bp_totally-made-up"))
        self.assertEqual(cm.exception.status_code, 401)

    def test_pending_user_token_locked_out(self):
        pending = mk_user("pending1", status="pending")
        out = main.token_create(main.TokenReq(label="t"), user={"id": pending})
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(bearer_request(out["token"]))
        self.assertEqual(cm.exception.status_code, 403)

    def test_tokens_scoped_to_owner(self):
        other = mk_user("frank")
        out = main.token_create(main.TokenReq(label="mine"), user={"id": self.uid})
        with self.assertRaises(HTTPException) as cm:
            main.token_delete(out["id"], user={"id": other})
        self.assertEqual(cm.exception.status_code, 404)
        self.assertEqual(len(main.token_list(user={"id": other})), 0)

    def test_basic_auth_accepts_bp_token_for_password_users(self):
        import base64
        out = main.token_create(main.TokenReq(label="opds"), user={"id": self.uid})
        creds = base64.b64encode(f"eve:{out['token']}".encode()).decode()
        req = Request(scope={"type": "http", "headers": [
            (b"authorization", f"Basic {creds}".encode())]})
        user = auth.current_user(req)
        self.assertEqual(user["id"], self.uid)
        # Wrong user's token rejected
        other = mk_user("frank2")
        creds_bad = base64.b64encode(f"frank2:{out['token']}".encode()).decode()
        req_bad = Request(scope={"type": "http", "headers": [
            (b"authorization", f"Basic {creds_bad}".encode())]})
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(req_bad)
        self.assertEqual(cm.exception.status_code, 401)
        self.assertNotEqual(other, self.uid)

    def test_token_prefix_last_used_at_expiry_and_audit(self):
        from datetime import datetime, timedelta, timezone
        out = main.token_create(main.TokenReq(label="cli", expires_days=30), user={"id": self.uid, "username": "eve"})
        self.assertEqual(out["token_prefix"], out["token"][:10])
        self.assertIsNotNone(out["expires_at"])
        self.assertIsNone(out["last_used_at"])

        toks = main.token_list(user={"id": self.uid})
        self.assertEqual(toks[0]["token_prefix"], out["token"][:10])
        self.assertIsNone(toks[0]["last_used_at"])
        self.assertEqual(toks[0]["expires_at"], out["expires_at"])

        # Authenticating records last_used_at
        user = auth.current_user(bearer_request(out["token"]))
        self.assertEqual(user["id"], self.uid)
        toks_after = main.token_list(user={"id": self.uid})
        self.assertTrue(bool(toks_after[0]["last_used_at"]))

        # Expired token rejected
        past = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        with db.conn() as con:
            con.execute("UPDATE api_tokens SET expires_at=? WHERE id=?", (past, out["id"]))
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(bearer_request(out["token"]))
        self.assertEqual(cm.exception.status_code, 401)

        # Past expires_at on create rejected
        with self.assertRaises(HTTPException) as cm2:
            main.token_create(main.TokenReq(label="bad", expires_at=past), user={"id": self.uid, "username": "eve"})
        self.assertEqual(cm2.exception.status_code, 400)

        # Audit log records create and revoke
        main.token_delete(out["id"], user={"id": self.uid, "username": "eve"})
        with db.conn() as con:
            actions = [r["action"] for r in con.execute("SELECT action FROM audit_log ORDER BY id").fetchall()]
        self.assertIn("user.token.create", actions)
        self.assertIn("user.token.revoke", actions)

    def test_logout_all_optional_token_and_kobo_revocation(self):
        from starlette.responses import Response
        import hashlib
        tok1 = main.token_create(main.TokenReq(label="t1"), user={"id": self.uid, "username": "eve"})
        with db.conn() as con:
            con.execute(
                "INSERT INTO kobo_tokens(user_id, token_hash, token_prefix) VALUES(?,?,?)",
                (self.uid, hashlib.sha256(b"kobo1").hexdigest(), "kobo1"),
            )
            tv_before = con.execute("SELECT token_version FROM users WHERE id=?", (self.uid,)).fetchone()["token_version"]

        # Default logout-all keeps API and Kobo tokens
        res1 = main.auth_logout_all(Response(), user={"id": self.uid, "username": "eve"})
        self.assertTrue(res1["ok"])
        self.assertEqual(len(main.token_list(user={"id": self.uid})), 1)
        with db.conn() as con:
            tv_after = con.execute("SELECT token_version FROM users WHERE id=?", (self.uid,)).fetchone()["token_version"]
            kobo_cnt = con.execute("SELECT COUNT(*) c FROM kobo_tokens WHERE user_id=?", (self.uid,)).fetchone()["c"]
        self.assertEqual(tv_after, tv_before + 1)
        self.assertEqual(kobo_cnt, 1)

        # With revoke_tokens=True, both API tokens and Kobo sync token are revoked
        res2 = main.auth_logout_all(
            Response(),
            req=main.LogoutAllReq(revoke_tokens=True),
            user={"id": self.uid, "username": "eve"},
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["revoked_api_count"], 1)
        self.assertEqual(res2["revoked_kobo_count"], 1)
        self.assertEqual(main.token_list(user={"id": self.uid}), [])
        with self.assertRaises(HTTPException) as cm:
            auth.current_user(bearer_request(tok1["token"]))
        self.assertEqual(cm.exception.status_code, 401)
        with db.conn() as con:
            kobo_cnt2 = con.execute("SELECT COUNT(*) c FROM kobo_tokens WHERE user_id=?", (self.uid,)).fetchone()["c"]
        self.assertEqual(kobo_cnt2, 0)


if __name__ == "__main__":
    unittest.main()
