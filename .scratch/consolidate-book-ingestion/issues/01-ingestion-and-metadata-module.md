# 01: Build transport-agnostic Book Ingestion & Metadata module and Book Source cover hook

**What to build:** A public image-format sniffer, an optional cover-fetch hook on the **Book Source** seam (overridden by LibGen), and a single transport-agnostic Book Ingestion & Metadata module owning staged-path and bytes ingestion, similar-book lookup, atomic book replacement, and lock-aware metadata and cover mutations with injectable external enrichment and fetch callables.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Image-format sniffer is exposed publicly on the metadata module
- [x] **Book Source** seam provides an optional cover-fetch hook (defaulting to generic fetch, overridden by LibGen for mirror rotation) tested independently
- [x] Book Ingestion & Metadata module owns path-based and bytes-based ingestion (format/magic validation, SHA-256 dedup, Trash restore on re-ingest, metadata fallback merging, generated placeholder cover, and atomic disk rollback on database failure) with zero source-specific imports
- [x] Module owns similar-book lookup, atomic book replacement (migrating collections, journal metadata, reading logs, annotations, vocabulary, and trashing the old copy), and all lock-aware metadata and cover update operations
- [x] Injectable metadata-enrichment and cover-fetch callables allow full offline behavioral tests against isolated temporary SQLite and storage directories
