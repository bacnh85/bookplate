# Shared catalog records are editable by any active Shelf Owner

Because book files are deduplicated globally by content hash, a single catalog record can belong to multiple users. We decided that any active **Shelf Owner** (plus administrators) may edit a book's shared metadata, cover, **Metadata Locks**, and **Work Group** links, rather than restricting edits to the original **Uploader**.

## Considered Options

- **Uploader-only editing (with ownership transfer on purge):** Avoids one user changing another's metadata, but breaks editing whenever a second user acquires the same file and requires complex ownership transfer logic when the original **Uploader** purges their copy.
- **Per-user metadata overlays:** Isolates every user's edits completely, but introduces heavy schema complexity and splits catalog indexing, covers, **Series**, and **Author Hubs** across overlays for what is primarily a trusted-household app.

## Consequences

- Eliminates the deadlock where a sole remaining **Shelf Owner** is permanently locked out of editing a book after the original **Uploader** leaves or purges their copy.
- Metadata, cover, and **Metadata Lock** edits propagate immediately to every **Shelf Owner** of that file, matching Bookplate's trusted-household operating model.
