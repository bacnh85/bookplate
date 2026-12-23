# 02: Extract Library domain module and rewire HTTP routes and MCP tools

**What to build:** A transport-agnostic Library domain module owning **Shelf** listing/search/detail, book removal, **Trash** lifecycle, series, authors, work groups, tags, wishlist, and unified EPUB-embedded book download preparation, wired cleanly into HTTP routes and MCP tools.

**Blocked by:** 01: Introduce domain error hierarchy, unified API token resolver, and FastAPI error mapping

**Status:** resolved

- [x] Library domain module owns visible book listing/search/detail, removal, **Trash** operations, series, authors/author hub, work grouping, tags, and wishlist with zero FastAPI dependencies
- [x] Unified book download preparation handles filename sanitization and optional EPUB metadata embedding for both HTTP file serving and MCP downloads, removing the duplicated implementation in MCP
- [x] Corresponding HTTP routes and MCP tools act as thin adapters over the Library module, deleting their lazy runtime lookups and HTTP model cross-imports
- [x] Behavioral tests exercise the Library module directly against an isolated SQLite database and temporary storage directory
- [x] All existing backend, MCP, and frontend test suites pass
