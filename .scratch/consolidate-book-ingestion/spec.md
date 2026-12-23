# Consolidate Book Ingestion, Replacement, and Cover/Metadata Updates

**Status:** resolved

## Problem Statement

Book ingestion, replacement, and cover/metadata mutation logic is fragmented across five separate entrypoints and four cover-persistence implementations. HTTP upload, HTTP replace, MCP upload, the **Download Queue** worker, and the ingest-folder watcher each repeat temp-file staging, extension allowlist checks, file-magic validation, and cleanup; the ingest watcher requires a callback indirection solely because ingestion is private to the main application module; four modules call a private image-detection helper to write covers and update the books table; metadata endpoints are split across two different modules despite sharing field-lock rules; and core ingestion leaks directly into the LibGen **Book Source** for mirror cover fetches.

## Solution

Consolidate the entire book-write lifecycle — staged-path and in-memory ingestion with SHA-256 deduplication and atomic disk rollback on database failure, similar-book lookup, atomic book replacement migrating collections/journal/annotations/vocabulary while moving the old copy to **Trash**, and lock-aware metadata and cover updates — into one transport-agnostic Book Ingestion & Metadata module. Make image-kind detection public, add an optional cover-fetch hook onto the **Book Source** seam (overridden by LibGen for mirror failover) so ingestion becomes completely source-agnostic, keep streaming size-cap enforcement at the HTTP edge, and rewire all five ingest entrypoints and all metadata/cover routes and MCP tools onto this single interface.

## User Stories

1. As a reader uploading a book via HTTP or MCP, dropping a file into the ingest folder, or completing a **Download Queue** job, I want format validation, file-magic checks, SHA-256 deduplication, metadata extraction, cover generation, and atomic disk-plus-database persistence handled identically by one ingestion module.
2. As a reader uploading a large PDF over HTTP, I want upload size caps enforced while streaming to a staged temporary file so large files never buffer completely in memory.
3. As a reader downloading a book from a **Book Source** whose cover requires mirror failover (such as LibGen), I want cover bytes resolved across the **Book Source** seam before ingestion so core ingestion stays independent of any specific **Book Source**.
4. As a reader replacing an owned book on my **Shelf** with a revised file, I want collections, journal metadata, reading logs, annotations, and vocabulary items migrated atomically to the new book and the old copy moved to **Trash** through one shared replacement operation.
5. As a reader editing book metadata, re-fetching metadata or covers, uploading a custom cover, or applying selective metadata picker candidates with field locks, I want all four cover-write paths and all lock rules enforced consistently by one module.
6. As an administrator running the ingest-folder watcher, I want the watcher to call the ingestion module directly without passing private callback functions from the main application module.
7. As a maintainer running tests, I want ingestion deduplication, rollback on database errors, replacement migration, lock enforcement, and cover persistence tested offline against temporary SQLite and storage directories using injectable enrichment and cover-fetch callables.

## Implementation Decisions

- **Single transport-agnostic module**: Build one Book Ingestion & Metadata module raising domain errors (aligned with the shared domain error hierarchy) and owning path-based ingestion (for streaming HTTP uploads and the ingest watcher), bytes-based ingestion (for MCP and the **Download Queue** worker), similar-book lookup, atomic book replacement, metadata patching, metadata re-fetch, cover re-fetch, custom cover upload, metadata candidate search, selective candidate apply, and field-lock updates.
- **Book Source cover seam**: Add an optional cover-fetch method on the shared **Book Source** interface (defaulting to generic HTTP fetch, overridden by LibGen for mirror rotation). Resolve source-specific fallback cover bytes through the **Book Source** adapter at the **Download Queue** worker before handing them into ingestion, deleting direct LibGen references from core ingestion.
- **Public image-kind detection**: Promote the private image-format sniffer to a public helper on the metadata module and use it uniformly across ingestion, custom cover uploads, and candidate apply.
- **Memory-bounded HTTP uploads**: Keep chunked upload streaming and max-upload-size enforcement at the HTTP route edge, handing the staged temporary path directly to path-based ingestion.
- **Direct watcher wiring**: Remove the ingest-function callback parameter from the ingest-folder watcher and have it call the ingestion module directly.
- **Injectable external enrichment and fetch seam**: Accept optional injectable metadata-enrichment and remote cover-fetch callables (defaulting to the production metadata and web-fetch modules) so core ingestion and metadata tests run fast and deterministically offline.

## Testing Decisions

- **Ingestion & Metadata seam (local-substitutable + injected fetchers)**: Test the module directly against an isolated temporary SQLite database and temporary content-addressed storage directory with stubbed metadata enrichment and cover fetchers — verifying format/magic rejection, SHA-256 deduplication and undelete-from-Trash, disk file rollback on database error, similar-book detection, atomic replacement migration, all four cover persistence paths, and locked-field preservation with and without force.
- **Book Source cover seam**: Test default cover fetching and LibGen mirror-rotating cover fetching independently of core ingestion.
- **Thin caller verification**: Keep existing HTTP upload, replace, metadata tools, ingest watcher, download worker, and MCP upload/cover tests passing through the unified module.
- **Prior art**: Existing Python unittest suites using isolated temporary SQLite databases and temporary data directories.

## Out of Scope

- Changing metadata parsing algorithms inside EPUB/PDF/MOBI extractors or adding new metadata providers.
- Changing content-addressed storage layout or PDF linearization logic.
- Refactoring **Shelf** reading/listing, **Collections**, or **Sharing** (covered by their own spec).

## Further Notes

- Completing this effort alongside Reading Activity, Domain Modules, and Notebook & Annotations retires the remaining ingestion and metadata lazy runtime lookups from the MCP server.
