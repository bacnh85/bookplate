# Unify Reading Progress and Shelf Status into One State Module

**Status:** resolved

## Problem Statement

**Reading Progress**, **Reading Sessions**, and **Reading Status** are written directly across five separate HTTP handlers and routers. Because each caller re-implements a subset of the rules, real behavioral drift has emerged: reading on Kobo or KOReader never logs **Reading Sessions** (omitting device reading from streaks, daily goals, and stats), KOReader never updates **Reading Status**, progress syncs and bulk status actions fail to auto-fill start/finish dates and skip Hardcover scrobbling, and yearly finished-book counts ignore books marked read manually or imported from external journals.

## Solution

Consolidate all writes and summary queries for **Reading Progress**, **Reading Sessions**, **Reading Status**, read-log reread counts, and reading statistics/goals into one transport-agnostic Reading Activity module. Route the web reader, Kobo sync, KOReader sync, manual metadata updates, bulk actions, journal read logs, and CSV/Calibre importers through this single seam, returning structured scrobble payloads for callers to dispatch consistently and switching bulk book deletion to the shared book-removal helper.

## User Stories

1. As a reader using the web reader, Kobo, or KOReader, I want forward **Reading Progress** on any device to log a capped **Reading Session** so that all my reading counts toward streaks, daily minute goals, and stats.
2. As a reader syncing from Kobo or KOReader after reading offline, I want session duration to be capped (or accept an explicit duration when provided) so that offline syncs never log unbounded phantom hours.
3. As a reader syncing from the web reader, Kobo, or KOReader, I want format-specific locators preserved safely (web replaces locators, Kobo preserves existing EPUB CFIs when sending device locations, KOReader preserves existing locators on conflict) without separate SQL paths.
4. As a reader advancing through a book on any device, I want **Reading Status** to auto-transition from unset to reading on first progress and from reading to read at 100% without ever overriding explicit choices such as want, dnf, or already read.
5. As a reader syncing explicit Kobo status hints (ReadyToRead or Finished), I want ReadyToRead to mark an unset book as want and Finished to mark an unset, reading, or want book as read without overriding dnf.
6. As a reader transitioning a book into reading or read through any path (web progress, Kobo, KOReader, manual metadata edit, or bulk status update), I want empty start or finish dates auto-filled consistently with today's UTC date.
7. As a reader checking yearly reading stats and goals, I want finished-this-year counts to include books completed via either 100% **Reading Progress** or explicit read **Reading Status** with a finish date this year (deduplicated per book) so manual entries and journal imports count toward yearly goals.
8. As a reader with Hardcover integration enabled, I want status, rating, or date updates triggered via manual edits, bulk status changes, or device/web progress transitions to emit a consistent scrobble payload for background dispatch.
9. As a reader logging or deleting reread entries in my reading journal, I want reread counts updated consistently through the same Reading Activity state module.
10. As a reader importing reading history from Goodreads, StoryGraph, or Calibre, I want book metadata merges executed atomically through the Reading Activity state module inside the importer transaction.
11. As a reader performing bulk book deletion, I want deletion to use the shared book-removal logic rather than duplicating ownership, share, and collection-pruning SQL.
12. As a maintainer, I want all reading-state invariants verified directly against an isolated SQLite database without booting FastAPI or duplicating test setups across five routers.

## Implementation Decisions

- **Single transport-agnostic module**: Introduce a deep Reading Activity module owning every write to **Reading Progress**, **Reading Sessions**, **Reading Status** metadata, and read-log reread counts, plus reading statistics and reading goals queries. Keep the module completely free of FastAPI dependencies (raise domain exceptions rather than HTTP exceptions, and return scrobble payloads rather than accepting background-task objects).
- **Caller-owned transactions**: Accept an optional database connection on write operations (opening a managed connection when omitted) so multi-book callers such as bulk actions and CSV importers execute atomically in a single transaction.
- **Unified progress recording**: Provide one progress-recording operation accepting clamped percentage, optional locator, an explicit locator-merge mode (replace, preserve existing EPUB CFI, or keep existing), optional explicit session minutes, and an optional device status hint (supporting Kobo ReadyToRead and Finished semantics).
- **Consistent session & date invariants**: Log a **Reading Session** on forward progress for all clients using the capped elapsed-time policy (or explicit duration when provided), and auto-fill empty start/finish dates whenever **Reading Status** transitions into reading or read across progress sync, manual updates, and bulk status updates.
- **Unified yearly finished count**: Compute finished-this-year counts once inside Reading Activity from the union of books reaching 100% **Reading Progress** this year and books with read **Reading Status** finished this year, deduplicated per book, and share that calculation across stats and goals.
- **Scrobble seam**: Return a structured scrobble payload whenever status, rating, or dates change so HTTP endpoints and routers dispatch Hardcover scrobbling uniformly at the transport edge without leaking transport concerns into domain logic.
- **Bulk delete cleanup**: Route bulk book deletion through the existing shared book-removal helper instead of duplicating SQL.

## Testing Decisions

- **Single local-substitutable seam**: Test the Reading Activity module directly against an isolated temporary SQLite database covering every state transition, locator-merge policy, Kobo status hint, forward-only capped session logging, automatic start/finish date fill, unified finished-year deduplication, reread-log increments/decrements, importer metadata merges, scrobble payload emission, and stats/goals calculations.
- **Thin protocol adapter verification**: Keep existing web progress, stats, goals, Kobo, KOReader, bulk, and journal router tests green and extend them to verify device session logging, bulk/progress scrobble dispatch (via a stubbed scrobble adapter), and bulk deletion consistency.
- **Prior art**: Existing Python unittest suites using isolated temporary SQLite databases.

## Out of Scope

- Refactoring authentication or API token lookups in KOReader (tracked separately).
- Refactoring journal CSV parsers or shelf-book matchers (tracked separately).
- Changing the Hardcover GraphQL client internals or adding new scrobble providers.
- Changing database table schemas.

## Further Notes

- Canonical domain terms (**Shelf**, **Reading Progress**, **Reading Session**, **Reading Status**) are recorded in the project glossary.
