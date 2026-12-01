# transaction.engine status

Checkpoint of work in progress. Newly developed software; no production use. Evidence only.

## How to run tests

    python3 -m venv .venv && . .venv/bin/activate
    pip install -e . pytest hypothesis coverage
    pytest -o addopts="" -q                       # full suite, about 3 minutes on 2 shared cores
    python tools/gen_docs.py --check              # generated reference docs match the code
    HYPOTHESIS_PROFILE=thorough pytest tests/test_properties.py
    FUZZ_EXAMPLES=4000 FUZZ_NO_SHRINK=1 pytest tests/test_fuzz.py -k sequences   # deeper engine fuzzing
    KILL_COUNT=6000 pytest tests/test_kill.py     # heavier SIGKILL runs (about 4 minutes)
    BITFLIP_ALL=1 pytest tests/test_fuzz.py -k bit_flip   # every byte offset instead of a sample

Last full run at this checkpoint: 319 passed, 0 failed, 176 s. Python 3.13, runtime has no third-party dependencies.
Size: about 5,900 lines under src/txengine, about 4,500 lines under tests (physical lines, unfiltered).
Coverage has NOT been measured yet. Benchmarks have NOT been run.

## Implemented and verified (tests)

Earlier checkpoint (235 tests): money and FX, segmented WAL, state machines, ledger, transactions, payments and outbox, settlement and disputes, recovery and migration, HTTP service, security regressions, stateful hypothesis machine (test_money, test_wal, test_fsm, test_ledger, test_txn, test_payments, test_settlement, test_disputes, test_recovery, test_migration, test_api, test_security, test_properties).

Added in this checkpoint:
- Crash injection at every fault point of a full lifecycle workload (298 hits: WAL append begin, partial, written, fsync, synced, done; segment creation; store append; checkpoint temp, rename, prune): recovery lands on the exact commit boundary, torn tail truncated only for partial writes, no stray temp files, retrying the interrupted command converges to the same hash-chain head as the crash-free run. Plus hypothesis-driven random scripts with a random crash hit (test_crash).
- Crash safety of backup and restore (built in a scratch directory and renamed): crash at each stage leaves no half-written destination, retry succeeds (test_crash).
- Power-loss simulation after every commit with six degradations of the unsynced tail (lose all, keep a third, two thirds, all, zero filled, garbage), for fsync always and batch: recovered head is a real commit boundary, never older than the last fsync; with always, no acknowledged commit is lost (test_powerloss).
- Real SIGKILL: random-moment kill cycles and self-kill at 13 named boundaries, each followed by recovery, verification, check that every acknowledged operation is present, resume, and final head equal to an uninterrupted run (test_kill, killworker).
- Real-thread concurrency: 8-thread racing writers whose commit order, replayed serially on a fresh engine, yields an identical hash chain; double-spend race with exactly one winner; same idempotency key from 16 threads; optimistic version conflicts; holds never over-reserve; readers always see conserved and balanced snapshots; payments, pump and settlement in parallel (test_concurrency). Mutation check: removing the commit lock fails these tests.
- Deterministic interleaving explorer: 570 exhaustive command-level schedules over four scenarios with oracle checks after every step and reproducibility checks (test_interleavings, interleave.py).
- Fuzzing: hypothesis command sequences with hostile arguments against 38 engine commands (a rejected command must leave state unchanged and only the documented error taxonomy may escape; 4000 examples run once, 300 by default); raw HTTP fuzz; parser, canonical encoding and WAL scanner fuzz; journal mutation (every field of every event, drop, reorder, duplicate records) always refused; bit-flip sweep (sample by default) always refused or recovered to a committed prefix (test_fuzz).
- Stateless hypothesis ledger properties: balanced journals stay balanced, unbalanced variants rejected without trace, no negative balances, resubmission adds no second effect, reversals preserve history and the journal is append-only, replay reproduces live state and every historical prefix (test_ledger_properties).
- Large seeded dataset (about 43,600 events by default): reproducible across processes and hash seeds, full verification, checkpoint-assisted recovery equals full replay, organisation isolation (test_scale).
- Generated reference docs in docs/generated (state machines with mermaid, API routes, errors, permissions, state model) from tools/gen_docs.py; --check passes.

## Defects found and fixed (each with a regression test)

Earlier: D-001 trailing newline accepted by `$` patterns; D-002 velocity index differed live versus recovery; D-003 partial remainder emitted an illegal second exception transition, and journaling before apply; D-004 spurious fee mismatch on partial settlement; D-005 failed open left the directory lock held.
This checkpoint:
- D-006 a crash inside an atomic write left `.tmp-*` files forever; now removed on open (found by the crash sweep).
- D-007 `check_invariants` and `verify` falsely reported a defect for an account in a currency with no postings (found by engine fuzzing).
- D-008 a duplicated journal record was silently skipped on replay; now refused as corruption (found by journal mutation).
- D-009 wrong-typed arguments reached planners and raised TypeError, KeyError or ValueError; all public Engine methods now validate (argcheck.py) and only TxError escapes (found by fuzzing).
- D-010 backup and restore wrote into the destination in place, so a crash or failure left a half-built directory that could open as empty data; now staged and renamed.
- D-011 seeded synthetic datasets were not reproducible because bootstrap tokens were random; synth now injects a seeded token source (synthetic data only).

## Partial

- Losing the final journal record (or a bit flip inside it) is indistinguishable from an unwritten command and recovers to the previous commit boundary with truncated_bytes reported; detecting tail deletion needs an externally anchored head hash (documented behaviour, not yet in LIMITATIONS.md because that file does not exist).
- Subprocess code (killworker) is not included in coverage; coverage itself is unmeasured.
- Journal is never pruned; checkpoints only bound recovery time.
- Benchmarks directory, deploy directory and .github/workflows are empty directories.

## Not started

- Coverage measurement (line and branch, target 85 percent, report the real figure) and gap closure.
- Benchmarks under bench/ with environment capture and BENCHMARKS.md.
- Docs: README (pyproject references README.md which does not exist), ARCHITECTURE, DEVELOPMENT, OPERATIONS, SECURITY with threat model, TESTING, LIMITATIONS, CHANGELOG, ADRs, API guide, troubleshooting, DEPENDENCIES.md, DOSSIER.md.
- tools/measure.py (source lines, complexity, duplication, test counts, git history, licence findings).
- Dockerfile, docker-compose.yml, GitHub Actions CI (docker cannot be run here), requirements.lock with hashes, SBOM.
- A tests/test_docs.py that runs `tools/gen_docs.py --check` and scans the tree for em dashes and attribution strings.
- Final acceptance review.

## Next steps in order

1. Coverage with branch measurement (`coverage run -m pytest`, then `coverage report`), close critical-path gaps.
2. Benchmarks with fixed seeds and environment JSON; BENCHMARKS.md from real output.
3. tools/measure.py, then docs set, ADRs, README, LIMITATIONS, DEPENDENCIES, SBOM, lockfile.
4. Dockerfile, compose, CI workflow; docs and hygiene test.
5. DOSSIER.md from measured values only; final full run and acceptance review.
