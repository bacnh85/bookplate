# 05: Extract Download Queue & Kindle domain operations and shift MCP tool tests in-process

**What to build:** Transport-agnostic **Download Queue** management (enqueue, list, retry, remove, format checks) and Kindle device/send domain operations wired into HTTP and MCP, plus migrating MCP tool behavioral tests in-process while retaining a thin HTTP/ASGI authentication smoke test.

**Blocked by:** 01: Introduce domain error hierarchy, unified API token resolver, and FastAPI error mapping, 02: Extract Library domain module and rewire HTTP routes and MCP tools, 03: Extract Collections & Smart Shelves domain module and eliminate sideways router imports, 04: Unify Sharing domain module (Book Shares, Collection Shares, Public Links) for HTTP and MCP

**Status:** resolved

- [x] Transport-agnostic **Download Queue** and Kindle operations own enqueue/list/retry/remove and device CRUD/delivery (with injectable SMTP sender for tests), wired into both HTTP routes and MCP tools
- [x] All lazy dynamic lookups and HTTP model cross-imports in the MCP server for Library, Collections, Smart Shelves, Sharing, Queue, and Kindle are removed
- [x] MCP tool behavior tests run directly in-process against SQLite with an injected SMTP stub rather than booting a live TCP server per test, while a concise ASGI/HTTP smoke test verifies bearer auth and MCP protocol transport
- [x] All backend, MCP, frontend, and lint checks pass
