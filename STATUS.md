# transaction.engine status

Checkpoint of work in progress. Newly developed software; no production use. Evidence only.

## How to run tests

    python3 -m venv .venv && . .venv/bin/activate
    pip install -e . pytest hypothesis coverage
    pytest -o addopts="" -q                     # full suite
    HYPOTHESIS_PROFILE=thorough pytest tests/test_properties.py

Last full run: 235 passed, 0 failed, about 16 s on 2 cores. Python 3.13, runtime has no third-party dependencies.
Size at this checkpoint: about 5,300 lines under src/txengine, about 2,550 lines under tests.
Coverage has NOT been measured yet.

## Implemented and verified (by tests listed)

- Fixed-precision money, FX with exact rationals and half-even rounding, largest-remainder allocation, static no-float check (test_money).
- Segmented WAL: length-prefixed, CRC-32 records, torn-tail truncation at every byte offset, bit-flip detection, mid-log corruption refusal, ENOSPC rollback, fsync failure poisoning (test_wal).
- Explicit state machines for transaction, batch, exception, dispute, period, hold; exhaustive illegal-transition checks (test_fsm).
- Double-entry ledger: immutable entries, hierarchies, multi-currency with FX rate records, holds, available and pending balances, periods with close, reversals as new entries, as-of balances, optimistic versions (test_ledger).
- Transactions: idempotency with fingerprint conflict detection, approvals with dual control, policy limits and velocity, scheduling, expiry, reversal, org isolation (test_txn).
- Payments: provider processor with unknown-outcome handling, failover only when not processed, outbox at-least-once delivery, hold and capture (test_payments).
- Settlement: batches, matcher with tolerance and ambiguity detection, partial settlement, exceptions with actions, returned items, reconciliation report (test_settlement). Disputes (test_disputes).
- Recovery: checkpoints, hash-chained events with optional HMAC key, tamper detection, backup, restore, point-in-time restore, apply-before-write commit path, audit trail and transaction reconstruction (test_recovery).
- Schema migration v1 to v2 on a committed v1 fixture, journal bytes untouched (test_migration).
- HTTP service with token auth, org isolation, throttling, limits, health, metrics, structured logs, graceful shutdown; CLI; seeded synthetic generator; security regression tests (test_api, test_security).
- Stateful hypothesis machine for balanced journals, conservation, duplicates, reversals, holds, payments with provider faults, settlement, restarts (test_properties; uncommitted until this commit).

## Defects found and fixed so far (each has a regression test)

- D-001 identifier, key, date and amount patterns used `$` and accepted a trailing newline.
- D-002 velocity index differed between live apply and recovery.
- D-003 accepting a partial remainder emitted a second exception transition (illegal); also exposed that events were journaled before apply, so commit now applies first and rebuilds state on failure.
- D-004 spurious fee mismatch on partial settlement; fee now compared cumulatively.
- D-005 failed open left the directory lock held.

## Partial

- test_security input-hardening oversize case tolerates a connection reset as a refusal (server does not drain oversized bodies).
- Journal is never pruned; checkpoints only bound recovery time.
- Unsynced writes are not modelled by a power-loss simulator, only by truncation tests.

## Not started

- Crash injection at every WAL boundary with final-digest equality after idempotent retry; SIGKILL of a real process; bit-flip sweep at engine level.
- Real-thread concurrency tests and the exhaustive deterministic interleaving simulator.
- API fuzzing (hypothesis over engine and raw HTTP), parser and event-mutation fuzzing.
- Large seeded dataset tests and reproducibility check across runs.
- Coverage measurement (line and branch) and gap closure toward 85 percent.
- Benchmarks under bench/ with environment JSON; BENCHMARKS.md.
- Docs: README, ARCHITECTURE (mermaid, generated from fsm.py), DEVELOPMENT, OPERATIONS, SECURITY with threat model, TESTING, LIMITATIONS, CHANGELOG, ADRs, API reference, data model, troubleshooting, DOSSIER.md and tools/ measurement script.
- Dockerfile, docker-compose.yml, GitHub Actions CI (docker cannot be run here), requirements.lock with hashes, dependency and licence inventory, SBOM.

## Next steps in order

1. Crash-injection suite (boundary kill, retry equals crash-free digest), then SIGKILL test.
2. Concurrency tests and interleaving simulator.
3. Fuzz tests and large seeded dataset tests.
4. Run coverage with branch measurement; close critical-path gaps.
5. Benchmarks with fixed seeds and environment capture.
6. Docs, ADRs, lockfile, licence inventory, deployment files, CI, DOSSIER.md.
7. Final full run and acceptance review.
