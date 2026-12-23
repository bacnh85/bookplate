# Deepen Z-Library Module & Account Pool Behind Book Source

**Status:** resolved

## Problem Statement

Z-Library integration is horizontally shredded across four separate backend modules plus helper functions inside the main application entrypoint. The Z-Library **Book Source** adapter is a shallow pass-through whose search method is overwritten at import time and whose download method is bypassed completely by the **Download Queue** worker. Account context is reconstructed in five places, session state relies on ambient process-wide globals and circular deferred imports, dual code paths persist for a retired host-session fallback, and the Z-Library test suites rely on 74 private monkeypatches that couple tightly to internal structure.

## Solution

Collapse Z-Library **Account Pool** management, round-robin rotation, quota cache and usage ledger, CLI session lifecycle with mirror auto-heal, EAPI probing (My Library and Booklists), startup quota polling, and **Book Source** search/download into one deep Z-Library module behind an explicit internal CLI and EAPI transport seam. Add a typed quota-exhaustion error and shared size parser to the **Book Source** seam so the **Download Queue** worker dispatches uniformly across all **Book Sources** with zero Z-Library special cases, drop the retired host-session fallback, and replace the legacy private monkeypatch tests with interface-level behavioral tests.

## User Stories

1. As a reader browsing the **Book Store**, I want Z-Library search to execute through the standard **Book Source** interface using the **Account Pool** without import-time hooks or ambient globals.
2. As a reader browsing the **Book Store** when one pooled Z-Library account has broken credentials or an expired session, I want search to automatically fail over to the next enabled account in the **Account Pool** so that one broken account does not take down search.
3. As a reader downloading a Z-Library book via the **Download Queue**, I want the **Account Pool** to rotate round-robin across enabled accounts with remaining daily quota, decrement cached quota on success, and log the download event in the usage ledger.
4. As a reader whose **Account Pool** hits a quota-shaped download failure (including dry-account responses with no file link), I want the download to rotate automatically to the next pooled account rather than failing immediately.
5. As a reader when every enabled account in the **Account Pool** is exhausted, I want the **Download Queue** job to pause in a quota-waiting state until the earliest reset timestamp through the generic **Book Source** quota-exhaustion contract.
6. As a reader checking remaining daily downloads when no Z-Library account is configured, I want the quota summary endpoint to return a clean zero-account aggregate rather than failing with a server error.
7. As an administrator managing the **Account Pool**, I want to list, add, update, delete, and verify pooled Z-Library accounts while keeping passwords off responses and invalidating cached sessions whenever credentials or mirrors change.
8. As an administrator when a pooled account's mirror rejects login, I want Z-Library to probe healthy mirrors via doctor auto-heal, retry login once on a healthy mirror, and persist the recovered mirror on that account.
9. As an administrator inspecting Z-Library download history, saved library, booklists, or live limits, I want explicit live probes to use the requested or first enabled pooled account and fail clearly with a service-unavailable error when the **Account Pool** is empty.
10. As an administrator running the server continuously, I want the background quota poller to warm stale **Account Pool** entries periodically without spawning redundant CLI calls for fresh entries.
11. As a maintainer running tests, I want Z-Library behavior — rotation, cooldown, mirror auto-heal, search failover, EAPI probing, and generic worker quota handling — verified through public interfaces using an in-memory transport adapter and temporary SQLite database, with zero private monkeypatches.

## Implementation Decisions

- **Uniform Book Source seam**: Add a typed quota-exhaustion error carrying an optional reset timestamp and move the shared size-string parser onto the **Book Source** seam. Keep the **Book Source** download interface minimal and unchanged across all sources, logging the downloaded filename (falling back to the book identifier) in the usage ledger.
- **Generic download worker dispatch**: Remove the Z-Library branch, dedicated download helper, and internal stop-job exception from the **Download Queue** worker so every **Book Source** dispatches through the same adapter download call and quota-exhaustion handler.
- **Single deep Z-Library module**: Consolidate **Account Pool** persistence, round-robin selection, quota caching, usage ledgering, CLI session handling, mirror auto-heal, EAPI probing (My Library and Booklists), quota polling, and **Book Source** search/download into one cohesive Z-Library module, deleting the three separate legacy top-level Z-Library files and removing the import-time search override hook.
- **Pool-only execution model**: Drop the dual host-session fallback path so all Z-Library operations execute exclusively against configured **Account Pool** accounts (retaining one-time startup migration from legacy settings/environment variables). When the pool is empty, the aggregate quota summary returns an empty zero-total aggregate (HTTP 200), while explicit single-account live admin probes fail cleanly (HTTP 503).
- **Search failover**: On account or authentication failures during search, automatically fail over to the next enabled account in the **Account Pool** while still surfacing mirror or network failures immediately after doctor auto-heal.
- **Explicit internal transport seam**: Pass account context explicitly on every call instead of relying on ambient module globals or context variables. Define an internal CLI and EAPI transport seam with two real adapters: the production CLI subprocess plus HTTP client adapter, and a lightweight in-memory fake transport adapter for tests. Serialize CLI invocations behind a single module-owned pool lock.

## Testing Decisions

- **Replace, don't layer**: Once behavioral tests at the deepened Z-Library interface and generic **Download Queue** worker cover all behaviors, delete the legacy monkeypatch-heavy tests that patch internal globals, session paths, and private helpers.
- **Test seams**:
  - **Internal transport seam**: Inject an in-memory fake CLI and EAPI transport adapter into the deepened Z-Library module, paired with a real temporary SQLite database and temporary session directory.
  - **Book Source seam**: Test the **Download Queue** worker's quota-exhaustion handling by registering or injecting a fake **Book Source** that raises the typed quota-exhaustion error.
- **Behaviors verified**: Account Pool CRUD, legacy settings seeding, round-robin selection skipping disabled/exhausted accounts, quota snapshot transitions (first snapshot, exhausted, daily reset, remaining increase), mirror doctor auto-heal and persistence, session re-login on domain change or auth failure, search failover across accounts, download rotation and pool exhaustion raising quota-exhausted with earliest reset time, EAPI endpoint discovery with single re-login retry, empty-pool aggregate vs. live-probe 503 behavior, and quota poller TTL skipping.
- **Prior art**: Existing Python unittest suites using isolated temporary SQLite databases and FastAPI test clients.

## Out of Scope

- Changing the LibGen **Book Source** internals or adding new **Book Sources**.
- Refactoring other non-Z-Library routes in the main application module (tracked separately).
- Implementing Z-Library saved-library write mutations (add/remove) or changing EAPI discovery semantics.
- Changing database schema for **Account Pool** or usage ledger tables.

## Further Notes

- Canonical domain terms (**Book Source**, **Book Store**, **Download Queue**, **Account Pool**) are recorded in the project glossary.
