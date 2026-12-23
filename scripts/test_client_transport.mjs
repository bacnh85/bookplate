import assert from "node:assert/strict";
import { createClientTransport } from "../web/js/client_transport.js";

function makeJsonResponse(body, { status = 200, statusText = "OK", headers = {} } = {}) {
  return new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status,
    statusText,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

// 1. JSON request: CSRF header, same-origin credentials, header merging, non-mutation
{
  const calls = [];
  const transport = createClientTransport({
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return makeJsonResponse({ ok: true, id: 42 });
    },
  });

  const opts = {
    method: "POST",
    headers: { "X-Custom": "abc" },
    json: { title: "Dune" },
  };
  const out = await transport.request("/api/books", opts);
  assert.deepEqual(out, { ok: true, id: 42 });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/books");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers["X-Requested-With"], "fetch");
  assert.equal(calls[0].init.headers["X-Custom"], "abc");
  assert.equal(calls[0].init.headers["Content-Type"], "application/json");
  assert.equal(calls[0].init.body, JSON.stringify({ title: "Dune" }));
  assert.equal("json" in calls[0].init, false, "json helper option should not leak into fetch init");
  assert.equal("body" in opts, false, "caller opts object must not be mutated");
}

// 2. Empty / non-JSON success body falls back to {}
{
  const transport = createClientTransport({
    fetchImpl: async () => new Response(null, { status: 204, statusText: "No Content" }),
  });
  const out = await transport.request("/api/items/1", { method: "DELETE" });
  assert.deepEqual(out, {});
}

// 3. Structured error propagation (status + detail, with statusText fallback)
{
  const transport = createClientTransport({
    fetchImpl: async (url) => {
      if (url === "/api/conflict") {
        return makeJsonResponse({ detail: "Collection already exists" }, { status: 409, statusText: "Conflict" });
      }
      return new Response("not json", { status: 502, statusText: "Bad Gateway" });
    },
  });

  await assert.rejects(
    () => transport.request("/api/conflict"),
    (err) => {
      assert.equal(err.status, 409);
      assert.equal(err.detail, "Collection already exists");
      assert.equal(err.message, "Collection already exists");
      return true;
    },
  );

  await assert.rejects(
    () => transport.request("/api/down"),
    (err) => {
      assert.equal(err.status, 502);
      assert.equal(err.detail, "Bad Gateway");
      assert.equal(err.message, "Bad Gateway");
      return true;
    },
  );
}

// 4. Unauthorized callback for JSON requests + /api/auth and noLogout exemptions
{
  let unauthCount = 0;
  const transport = createClientTransport({
    onUnauthorized: () => { unauthCount += 1; },
    fetchImpl: async () => makeJsonResponse({ detail: "Session expired" }, { status: 401, statusText: "Unauthorized" }),
  });

  await assert.rejects(
    () => transport.request("/api/books"),
    (err) => {
      assert.equal(err.status, 401);
      assert.equal(err.message, "signed out");
      return true;
    },
  );
  assert.equal(unauthCount, 1);

  await assert.rejects(
    () => transport.request("/api/auth/login", { method: "POST", json: { user: "a" } }),
    (err) => {
      assert.equal(err.status, 401);
      assert.equal(err.detail, "Session expired");
      assert.equal(err.message, "Session expired");
      return true;
    },
  );
  assert.equal(unauthCount, 1, "/api/auth routes must not trigger onUnauthorized");

  await assert.rejects(
    () => transport.request("/api/me", { noLogout: true }),
    (err) => {
      assert.equal(err.status, 401);
      assert.equal(err.detail, "Session expired");
      return true;
    },
  );
  assert.equal(unauthCount, 1, "noLogout requests must not trigger onUnauthorized");
}

function makeSseResponse(chunks, { status = 200, statusText = "OK", contentType = "text/event-stream; charset=utf-8" } = {}) {
  const enc = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(typeof chunk === "string" ? enc.encode(chunk) : chunk);
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status,
    statusText,
    headers: { "Content-Type": contentType },
  });
}

// 5. Chunked SSE stream parsing: split lines, split UTF-8, CRLF, comments, malformed JSON, trailing EOF line
{
  const enc = new TextEncoder();
  const emojiBytes = enc.encode('data: {"delta":"📚"}\r\n');
  const firstHalf = emojiBytes.slice(0, 18);
  const secondHalf = emojiBytes.slice(18);
  const calls = [];
  const transport = createClientTransport({
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return makeSseResponse([
        ": keepalive\r\n\r\n",
        "data: {\"del",
        "ta\":\"Hello \"}\n",
        firstHalf,
        secondHalf,
        "data: {malformed json}\n",
        "data:   \n",
        "data: {\"delta\":\"world\"}\r\n",
        "data: {\"error\":\"rate limited\"}\n",
        "data: {\"done\":true,\"reply\":\"Hello 📚world\",\"actions\":[{\"type\":\"queue\",\"id\":\"1\"}]}",
      ]);
    },
  });

  const events = [];
  for await (const ev of transport.streamSSE("/api/ai/chat/stream", {
    method: "POST",
    json: { messages: [{ role: "user", content: "hi" }] },
  })) {
    events.push(ev);
  }

  assert.equal(calls.length, 1);
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.headers["X-Requested-With"], "fetch");
  assert.equal(calls[0].init.headers["Content-Type"], "application/json");
  assert.deepEqual(events, [
    { type: "delta", delta: "Hello " },
    { type: "delta", delta: "📚" },
    { type: "delta", delta: "world" },
    { type: "error", error: "rate limited" },
    {
      type: "done",
      reply: "Hello 📚world",
      actions: [{ type: "queue", id: "1" }],
      data: { done: true, reply: "Hello 📚world", actions: [{ type: "queue", id: "1" }] },
    },
  ]);
}

// 6. Non-SSE JSON fallback on streamSSE yields a single done event
{
  const transport = createClientTransport({
    fetchImpl: async () => makeJsonResponse({ reply: "fallback reply", actions: [{ type: "refetch_cover", book_id: 7 }] }),
  });

  const events = [];
  for await (const ev of transport.streamSSE("/api/ai/chat/stream", { method: "POST", json: { messages: [] } })) {
    events.push(ev);
  }
  assert.deepEqual(events, [
    {
      type: "done",
      reply: "fallback reply",
      actions: [{ type: "refetch_cover", book_id: 7 }],
      data: { reply: "fallback reply", actions: [{ type: "refetch_cover", book_id: 7 }] },
    },
  ]);

  // Abort while reading non-SSE JSON fallback body throws AbortError and yields nothing
  const fallbackCtrl = new AbortController();
  const transportAbortFallback = createClientTransport({
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      statusText: "OK",
      headers: new Headers({ "Content-Type": "application/json" }),
      body: null,
      async json() {
        fallbackCtrl.abort();
        return { reply: "should not yield", actions: [] };
      },
    }),
  });
  await assert.rejects(
    async () => {
      for await (const _ev of transportAbortFallback.streamSSE("/api/ai/chat/stream", { signal: fallbackCtrl.signal })) {
        assert.fail("should not yield when aborted while reading non-SSE fallback JSON");
      }
    },
    (err) => err.name === "AbortError",
  );
}

// 7. AbortSignal cancellation on streamSSE (pre-aborted and mid-stream)
{
  let fetchCalled = false;
  const preAborted = new AbortController();
  preAborted.abort();
  const transport1 = createClientTransport({
    fetchImpl: async () => { fetchCalled = true; return makeSseResponse([]); },
  });
  await assert.rejects(
    async () => {
      for await (const _ev of transport1.streamSSE("/api/ai/chat/stream", { signal: preAborted.signal })) {
        assert.fail("should not yield on pre-aborted signal");
      }
    },
    (err) => err.name === "AbortError",
  );
  assert.equal(fetchCalled, false, "pre-aborted stream must not call fetch");

  const midCtrl = new AbortController();
  let receivedSignal = null;
  let canceled = false;
  const transport2 = createClientTransport({
    fetchImpl: async (_url, init) => {
      receivedSignal = init.signal;
      const enc = new TextEncoder();
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(enc.encode('data: {"delta":"part1"}\n'));
          controller.enqueue(enc.encode('data: {"delta":"part2"}\n'));
        },
        cancel() {
          canceled = true;
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      });
    },
  });

  const got = [];
  await assert.rejects(
    async () => {
      for await (const ev of transport2.streamSSE("/api/ai/chat/stream", { signal: midCtrl.signal })) {
        got.push(ev);
        midCtrl.abort();
      }
    },
    (err) => err.name === "AbortError",
  );
  assert.equal(receivedSignal, midCtrl.signal, "signal must be forwarded to fetch");
  assert.deepEqual(got, [{ type: "delta", delta: "part1" }]);
  assert.equal(canceled, true, "underlying reader must be canceled on abort");
}

// 8. Unauthorized callback and structured HTTP error on streamSSE
{
  let unauthCount = 0;
  const transport = createClientTransport({
    onUnauthorized: () => { unauthCount += 1; },
    fetchImpl: async (url) => {
      if (url === "/api/err") {
        return makeJsonResponse({ detail: "AI disabled" }, { status: 403, statusText: "Forbidden" });
      }
      return makeJsonResponse({ detail: "No session" }, { status: 401, statusText: "Unauthorized" });
    },
  });

  await assert.rejects(
    async () => {
      for await (const _ev of transport.streamSSE("/api/ai/chat/stream")) {
        assert.fail("should not yield on 401");
      }
    },
    (err) => err.status === 401 && err.message === "signed out",
  );
  assert.equal(unauthCount, 1);

  await assert.rejects(
    async () => {
      for await (const _ev of transport.streamSSE("/api/auth/stream")) {
        assert.fail("should not yield on 401");
      }
    },
    (err) => err.status === 401 && err.detail === "No session",
  );
  assert.equal(unauthCount, 1, "/api/auth SSE route must be exempt from onUnauthorized");

  await assert.rejects(
    async () => {
      for await (const _ev of transport.streamSSE("/api/ai/chat/stream", { noLogout: true })) {
        assert.fail("should not yield on 401");
      }
    },
    (err) => err.status === 401 && err.detail === "No session",
  );
  assert.equal(unauthCount, 1, "noLogout SSE request must be exempt from onUnauthorized");

  await assert.rejects(
    async () => {
      for await (const _ev of transport.streamSSE("/api/err")) {
        assert.fail("should not yield on 403");
      }
    },
    (err) => err.status === 403 && err.detail === "AI disabled" && err.message === "AI disabled",
  );
}

// 9. fetchRaw returns raw Response with CSRF header, same-origin credentials, merged headers, and 401 handling
{
  const calls = [];
  const rawBytes = new Uint8Array([1, 2, 3, 4]);
  const transport = createClientTransport({
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return new Response(rawBytes, {
        status: 206,
        statusText: "Partial Content",
        headers: { "Content-Range": "bytes 0-3/100", "Content-Type": "application/pdf" },
      });
    },
  });

  const opts = { headers: { Range: "bytes=0-3" }, method: "GET" };
  const res = await transport.fetchRaw("/api/books/1/file?reader=1", opts);
  assert.equal(res.status, 206);
  assert.equal(res.headers.get("content-range"), "bytes 0-3/100");
  assert.deepEqual(new Uint8Array(await res.arrayBuffer()), rawBytes);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/books/1/file?reader=1");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.headers["X-Requested-With"], "fetch");
  assert.equal(calls[0].init.headers.Range, "bytes=0-3");
  assert.equal("Range" in opts.headers, true);
  assert.equal("X-Requested-With" in opts.headers, false, "caller opts must not be mutated");

  // Non-401 error response is returned raw (caller decides how to inspect status/body)
  const errTransport = createClientTransport({
    fetchImpl: async () => makeJsonResponse({ detail: "TTS busy" }, { status: 503, statusText: "Service Unavailable" }),
  });
  const errRes = await errTransport.fetchRaw("/api/tts", { method: "POST", json: { text: "hi" } });
  assert.equal(errRes.ok, false);
  assert.equal(errRes.status, 503);
  assert.deepEqual(await errRes.json(), { detail: "TTS busy" });

  // 401 triggers onUnauthorized unless exempt via /api/auth or noLogout
  let unauthCount = 0;
  const unauthTransport = createClientTransport({
    onUnauthorized: () => { unauthCount += 1; },
    fetchImpl: async () => new Response(null, { status: 401, statusText: "Unauthorized" }),
  });
  await assert.rejects(
    () => unauthTransport.fetchRaw("/api/tts", { method: "POST", json: { text: "hi" } }),
    (err) => err.status === 401 && err.message === "signed out",
  );
  assert.equal(unauthCount, 1);

  const authExemptRes = await unauthTransport.fetchRaw("/api/auth/check");
  assert.equal(authExemptRes.status, 401);
  assert.equal(unauthCount, 1, "/api/auth must be exempt from onUnauthorized");

  const noLogoutRes = await unauthTransport.fetchRaw("/api/books/1/file", { noLogout: true });
  assert.equal(noLogoutRes.status, 401);
  assert.equal(unauthCount, 1, "noLogout must be exempt from onUnauthorized");
}

console.log("test_client_transport OK");
