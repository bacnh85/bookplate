# Place Transport-Agnostic Domain Modules Below HTTP Routes and MCP Tools

**Status:** resolved

## Problem Statement

Core backend domain logic lives inside FastAPI route handlers rather than below the HTTP transport edge. Because both HTTP routes and the MCP server expose the same operations, the MCP server resorts to 87 lazy dynamic runtime lookups across application and router modules, imports 28 HTTP Pydantic request models, calls private route helpers, unwraps HTTP responses, and duplicates book download preparation. Meanwhile, shared helpers raise FastAPI HTTP exceptions directly, API token lookup SQL is duplicated four times with inconsistent status handling, sibling routers import each other sideways for smart-shelf evaluation, direct book sharing is split away from collection sharing, and MCP tests must boot a live TCP server.

## Solution

Introduce a shared transport-agnostic domain error hierarchy with a single FastAPI exception mapper, unify API token resolution in the authentication module, remove thin forwarding wrappers from the main entrypoint, and extract four cohesive domain modules below both HTTP routers and MCP tools: Library (Shelf, Trash, Series, Authors, Work Groups, Tags, Wishlist, and unified book-download preparation), Collections & Smart Shelves, Sharing (direct book shares, collection shares, and Public Links), and Download Queue & Kindle operations. Rewire HTTP routes, Kobo/OPDS routers, and MCP tools as thin parallel adapters over these domain interfaces, and shift MCP tool behavioral tests in-process while keeping a thin HTTP authentication smoke test.

## User Stories

1. As an administrator or external client authenticating with an API token across HTTP, MCP, or KOReader, I want token lookup and status checking handled by one shared resolver so revocation and hashing behavior stay identical everywhere.
2. As an MCP client searching a **Shelf**, fetching book details, managing **Trash**, or browsing series, authors, tags, work groups, and wishlists, I want MCP tools to invoke Library domain operations directly without circular lazy imports or HTTP model construction.
3. As a reader or MCP client downloading a book with embedded metadata, I want HTTP and MCP downloads to share one EPUB metadata-embedding and filename-sanitization preparation path so downloaded files stay consistent.
4. As a reader organizing **Collections** and **Smart Shelves** across the web UI, MCP, Kobo, or OPDS, I want collection management and rule evaluation served by one domain module with zero sideways router-to-router imports.
5. As a reader sharing books, sharing **Collections**, or creating **Public Links** via HTTP or MCP, I want all three sharing workflows governed by one unified Sharing domain module.
6. As a reader queuing **Book Source** downloads or managing Kindle devices and deliveries via HTTP or MCP, I want queue operations and Kindle delivery invoked through transport-agnostic domain modules.
7. As a maintainer, I want shared domain helpers and domain modules to raise plain domain errors (never HTTP exceptions) translated once at the HTTP edge so business logic is testable directly against SQLite without FastAPI.
8. As a maintainer running MCP tests, I want tool behavior verified quickly in-process against an isolated SQLite database while keeping a lightweight ASGI/HTTP smoke test for the MCP transport and bearer authentication.

## Implementation Decisions

- **Non-overlapping scope**: Cover the shared foundation (domain errors, unified API token resolver, forwarding-wrapper removal) plus the four domain slices not owned by separate efforts (Library, Collections & Smart Shelves, Sharing, and Download Queue & Kindle). Reading Activity, Book Ingestion & Metadata, and Notebook & Annotations are covered by their own specs and will retire their remaining lazy MCP calls independently.
- **Domain error hierarchy & single HTTP mapping**: Define a small domain exception hierarchy (not found, forbidden, validation, conflict, unavailable) and register one global FastAPI exception handler mapping domain errors to standard HTTP status codes (404, 403, 400, 409, 503). Remove FastAPI HTTP exception imports from shared services and delete the seven thin pass-through forwarding wrappers in the main application module.
- **Unified API token resolution**: Expose a single API token resolver on the authentication module used by HTTP bearer auth, HTTP basic fallback, MCP middleware/context, and KOReader auth. Preserve existing status-code contracts (HTTP returns 403 for inactive accounts; MCP and KOReader reject inactive accounts with 401).
- **Library domain module**: Consolidate **Shelf** listing/search/detail, book removal, **Trash** list/restore/purge/empty, series, authors and author hub, work-group management, tags, wishlist, and unified EPUB-embedded book download preparation below HTTP and MCP.
- **Collections & Smart Shelves domain module**: Consolidate **Collection** CRUD/membership and **Smart Shelf** compilation, evaluation, preview, and CRUD below HTTP routers, Kobo, OPDS, and MCP — eliminating all sideways imports into the smart-shelves router and removing duplicate MCP pre-checks.
- **Sharing domain module**: Co-locate direct book shares, **Collection** shares, and **Public Links** in one transport-agnostic Sharing module below HTTP routes and MCP tools.
- **Download Queue & Kindle domain operations**: Extract queue enqueue/list/retry/remove and Kindle device/send operations into transport-agnostic domain functions accepting injectable SMTP delivery for tests, eliminating corresponding lazy lookups and HTTP Pydantic cross-imports in the MCP server.

## Testing Decisions

- **Domain module seam (local-substitutable)**: Test each new domain module directly against an isolated temporary SQLite database and temporary storage directory (plus an injected Kindle delivery stub) with zero FastAPI dependencies.
- **Thin adapter & MCP testing**: Keep a concise HTTP/ASGI smoke test verifying bearer token authentication, inactive-user rejection, and MCP streamable-HTTP protocol wiring; migrate MCP tool behavior tests in-process over SQLite so tests run fast without booting a TCP server per suite.
- **Auth consistency checks**: Verify all four token-auth call sites share the single resolver and preserve expected 401/403 status codes for missing, invalid, and inactive tokens.
- **Prior art**: Existing Python unittest suites using isolated temporary SQLite databases and FastAPI test clients.

## Out of Scope

- Reading Activity (progress, sessions, status, stats, goals, read logs) — covered by its own spec.
- Book Ingestion, Replacement, and Cover/Metadata mutations — covered separately.
- Annotations, Notebook, Vocabulary, Daily Review, and Annotation Exporters — covered separately.
- Changing REST endpoint URLs, JSON payloads, or MCP tool names/schemas.

## Further Notes

- Canonical domain terms (**Shelf**, **Collection**, **Smart Shelf**, **Public Link**, **Trash**, **Book Source**, **Download Queue**) are recorded in the project glossary.
