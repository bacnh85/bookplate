# Unify Annotations, Notebook, Exporters, and Shelf Matching

**Status:** resolved

## Problem Statement

**Annotation** persistence, **Notebook** queries, and annotation exports are scattered across three separate backend modules: basic annotation CRUD and Markdown/Obsidian export live in the main application module, Readwise JSON export is bolted onto the reader-tools router alongside unrelated font and TTS endpoints, and the **Notebook** router owns highlights, tags, external linking, vocabulary, **Daily Review**, Kindle/Kobo importers, and a second export implementation that duplicates YAML escaping and diverges in formatting. Simultaneously, the MCP server relies on 14 lazy runtime lookups into the **Notebook** router (even unwrapping raw HTTP response bodies for exports), and the reading journal and **Notebook** importers maintain two separate, divergent shelf-book matchers.

## Solution

Extract a pure in-process Shelf Matcher module combining ISBN-13/ISBN-10 normalization, author-name inversion, and title/token matching for both reading-journal and **Notebook** importers, and extract a single transport-agnostic **Notebook** domain module owning **Annotation** CRUD, **Notebook** and **AI Assistant** search, vocabulary management, SM-2 **Daily Review**, Kindle/Kobo highlight import, and one unified Markdown/Obsidian/JSON exporter preserving exact backward-compatible formats. Rewire all HTTP routes, AI search, and MCP tools as thin adapters over the **Notebook** module and remove unrelated annotation export code from the reader-tools router.

## User Stories

1. As a reader importing Kindle clippings or Kobo highlights into my **Notebook**, I want book matching to use the same ISBN-13/ISBN-10 conversion and inverted-author matching as Goodreads/StoryGraph/Calibre imports so external highlights link accurately to books on my **Shelf**.
2. As a reader creating, editing, listing, or deleting **Annotations** in the reader, **Notebook**, or via MCP, I want all annotation mutations governed by one unified **Notebook** domain module.
3. As a reader exporting a single book's notes in Obsidian format, I want full book-level YAML frontmatter (ISBN, series, **Reading Status**, rating, tags, start/finish dates) preserved identically through the unified exporter.
4. As a reader exporting my whole **Notebook** in Markdown, Obsidian, or extended JSON (including tags, external highlights, and shared highlights), I want consistent YAML escaping and Obsidian callout formatting shared with single-book exports.
5. As a reader or integration fetching the Readwise-compatible JSON annotation export, I want the compact eight-field JSON contract served through the unified exporter rather than bolted onto the reader-tools router.
6. As an MCP client invoking **Notebook**, **Annotation**, vocabulary, or **Daily Review** tools, I want tools to call the transport-agnostic **Notebook** module directly without lazy router imports, HTTP model construction, or HTTP response body unwrapping.
7. As a maintainer running tests, I want shelf-book matching tested purely in-memory with zero database setup, and **Notebook** CRUD, SM-2 scheduling, importers, and exporters tested directly against an isolated SQLite database.

## Implementation Decisions

- **Pure in-process Shelf Matcher module**: Consolidate book matching into a standalone in-process module supporting ISBN-13 to ISBN-10 conversion, primary-author normalization including inverted last-first forms, author token overlap, and unique-title fallback. Wire both reading-journal CSV/Calibre importers and **Notebook** Kindle/Kobo highlight importers onto this single matcher and delete both duplicated implementations.
- **Single transport-agnostic Notebook module**: Consolidate **Annotation** CRUD, **Notebook** filtered queries, **AI Assistant** notebook search, vocabulary CRUD, SM-2 **Daily Review** scheduling and submission, Kindle/Kobo highlight importers, external highlight linking, and all annotation/notebook exporters into one domain module built on the shared domain error hierarchy (zero FastAPI dependencies).
- **Unified exporter core with backward-compatible contracts**: Share one YAML scalar helper, one Obsidian callout formatter, and one highlight query core across all export formats while supporting explicit scope and format options that preserve exact backward-compatible output for single-book Obsidian frontmatter, Markdown notes, compact eight-field Readwise JSON, and extended **Notebook** exports.
- **Thin adapters & clean router ownership**: Keep all existing HTTP endpoints working as thin adapters over the **Notebook** module, move the Readwise JSON export route out of the reader-tools router so reader tools owns only fonts/TTS/translation, wire AI search directly to the **Notebook** module, and remove the remaining lazy runtime lookups and response-body unwrapping from the MCP server.

## Testing Decisions

- **Shelf Matcher seam (in-process)**: Test ISBN-13 to ISBN-10 matching, inverted author names, multi-author token overlap, ambiguous-title rejection, and unique-title fallback purely in memory with zero SQLite setup.
- **Notebook & Exporters seam (local-substitutable)**: Test the transport-agnostic **Notebook** module directly against an isolated temporary SQLite database covering **Annotation** CRUD, **Notebook** and AI search, vocabulary CRUD, SM-2 **Daily Review** intervals, Kindle/Kobo import matching, and all export formats (single-book Obsidian frontmatter, shelf Markdown, Readwise JSON, and extended **Notebook** Markdown/Obsidian/JSON).
- **Thin adapter verification**: Keep existing annotation, notebook, journal-import, reader-tools, and MCP test suites passing.
- **Prior art**: Existing Python unittest suites using isolated temporary SQLite databases.

## Out of Scope

- Changing SM-2 spaced-repetition formula coefficients or **Daily Review** UI workflows.
- Adding new export targets (such as Anki deck binary generation) beyond existing Markdown, Obsidian, and JSON contracts.
- Refactoring journal CSV/Calibre parsers beyond switching them to the shared Shelf Matcher.

## Further Notes

- Canonical domain terms (**Shelf**, **Annotation**, **Notebook**, **Daily Review**, **AI Assistant**, **Reading Status**) are recorded in the project glossary.
- Together with Reading Activity, Domain Modules, and Book Ingestion & Metadata, this effort eliminates all remaining lazy runtime route lookups in the MCP server.

## Resolution

- Implemented all three tickets (`01`–`03`) on integration branch `feat/unify-notebook-and-shelf-matcher` (`b82dadd`, `fd600b8`, `eb881e3`), followed by a two-axis code review (Standards + Spec) and review-fix commit (`d066ff2`).
- Verified via `bash scripts/check.sh` (`ruff check`, `node --check`, all Node UI suites, and all 41 Python test suites passing).
