# 02: Build transport-agnostic Notebook & Annotations domain module with unified exporters

**What to build:** A single transport-agnostic **Notebook** domain module owning **Annotation** CRUD, **Notebook** and **AI Assistant** search, vocabulary CRUD, SM-2 **Daily Review**, Kindle/Kobo highlight import, external highlight linking, and a unified Markdown/Obsidian/JSON exporter core preserving all existing export contracts.

**Blocked by:** 01: Extract pure in-process Shelf Matcher module and wire journal and Notebook importers

**Status:** resolved

- [x] **Notebook** domain module has zero FastAPI dependencies and raises shared domain exceptions
- [x] Module owns **Annotation** CRUD, filtered **Notebook** queries, **AI Assistant** notebook search, vocabulary CRUD, SM-2 **Daily Review** queue and submission, external highlight linking, and Kindle/Kobo highlight import using the shared Shelf Matcher
- [x] Unified exporter core shares one YAML scalar helper and Obsidian callout builder while preserving exact backward-compatible output for single-book Obsidian frontmatter, Markdown notes, compact eight-field Readwise JSON, and extended **Notebook** Markdown, Obsidian, and JSON exports
- [x] Behavioral tests verify every operation and export format directly against an isolated temporary SQLite database

## Comments

- Implemented in `fd600b8` (`app/notebook.py`, `scripts/test_notebook_domain.py`), fast-forward merged onto `feat/unify-notebook-and-shelf-matcher`. Verified zero transport dependencies and full export contract parity across single-book Obsidian frontmatter, shelf Markdown, Readwise 8-field JSON, and extended Notebook Markdown/Obsidian (multiline-safe callouts)/JSON.
- Code-review fix pass (`d066ff2`) added `_VOCAB_MAX_LENGTHS` validation before DB writes on `save_vocab`/`update_vocab` (moving silent clamping into `_process_import`), validated `submit_review` `action` before DB lookup for `vocab`, rejected `bool`/non-`int` values in `update_review_settings`, and dropped unused columns from `_load_visible_books`.
