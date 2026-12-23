# 04: Unify Sharing domain module (Book Shares, Collection Shares, Public Links) for HTTP and MCP

**What to build:** A single transport-agnostic Sharing domain module co-locating direct book sharing, **Collection** sharing, and **Public Link** management below both HTTP routes and MCP tools.

**Blocked by:** 01: Introduce domain error hierarchy, unified API token resolver, and FastAPI error mapping

**Status:** resolved

- [x] Sharing domain module owns direct book shares, **Collection** shares, and **Public Link** creation, listing, resolution, and revocation with zero FastAPI dependencies
- [x] Direct book-share routes, sharing router routes, and MCP sharing tools all delegate thinly to the Sharing module, removing sharing lazy lookups and HTTP model cross-imports
- [x] Behavioral tests verify book share visibility, collection share pruning, and **Public Link** expiry/revocation directly on SQLite
- [x] All existing sharing, security, and MCP test suites pass
