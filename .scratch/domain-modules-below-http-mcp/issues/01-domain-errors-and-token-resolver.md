# 01: Introduce domain error hierarchy, unified API token resolver, and FastAPI error mapping

**What to build:** A shared transport-agnostic domain exception hierarchy with one global FastAPI exception handler, a unified API token resolver replacing four duplicated token queries across HTTP/MCP/KOReader, and removal of HTTP exceptions from shared services plus the seven thin forwarding wrappers in the main application module.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Domain exception hierarchy (not found, forbidden, validation, conflict, unavailable) is mapped once at the FastAPI edge to matching HTTP status codes and detail payloads
- [x] Shared service helpers raise domain exceptions with zero FastAPI imports, and the seven thin pass-through forwarding wrappers in the main application module are removed
- [x] Single API token resolver replaces all four duplicated token hash queries across HTTP auth, Basic fallback, MCP middleware/context, and KOReader while preserving existing 401/403 inactive-user responses
- [x] Behavioral tests verify domain error mapping and unified token resolution across valid, invalid, and inactive tokens
- [x] All existing backend and frontend test suites pass
