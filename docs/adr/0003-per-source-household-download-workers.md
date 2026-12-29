# Execute the Download Queue with independent per-source household workers

Bookplate's **Download Queue** tracks jobs per user while fetching from both quota-free **Book Sources** (LibGen) and quota-limited **Account Pools** (Z-Library). We decided to run one independent household worker per **Book Source**, using per-user round-robin scheduling on quota-limited sources, rather than a single global FIFO worker or isolated per-user workers.

## Considered Options

- **Single global FIFO worker:** Simplifies concurrency, but allows a slow large download from a quota-free source to block every job on quota-limited sources and lets one user's bulk queue starve the rest of the household.
- **Isolated per-user workers with hard daily caps:** Guarantees strict isolation, but duplicates retry/backoff orchestration and splits accounting across a shared **Account Pool** whose daily limit is enforced upstream per account.

## Consequences

- Slow LibGen transfers never block Z-Library downloads (and vice versa).
- Round-robin claiming prevents one user from monopolizing daily **Account Pool** quota without needing hard per-user caps upfront (hard caps remain an optional future enhancement).
- Job records remain owned by and visible to the requesting user, while execution coordination stays centralized per **Book Source**.
