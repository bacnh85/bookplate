# Bookplate

A self-hosted ebook library for organizing a personal catalog, discovering books from external catalogs, reading across devices, and curating reading notes.

## Language

### Catalog & Organization

**Shelf**:
A user's personal catalog of visible books, including books they hold directly and books shared with them.
_Avoid_: Library (when referring to an individual user's catalog)

**Shelf Owner**:
A user who holds a direct ownership stake in a book on their **Shelf**, granting permission to share, trash, replace, and edit its shared catalog record.
_Avoid_: Book owner

**Uploader**:
The user who originally introduced a book file into the instance; distinct from any subsequent **Shelf Owner** who acquires the same deduplicated file.

**Work Group**:
A set of linked **Editions** representing the same underlying book across formats, sharing **Reading Status** and **Reading Journal** while keeping **Reading Progress** and **Annotations** per file.
_Avoid_: Format group

**Edition**:
An individual book file stored on a **Shelf** (such as an EPUB or PDF), optionally linked with other format variants inside a **Work Group**.

**Collection**:
A user-curated group of books on a **Shelf** that can be organized manually and shared with other users.

**Smart Shelf**:
A dynamic, rule-based view over a user's **Shelf** evaluated automatically from metadata, **Personal Tags**, progress, or **Reading Status** criteria.
_Avoid_: Magic Shelf

**Wishlist**:
A user's list of unowned books they intend to acquire, bridging catalog imports and **Book Store** discovery.

**Series**:
An ordered grouping of books belonging to the same sequence, identified by a series name and reading-order number.

**Author Hub**:
An aggregated view of a single author's books on a **Shelf**, grouped by **Series** and standalone works.

**Category**:
A catalog-level genre or subject classification attached to a book's shared metadata.

**Personal Tag**:
A user-specific label attached to a book within their **Reading Journal**, separate from shared **Categories** and **Notebook Tags**.

**Metadata Lock**:
A per-field safeguard preventing automated enrichment or re-fetching from overwriting manually curated book metadata.

**Trash**:
The reversible soft-deleted holding area for books removed from a **Shelf** before permanent purge or restore, preserving **Collection** memberships while suspended.

**Watch Folder**:
An administrator-configured directory polled automatically to ingest new book files onto a designated **Shelf**.

### Reading & Notes

**Reading Progress**:
A user's current position in a specific **Edition** on their **Shelf**, recorded as a percentage and optional format-specific locator.

**Reading Session**:
A logged span of active reading time for a book—reported directly by the reader or synced e-reader, or estimated from forward **Reading Progress** when no duration is supplied—used to compute statistics, streaks, and **Reading Goals**.

**Reading Status**:
A user's four-state shelf state for a book (want, reading, read, or dnf), synchronized across all **Editions** in a **Work Group**.

**Reading Journal**:
A user's personal record for a book—comprising rating, review, **Personal Tags**, and **Read Entries**—synchronized across all **Editions** in a **Work Group**.
_Avoid_: Book meta

**Read Entry**:
A single dated start-to-finish reading or re-read record inside a book's **Reading Journal**, driving re-read counts and yearly **Reading Goals**.
_Avoid_: Reading log row

**Reading Goal**:
A user's self-assigned reading target, measured as books finished per year and active reading minutes per day.

**Reading Profile**:
A saved bundle of typography, theme, and layout preferences applied per format inside the in-browser reader.

**Annotation**:
A user's highlight, underline, or bookmark (with an optional attached note) anchored to a specific **Edition** on their **Shelf** or imported as an **External Clipping**.

**External Clipping**:
An **Annotation** or **Vocabulary** item imported from an external e-reader that is not yet linked to a book on the user's **Shelf**.

**Vocabulary**:
A user's saved words and short phrases with optional context and definitions, managed inside the **Notebook** and reviewed in **Daily Review**.
_Avoid_: Word list

**Notebook Tag**:
A user-specific label attached to an **Annotation** or **Vocabulary** item inside the **Notebook**, distinct from **Personal Tags** on books.

**Notebook**:
The unified hub for searching, tagging, exporting, and linking **External Clippings** to **Shelf** books, managing **Vocabulary**, and running **Daily Review**.

**Daily Review**:
A spaced-repetition review session combining due **Annotations** and **Vocabulary** items to reinforce retention.

**Book Club**:
Household-wide opt-in sharing of **Annotations** for a given book across users who hold that same book on their **Shelf**.
_Avoid_: Household highlights

**Quote Card**:
A shareable rendered image featuring a passage from an **Annotation** alongside its book attribution.

### Book Store & AI

**Book Source**:
An external ebook catalog (such as Z-Library or LibGen) that provides search results and downloadable book files.

**Mirror**:
A reachable host endpoint serving a **Book Source**, tracked for health and automatic failover during search and downloads.

**Book Store**:
The search and discovery view across enabled **Book Sources** for finding books to add to a **Shelf** or **Wishlist**.
_Avoid_: Z-Lib tab, Find

**Account Pool**:
A set of configured accounts for a quota-limited **Book Source** that are rotated automatically across downloads, tracking per-account daily remaining quota and cooldown resets.

**Download Queue**:
Per-user job tracking over independent per-source household workers that fetch books from **Book Sources**, respect daily quotas on quota-limited sources, and add completed books to a **Shelf**.
_Avoid_: Z-Lib queue

**AI Assistant**:
The conversational helper that searches a user's **Shelf**, **Notebook**, and **Book Store** and proposes **Action Cards** for the user to apply.

**Action Card**:
A concrete, user-approved operation proposed by the **AI Assistant** — such as queueing a book in the **Download Queue**, adding to a **Wishlist**, organizing **Collections**, updating a **Reading Journal**, or correcting book metadata.

### Sharing, Sync & Administration

**Public Link**:
A time-limited or revocable unauthenticated link granting download-only access to a **Shelf Owner**'s book or **Collection**.

**Broadcast**:
An administrator-initiated bulk delivery of a book file to selected active users via email and/or **Send to Kindle**.
_Avoid_: Email to all

**Send to Kindle**:
One-click email delivery of a compatible book file from a **Shelf** to a user's configured Kindle email address through the instance's mail gateway.

**Kobo Sync**:
Direct wireless synchronization between a stock Kobo e-reader and a scoped subset of a user's **Shelf**, with on-the-fly format conversion and bidirectional **Reading Progress**.

**KOReader Sync**:
Bidirectional **Reading Progress** synchronization compatible with stock KOReader devices using a dedicated per-user sync key.

**OPDS Catalog**:
A feed-based catalog exposing a user's **Shelf**, **Collections**, **Smart Shelves**, **Series**, and **Author Hubs** to third-party reader apps.

**Hardcover Scrobbling**:
One-way automatic push of **Reading Progress**, **Reading Status**, and **Reading Journal** updates to a user's connected Hardcover account.

**API Token**:
A revocable personal bearer credential authenticating external tools, MCP agents, **OPDS Catalog** clients, and legacy **KOReader Sync** requests on behalf of a user.

**Single Sign-On**:
External identity-provider authentication (OIDC) linked to a Bookplate user account for login and optional group-based access control.

**Audit Log**:
An append-only record of administrative and security-relevant events across the instance.
