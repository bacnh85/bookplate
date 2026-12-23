# Centralize Asset Fingerprinting and Invert Service Worker Caching

**Status:** resolved

## Problem Statement

Static frontend cache busting is currently maintained by hand across 11 source files (HTML pages, JavaScript module imports, and vendored reader scripts) plus 8 test files, two of which pin exact version integers and break on every routine bump. At the same time, the service worker precaches unstamped URLs that miss stamped browser requests on first visit, and it relies on a 21-prefix API denylist that fails open — silently caching sensitive or dynamic responses whenever a new backend router is added.

## Solution

Replace manual static-file serving with a server-side Asset Delivery module that computes stat-cached transitive content hashes across the frontend directory and stamps local asset URLs automatically when serving HTML, JavaScript modules (static and dynamic relative imports), and the service worker (generating both its cache version and matching stamped precache shell including all discovered helper modules). Serve matching fingerprinted assets as immutable while keeping entrypoints no-cache, remove all manual version query stamps from source files, invert the service worker's API caching from a denylist to an explicit offline-safe allowlist, and replace magic-number version assertions with behavioral delivery tests.

## User Stories

1. As a reader loading the app after a deployment behind Cloudflare or browser caches, I want every stylesheet, script, and reader module URL stamped automatically with its content hash so that I never execute stale frontend code.
2. As a reader loading the app when only a leaf helper module changed, I want transitive dependency hashing to roll the hash of every importing script, HTML entrypoint, and service worker shell so that immutable CDN caches never serve an outdated parent pointing at stale children.
3. As a reader installing the app for offline use, I want the service worker's precache shell to contain the exact stamped asset URLs referenced by the HTML and scripts so that first-visit offline navigation hits the precache cleanly without duplicate entries.
4. As a reader adding or removing frontend helper modules, I want the service worker precache shell and version string to update automatically at delivery time without hand-editing a hardcoded list.
5. As a reader using any newly added backend endpoint, I want the service worker to bypass caching by default (failing closed) and only cache explicitly allowlisted offline-safe library and reader read endpoints.
6. As a reader browsing offline, I want my **Shelf** book list, book metadata, book covers, book files (with Range slicing), annotations, collections, and custom fonts to remain available from the offline cache.
7. As a developer editing frontend files locally without restarting the server, I want stat-based cache invalidation to detect changed files immediately and serve fresh hashes on reload.
8. As a maintainer, I want zero manual version query stamps in HTML or JavaScript source files so that files stay clean, valid Node ESM on disk and routine UI edits never break version-pin tests.
9. As a security-conscious operator, I want automatic HTML attribute rewriting to leave inline script contents untouched so that SHA-256 Content-Security-Policy script hashes remain valid.

## Implementation Decisions

- **Server-side Asset Delivery module**: Replace the thin no-cache static mount with a dedicated Asset Delivery module backed by the frontend directory. Cache per-file hashes and rewritten bodies keyed on file modification time and size so production overhead stays negligible while local edits reflect immediately without server restarts.
- **Transitive content hashing**: Compute hashes bottom-up over rewritten output for JavaScript modules (rewriting both static imports and dynamic relative/local imports, including vendored reader modules) so changing any leaf module rolls the hash of its importers, HTML entrypoints, and service worker. Handle potential import cycles safely without infinite recursion.
- **Dynamic service worker generation**: Render the service worker at delivery time with a precache shell containing stamped URLs for all static shell assets plus every discovered frontend helper module, deriving the service worker cache version from the combined hash of the rendered shell. Keep HTML entrypoints unstamped in the shell so navigation requests match cleanly.
- **Coherent Cache-Control headers**: Serve responses whose query hash matches the current content hash with long-lived public immutable caching; serve HTML entrypoints, the service worker, and unstamped or mismatched requests with no-cache revalidation.
- **CSP preservation**: Rewrite only external asset URL references in HTML markup so inline script bodies (and their startup SHA-256 Content-Security-Policy hashes) remain byte-for-byte identical.
- **Fail-closed service worker API allowlist**: Replace the 21-prefix API denylist with an explicit allowlist permitting offline caching only for GET requests to the book list, book detail, book cover, book file (with Range support), book annotations, collections list, and custom fonts. Every other API route bypasses the service worker automatically.

## Testing Decisions

- **Asset Delivery seam (local-substitutable)**: Test Asset Delivery through FastAPI's test client against an isolated temporary asset directory verifying HTML and JavaScript URL stamping (including dynamic relative imports), transitive hash propagation when a leaf file changes, hot-edit mtime detection, service worker version and stamped shell parity (including auto-discovered helper modules), immutable vs. no-cache response headers, and unchanged inline script CSP hashes.
- **Service worker allowlist seam (in-process)**: Test the service worker's offline allowlist predicate directly in Node against allowlisted read paths (with and without query strings) and non-allowlisted paths (auth, admin, store, AI, notebook, tokens, exports, and arbitrary unknown future API paths).
- **Replace, don't layer**: Delete all manual version-stamp and cache-version regex assertions across the eight legacy frontend test files once the Asset Delivery and allowlist behavioral tests are in place.
- **Prior art**: Existing Python unittest suites with FastAPI TestClient and zero-dependency Node assertion tests.

## Out of Scope

- Introducing a frontend bundler, build pipeline, or content-hashed filenames on disk.
- Refactoring offline cache helpers inside frontend JavaScript modules (covered separately).
- Changing Content-Security-Policy directives or adding new inline scripts.
- Modifying book cover mtime query cache tokens generated from database records.

## Further Notes

- Removing manual version stamps from source files also simplifies direct Node ESM imports for the frontend deepening effort.
