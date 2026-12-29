# 04: Public Link Boundaries & Book Club Coherence

**What to build:** Close **Public Link** authorization leaks, add a central *"My Public Links"* management view, clarify and harden **Book Club** household-wide opt-in highlight sharing, fix duplicate-CFI collisions in the reader, and let shared-book recipients export Obsidian notes from Book Detail.

**Blocked by:** 01

**Status:** resolved

- [x] Close the non-owner **Collection** **Public Link** re-share bypass (`app/sharing.py:target_books_for_link:375-384`) so a **Collection** **Public Link** only serves books owned by the link creator (`user_books`), never another user's shared book placed into that **Collection**.
- [x] Check creator `users.status == 'active'` inside `sharing.resolve_public_link` (`app/sharing.py:344-368`) so disabling a user immediately invalidates all of their active **Public Links**.
- [x] Add a central *"My Public Links"* management view in Settings (`web/index.html`, `web/app.js`) backed by `GET /api/public-links`, including orphaned links for deleted books/**Collections** so users can audit and revoke them.
- [x] Mark shared **Collections** clearly inside the `"Add to Collection…"` modal (`web/app.js:1730`), explaining owner-only book addition rules where `can_edit=1` applies.
- [x] Align **Book Club** UI copy (`web/reader.html`, `web/index.html`, `web/js/notebook.js`) with `GLOSSARY.md` (explicitly household-wide opt-in highlight sharing per book).
- [x] Expose filter controls (book, member, tag, color, kind) on the **Book Club** tab (`web/js/notebook.js:158`).
- [x] Fix duplicate-CFI collision in `web/reader.js:450` and `web/foliate-js/view.js:385` so two **Book Club** members highlighting the exact same CFI both render cleanly without overwriting each other.
- [x] Move `#sd-export-obsidian` out of `#sd-edit-sec` (`web/index.html:908`, `web/app.js:2375`) so shared-book recipients can export their own Obsidian notes from Book Detail.
- [x] Add/update tests in `scripts/test_sharing.py`, `scripts/test_sharing_domain.py`, `scripts/test_sharing_ui.mjs`, and `scripts/test_notebook_ui.mjs`.

## Comments

- Resolved on `feat/feature-improvements` (impl `40713fa`, merge `0e6295a`, review fixes `0c4560f`; review fixes merged in `f9eea98`).
