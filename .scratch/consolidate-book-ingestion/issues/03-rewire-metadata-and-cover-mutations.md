# 03: Rewire all metadata and cover mutation routes and MCP tools

**What to build:** Route book metadata patching, metadata re-fetch, cover re-fetch, custom cover upload, metadata candidate search, selective candidate apply, and field-lock updates across HTTP routes, the metadata-tools router, and MCP tools through the unified Book Ingestion & Metadata module.

**Blocked by:** 01: Build transport-agnostic Book Ingestion & Metadata module and Book Source cover hook

**Status:** resolved

- [x] Book patch, remetadata, cover refetch, and custom cover upload HTTP routes delegate thinly to the unified module, collapsing all four cover-write implementations into one
- [x] Metadata-tools router (candidates, selective apply, field locks) delegates thinly to the unified module
- [x] MCP metadata, cover upload, cover refetch, candidate, apply, and lock tools invoke the unified module directly, removing their lazy runtime lookups and HTTP model cross-imports
- [x] All backend, metadata-tools, format, and MCP test suites pass
