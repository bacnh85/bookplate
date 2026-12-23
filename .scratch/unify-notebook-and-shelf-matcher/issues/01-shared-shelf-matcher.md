# 01: Extract pure in-process Shelf Matcher module and wire journal and Notebook importers

**What to build:** A pure in-process Shelf Matcher module combining ISBN-13/ISBN-10 normalization, inverted-author matching, author token overlap, and unique-title fallback — wired into both reading-journal importers and **Notebook** highlight importers to replace both duplicated matchers.

**Blocked by:** None (can start immediately)

**Status:** resolved

- [x] Pure in-process Shelf Matcher handles ISBN-13 to ISBN-10 conversion, normalized primary-author variants (including last-first inversion), author token overlap, and unique-title fallback with zero database coupling
- [x] Reading-journal CSV and Calibre importers delegate book matching to the shared Shelf Matcher
- [x] **Notebook** Kindle clippings and Kobo highlight importers delegate book matching to the shared Shelf Matcher, gaining ISBN-13/ISBN-10 and inverted-author matching
- [x] Both legacy duplicated matcher implementations are deleted
- [x] Pure in-memory behavioral tests cover ISBN conversion, author inversion, ambiguous titles, and unique-title fallback, and existing journal and notebook import tests pass

## Comments

- Implemented in `b82dadd` (`app/shelf_matcher.py`, `app/routers/journal.py`, `app/routers/notebook.py`, `scripts/test_shelf_matcher.py`, `scripts/test_notebook.py`), fast-forward merged onto `feat/unify-notebook-and-shelf-matcher`. Unique-title fallback applies only when the imported author is blank; ambiguous titles and mismatched non-empty authors return `None`.
- Code-review fix pass (`d066ff2`) re-exported `shelf_matcher.norm_title` in `app/services.py`, removed unused `ShelfIndex.match(...)`, and restricted `"Last, First"` inversion to comma-only two-part author strings.
