# Deepen Ebook Reader Behind Format Adapters, Reader Progress, and Shared Quote Card

**Status:** resolved

## Problem Statement

The ebook reader script tangles two genuinely different format engines (reflowable EPUB/Overlayer and fixed-page PDF/textLayer) behind more than a dozen scattered format conditionals, executes a top-level network fetch on module load (preventing direct imports in Node tests), and forced five PDF-only helper functions into the general utilities module purely for testability. Meanwhile, quote-card canvas rendering has been duplicated and drifted between the reader and Notebook (the reader lacks CJK and unbroken-token wrapping), the reader issues a dozen raw fetch calls without consistent unauthorized-session handling, and the main app's offline book toggle still skips caching annotations for PDF books.

## Solution

Split the reader along its real seams while keeping browser-bound chrome simple in the reader bootstrap: introduce a Reader Format seam with Reflow and PDF adapters that re-absorb the five orphaned PDF helpers from the utilities module, extract a shared Quote Card module combining CJK-safe wrapping with the warm Bookplate styling for both the reader and Notebook, build a headless Reader Progress module and shared Offline Book Cache module (fixing offline PDF annotations), and route all reader HTTP requests through the shared Client Transport with consistent unauthorized cache-wipe and redirect handling.

## User Stories

1. As a reader opening either an EPUB/reflowable book or a PDF, I want highlights, underlines, selection-to-locator capture, annotation jumps, redraws, and in-book search dispatched uniformly through a format adapter so format-specific logic lives in one cohesive place.
2. As a reader creating a shareable quote card from either the ebook reader or Notebook, I want identical Bookplate styling and proper character-level line wrapping for CJK, Thai, and unbroken long tokens so text never overflows the card.
3. As a reader reading in the browser, I want **Reading Progress** debouncing, transient failure retries, clock-offset anchoring for skew-proof newer-of resume, and deep-link progress-save suppression governed by a headless module testable directly in Node.
4. As a reader whose session expires mid-read, I want any reader request (annotations, progress, vocabulary, dictionary, translation, AI passage explanation, TTS, fonts, or book fetch) to handle unauthorized responses consistently by clearing the offline API cache and redirecting to sign-in.
5. As a reader saving a PDF book for offline reading from my **Shelf**, I want its annotations cached alongside the book file and metadata just like reflowable books so PDF highlights remain visible offline.
6. As a maintainer, I want the five PDF-only helpers moved out of the shared utilities module into the PDF format adapter and duplicated localStorage helpers removed from the reader script.

## Implementation Decisions

- **Reader Format seam (two real adapters)**: Introduce a Reader Format module exposing a uniform interface for highlight rendering, selection-to-locator capture, annotation navigation, redrawing, and search, backed by two adapters: Reflow/Overlayer and PDF/textLayer (plus graceful annotation hiding for image-only CBZ). Re-absorb all five orphaned PDF helpers from the shared utilities module into the PDF adapter and eliminate scattered format conditionals across the reader script.
- **Shared Quote Card module**: Consolidate the two drifted 1080x1080 canvas quote-card renderers into one shared module combining character-level fallback wrapping (for CJK, Thai, and unbroken tokens) with Bookplate's warm paper, oxblood rule, opening quote mark, and wordmark design; wire both the reader and Notebook to use it.
- **Headless Reader Progress module**: Extract debounced progress synchronization, transient error retry, server clock-offset anchoring, skew-proof newer-of resume comparison, and deep-link save suppression into a headless module accepting injected transport, storage, and clock adapters.
- **Shared Offline Book Cache & Client Transport adoption**: Centralize offline book cache naming and save/clear/list helpers (fixing the bug that skipped caching annotations for PDF books) and route all reader requests through the shared Client Transport module so unauthorized responses consistently wipe the offline API cache and redirect.
- **YAGNI scope guardrail**: Keep inherently browser-bound reader platform logic (iOS safe-area and visual-viewport clamping, custom reader element wiring, keyboard/touch chrome auto-hide) simple inside the reader page bootstrap rather than inventing single-adapter shims, removing only duplicated storage wrappers in favor of the shared utilities module.

## Testing Decisions

- **Reader Format seam (in-process)**: Test both Reflow and PDF adapters through the Reader Format interface in Node (covering PDF locator parsing, highlight class mapping, search regex construction, text-offset capture, span wrapping, and jump dispatch), replacing tests against the old orphaned utility exports.
- **Quote Card seam (in-process)**: Test quote line wrapping (ASCII, multi-paragraph, CJK/Thai, long unbroken tokens, max-line ellipsis truncation) and card drawing in Node against a lightweight canvas context stub.
- **Reader Progress & Offline Cache seam (ports & adapters)**: Test headless Reader Progress (debounce, 5xx retry, 401 unauthorized handling, clock-offset anchoring, newer-of resume, deep-link suppression) and shared Offline Book Cache helpers (verifying PDF annotations are cached offline) in Node using in-memory transport, storage, CacheStorage, and clock stubs.
- **Replace, don't layer**: Remove obsolete internal-variable grep assertions on the reader script once interface-level behavioral tests cover progress and format behavior directly.
- **Prior art**: Zero-dependency Node ESM test scripts using Node's built-in assertion module.

## Out of Scope

- Replacing or modifying vendored foliate-js rendering internals.
- Abstracting iOS safe-area or visual-viewport workarounds into separate platform adapters.
- Changing backend annotation, translation, TTS, or progress endpoints.

## Further Notes

- Builds cleanly on the shared Client Transport module introduced by the frontend deepening effort.

## Resolution

- Implemented all four tickets (`01`–`04`) on integration branch `feat/deepen-reader-and-quote-card`, followed by a two-axis code review (Standards + Spec) and review-fix merge (`941a155`).
- Verified via `bash scripts/check.sh` (ruff, `node --check`, all Node UI suites, and all 38 Python test suites passing).
