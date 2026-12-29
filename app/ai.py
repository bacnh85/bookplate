"""AI helpers via any OpenAI-compatible endpoint (default Z.AI GLM):
metadata fallback extraction + the assistant chat (tool loop + actions parser)."""
import inspect
import json
import math
import re
import time
from urllib.parse import urlparse

import httpx

from . import settings


_HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None


def set_http_transport(
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncBaseTransport | None:
    """Inject an httpx transport (e.g. MockTransport in tests); returns previous."""
    global _HTTP_TRANSPORT
    prev = _HTTP_TRANSPORT
    _HTTP_TRANSPORT = transport
    return prev


def _async_client(timeout: float) -> httpx.AsyncClient:
    if _HTTP_TRANSPORT is not None:
        return httpx.AsyncClient(timeout=timeout, transport=_HTTP_TRANSPORT)
    return httpx.AsyncClient(timeout=timeout)


class AIUnavailable(Exception):
    """Endpoint unreachable / rejected the request; maps to HTTP 503."""
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


def ai_enabled() -> bool:
    """Gate before ai_extract/ai_chat: explicit off switch wins, then key presence."""
    # whitespace-only key must count as unconfigured (matches _cfg's strip)
    return settings.get("ai.enabled", "") != "0" and bool(settings.get("ai.api_key").strip())


def _cfg() -> tuple[str, str, str]:
    key = settings.get("ai.api_key").strip()  # pasted keys can carry trailing ws
    # z.ai's OpenAI-compatible surface lives under /api/paas/v4 — /api/openai/v1
    # is a router 404 for every request (validated 2026-09-20 against a live key)
    base = settings.get("ai.base_url", "https://api.z.ai/api/paas/v4").rstrip("/")
    # glm-4.6 validated against a live z.ai key 2026-09-20; glm-5.3-flash is not
    # on this account — if a model 404s, set ai.model in Admin → Settings
    model = settings.get("ai.model", "glm-4.6")
    return key, base, model


async def test_connection(
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> dict:
    """Send a minimal probe to the OpenAI-compatible chat/completions endpoint.
    Allows testing overrides (e.g. unsaved Admin form inputs) and ignores ai.enabled."""
    saved_key, saved_base, saved_model = _cfg()
    key = (api_key or "").strip() or saved_key
    base = ((base_url or "").strip() or saved_base).rstrip("/")
    eff_model = (model or "").strip() or saved_model
    if not key:
        raise AIUnavailable("AI API key is not configured")
    if not base.startswith(("http://", "https://")):
        raise AIUnavailable("AI base URL must start with http:// or https://")
    t0 = time.monotonic()
    try:
        async with _async_client(15) as cx:
            r = await cx.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": eff_model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 4,
                    "temperature": 0,
                },
            )
            if r.status_code != 200:
                raise AIUnavailable(
                    f"AI endpoint HTTP {r.status_code}: {(r.text or '')[:300]}",
                    status=r.status_code,
                )
            try:
                _ = r.json()["choices"][0]["message"]
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise AIUnavailable(f"AI endpoint returned junk: {(r.text or '')[:200]}") from e
    except httpx.HTTPError as e:
        raise AIUnavailable(f"AI endpoint unreachable: {e}") from e
    elapsed_ms = int(round((time.monotonic() - t0) * 1000))
    return {"ok": True, "base_url": base, "model": eff_model, "latency_ms": elapsed_ms}


async def ai_extract(filename: str, sample_text: str) -> dict | None:
    """Returns {title, author, category} or None. Needs an API key (admin Settings
    or env); ai.enabled='0' is an explicit off switch."""
    if settings.get("ai.enabled", "") == "0":
        return None
    if not ai_enabled():
        return None
    key, base, model = _cfg()
    text = (sample_text or "")[:2500]
    try:
        async with _async_client(25) as cx:
            r = await cx.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content":
                            "Extract book metadata. Reply with ONLY a JSON object: "
                            '{"title": str, "author": str, "category": str}'},
                        {"role": "user", "content":
                            f"Filename: {filename}\n\nFirst pages:\n{text or '(no text)'}"},
                    ],
                    "temperature": 0.1,
                },
            )
            content = r.json()["choices"][0]["message"]["content"]
            m = re.search(r"\{.*\}", content, re.S)
            return json.loads(m.group(0)) if m else None
    except Exception:
        return None


# ---------- assistant chat ----------

# Read-only tools only: search stores or the user's personal Notebook.
# Mutations are NEVER tools — they come back as ```actions proposals the user confirms.
def _source_ids() -> list[str]:
    from .sources import registry
    return registry.ids()


def _tools_schema() -> list[dict]:
    from .sources import registry
    srcs = registry.enabled_ids()
    tools: list[dict] = []
    if srcs:
        src_labels = " / ".join(srcs)
        src_enum = ["all", *srcs]
        tools.append({
            "type": "function",
            "function": {
                "name": "search_store",
                "description": f"Search configured ebook stores ({src_labels}) or 'all' "
                               "for real downloadable books. Returns rows: id, source, name, "
                               "authors, year, extension, size, cover, language, rating, publisher, "
                               "isbn, in_library, book_id (and alternatives when searching 'all').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "title, author, or topic"},
                        "source": {"type": "string", "enum": src_enum,
                                   "description": "which store, or 'all' to search every enabled store; omit for default"},
                        "ext": {"type": "string",
                                "description": "optional file format filter (epub, pdf, mobi, azw3, fb2, cbz)"},
                        "lang": {"type": "string",
                                 "description": "optional language code or name (e.g. en, vi, fr, de, es, zh, ja, ko, ru, it, pt, nl, pl, ar)"},
                    },
                    "required": ["query"],
                },
            },
        })
    tools.append({
        "type": "function",
        "function": {
            "name": "search_library",
            "description": "Search the user's entire Shelf (including books beyond the 200-book "
                           "context summary) by title, author, series, category, personal tag, or "
                           "reading status. Always use this before claiming the user does or does "
                           "not own a book when the shelf summary is truncated.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "title, author, series, category, or personal tag"},
                    "status": {"type": "string", "enum": ["want", "reading", "read", "dnf"],
                               "description": "optional reading status filter"},
                    "limit": {"type": "integer", "description": "max results (1-25, default 10)"},
                },
                "required": ["query"],
            },
        },
    })
    tools.append({
        "type": "function",
        "function": {
            "name": "search_notebook",
            "description": "Search the user's personal Notebook (book highlights, notes, tags, "
                           "and saved vocabulary) to answer questions grounded in what they "
                           "have read and highlighted.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "keywords, phrase, tag, or book title"},
                    "kind": {"type": "string", "enum": ["all", "highlights", "vocab"],
                             "description": "scope of search; defaults to 'all'"},
                },
                "required": ["query"],
            },
        },
    })
    return tools


async def _complete(cx: httpx.AsyncClient, url: str, headers: dict, model: str,
                    msgs: list[dict], tools: bool) -> dict:
    """One chat/completions call → the assistant message dict."""
    body = {"model": model, "messages": msgs, "temperature": 0.4}
    if tools:
        body["tools"] = _tools_schema()
    r = await cx.post(url, headers=headers, json=body)
    if r.status_code != 200:
        raise AIUnavailable(f"AI endpoint HTTP {r.status_code}: {(r.text or '')[:300]}",
                            status=r.status_code)
    try:
        return r.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise AIUnavailable(f"AI endpoint returned junk: {(r.text or '')[:200]}") from e


async def _run_tool(search_store, args: dict, name: str = "search_store",
                    search_notebook=None, search_library=None) -> str:
    """Read-only tool execution; every failure becomes a relayable string."""
    try:
        if name == "search_library":
            if search_library is None:
                return json.dumps({"error": "library search unavailable"})
            status = args.get("status") if args.get("status") in ("want", "reading", "read", "dnf") else None
            try:
                limit = max(1, min(25, int(args.get("limit") or 10)))
            except (TypeError, ValueError):
                limit = 10
            res = search_library(str(args.get("query") or "")[:200], status=status, limit=limit)
            if hasattr(res, "__await__"):
                res = await res
            return json.dumps(res)
        if name == "search_notebook":
            if search_notebook is None:
                return json.dumps({"error": "notebook search unavailable"})
            kind = args.get("kind") if args.get("kind") in ("all", "highlights", "vocab") else "all"
            res = search_notebook(str(args.get("query") or "")[:200], kind)
            if hasattr(res, "__await__"):
                res = await res
            return json.dumps(res)
        if name != "search_store":
            return json.dumps({"error": f"unknown tool: {name}"})
        allowed = set(_source_ids()) | {"all"}
        raw_src = args.get("source")
        source = raw_src if raw_src in allowed else None
        ext = _str(args.get("ext")).lower()[:16]
        lang = _str(args.get("lang"))[:32]
        query = str(args.get("query") or "")[:200]
        try:
            sig = inspect.signature(search_store)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            extra_kw = {}
            if ext and (has_varkw or "ext" in params):
                extra_kw["ext"] = ext
            if lang and (has_varkw or "lang" in params):
                extra_kw["lang"] = lang
        except (TypeError, ValueError):
            extra_kw = {}
        rows = await search_store(query, source, **extra_kw)
        if isinstance(rows, dict):
            out = dict(rows)
            if isinstance(out.get("results"), list):
                out["results"] = out["results"][:8]
            return json.dumps(out)
        if not isinstance(rows, list):
            rows = [str(rows)[:500]]
        return json.dumps(rows[:8])
    except Exception as e:  # adapter errors (unconfigured, quota, mirror down)
        return json.dumps({"error": str(e)[:300]})


def _str(v) -> str:
    return str(v if v is not None else "").strip()


def _ids(v) -> list[int]:
    out = []
    for x in (v if isinstance(v, list) else [])[:50]:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            pass
    return out


def _valid_action(a) -> dict | None:
    """Whitelist + coerce one proposed action; anything odd is dropped."""
    if not isinstance(a, dict):
        return None
    t = a.get("type")
    if t == "queue":
        # source is required: defaulting an unknown id to a store would queue a
        # doomed job that burns a real download attempt
        if not _str(a.get("id")) or a.get("source") not in _source_ids():
            return None
        out = {"type": "queue",
               "source": a.get("source"),
               "id": _str(a.get("id")), "name": _str(a.get("name")),
               "authors": _str(a.get("authors")), "cover": _str(a.get("cover")),
               "extension": _str(a.get("extension")).lower(), "size": _str(a.get("size"))}
        for extra_k in ("isbn", "year", "language", "publisher", "description"):
            if _str(a.get(extra_k)):
                out[extra_k] = _str(a.get(extra_k))
        return out
    if t == "collection_create":
        if not _str(a.get("name")):
            return None
        return {"type": t, "name": _str(a.get("name")), "book_ids": _ids(a.get("book_ids"))}
    if t == "collection_add":
        try:
            cid = int(a.get("collection_id"))
        except (TypeError, ValueError):
            return None
        return {"type": t, "collection_id": cid, "book_ids": _ids(a.get("book_ids"))}
    if t == "collection_remove":
        try:
            cid = int(a.get("collection_id"))
        except (TypeError, ValueError):
            return None
        bids = _ids(a.get("book_ids"))
        if not bids:
            return None
        return {"type": t, "collection_id": cid, "book_ids": bids}
    if t == "wishlist_add":
        title = _str(a.get("title"))[:500]
        if not title:
            return None
        out: dict = {"type": t, "title": title}
        for k, lim in (("authors", 500), ("isbn", 64), ("series", 300), ("notes", 4000)):
            val = _str(a.get(k))[:lim]
            if val:
                out[k] = val
        if a.get("series_index") is not None and not isinstance(a.get("series_index"), bool):
            try:
                si = float(a.get("series_index"))
                if math.isfinite(si) and 0 <= si <= 10000:
                    out["series_index"] = int(si) if si.is_integer() else si
            except (TypeError, ValueError):
                pass
        cover = _str(a.get("cover_url"))[:2000]
        if cover:
            u = urlparse(cover)
            if u.scheme in ("http", "https") and u.netloc:
                out["cover_url"] = cover
        return out
    if t == "journal_update":
        try:
            bid = int(a.get("book_id"))
        except (TypeError, ValueError):
            return None
        out = {"type": t, "book_id": bid}
        status = _str(a.get("status")).lower()
        if status in ("want", "reading", "read", "dnf"):
            out["status"] = status
        raw_rating = a.get("rating")
        if raw_rating is not None and not isinstance(raw_rating, bool):
            try:
                rf = float(raw_rating)
                if math.isfinite(rf) and 0 <= rf <= 5 and abs(rf * 2 - round(rf * 2)) < 1e-9:
                    out["rating"] = int(rf) if rf == 0 else rf
            except (TypeError, ValueError):
                pass
        tags = _str(a.get("tags"))[:1000]
        if tags:
            out["tags"] = tags
        review = _str(a.get("review"))[:4000]
        if review:
            out["review"] = review
        if len(out) == 2:
            return None
        return out
    if t in ("remetadata", "refetch_cover"):
        try:
            bid = int(a.get("book_id"))
        except (TypeError, ValueError):
            return None
        out = {"type": t, "book_id": bid}
        if t == "remetadata":
            out["query"] = _str(a.get("query"))[:200]
        return out
    if t == "update_meta":
        try:
            bid = int(a.get("book_id"))
        except (TypeError, ValueError):
            return None
        fields = a.get("fields")
        clean: dict = {}
        for k, v in (fields.items() if isinstance(fields, dict) else []):
            if k not in ("title", "authors", "categories", "year", "description",
                         "language", "isbn", "series", "series_index"):
                continue  # whitelist — the model may not invent columns
            if k == "year":
                try:
                    clean[k] = int(v)
                except (TypeError, ValueError):
                    pass
            elif k == "series_index":
                if not isinstance(v, bool):
                    try:
                        si = float(v)
                        if math.isfinite(si) and 0 <= si <= 10000:
                            clean[k] = int(si) if si.is_integer() else si
                    except (TypeError, ValueError):
                        pass
            elif _str(v):
                clean[k] = _str(v)[:300]
        if not clean:
            return None
        return {"type": t, "book_id": bid, "fields": clean}
    return None


def split_actions(text: str) -> tuple[str, list[dict]]:
    """Extract the last ```actions fenced JSON from a reply; return (clean_text,
    validated_actions). Absent or malformed block ⇒ ([], text unchanged) — never
    an error: prose must survive a model that ignores the contract."""
    last = None
    for last in re.finditer(r"```actions\s*(.*?)\s*```", text, re.S):
        pass
    if last is None:
        return text.strip(), []
    clean = (text[:last.start()] + text[last.end():]).strip()
    try:
        data = json.loads(last.group(1))
    except ValueError:
        return clean, []
    items = data.get("actions") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return clean, []
    return clean, [a for a in (_valid_action(x) for x in items[:20]) if a]


async def ai_chat(system: str, messages: list[dict], search_store,
                  search_notebook=None, search_library=None) -> dict:
    """One assistant turn: completion loop with read-only tools (max 3
    rounds), then split trailing ```actions out of the reply. `search_store`
    (injected by main.py) is async (query, source|None) -> list[dict]."""
    if not ai_enabled():
        raise AIUnavailable("AI assist is not configured (Admin → Settings)")
    key, base, model = _cfg()
    headers = {"Authorization": f"Bearer {key}"}
    url = f"{base}/chat/completions"
    msgs = [{"role": "system", "content": system}, *messages]
    try:
        async with _async_client(90) as cx:
            use_tools = True
            try:
                msg = await _complete(cx, url, headers, model, msgs, True)
            except AIUnavailable as e:
                # endpoints without tool support reject the schema with 400/422
                # (some 404/501); anything else (401/429/5xx) is a real failure —
                # structured status check, not error-text substring matching
                if e.status not in (400, 404, 422, 501):
                    raise
                use_tools = False  # endpoint has no tool-calling — plain chat
                msg = await _complete(cx, url, headers, model, msgs, False)
            rounds = 0
            while use_tools and msg.get("tool_calls") and rounds < 3:
                rounds += 1
                msgs.append({"role": "assistant", "content": msg.get("content"),
                             "tool_calls": msg["tool_calls"]})
                for tc in msg["tool_calls"]:
                    fn = tc.get("function") or {}
                    tc_name = fn.get("name") or "search_store"
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    safe_args = args if isinstance(args, dict) else {}
                    out = await _run_tool(
                        search_store,
                        safe_args,
                        name=tc_name,
                        search_notebook=search_notebook,
                        search_library=search_library,
                    )
                    msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                                 "content": out})
                msg = await _complete(cx, url, headers, model, msgs, True)
            if use_tools and msg.get("tool_calls"):
                # round budget exhausted mid-tool-chain: force a prose answer
                # (no tools in the schema; a stubborn model may still stall — ceiling)
                msg = await _complete(cx, url, headers, model, msgs, False)
    except httpx.HTTPError as e:
        raise AIUnavailable(f"AI endpoint unreachable: {e}") from e
    reply, actions = split_actions(str(msg.get("content") or ""))
    return {"reply": reply or "(empty reply)", "actions": actions}


_ACTIONS_TAG = "```actions"


def _holdback_len(s: str) -> int:
    """Return length of trailing partial prefix of _ACTIONS_TAG so tokens like '```'
    followed by 'actions' do not flicker in the UI before the block is detected."""
    max_k = min(len(s), len(_ACTIONS_TAG) - 1)
    for k in range(max_k, 0, -1):
        if s.endswith(_ACTIONS_TAG[:k]):
            return k
    return 0


def _tool_status_label(name: str, args: dict) -> str:
    if name == "search_library":
        return "Searching your Shelf…"
    if name == "search_notebook":
        return "Searching Notebook…"
    if name == "search_store":
        raw_src = _str(args.get("source")).lower()
        if raw_src == "all":
            return "Searching all Book Stores…"
        if raw_src:
            from .sources import registry
            adapter = registry.get(raw_src)
            if adapter is not None:
                return f"Searching {adapter.label}…"
        return "Searching Book Store…"
    return "Running tool…"


async def ai_chat_stream(system: str, messages: list[dict], search_store,
                         search_notebook=None, search_library=None):
    """Streaming variant of ai_chat(): yields event dicts:
      - {"tool": str, "status": str, "query": str} before each read-only tool call
      - {"delta": str} for incremental prose tokens (suppressing trailing ```actions JSON)
      - {"done": True, "reply": str, "actions": list[dict]} on completion
      - {"error": str} on upstream failure
    Supports OpenAI-compatible SSE streams and non-streaming JSON fallbacks."""
    if not ai_enabled():
        yield {"error": "AI assist is not configured (Admin → Settings)"}
        return
    key, base, model = _cfg()
    headers = {"Authorization": f"Bearer {key}"}
    url = f"{base}/chat/completions"
    msgs = [{"role": "system", "content": system}, *messages]

    async def stream_once(cx: httpx.AsyncClient, use_tools: bool):
        body = {"model": model, "messages": msgs, "temperature": 0.4, "stream": True}
        if use_tools:
            body["tools"] = _tools_schema()
        acc = ""
        sent = 0
        tool_calls: dict[int, dict] = {}
        async with cx.stream("POST", url, headers=headers, json=body) as r:
            if r.status_code != 200:
                raw_err = (await r.aread()).decode(errors="replace")[:300]
                raise AIUnavailable(f"AI endpoint HTTP {r.status_code}: {raw_err}",
                                    status=r.status_code)
            ctype = (r.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                raw = await r.aread()
                try:
                    data = json.loads(raw)
                    m = data["choices"][0]["message"]
                except (ValueError, KeyError, IndexError, TypeError) as e:
                    raise AIUnavailable(f"AI endpoint returned junk: {raw[:200]!r}") from e
                tcs = m.get("tool_calls") or []
                text = str(m.get("content") or "")
                yield ("_result", text, sent, tcs)
                return
            async for line in r.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                choice = ((chunk.get("choices") or [{}])[0] or {})
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    piece = str(delta["content"])
                    acc += piece
                    # Hold back text once ```actions (or any prefix of it) starts
                    cut = acc.find(_ACTIONS_TAG)
                    safe_end = cut if cut != -1 else len(acc) - _holdback_len(acc)
                    if safe_end > sent:
                        chunk_out = acc[sent:safe_end]
                        sent = safe_end
                        yield ("delta", chunk_out)
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index") or 0)
                    slot = tool_calls.setdefault(idx, {"id": "", "type": "function",
                                                      "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
        tcs_list = [tool_calls[i] for i in sorted(tool_calls)] if tool_calls else []
        yield ("_result", acc, sent, tcs_list)

    try:
        async with _async_client(90) as cx:
            use_tools = True
            streamed_prefix = ""
            for round_idx in range(4):
                allow_tools = use_tools and round_idx < 3
                final_text = ""
                sent_len = 0
                final_tcs: list[dict] = []
                try:
                    async for ev in stream_once(cx, allow_tools):
                        if ev[0] == "delta":
                            yield {"delta": ev[1]}
                        elif ev[0] == "_result":
                            _, final_text, sent_len, final_tcs = ev
                except AIUnavailable as e:
                    if round_idx == 0 and allow_tools and e.status in (400, 404, 422, 501):
                        use_tools = False
                        async for ev in stream_once(cx, False):
                            if ev[0] == "delta":
                                yield {"delta": ev[1]}
                            elif ev[0] == "_result":
                                _, final_text, sent_len, final_tcs = ev
                    else:
                        raise
                if not final_tcs or round_idx >= 3:
                    combined = streamed_prefix + final_text
                    reply, actions = split_actions(combined)
                    yield {"done": True, "reply": reply or "(empty reply)", "actions": actions}
                    return
                if sent_len:
                    streamed_prefix += final_text[:sent_len] + "\n\n"
                    yield {"delta": "\n\n"}
                msgs.append({"role": "assistant", "content": final_text or None, "tool_calls": final_tcs})
                for tc in final_tcs:
                    fn = tc.get("function") or {}
                    tc_name = fn.get("name") or "search_store"
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        args = {}
                    safe_args = args if isinstance(args, dict) else {}
                    yield {
                        "tool": tc_name,
                        "status": _tool_status_label(tc_name, safe_args),
                        "query": _str(safe_args.get("query"))[:120],
                    }
                    out = await _run_tool(
                        search_store,
                        safe_args,
                        name=tc_name,
                        search_notebook=search_notebook,
                        search_library=search_library,
                    )
                    msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": out})
    except (AIUnavailable, httpx.HTTPError) as e:
        yield {"error": str(e)}
