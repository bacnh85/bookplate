# Bookplate

A self-hosted ebook library for organizing a personal catalog, discovering books from external catalogs, reading across devices, and curating reading notes.

## Language

**Shelf**:
A user's personal catalog of visible books, including books they uploaded and books shared with them.

**Book Source**:
An external ebook catalog (such as Z-Library or LibGen) that provides search results and downloadable book files.

**Book Store**:
The search and discovery view across enabled **Book Sources** for finding books to add to a **Shelf**.
_Avoid_: Z-Lib tab, Find

**Download Queue**:
The per-user background queue that fetches books from **Book Sources**, tracks daily quota and transfer progress, and adds completed books to a **Shelf**.
_Avoid_: Z-Lib queue

**AI Assistant**:
The conversational helper that answers questions about a **Shelf** and proposes **Action Cards** for the user to apply.

**Action Card**:
A concrete, user-approved operation proposed by the **AI Assistant** — such as queueing a book in the **Download Queue**, organizing collections, or correcting book metadata.

**Account Pool**:
A set of configured accounts for a quota-limited **Book Source** that are rotated automatically across downloads, tracking per-account daily remaining quota and cooldown resets.

**Reading Progress**:
A user's current position in a book on their **Shelf**, recorded as a percentage and optional format-specific locator.

**Reading Session**:
A logged span of forward **Reading Progress** with estimated reading duration, used to compute reading statistics, streaks, and daily goals.

**Reading Status**:
A user's shelf state for a book (want, reading, read, or dnf), paired with optional rating, start/finish dates, review, tags, and reread history.

**Collection**:
A user-curated group of books on a **Shelf** that can be organized manually and shared with other users.

**Smart Shelf**:
A dynamic, rule-based view over a user's **Shelf** evaluated automatically from metadata, tags, progress, or **Reading Status** criteria.

**Public Link**:
A time-limited or revocable unauthenticated link granting read or download access to a single book or **Collection**.

**Trash**:
The soft-deleted holding area for books removed from a user's **Shelf** before permanent purge or restore.

**Annotation**:
A user's highlight, underline, note, or bookmark anchored to a book on their **Shelf** or imported from an external reading device.

**Notebook**:
The unified hub for searching, tagging, exporting, and linking **Annotations**, managing saved vocabulary, and running spaced-repetition review.

**Daily Review**:
A spaced-repetition review session combining due **Annotations** and vocabulary items to reinforce retention.
