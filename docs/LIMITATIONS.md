# Known limitations

This list is deliberately specific. Each item is either a missing capability, a measured boundary or an area where no verification exists. Nothing in the repository claims the opposite of any entry.

## Scope and maturity

- Newly developed software with no production use, no customers and no independent review. The tests and measurements in this repository are the whole evidential basis.
- Providers are simulations (`providers.py`). No real payment network, card scheme, bank file format or provider API is implemented or tested. `txe serve` registers no provider, so it cannot process payments on its own (see `DEPLOYMENT.md`).
- Supported on Linux with Python 3.13 only. Not run on macOS, Windows (unsupported: `fcntl`) or other Python versions.
- The container image, compose file, systemd unit and CI workflow have not been executed.

## Architecture

- Single process, single data directory, single writer. No replication, clustering, failover or sharding. The journal and state exist on one host.
- All state is held in memory (about 2.7 KB per journal event as measured). There is no paging or eviction.
- One commit lock serialises all commands. Throughput does not increase with threads and one slow fsync delays every caller. Peak measured throughput is in `BENCHMARKS.md`; it is that of a single-threaded Python process.
- The journal is never pruned or compacted. Disk use grows monotonically; checkpoints only bound recovery time. Archived-segment handling exists only as far as recovery tolerating a journal that starts after sequence 1 when a checkpoint covers it; `txe verify` and point-in-time restore require the journal from sequence 1.
- A failed commit (for example an I/O error) rebuilds state from the whole journal and leaves the engine read-only until restart. Recovery cost is proportional to the journal since the last checkpoint.
- Backup through the CLI requires the service to be stopped (the directory lock). There is no online backup route. Volume snapshots are a reasoned alternative, not a tested one.
- `Engine.events` and audit queries scan the journal from the start (O(journal)); there is no secondary index on disk.

## Integrity

- Deleting the final journal record(s) cannot be detected from the journal alone (it is indistinguishable from a command that was never written). Store the head hash outside the host to detect it. A flipped bit inside the final record has the same effect: it is treated as a torn tail and truncated.
- Without an audit key the hash chain does not stop a deliberate rewrite by someone who recomputes it. With a key (HMAC), losing the key makes the journal unusable.
- Whether acknowledged commits survive power loss depends on `fsync` being honoured by the OS, filesystem and hypervisor. The tests simulate power loss by degrading the unsynced tail; they cannot test hardware. The reference benchmark ran on a virtual block device and does not establish host-level durability.
- Read-only CLI commands (`verify`, `audit`) construct a `Store`, which creates empty `wal/` and `checkpoints/` directories and a `meta.json` if pointed at a path that does not exist. A mistyped path yields an empty data directory, not an error.

## Security

- The failed-authentication throttle is keyed by TCP peer, so behind a reverse proxy all callers share one key: rate limit at the proxy. `/readyz` is unauthenticated and reports the global `head_seq`. `events` and audit scans hold the commit lock for the length of the journal scan.
- No TLS, no built-in rate limiting beyond failed authentication, no token rotation workflow, no multi-factor, no external identity integration. Authentication is bearer tokens only.
- Nothing is encrypted at rest.
- Static analysis and a dependency audit were run in Round IV (`REVIEW.md`); no penetration test has been run; there are no third-party runtime dependencies to audit. See `SECURITY.md`.
- `http.server` is single-purpose and thread-per-connection: it is not hardened against slow-client or connection-exhaustion attacks (a per-connection 15 s timeout and a 1 MiB body limit exist).

## Financial scope

- Currencies: a fixed table in `money.py` (minor-unit exponents). No cryptocurrencies, no rounding modes other than half-even.
- FX: two-currency entries against a recorded rate; no triangulation or revaluation.
- No tax, invoicing, interest accrual, statements, multi-entity consolidation or chart-of-accounts templates.
- Reconciliation is by provider reference, then amount within tolerance and date window; there is no fuzzy text matching.
- Disputes are a bookkeeping workflow (reserve, release, chargeback); there is no integration with card scheme timelines.

## Verification boundaries

- Coverage is measured over the in-process test run. Code executed only in subprocesses killed with SIGKILL (the kill-test worker) is not counted. Figures are in `TESTING.md`.
- Concurrency tests use real threads in one process; there is no multi-process contention test beyond the single-writer lock refusal.
- Fuzzing and property tests are sampled (60 examples by default per property in the default profile, more with `HYPOTHESIS_PROFILE=thorough`); they are not exhaustive proofs. The deterministic interleaving explorer is exhaustive only for its four small scenarios.
- Benchmarks were taken on a shared two-CPU virtual machine with other builders running; the load average is recorded with every run and the numbers carry that noise.
