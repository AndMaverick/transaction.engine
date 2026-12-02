# Technical dossier: transaction.engine 0.1.0

Prepared for independent engineering review. Every figure is measured from the repository at the commit named in `STATUS.md`, or is stated to be unmeasured. Nothing here is a claim about production use: there has been none.

## 1. Purpose and operational use cases

transaction.engine is a double-entry ledger with a payment transaction lifecycle on top of a verified, crash-safe, hash-chained journal. It is designed for a system of record for balances and money movement where the questions that matter are "can every balance be recomputed from immutable history" and "what exactly happened after a crash".

Use cases the implementation supports and the tests exercise:

- Multi-organisation ledgers with immutable balanced entries, accounting periods, holds, restrictions, overdraft limits, reversals and FX entries.
- Idempotent transfers and payments with risk policy, maker-checker approval, scheduling and expiry.
- Payment dispatch through a transactional outbox to provider adapters (simulated only), with unknown-outcome handling.
- Settlement batching, provider-report reconciliation with tolerance matching, exception workflow, disputes with reserve and chargeback.
- Audit: per-entity trails, transaction history reconstruction, balances and state as of any journal sequence, backup, point-in-time restore, offline verification.

Not use cases: processing real payments (no real provider integration exists), regulated custody, multi-node availability. See section 12.

## 2. Languages and architectural components

Python 3.13, standard library only at runtime. Shell (quick start, CI), YAML (CI, compose), Dockerfile, systemd unit, JSON (SBOM, benchmark results), Markdown and Mermaid (documentation).

Components (module map and diagrams in `docs/ARCHITECTURE.md`): engine facade with single commit lock; pure decision modules (ledger, transactions, risk, routing, settlement, reconciliation, disputes); state projection and state-machine tables; event envelope and hash chain; segmented WAL and store (checkpoints, recovery, backup, restore, migration); integrity verification; authorisation; HTTP service and CLI; simulated providers and a seeded synthetic data generator.

## 3. Size: application and tests measured separately

Counted by `tools/measure.py` at this checkpoint (definitions in its docstring; physical lines include blanks and comments, code lines exclude blanks, comments and docstrings).

| Tree | Files | Physical lines | Code lines | Classes | Functions and methods | Test functions |
|---|---|---|---|---|---|---|
| Application `src/txengine` (Round IV recount: 5,640 physical lines; other columns not recounted) | 30 | 5,560 | 4,378 | 61 | 460 (216 are methods) | 0 |
| Tests `tests` (Round IV recount: 36 files, 6,371 physical lines; other columns not recounted) | 34 | 5,896 | 4,811 | 16 | 442 | 248 (423 test cases after parametrisation) |
| Benchmark `bench` | 1 | 761 | 647 | 2 | 27 | 0 |
| Tools `tools` | 3 | 437 | 342 | 0 | 22 | 0 |

Application modules: 30 Python files (29 modules plus `__init__`). Application cyclomatic-style complexity (decision points per function): mean 3.66, median 2, maximum 62 (`integrity.invariants`, a single linear checker of every invariant), 17 functions above 15, the next largest being `txn.normalise` (43), `reconcile.match` (30), `routing.validate_routing` (29) and `settlement.apply_report` (25). Duplicated 6-line windows: 0.0 percent in the application, 0.17 percent in tests. The largest application files are `engine.py` (751 lines), `api.py` (601), `store.py` (422), `state.py` (416) and `txn.py` (384).

## 4. Testing methodology and results

Methodology and the claim-by-claim table are in `docs/TESTING.md`: unit and property tests, stateful hypothesis machines, exhaustive small-scope interleaving exploration, deterministic crash injection at every fault point, power-loss simulation, real SIGKILL tests, real-thread concurrency tests with a mutation check, fuzzing of commands, HTTP, parsers and the WAL scanner, journal mutation and bit-flip sweeps, mutation tests of the invariant checker, a large seeded dataset, and execution of the documented quick start.

Results (details and exact figures of the acceptance run are in `STATUS.md`): 479 test cases at the Round IV checkpoint (423 at Round III; 479 passed under coverage in 438.8 s). At the previous checkpoint 319 tests passed. In this round the first full run after adding tests (under coverage) passed 414 of 415 executed (the 8 documentation-hygiene tests were run separately); the one failure was a statistical guard in `test_fuzz` (D-015, fixed). The final acceptance run is recorded in `STATUS.md`.

## 5. Coverage

Round IV rerun (coverage.py 7.18.0, branch, one full run of 479 tests): 4,212 statements with 102 missed, 1,370 branches with 88 partial, 97 percent combined; `docs/coverage-report.txt`. Round III run:  4,056 of 4,159 statements (97.5 percent), 1,253 of 1,344 branches (93.2 percent), 96.5 percent combined. Per-module report: `docs/coverage-report.txt`. Before this round: 89.1 percent statements, 83.9 percent branches, 87.8 percent combined. The unexecuted remainder and the limits of the measure are described in `docs/TESTING.md`. Not counted: code that runs only in SIGKILLed processes.

## 6. Benchmarks and hardware conditions

Recorded in `bench/results/2026-12-01-default.json` and presented with conditions in `docs/BENCHMARKS.md`. Environment: 2 logical CPUs (Intel Xeon 2.30 GHz) virtual machine, 8,023 MB RAM, working filesystem reported as ext2/ext3 family by the probe, virtual block device, CPython 3.13.18, shared with four other build jobs (load average 3.3 to 4.4 on 2 CPUs). Headline measurements from that run (wall-clock varied up to three times between executions on the shared machine):

- Sequential transfers: 2,124 per second with `fsync=always` (p50 0.40 ms, p99 1.34 ms); 3,982 per second batch; 3,674 (always) to 4,949 (batch) per CPU-second.
- Eight-thread concurrent submission: 4,710 to 6,273 per second across 1 to 8 threads (up to 6,451 per CPU-second), no scaling beyond one thread (single commit lock), with exactly-once verified under shared keys.
- Settlement of 3,000 payments: submit 5,521 per second, pump 2,890 per second, batch reconcile 4,551 items per second with 888 scripted exceptions, report agrees with the ledger.
- Journal: 549.8 bytes per event; offline verification 9,860 events per second (7.17 s for 70,693 events); checkpoint 27.3 MB; restore verified equal to source.
- Recovery: 69,860 events replayed in 2.79 s with no checkpoint, 0.89 s with checkpoints; three real SIGKILL rounds each recovered every acknowledged commit.
- Memory: 2.2 to 2.5 KB resident per journal event.

The accounting invariants (balances recomputed from entries, zero-sum trial balance, conservation of wallet totals, full journal verification) were checked during and after every workload; a violation aborts the run.

## 7. Defects discovered and corrected

Each has a regression test. IDs D-001 to D-011 are from earlier rounds (`STATUS.md` history and `CHANGELOG.md`).

| ID | Defect | Round |
|---|---|---|
| D-001 | A trailing newline was accepted where `$` anchored identifier patterns were used | I |
| D-002 | The velocity index differed between live state and recovery | I |
| D-003 | A partial remainder emitted an illegal second exception transition; journaling happened before apply | I |
| D-004 | Spurious fee mismatch on partial settlement | I |
| D-005 | A failed open left the directory lock held | I |
| D-006 | A crash inside an atomic write left `.tmp-*` files forever | II |
| D-007 | `check_invariants` and `verify` falsely reported a defect for an account in a currency with no postings | II |
| D-008 | A duplicated journal record was silently skipped on replay | II |
| D-009 | Wrong-typed arguments raised TypeError, KeyError or ValueError from planners | II |
| D-010 | Backup and restore wrote into the destination in place; a crash left a half-built directory that could open as empty data | II |
| D-011 | Seeded synthetic datasets were not reproducible because bootstrap tokens were random | II |
| D-012 | `txe audit` opened the WAL for writing, truncating a torn tail and able to race a live writer | III |
| D-013 | Generated error reference showed the Python base-class text for most codes | III |
| D-014 | A checksum-valid journal record whose payload was a list of non-objects escaped recovery as a TypeError rather than a CorruptionError | `test_store_gaps` | III |
| D-015 | A statistical guard in `test_fuzz` required at least 8 distinct rejection codes; the count is random (observed 7 to 11) and the guard failed a full run. Replaced by a margin below the observed minimum plus a requirement that business-rule refusals were reached | III |
| D-016 | Ambiguous HTTP framing (Content-Length with Transfer-Encoding, duplicate Content-Length, headers dropped after a malformed line): request smuggling risk behind a proxy. High | IV |
| D-017 | Body of a request refused before reading was parsed as the next request on a persistent connection. High | IV |
| D-018 | Non-ASCII digit or over-long Content-Length gave HTTP 500. Medium | IV |
| D-019 | Malformed request target or more than 20 query fields gave HTTP 500. Low | IV |
| D-020 | A transfer with an open or lost dispute could be reversed, refunding the payer twice. High | IV |
| D-021 | Retry of an accepted submission failed after an account it names was closed. Medium | IV |
| D-022 | `MAX_MINOR` not enforced on entry lines, holds and fees; a tenant could make checkpoints, `head()` and `verify` fail for all. High | IV |
| D-023 | Settlement report line without amount raised KeyError (HTTP 500). Low | IV |
| D-024 | Failed automatic checkpoint reported a durable commit as failed. Medium | IV |
| D-025 | Amounts, rates and dates accepted non-ASCII digits. Low | IV |

Round III found no defect in balance, settlement or reconciliation arithmetic; the coverage-driven tests passed on their first execution for those paths. That is a result, and the reader should weigh it as such rather than as proof of absence.

## 8. Security verification performed

Round IV: independent review with raw-socket HTTP probes, concurrency probes, bandit (0 high, 0 medium, 3 low), ruff, mypy, pip-audit (no known vulnerabilities in the lock) and a secret scan; 10 defects found and fixed, 6 findings documented. Full account in `docs/REVIEW.md`. The rest of this section is the Round III record.

Role matrix over HTTP; token lifecycle (missing, malformed, unknown, revoked, expired, disabled principal); cross-organisation access and revocation; privilege-escalation attempts; platform administrator separation of duties; idempotency attacks and a 16-thread same-key race; failed-authentication throttling; input hardening (size, type, floats, duplicate keys, unknown fields, chunked bodies); secrets not stored in the journal; error responses not leaking internals; engine command fuzzing with hostile arguments; raw HTTP fuzzing; journal tamper tests (every field of every event, drop, reorder, duplicate, bit flips). Model and limits: `docs/SECURITY.md`. Not performed: static analysis, linting, dependency vulnerability audit (no runtime dependencies exist), penetration testing, independent review, TLS or encryption at rest (not implemented).

## 9. External dependencies and licences

Runtime: none (verified by import scan, `tools/measure.py`). Development tooling, pinned with hashes: pytest 9.2.0 (MIT), pluggy 1.7.0 (MIT), iniconfig 2.3.1 (MIT), packaging 26.4 (Apache-2.0 OR BSD-2-Clause), Pygments 2.21.0 (BSD-2-Clause), hypothesis 6.170.27 (MPL-2.0), sortedcontainers 2.4.0 (Apache-2.0), coverage 7.18.0 (Apache-2.0). Project licence: proprietary, all rights reserved (AndMaverick LLC). Bill of materials: `sbom.cdx.json` (CycloneDX 1.5). Detail: `docs/DEPENDENCIES.md`.

## 10. Development provenance and engineering history

The repository history is unmodified and is the authoritative record (`git log`). Recorded history at this checkpoint: 14 commits on one branch up to `28c5f0b` (the Round III documentation commit follows), all on 2026-12-01, all carrying one author and committer identity (AndMaverick, the repository owner's configured identity). The first commit is `c8020a2` (13:31 local), the first checkpoint of the second round is `54db114` (18:20), and `ac3b89b` (18:53) closed it. Round III commits follow it.

The software was written in three bounded build rounds of an internal exercise (Round I: ledger core, transaction processing, service; Round II: crash, concurrency and fuzz verification; Round III: measurement and operational completeness). The code and documents were produced by an automated coding agent working under the direction of the owner; the repository records the owner's identity as author by the owner's instruction on attribution, and the agent is not listed as an author. This paragraph, together with the history, is the provenance record. There has been no deployment, no customer, no user, no external contributor and no external review.

Round-by-round change summaries are in `CHANGELOG.md`.

## 11. Verification of this dossier

`tools/measure.py` regenerates the size, complexity, history, import and hygiene figures; `coverage report` regenerates coverage; `python bench/bench.py` regenerates benchmarks; `pytest` regenerates test results. `tests/test_docs.py` fails if a generated document is stale, a link is dead, a placeholder marker or em dash is present, or tool attribution appears anywhere in the tree.

## 12. Known limitations and remaining work

Full list in `docs/LIMITATIONS.md`. The ones a reviewer should weigh first:

1. Simulated providers only; `txe serve` registers none.
2. Single process, single node, all state in memory (2.2 to 2.5 KB per event measured), single commit lock (no throughput scaling with threads), journal never pruned.
3. No TLS, no encryption at rest, bearer tokens only.
4. Tail deletion of the journal is undetectable from the journal alone; an externally stored head hash is required.
5. No online backup through the CLI (service must be stopped), no replication.
6. Image, compose file, systemd unit and CI workflow written but never executed.
7. Benchmarks taken on a shared, oversubscribed two-CPU VM; wall-clock figures vary by up to 3x.
8. One independent code review (Round IV, `docs/REVIEW.md`); no penetration test, TLS or slow-client testing; mypy is not clean (64 errors, unannotated code); Linux and Python 3.13 only.

Remaining work, in no particular priority: online consistent backup; journal archival and pruning; paging or snapshot-only state; a real provider adapter interface exercised against a real or contract-tested provider; dependency-free TLS or a documented proxy reference configuration that has been run; execution of the container and CI configuration; static analysis; benchmarks on dedicated hardware.
