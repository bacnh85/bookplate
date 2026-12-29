"""Pure domain module for Hardcover GraphQL scrobbling and connection testing.

Zero FastAPI/Starlette/router/auth imports; raises app.errors.* exceptions on
explicit user-initiated operations while keeping scrobbling best-effort (never
raises; persists last_error/last_error_at in user_integrations).
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import re
import sqlite3
import time
from typing import Any

import httpx

from . import db, errors, settings, shelf_matcher

HARDCOVER_GRAPHQL_URL = "https://api.hardcover.app/v1/graphql"

HARDCOVER_STATUS_IDS = {
    "want": 1,
    "reading": 2,
    "read": 3,
    "dnf": 5,
}

# Keep strong references to fire-and-forget scrobble tasks spawned from MCP.
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()
_SCROBBLE_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}
_SCROBBLE_LOCK_REFS: dict[tuple[int, str], int] = {}


@asynccontextmanager
async def _scrobble_lock(key: tuple[int, str]):
    lock = _SCROBBLE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SCROBBLE_LOCKS[key] = lock
    _SCROBBLE_LOCK_REFS[key] = _SCROBBLE_LOCK_REFS.get(key, 0) + 1
    try:
        async with lock:
            yield
    finally:
        rem = _SCROBBLE_LOCK_REFS.get(key, 1) - 1
        if rem <= 0:
            _SCROBBLE_LOCK_REFS.pop(key, None)
            _SCROBBLE_LOCKS.pop(key, None)
        else:
            _SCROBBLE_LOCK_REFS[key] = rem


def clean_token(raw: str | None) -> str:
    """Strip whitespace and optional leading 'Bearer ' prefix."""
    return re.sub(r"^Bearer\s+", "", (raw or "").strip(), flags=re.I).strip()


def _sanitize_error(msg: str, token: str = "") -> str:
    out = (msg or "").strip()
    if token:
        out = out.replace(token, "[redacted]")
    return out[:300]


def format_integration_row(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any]:
    tok = (row["token"] or "") if row else ""
    hint = ("••••" if len(tok) <= 4 else ("…" + tok[-4:])) if tok else ""
    if not row:
        return {
            "configured": False,
            "enabled": False,
            "token_hint": "",
            "last_sync_at": None,
            "last_error": "",
            "last_error_at": None,
        }
    keys = row.keys() if hasattr(row, "keys") else ()
    return {
        "configured": bool(tok),
        "enabled": bool(row["enabled"]),
        "token_hint": hint,
        "last_sync_at": row["last_sync_at"] if "last_sync_at" in keys else None,
        "last_error": (row["last_error"] or "") if "last_error" in keys else "",
        "last_error_at": row["last_error_at"] if "last_error_at" in keys else None,
    }


def get_integration(user_id: int) -> dict[str, Any]:
    with db.conn() as con:
        row = con.execute(
            "SELECT token, enabled, last_sync_at, last_error, last_error_at "
            "FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user_id,),
        ).fetchone()
    return format_integration_row(row)


def put_integration(
    user_id: int,
    *,
    token: str = "",
    enabled: bool = True,
    clear: bool = False,
) -> dict[str, Any]:
    if len(token) > 2000:
        raise errors.ValidationError("token exceeds 2000 characters")
    with db.conn() as con:
        if clear:
            con.execute(
                "DELETE FROM user_integrations WHERE user_id=? AND provider='hardcover'",
                (user_id,),
            )
            return format_integration_row(None)
        existing = con.execute(
            "SELECT token, enabled, last_sync_at, last_error, last_error_at "
            "FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user_id,),
        ).fetchone()
        clean_tok = clean_token(token)
        final_tok = clean_tok if clean_tok else ((existing["token"] or "") if existing else "")
        con.execute(
            """INSERT INTO user_integrations(user_id, provider, token, enabled, last_error, last_error_at)
               VALUES(?,?,?,?,'',NULL)
               ON CONFLICT(user_id, provider) DO UPDATE SET
                 token=excluded.token,
                 enabled=excluded.enabled,
                 last_error=CASE WHEN excluded.token != user_integrations.token THEN '' ELSE user_integrations.last_error END,
                 last_error_at=CASE WHEN excluded.token != user_integrations.token THEN NULL ELSE user_integrations.last_error_at END""",
            (user_id, "hardcover", final_tok, 1 if enabled else 0),
        )
        row = con.execute(
            "SELECT token, enabled, last_sync_at, last_error, last_error_at "
            "FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user_id,),
        ).fetchone()
    return format_integration_row(row)


def delete_integration(user_id: int) -> dict[str, bool]:
    with db.conn() as con:
        con.execute(
            "DELETE FROM user_integrations WHERE user_id=? AND provider='hardcover'",
            (user_id,),
        )
    return {"ok": True}


def record_sync_success(user_id: int) -> None:
    with db.conn() as con:
        con.execute(
            "UPDATE user_integrations "
            "SET last_sync_at=datetime('now'), last_error='', last_error_at=NULL "
            "WHERE user_id=? AND provider='hardcover'",
            (user_id,),
        )


def record_sync_error(user_id: int, message: str, *, token: str = "") -> None:
    clean_msg = _sanitize_error(message, token=token)
    with db.conn() as con:
        con.execute(
            "UPDATE user_integrations "
            "SET last_error=?, last_error_at=datetime('now') "
            "WHERE user_id=? AND provider='hardcover'",
            (clean_msg, user_id),
        )


def _doc_isbns(doc: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    raw_list: list[Any] = []
    for field in ("isbns", "isbn_10", "isbn_13"):
        val = doc.get(field)
        if isinstance(val, str):
            raw_list.append(val)
        elif isinstance(val, list):
            raw_list.extend(val)
    default_ed = doc.get("default_edition")
    if isinstance(default_ed, dict):
        for field in ("isbn_10", "isbn_13"):
            if default_ed.get(field):
                raw_list.append(default_ed[field])
    for item in raw_list:
        for k in shelf_matcher.isbn_keys(str(item)):
            keys.add(k)
    return keys


def _doc_authors_str(doc: dict[str, Any]) -> str:
    raw_authors = doc.get("author_names")
    if isinstance(raw_authors, list):
        return ", ".join(str(a).strip() for a in raw_authors if str(a).strip())
    if isinstance(raw_authors, str) and raw_authors.strip():
        return raw_authors.strip()
    contribs = doc.get("contributions")
    if isinstance(contribs, list):
        names = [
            str((c.get("author") or {}).get("name") or "").strip()
            for c in contribs
            if isinstance(c, dict)
        ]
        return ", ".join(n for n in names if n)
    return ""


def match_book_doc(docs: list[Any], book: dict[str, Any]) -> int | None:
    """Return a verified Hardcover book_id matching ISBN or title+author, else None."""
    target_isbns = set(shelf_matcher.isbn_keys(book.get("isbn")))
    target_title = shelf_matcher.norm_title(book.get("title") or "")
    target_author_vars = set(shelf_matcher.norm_author_variants(book.get("authors") or ""))
    target_author_toks = shelf_matcher.author_tokens(book.get("authors") or "")

    valid_docs = [d for d in docs if isinstance(d, dict) and d.get("id")]
    if not valid_docs:
        return None

    # 1. Exact ISBN match takes priority
    if target_isbns:
        for doc in valid_docs:
            if _doc_isbns(doc) & target_isbns:
                try:
                    return int(doc["id"])
                except (TypeError, ValueError):
                    continue

    # 2. Verified title + author match
    if target_title and (target_author_vars or target_author_toks):
        for doc in valid_docs:
            doc_title = shelf_matcher.norm_title(doc.get("title") or "")
            if not doc_title or doc_title != target_title:
                continue
            doc_authors = _doc_authors_str(doc)
            if not doc_authors:
                continue
            doc_vars = set(shelf_matcher.norm_author_variants(doc_authors))
            if target_author_vars & doc_vars:
                try:
                    return int(doc["id"])
                except (TypeError, ValueError):
                    continue
            doc_toks = shelf_matcher.author_tokens(doc_authors)
            if target_author_toks and doc_toks and (target_author_toks & doc_toks):
                # Require strong overlap when falling back to token intersection
                min_len = min(len(target_author_toks), len(doc_toks))
                if len(target_author_toks & doc_toks) >= min(2, min_len):
                    try:
                        return int(doc["id"])
                    except (TypeError, ValueError):
                        continue

    return None


def _parse_search_docs(spayload: dict[str, Any]) -> list[Any]:
    raw_res = (((spayload.get("data") or {}).get("search") or {}).get("results"))
    if isinstance(raw_res, str):
        raw_res = json.loads(raw_res)
    if isinstance(raw_res, dict):
        hits = raw_res.get("hits") or []
        return [h.get("document") if isinstance(h, dict) and "document" in h else h for h in hits]
    if isinstance(raw_res, list):
        return raw_res
    return []


def _extract_user_book_id(mpayload: dict[str, Any]) -> int | None:
    ins = ((mpayload.get("data") or {}).get("insert_user_book"))
    if isinstance(ins, dict):
        if ins.get("id"):
            try:
                return int(ins["id"])
            except (TypeError, ValueError):
                pass
        ub = ins.get("user_book")
        if isinstance(ub, dict) and ub.get("id"):
            try:
                return int(ub["id"])
            except (TypeError, ValueError):
                pass
    return None


async def test_connection(
    token: str,
    *,
    client_factory=None,
) -> dict[str, Any]:
    """Verify a Hardcover Bearer token against `{ me { id username } }`."""
    clean_tok = clean_token(token)
    if not clean_tok:
        raise errors.ValidationError("Hardcover token is not configured")
    factory = client_factory or httpx.AsyncClient
    headers = {"Authorization": f"Bearer {clean_tok}", "Content-Type": "application/json"}
    query = "query TestHardcoverMe { me { id username } }"
    t0 = time.monotonic()
    try:
        async with factory(timeout=8.0) as cx:
            r = await cx.post(
                HARDCOVER_GRAPHQL_URL,
                headers=headers,
                json={"query": query},
            )
    except Exception as exc:  # noqa: BLE001
        raise errors.UnavailableError(
            f"Hardcover unreachable: {_sanitize_error(str(exc), token=clean_tok)}"
        ) from exc
    latency_ms = int((time.monotonic() - t0) * 1000)
    if r.status_code != 200:
        raise errors.UnavailableError(f"Hardcover returned HTTP {r.status_code}")
    try:
        payload = r.json() or {}
    except Exception as exc:  # noqa: BLE001
        raise errors.UnavailableError("Hardcover returned invalid JSON") from exc
    if payload.get("errors"):
        msg = "; ".join(str(e.get("message") or e) for e in payload["errors"] if isinstance(e, dict))
        raise errors.UnavailableError(
            f"Hardcover error: {_sanitize_error(msg or 'unauthorized', token=clean_tok)}"
        )
    me_raw = (payload.get("data") or {}).get("me")
    me_obj = me_raw[0] if isinstance(me_raw, list) and me_raw else (me_raw if isinstance(me_raw, dict) else None)
    if not me_obj or not me_obj.get("id"):
        raise errors.UnavailableError("Hardcover token rejected (empty account response)")
    return {
        "ok": True,
        "user_id": me_obj.get("id"),
        "username": str(me_obj.get("username") or ""),
        "latency_ms": latency_ms,
    }


async def test_user_connection(user_id: int, *, token_override: str = "", client_factory=None) -> dict[str, Any]:
    tok = clean_token(token_override)
    if not tok:
        with db.conn() as con:
            row = con.execute(
                "SELECT token FROM user_integrations WHERE user_id=? AND provider='hardcover'",
                (user_id,),
            ).fetchone()
        tok = clean_token(row["token"] if row else "")
    return await test_connection(tok, client_factory=client_factory)


async def test_admin_connection(*, api_key_override: str = "", client_factory=None) -> dict[str, Any]:
    key = clean_token(api_key_override) or clean_token(settings.get("hardcover.api_key"))
    return await test_connection(key, client_factory=client_factory)


async def scrobble_to_hardcover(
    user_id: int,
    book: dict[str, Any],
    meta: dict[str, Any],
    *,
    client_factory=None,
) -> bool:
    """Best-effort scrobble of status/rating/dates/review/read logs to Hardcover. Never raises."""
    token = ""
    try:
        wg = ""
        bid = book.get("id")
        if bid:
            with db.conn() as con:
                brow = con.execute("SELECT work_group_id FROM books WHERE id=?", (bid,)).fetchone()
                wg = (brow["work_group_id"] or "").strip() if brow else ""
            lock_key = (user_id, f"wg:{wg}" if wg else f"book:{bid}")
        else:
            lock_key = (user_id, "nobook")

        async with _scrobble_lock(lock_key):
            with db.conn() as con:
                integ = con.execute(
                    "SELECT token, enabled FROM user_integrations WHERE user_id=? AND provider='hardcover'",
                    (user_id,),
                ).fetchone()
                read_rows = []
                if bid:
                    read_rows = [
                        dict(r)
                        for r in con.execute(
                            "SELECT id, started_at, finished_at, notes FROM reading_log "
                            "WHERE user_id=? AND book_id=? AND hardcover_synced_at IS NULL "
                            "ORDER BY COALESCE(finished_at, started_at, '') ASC, id ASC",
                            (user_id, bid),
                        ).fetchall()
                    ]
            if not integ or not integ["enabled"] or not (integ["token"] or "").strip():
                return False
            token = integ["token"].strip()
            status_id = HARDCOVER_STATUS_IDS.get(meta.get("status") or "")
            rating = meta.get("rating")
            review = (meta.get("review") or "").strip()
            if status_id is None and rating is None and not review and not read_rows:
                return False

            isbn = shelf_matcher.clean_isbn(book.get("isbn"))
            query_str = isbn or f"{book.get('title') or ''} {book.get('authors') or ''}".strip()
            if not query_str:
                record_sync_error(user_id, "missing ISBN, title, and author for Hardcover lookup", token=token)
                return False

            factory = client_factory or httpx.AsyncClient
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            search_gql = (
                "query SearchBooks($q: String!) { "
                'search(query: $q, query_type: "Book", per_page: 5) { results } }'
            )
            async with factory(timeout=6.0) as cx:
                sr = await cx.post(
                    HARDCOVER_GRAPHQL_URL,
                    headers=headers,
                    json={"query": search_gql, "variables": {"q": query_str}},
                )
                if sr.status_code != 200:
                    record_sync_error(user_id, f"Hardcover search returned HTTP {sr.status_code}", token=token)
                    return False
                spayload = sr.json() or {}
                if spayload.get("errors"):
                    err_msg = "; ".join(
                        str(e.get("message") or e) for e in spayload["errors"] if isinstance(e, dict)
                    )
                    record_sync_error(user_id, f"Hardcover search error: {err_msg}", token=token)
                    return False
                docs = _parse_search_docs(spayload)
                hc_book_id = match_book_doc(docs, book)
                if hc_book_id is None:
                    record_sync_error(
                        user_id,
                        f"no verified ISBN or title+author match on Hardcover for '{book.get('title') or query_str}'",
                        token=token,
                    )
                    return False

                obj: dict[str, Any] = {"book_id": hc_book_id}
                if status_id is not None:
                    obj["status_id"] = status_id
                if rating is not None:
                    obj["rating"] = float(rating)
                if meta.get("started_at"):
                    obj["date_started"] = meta["started_at"]
                if meta.get("finished_at"):
                    obj["date_finished"] = meta["finished_at"]
                if review:
                    obj["review_raw"] = review

                mut_gql = (
                    "mutation UpsertUserBook($object: UserBookCreateInput!) { "
                    "insert_user_book(object: $object) { id } }"
                )
                mr = await cx.post(
                    HARDCOVER_GRAPHQL_URL,
                    headers=headers,
                    json={"query": mut_gql, "variables": {"object": obj}},
                )
                if mr.status_code != 200:
                    record_sync_error(user_id, f"Hardcover update returned HTTP {mr.status_code}", token=token)
                    return False
                mpayload = mr.json() or {}
                if mpayload.get("errors"):
                    err_msg = "; ".join(
                        str(e.get("message") or e) for e in mpayload["errors"] if isinstance(e, dict)
                    )
                    record_sync_error(user_id, f"Hardcover update error: {err_msg}", token=token)
                    return False

                user_book_id = _extract_user_book_id(mpayload)
                if user_book_id and read_rows:
                    read_mut_gql = (
                        "mutation InsertUserBookRead($user_book_id: Int!, $user_book_read: DatesReadInput!) { "
                        "insert_user_book_read(user_book_id: $user_book_id, user_book_read: $user_book_read) { id } }"
                    )
                    for entry in read_rows:
                        read_obj: dict[str, Any] = {}
                        if entry.get("started_at"):
                            read_obj["started_at"] = entry["started_at"]
                        if entry.get("finished_at"):
                            read_obj["finished_at"] = entry["finished_at"]
                        if not read_obj:
                            continue
                        rr = await cx.post(
                            HARDCOVER_GRAPHQL_URL,
                            headers=headers,
                            json={
                                "query": read_mut_gql,
                                "variables": {
                                    "user_book_id": user_book_id,
                                    "user_book_read": read_obj,
                                },
                            },
                        )
                        if rr.status_code != 200:
                            record_sync_error(
                                user_id,
                                f"Hardcover read-log sync returned HTTP {rr.status_code}",
                                token=token,
                            )
                            return False
                        rpayload = rr.json() or {}
                        if rpayload.get("errors"):
                            err_msg = "; ".join(
                                str(e.get("message") or e) for e in rpayload["errors"] if isinstance(e, dict)
                            )
                            record_sync_error(user_id, f"Hardcover read-log error: {err_msg}", token=token)
                            return False
                        if entry.get("id") is not None:
                            with db.conn() as con:
                                if wg:
                                    con.execute(
                                        """UPDATE reading_log
                                           SET hardcover_synced_at=datetime('now')
                                           WHERE id=?
                                              OR (user_id=?
                                                  AND hardcover_synced_at IS NULL
                                                  AND COALESCE(started_at, '')=?
                                                  AND COALESCE(finished_at, '')=?
                                                  AND COALESCE(notes, '')=?
                                                  AND book_id IN (SELECT id FROM books WHERE work_group_id=?))""",
                                        (
                                            entry["id"],
                                            user_id,
                                            entry.get("started_at") or "",
                                            entry.get("finished_at") or "",
                                            entry.get("notes") or "",
                                            wg,
                                        ),
                                    )
                                else:
                                    con.execute(
                                        "UPDATE reading_log SET hardcover_synced_at=datetime('now') WHERE id=?",
                                        (entry["id"],),
                                    )

        record_sync_success(user_id)
        return True
    except Exception as exc:  # noqa: BLE001
        record_sync_error(user_id, str(exc) or type(exc).__name__, token=token)
        return False


def schedule_scrobble_async(scrobble) -> asyncio.Task[bool] | None:
    """Best-effort fire-and-forget scrobble task for async callers without BackgroundTasks (e.g. MCP)."""
    if scrobble is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(
        scrobble_to_hardcover(scrobble.user_id, scrobble.book, scrobble.meta)
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task
