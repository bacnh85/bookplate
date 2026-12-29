# Synchronize Reading Journal across a Work Group while keeping progress per file

A **Work Group** links multiple format **Editions** (such as EPUB and PDF) of the same book. We decided to keep **Reading Progress** and **Annotations** anchored to individual files, while keeping **Reading Status** and **Reading Journal** (rating, review, **Personal Tags**, and **Read Entries**) synchronized across sibling **Editions** via write-time fan-out and link-time merge rather than introducing a separate work-level metadata table.

## Considered Options

- **Display-only grouping:** Leaves status, ratings, and reviews isolated per file, causing grouped shelf tiles to show stale or missing state when a user reads or rates a non-representative **Edition**.
- **Dedicated work-level metadata table:** Normalizes journal state onto a synthetic **Work Group** key, but forces a sweeping rewrite across catalog queries, exporters, **Kobo Sync**, **Hardcover Scrobbling**, and MCP tools—and complicates unlinking.

## Consequences

- Single-file queries, exports, **Kobo Sync**, and MCP tools continue reading per-book journal rows without structural joins.
- Linking **Editions** merges non-empty fields, takes the highest **Reading Status**, and unions **Personal Tags** and **Read Entries**; unlinking an **Edition** cleanly preserves its last synced snapshot.
- Because **Reading Progress** locators and **Annotations** are format-specific (e.g., CFI vs. PDF page), they remain strictly per-file.
