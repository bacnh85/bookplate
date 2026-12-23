# 02: Rewire all five ingest entrypoints to the unified ingestion module

**What to build:** Route HTTP upload, HTTP book replacement, MCP book upload, the **Download Queue** worker, and the ingest-folder watcher through the unified Book Ingestion & Metadata module, removing duplicated staging/validation code, the watcher callback indirection, and LibGen leakage from ingestion.

**Blocked by:** 01: Build transport-agnostic Book Ingestion & Metadata module and Book Source cover hook

**Status:** resolved

- [x] HTTP upload and replace routes keep streaming size-cap enforcement at the HTTP edge and delegate validation, ingestion, similar-book lookup, and replacement migration to the unified module
- [x] MCP book upload delegates bytes ingestion, optional metadata patching, and replacement to the unified module without lazy runtime lookups into the main application module
- [x] **Download Queue** worker resolves source-specific fallback cover bytes through the **Book Source** cover hook and delegates ingestion to the unified module
- [x] Ingest-folder watcher calls the unified ingestion module directly with the callback parameter removed
- [x] Legacy private ingestion function is deleted from the main application module, and all upload, replace, worker, watcher, and MCP tests pass
