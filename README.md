# Bookplate — self-hosted ebook library

Self-hosted multi-user ebook library: upload or Watch Folder ingest with
auto-metadata and SHA-256 dedup, in-browser reader with offline sync outbox and
Neural TTS, Unified **Notebook** with Vocabulary Builder and SM-2 **Daily
Review**, **LibGen** (default, no account required) and **Z-Library** Account
Pool search/download, **Ask AI** assistant + 90-tool **MCP** server,
**Send to Kindle**, **Kobo Sync**, stock **KOReader Sync**, **OPDS 1.2/2.0**,
user-to-user sharing & expiring public links, **Pocket ID / OIDC** SSO, and
AI metadata fallback (optional).

![Home — library stats, active reading time, goals, Daily Review, and reading strips](docs/images/home.png)

![Library — 3D cover tiles, status and Personal Tag chips, and the ⋯ context menu](docs/images/library.png)

![Book Store — Z-Library Account Pool and LibGen federated search](docs/images/book-store.png)

![Book detail — metadata, zero-quota LibGen alternative, Wishlist, and related books](docs/images/book-detail.png)

![Ask AI — natural-language search with persisted Action Cards and batch Apply all](docs/images/ai-chat.png)

## Features

**Interface & Organization**
- **Apple Books–style UI & themes**: Auto / Day / Sepia / Night palettes, grid or
  list layout, and a sidebar covering Home, Book Store, Wishlist, Notebook (with
  live due badge), Library filters (All, Books, PDFs, Comics, Series, Authors),
  My Collections, Smart Shelves, Trash (with count badge), and built-in
  Documentation. 3D book tiles render full-bleed cover art on an edge-matched
  case with a slim spine, progress/rating row, and a `⋯` menu (Read, Details &
  Edit, Download, Save for offline, Broadcast, Share, status/rating, Export
  notes, Add to Collection, Move to Trash).
- **Scoped search & Bulk Select**: `#search` filters the active view (with a
  one-click *Search entire shelf* escape); Bulk Select works across Shelf,
  Collections, Smart Shelves, and Author Hubs for bulk status, Trash,
  collection add/remove, Personal Tag add/remove, edition linking, and metadata
  re-fetch.
- **Reading progress, active sessions & Reading Goals**: the reader syncs your
  position (EPUB CFI + percent) across devices (newest position wins) and logs
  explicit active reading time via idle-capped heartbeats (and Kobo
  `SpentReadingMinutes`, falling back to forward `%`-delta estimates labeled
  "est."). Home uses your **per-user timezone** for streaks, monthly minutes,
  yearly books finished, a 30-day bar strip, top books, Continue reading
  (includes `reading` at 0%, excludes `read`/`dnf`), and customizable
  **Reading Goals** (yearly books + daily minutes).
- **Reading Status, Reading Journal & Hardcover Scrobbling**: track four-state
  status (`Want to read` / `Reading` / `Read` / `DNF`, never overriding your
  explicit choice), rate `0.5–5 ★` (half-stars), log started/finished dates,
  reviews, **Personal Tags** (with autocomplete, filter chips, and FTS5 search),
  and editable **Read Entries** (re-reads feed yearly Reading Goals and
  `reread_count`). Connect a personal token under *Settings → Import & Sync* for
  one-way **Hardcover Scrobbling** with status/error reporting and a **Test
  connection** check.
- **My Collections, Smart Shelves & Shared Collections**: create manual
  collections or dynamic rule-based **Smart Shelves** (presets, AND/OR rules
  across status, rating, format, language, author, category, series, year,
  progress, added date, and exact Personal Tags — including `not_contains` and
  `is_empty` — plus live matching-book preview and sort override). Share
  collections with household users (read-only or collaborative).
- **Author Hubs, Work Groups (Editions) & Wishlist**: browse aggregated
  **Authors** with deduplicated Series/standalone counts. Link multi-format
  **Editions** (`EPUB` + `PDF`) into a **Work Group** using the searchable
  picker: Reading Status and Reading Journal sync across linked editions while
  Reading Progress and Annotations stay per file. Track unowned books in your
  **Wishlist** (manual, Book Store, AI, or unmatched CSV/Calibre imports) with
  one-click Store search and auto-fulfillment on upload or download.
- **Reversible Trash & lossless File Replacement**: deleting moves books to
  **Trash** (preserving Collection memberships while hidden; purging a
  sole-owned book demotes its Annotations to External Clippings instead of
  losing them). **Replace file** swaps an edition while migrating collections,
  progress, reading sessions, Work Group links, journal, shares, public links,
  and locked metadata/cover.
- **Expiring Public Share Links**: mint password-protected, expiring,
  download-capped `/s/<token>` download-only pages for owned books or
  collections, and audit/revoke every link in **Settings → Account → My Public
  Links**. Links automatically invalidate if their creator is disabled.

![Smart Shelves — dynamic rule builder with presets and live matching preview](docs/images/smart-shelves.png)

![Author Hub — aggregated deduplicated stats, series groups, and standalone works](docs/images/author-hub.png)

![Book Journal — half-star ratings, dates, Personal Tags, linked Editions, and Read Entries](docs/images/book-journal.png)

![Public Share — password-protected, expiring guest download page](docs/images/public-share.png)

**Notebook, Vocabulary & Daily Review**
- **Unified Notebook**: top-level hub with four tabs — **Highlights**,
  **Book Club** (household-wide opt-in shared annotations per book with member
  and book filters), **Vocabulary**, and **Daily Review**. Filter highlights by
  source, color, kind, favorited, review state (`active` / `archived`), or
  `#tag` chips.
- **Vocabulary Builder**: save words and phrases directly from reader
  Define/Translate popups (supports accented, Vietnamese, CJK, and unmatched
  terms) or add entries manually with definitions, translations, target
  language, context sentences, notes, tags, and book links.
- **Daily Review**: SM-2 spaced-repetition session combining due highlights and
  vocabulary flashcards with daily caps, `include_external` toggle, keyboard
  shortcuts (`Space` to reveal, `1–4` to rate), intraday `"Again"` re-queueing,
  and **Undo**.
- **Kindle & Kobo Importers**: import `My Clippings.txt` (Kindle) or
  `KoboReader.sqlite` (highlights + My Words) with shelf-matching previews and
  duplicate skipping. Unmatched entries appear as **External Clippings** that
  you can link to a shelf book later.
- **Unified exports**: export highlights as **Markdown**, **Obsidian**
  callouts (with consistent YAML frontmatter and tags), or **Readwise v2 JSON**
  (`{"highlights":[...]}`); export vocabulary as **Anki `.tsv`**, **CSV**, or
  **JSON**. Shared-book recipients can also export Obsidian notes directly from
  Book Detail.

![Unified Notebook — highlights, Book Club notes, tags, and Obsidian/Readwise exports](docs/images/notebook.png)

![Daily Review — SM-2 spaced-repetition vocabulary and highlight flashcards](docs/images/daily-review.png)

**Ask AI**
- Optional chat assistant (same OpenAI-compatible endpoint configured in
  *Admin → Settings → Sources & AI*, with a **Test connection** button) that
  streams live tool-call progress (`search_library`, `search_store` with
  format/language filters and quota-aware fallback).
- Rich shelf context includes Reading Status, progress, ratings, Personal Tags,
  Wishlist, and Reading Goals.
- **Every action is a confirmation card you apply**: proposes 9 Action Card
  types (`queue`, `collection_create`, `collection_add`, `collection_remove`,
  `wishlist_add`, `journal_update`, `update_meta` including series/series index,
  `remetadata`, `refetch_cover`), with source and shelf badges, persisted
  history & cards across reloads, **Apply all**, and error **Retry**.

**Library & Ingestion**
- Upload PDF, EPUB, MOBI, AZW, AZW3, PRC, FB2, CBZ — drag-and-drop or file
  picker, sequential batch uploads with per-file progress. Formats the reader
  cannot open (DJVU, CBR, DOCX, TXT, RTF, LIT) are refused at search and queue
  time.
- **Watch Folder**: optionally poll `data/ingest/` recursively for new ebook
  files onto a designated target Shelf, with **Scan now** and a quarantined
  `_failed/` error list (retry or delete) in *Admin → App settings → Watch
  Folder*.
- **Shelf Owner editing & Metadata Locks**: any active **Shelf Owner** (plus
  admins) can edit a book's shared catalog record, cover, Work Group links, and
  per-field **Metadata Locks** (including `cover`), so automated refreshes
  never overwrite curated edits. Manual saves can auto-lock edited fields.
- **Automatic metadata & Match metadata picker**: embedded metadata (EPUB, PDF,
  MOBI/AZW3 EXTH headers, FB2 XML, CBZ ComicInfo) → filename parsing →
  Hardcover / Google Books / Open Library enrichment → optional AI fallback.
  Compare candidates side-by-side in **Match metadata** (with ISBN search),
  write updated metadata/covers back into EPUB downloads (`?embed_meta=1`), and
  import history/libraries from **Goodreads / StoryGraph CSV** or **Calibre
  `metadata.db`** (routing Calibre comments into descriptions cleanly).
- **Series & FTS5 search**: series name + reading-order index are parsed on
  upload and editable per book; full-text search (SQLite FTS5) spans title,
  author, categories, ISBN, series, Personal Tags, and reviews with
  quoted-phrase support.
- **Content-addressed storage** (SHA-256) with instant file dedup, logical
  duplicate flagging, and **guaranteed covers** (embedded art → PDF page-1 →
  Google/OL/Hardcover → deterministic generated cover fallback).

**Reading & Offline Sync**
- **In-browser reader** (vendored `foliate-js`): paginated
  EPUB/MOBI/AZW/AZW3/PRC/FB2, linearized streaming **PDF** with **Pages /
  Scroll** toggle, and **CBZ** comics with manga RTL mode and page-index
  bookmarks. Auto-hiding Kindle-style chrome with a peek footer (`chapter · %`),
  justified/hyphenated book typography, per-format **Reading Profiles**, and
  admin-uploaded custom `.woff2` / `.ttf` / `.otf` fonts.
- **Highlights, notes, bookmarks & Quote Cards**: select text to highlight or
  underline (yellow/blue/green/red/under), attach notes, tag, favorite, and opt
  in to **Book Club** sharing; render shareable PNG **Quote Cards**; use inline
  **Define** and AI **Translate** with one-click **+ Save to Vocab** (works with
  Vietnamese, accented, and CJK text).
- **Read Aloud TTS & Neural TTS**: browser speech synthesis or optional
  OpenAI-compatible **Neural TTS** with sentence highlighting,
  start-from-current-position, mid-chapter page turns, 1–2 sentence lookahead
  prefetch, and PDF page TTS.
- **In-book search & offline download**: whole-book search (EPUB/MOBI/FB2/PDF)
  with highlighted excerpts and click-to-jump; download any book offline.
- **Offline Reading & Sync Outbox (PWA)**: installable manifest + service worker
  precaching `/foliate-js/*`, fonts, covers, and **Book Club** annotation
  caches. Books show offline badges (with an **Offline** filter chip), stream via
  synthesized HTTP Range responses, and queue offline progress, active reading
  minutes, highlights, and bookmarks in an **IndexedDB sync outbox** that
  replays automatically on reconnect (with client idempotency IDs and
  last-write-wins timestamps).

![Web Reader — shareable Quote Card, Book Club highlights, tags, and Notebook exports](docs/images/reader-powerups.png)

**Book Store & Download Queue**
- **Z-Library Account Pool & LibGen**: source status cards show connected
  accounts, combined daily quota across the pool (with reset time), and active
  LibGen mirrors. **LibGen** is enabled by default with no account or daily
  quota required, automatic mirror failover, MD5 verification, cover proxying,
  and a **Test mirrors** probe. **Z-Library** uses the bundled `zlib` CLI with
  auto-login, session renewal, and `zlib doctor --eapi` mirror auto-healing.
- **Federated discovery**: dynamic source tabs from `/api/sources`, **14
  language filters**, format chips (`epub`, `pdf`, `mobi`, `azw`, `azw3`, `prc`,
  `fb2`, `cbz`), **sorting** (relevance, year, title, size, rating), infinite
  scroll, smart `"On shelf ✓"` detection across uploads and linked editions
  (clicking opens the shelf book), zero-quota **LibGen alternative** button when
  a result exists on both sources, and one-click **Add to wishlist**.
- **Per-source household Download Queue**: independent worker per Book Source
  (so LibGen never blocks behind Z-Library) with per-user round-robin claiming
  on quota-limited sources. Rotates across the Z-Library account pool, retries
  transient failures with backoff (3 attempts, 5/30 min, displaying next retry
  time), survives restarts, lets you **cancel in-flight jobs**, bulk **Retry all
  failed / Clear completed / Clear failed**, and fires completion toasts with
  live view refresh.

**E-Reader Sync & OPDS**
- **Send to Kindle**: one-click email of EPUB, PDF, or auto-converted FB2 via
  SMTP (with automatic EPUB metadata/cover embedding, default device toggle,
  visible approved-sender hint for all users, and Admin **Send test email**).
- **Native Kobo Sync**: wireless sync at `/kobo/<token>` with on-the-fly
  **KEPUB** conversion, chunked paginated sync, bidirectional reading progress
  and `SpentReadingMinutes`, `ChangedEntitlement` metadata/cover updates,
  archived-book restore, and optional scoping to a Collection or Smart Shelf
  (with a wipe-prevention guard if the scoped shelf is deleted or unshared).
- **Stock KOReader Sync**: bidirectional progress sync at `/api/koreader` using
  KOReader partial MD5 hashes and a dedicated per-user sync password configured
  under *Settings → Devices & Sync* (also accepts `bp_` bearer tokens).
- **OPDS 1.2 & 2.0 catalogs**: `/opds` (Atom) and `/opds/v2` (JSON) with
  paginated sub-feeds for Collections, Smart Shelves, Series, and Authors —
  authenticated via HTTP Basic using your password **or** a personal `bp_` API
  token.

![Devices & Sync — Kindle devices, Kobo Sync (KEPUB), KOReader Sync, and OPDS Catalog](docs/images/kobo-sync.png)

**Users, Auth & Integrations**
- Multi-user roles (**admin** and **user**) with **username + password** and
  optional **Pocket ID / OIDC Single Sign-On** (Authorization Code + PKCE S256,
  group access/admin mapping, `auto_link` by verified email or username, and
  per-user account linking under *Settings → Single Sign-On*).
- **First boot creates the admin account** from `BOOKPLATE_ADMIN_USER` (default
  `admin`) and `BOOKPLATE_ADMIN_PASS` — or generates one printed to the log and
  saved to `data/initial_admin_password` (delete after first login).
- **Registration & sessions**: open-with-approval (default) or closed; the last
  active admin cannot be demoted or disabled (409). **Sign out everywhere**
  revokes all browser sessions, with an optional checkbox to also revoke API
  tokens and your Kobo Sync URL.
- **API tokens & 90-tool MCP server**: create personal bearer tokens (`bp_…`,
  hashed at rest, shown once, optional expiration + `last_used_at` tracking,
  revocable under *Settings → API*) for the REST API and the streamable-HTTP
  **MCP server at `/mcp`** (covers search/filter, bulk ops, direct
  upload/download/replace, covers, Trash, Collections, Smart Shelves, Wishlist,
  store queueing/limits, metadata/cover repair, journal/goals/annotations,
  Notebook/vocab/review settings, Kobo Sync config, sharing, and Send to
  Kindle — automatically triggering configured **Hardcover Scrobbling**).

![API tokens — per-user bearer tokens with expiration and usage tracking for REST and MCP](docs/images/api-tokens.png)

**Admin panel** (in-app, admin only)
- **Users**: create, approve, enable/disable, set role, reset password, set
  email, unlink OIDC.
- **App settings** (organized into sub-tabs, DB-backed, secrets masked on read):
  - **Sources & AI**: LibGen enabled + mirrors (**Test mirrors**), AI endpoint
    (**Test connection**), Neural TTS, and server-wide Hardcover metadata key
    (**Test connection**).
  - **Email & Auth**: Send to Kindle SMTP (**Send test email**), registration
    mode, and OIDC / Pocket ID (**Test connection**).
  - **Watch Folder**: toggle `data/ingest/` auto-import, target Shelf user,
    **Scan now**, and quarantined `_failed/` list.
  - **Appearance**: upload/delete custom `.woff2` / `.ttf` / `.otf` reader
    fonts.
  - **Maintenance**: System Diagnostics (disk breakdown, worker health),
    consistent **DB-only SQLite backup** (`VACUUM INTO`), Orphan & Temp File GC
    (covering `books/`, `covers/`, `linearized/`, `tmp/`, and aged `_failed/`),
    and **Recent broadcasts** (email/Kindle broadcasts to all or selected users
    with preview, per-user Kindle opt-out, and retry failed).
  - **Audit Log**: searchable, filterable, paginated append-only log of admin
    and security events.
- **Z-Library**: **Account Pool** management (add/edit/verify/reorder accounts,
  account picker for download history & saved books, pool-wide quota, and usage
  ledger).

**Ops**
- Single container, one volume (`/app/data`) holds everything — DB, books,
  covers, fonts, ingest folder.
- Multi-arch image (`amd64` + `arm64`), checksum-verified `zlib` CLI baked in.
- No build step: vanilla ESM frontend + vendored `foliate-js`, automatic
  transitive `?v=` asset stamping via `app/assets.py`.

## Deploy with Docker

Multi-arch image (`linux/amd64` + `linux/arm64`) published to GHCR by CI on every push to
`main` and every `v*` tag. Docker picks the right variant automatically — x86-64 servers,
Apple Silicon, Raspberry Pi 4/5 and ARM NAS all just `docker pull`.

```bash
# quick start
docker run -d --name bookplate -p 8480:8480 -v bookplate-data:/app/data \
  ghcr.io/bacnh85/bookplate:latest

# or with compose (recommended)
docker compose up -d
# then open http://localhost:8480
```

All state lives in the mounted volume (`/app/data` inside the container): SQLite DB,
book files, covers. Back up = copy that volume. To move an existing local-dev install,
stop the server and copy the whole local `data/` dir into the volume — with compose
(named volume `bookplate-data`) one way:

```bash
docker run --rm -v bookplate-data:/dest -v "$PWD/data":/src:ro alpine sh -c 'cp -a /src/. /dest/ && chown -R 1000:1000 /dest'
```

Frontend caching: HTML is served `Cache-Control: no-cache`, but proxies/CDNs in front
(most notably Cloudflare's default Browser Cache TTL) may pin JS/CSS for a long time.
Asset URLs are stamped automatically at serve time by `app/assets.py:AssetDelivery`
(stat-cached transitive `?v=` stamping for top-level assets and `web/foliate-js/*.js`
relative ES module imports), so proxies/CDNs always pick up fresh assets without manual
directory renaming.

The `chown` matters: `cp -a` keeps the source uid (501 on macOS, your uid on Linux) but
the container runs as uid 1000 — without it the migrated DB is unwritable and the
container crash-loops.

### Image tags

| Tag | What |
|---|---|
| `latest` | newest build from `main` |
| `main` | current `main` (same as `latest`) |
| `1.5.0`, `1.5` | release builds (`git tag v1.5.0 && git push --tags`) |
| `sha-<commit>` | exact commit a running container came from |

### Configuration

Everything is configured in the app — **no provider env vars, no `.env.local`**.
After first boot, sign in as the admin and set the Z-Library account and AI key
(LibGen is enabled by default) under **Admin → Settings**. Values live in `data/ebook.db` (masked in
reads, never echoed back; the "clear" link empties a field).

The only optional env keys are the admin bootstrap (see below),
`BOOKPLATE_DATA_DIR`, and `BOOKPLATE_MCP_MAX_UPLOAD_MB`.

### First boot & admin bootstrap

On an **empty** users table the app creates the admin account itself:

- `BOOKPLATE_ADMIN_USER` — username (default `admin`).
- `BOOKPLATE_ADMIN_PASS` — password. If unset, one is **generated**: printed once to
  the container log (`docker logs bookplate`) and saved to
  `data/initial_admin_password` (mode 0600). Read it, sign in, then delete the file.

Bootstrap runs only while the users table is empty — it never touches existing
accounts. Already deployed? Existing users keep working; the column rename
(`email` → `username`) is automatic and email-shaped usernames keep working.
Legacy provider env vars (`ZLIB_*`, `ZAI_*`) are imported into the
settings table **once** on the first boot after upgrading (only keys never set
in the UI); after that env is ignored entirely.

### Users, roles & registration
- Registration defaults to **approval required**: new signups land as *pending*, can't
  log in, and appear in Admin → Users for approval. Admin → App settings → Email & Auth
  can switch registration to **closed**.
- Admins manage accounts in Admin → Users: approve/enable/disable, set role, reset
  password, update email, or unlink OIDC. The last active admin can't be demoted or
  disabled (409).
- All users share the Z-Library **Account Pool**'s combined daily download limit
  (per-source workers with per-user round-robin claiming).

### Z-Library admin (Admin → Z-Library)

Pool-wide daily quota display, multi-account management (add, edit, verify,
reorder), an account picker for each account's **download history** (one click
re-queues any item) and **My library** (`/eapi/user/book/saved`), plus the
pool's **usage ledger** — admin-only.

### Notes

- The server is plain HTTP — put a TLS reverse proxy (e.g. Caddy) in front for anything
  beyond a trusted LAN (OPDS/reader apps use basic auth).
- Healthcheck is built into the image; `docker ps` shows `healthy` once up.
- Prefer the named volume (compose default). Bind-mounting a host dir instead? On
  Linux, pre-create it with the right owner or the container (uid 1000) can't write:
  `mkdir -p data && sudo chown 1000:1000 data`
- Pulling from a private package? `docker login ghcr.io` with a GitHub PAT (read:packages),
  or flip the package to public in the GitHub UI (Package settings → visibility).

## Local development (macOS)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
scripts/serve.sh &                      # binds 127.0.0.1:8480 (keepalive, auto-restarts)
HOST=0.0.0.0 scripts/serve.sh &         # or LAN-exposed for iPhone/iPad testing
# open http://localhost:8480
# stop:  kill $(cat data/serve.pid)
```

`scripts/serve.sh` must be started from a Terminal context: macOS TCC denies
launchd-spawned processes access to `/Volumes`, so a LaunchAgent cannot run this
repo (verified: launchd children get `getcwd: Operation not permitted`). After a
reboot, start it again — or ask the agent to.

⚠️ The server is plain HTTP. On `HOST=0.0.0.0` — including OPDS basic auth —
credentials cross the LAN in cleartext; fine for a trusted home LAN, use a TLS
reverse proxy (e.g. Caddy) for anything wider.

## Data (migration-ready)

All state lives in `data/` (gitignored): `ebook.db` (+WAL), content-addressed
`books/`, `covers/`, `linearized/`, `fonts/`, `ingest/`, `tmp/`. To migrate to
a remote server later, Docker-mount this one folder as a volume — nothing else
needs copying.

### Optional env

| Var | Purpose |
|---|---|
| `BOOKPLATE_ADMIN_USER` | Bootstrap admin username (default `admin`) — only used while the users table is empty |
| `BOOKPLATE_ADMIN_PASS` | Bootstrap admin password — if unset, generated (logged + `data/initial_admin_password`) |
| `BOOKPLATE_DATA_DIR` | Data directory override (tests, non-default volume mounts) |
| `BOOKPLATE_MCP_MAX_UPLOAD_MB` | Max upload size for MCP `upload_book` (default `50`) |

Z-Library / LibGen / AI / TTS / SMTP / OIDC / Hardcover settings are configured
in **Admin → App settings** (or **Admin → Z-Library**) after first login, no
restart needed. Z-Library uses the `zlib` CLI (EAPI mobile-app API, auto-solves
the DiamWall proof-of-work that walls raw HTTP clients); the app auto-logins
from the configured account and re-logins when a session expires.

```bash
brew install heartleo/tap/zlib
zlib doctor --eapi                        # pick a 'healthy' domain (e.g. z-lib.gd)
zlib login --eapi --email you@x --password ... --domain https://z-lib.gd
```

If the configured mirror dies later, the app re-runs `zlib doctor --eapi`, retries
login on a different healthy domain, and remembers it in Admin → Z-Library.

### LibGen (Library Genesis — no account required)

Bookplate ships with a pluggable book-source registry (`app/sources/`) supporting
Z-Library and **LibGen** (`libgen.li`-family mirrors). LibGen requires no account,
API key, or daily quota and is enabled by default.

- Manage **Enabled** and the comma-separated **Mirrors** list in **Admin → App settings → Sources & AI**.
- Use **Test mirrors** to check reachability and latency.
- Search automatically queries books, fiction, and comics, filters to Bookplate's
  supported reader formats, and fails over to the next mirror on timeout/block.
- Downloads resolve `ads.php` → `get.php` with SSRF-pinned hops, MD5 verification,
  and cross-source `"On shelf ✓"` detection via `books.md5` and shelf matching.

Add keys via **Admin → App settings** — no restart needed.

## Test

Use `scripts/check.sh` to run lint, JS syntax checks, unit suites, isolated e2e
tests, and headless Chrome smoke checks:

```bash
bash scripts/check.sh                     # ruff + node --check + all Node & Python unit suites
bash scripts/check.sh --lint-only         # fast ruff + JS syntax check
bash scripts/check.sh --only scripts/test_zlibrary.py scripts/test_ai_ui.mjs
bash scripts/check.sh --e2e               # isolated selftest.py against temp BOOKPLATE_DATA_DIR
bash scripts/check.sh --browser           # headless Chrome smoke_browser.py
```

The e2e suite runs two ways: on a **fresh database** (CI) it signs in with the
bootstrap admin (pass `BOOKPLATE_ADMIN_PASS` to the container, or let the runner
read `data/initial_admin_password`); on a **populated server** set
`SELFTEST_ADMIN_USER` / `SELFTEST_ADMIN_PASS` to an existing admin so the suite
can approve its test users. In both modes registrations land as *pending* and
the suite approves them via the admin API.

## iPhone / iPad

- Browser: works in Safari (reader, upload, search, offline PWA reading).
- Native reader apps (KyBook 3, MapleRead, Yomu, Thorium): add OPDS catalog
  `http://<host>:8480/opds` (1.2) or `/opds/v2` (2.0) with your username +
  password or a `bp_` API token (HTTP basic auth — cleartext over plain HTTP,
  see the warning above).

## Layout

- `app/` — FastAPI backend & transport-agnostic domain modules: `db.py`
  (SQLite+FTS5, migrations), `auth.py` (JWT + roles + API tokens), `oidc.py`,
  `settings.py`, `storage.py` (SHA-256 store), `assets.py` (dynamic `?v=`
  stamping & SW shell injection), `library.py`, `collections.py`, `sharing.py`,
  `ingestion.py`, `ingest_watch.py`, `metadata.py`, `epub_tools.py`,
  `download_queue.py`, `kindle.py`, `kobo.py`, `notebook.py`,
  `reading_activity.py`, `shelf_matcher.py`, `broadcast.py`, `hardcover.py`,
  `ai.py`, `mcp_server.py` (90 tools), `opds.py`, `webfetch.py`, `services.py`,
  `main.py`
- `app/routers/` — HTTP route modules (`broadcast`, `goals`, `journal`, `kobo`,
  `koreader`, `metadata_tools`, `notebook`, `opds`, `ops`, `reader_tools`,
  `sharing`, `smart_shelves`)
- `app/sources/` — pluggable Book Source registry (`__init__.py`, `zlibrary.py`,
  `libgen.py`)
- `web/` — vanilla ESM SPA (`index.html`, `app.js`, `app.css`, `reader.html`,
  `reader.js`, `docs.html`, `sw.js`) + vendored `foliate-js` (no build step)
- `web/js/` — frontend domain & helper modules (`ai_assistant`, `book_store`,
  `client_transport`, `download_queue`, `markdown`, `notebook`,
  `offline_book_cache`, `quote_card`, `reader_format`, `reader_progress`,
  `utils`)
- `scripts/` — `check.sh` (lint/unit/e2e/browser runner), `serve.sh` (local
  keepalive server), `selftest.py`, `smoke_browser.py`, `test_*.py` &
  `test_*.mjs` suites, `capture_shots.py` (`--demo-features` regenerates all 14
  isolated showcase README screenshots via headless Chrome)
- `docs/images/` — README screenshots
- `data/` — SQLite DB, content-addressed book files, covers, fonts, ingest
  folder (gitignored)
