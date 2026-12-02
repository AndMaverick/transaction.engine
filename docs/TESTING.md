# Testing

## Running

```sh
pytest -o addopts="" -q                      # everything: 423 tests, about 3 to 4 minutes on two shared cores
pytest -o addopts="" -q tests/test_closure.py   # a single file
python tools/gen_docs.py --check             # generated reference documents match the code
python tools/gen_sbom.py --check             # SBOM matches requirements.lock

coverage run -m pytest -o addopts="" -q -p no:cacheprovider && coverage combine && coverage report --precision=1

HYPOTHESIS_PROFILE=thorough pytest tests/test_properties.py            # 400 examples per property instead of 60
FUZZ_EXAMPLES=4000 FUZZ_NO_SHRINK=1 pytest tests/test_fuzz.py -k sequences    # deeper engine command fuzzing
KILL_COUNT=6000 pytest tests/test_kill.py                              # heavier SIGKILL runs, about 4 minutes
BITFLIP_ALL=1 pytest tests/test_fuzz.py -k bit_flip                    # every byte offset, not a sample
```

All tests use synthetic data and temporary directories. No test touches the network.

## Methodology

The suite is organised around the claims the software makes, and each claim is attacked from more than one direction.

| Claim | How it is tested | Files |
|---|---|---|
| Money arithmetic is exact | unit and property tests of parsing, formatting, rounding, allocation, FX | `test_money` |
| Journal format is crash-safe | torn writes at every byte, checksum damage, segment rollover, fsync failure poisoning | `test_wal`, `test_recovery` |
| A crash at any point leaves a recoverable, correct state | fault injection at all 298 hit points of a full workload (WAL begin, partial write, fsync, segment creation, store append, checkpoint temp, rename, prune); retry converges to the crash-free head | `test_crash` |
| Power loss loses at most unsynced commits | after every commit, six degradations of the unsynced tail; with `always` nothing acknowledged is lost | `test_powerloss` |
| Real process death is survivable | `SIGKILL` of a writer process at random moments and at 13 named boundaries, then recovery, verification, acknowledged-operation presence and convergence to the uninterrupted head | `test_kill`, `killworker` |
| Commits are serializable | 8 racing threads, commit order replayed serially on a fresh engine gives an identical hash chain; double-spend race with one winner; same idempotency key from 16 threads; a mutation check (remove the lock, tests fail) | `test_concurrency` |
| Every interleaving of small scenarios is correct | exhaustive command-level schedules (570) with oracles after each step | `test_interleavings`, `interleave` |
| The ledger invariants hold for arbitrary operations | stateless hypothesis properties and a stateful rule machine; replay of live state and of every prefix | `test_ledger_properties`, `test_properties` |
| The invariant checker detects wrong books | 20 mutations of a copy of real state, each must be named; drift between memory and journal fails `verify` | `test_invariants_detect` |
| Hostile input cannot corrupt or crash | hypothesis command sequences with hostile arguments against 38 commands (a refused command leaves no trace; only documented errors escape); raw HTTP fuzz; parser, canonical encoding and WAL scanner fuzz; journal mutation of every field of every event; bit-flip sweep | `test_fuzz` |
| Recovery refuses what the journal does not justify | every way a checkpoint can be wrong, checksum-valid but meaningless records, header disagreement, unappliable events, restore manifest mismatch, backup and atomic-write failure cleanup | `test_store_gaps`, `test_recovery`, `test_migration` |
| Payment, settlement and dispute logic | lifecycle, provider faults (timeout before and after processing, errors, declines, unknown outcome, lookup), failover only when definitely not processed, report discrepancies (short, over, missing, duplicate, stripped reference, returned, currency, ambiguous), exception resolution, redelivery | `test_payments`, `test_settlement`, `test_disputes`, `test_closure`, `test_txn` |
| State machines are consistent | tables, reachability, terminal states, documentation generated from them | `test_fsm` |
| Authentication, authorisation and organisation isolation | token states, role matrix over HTTP, cross-organisation access, escalation, throttling, input hardening, error leakage, secrets not journaled | `test_security` |
| The service and CLI work end to end | every route group over HTTP, every `txe` command, graceful shutdown | `test_api`, `test_api_flows`, `test_cli` |
| Large datasets behave | about 43,600 seeded events, reproducible across processes and hash seeds, checkpoint-assisted recovery equals full replay | `test_scale` |
| The documentation is true | the quick start is executed as written; generated documents are checked against the code; links, placeholders, em dashes and attribution strings are scanned | `test_quickstart`, `test_docs` |

Design rules for the tests: an assertion states an observable outcome (a balance, a state, a refusal, a head hash); tests that refuse something also assert that nothing changed; tests that move money also assert the books balance; probabilistic tests print what they reached and guard against fuzzers that only ever hit the first check.

## Results at this checkpoint

| | |
|---|---|
| Tests collected | 423 |
| Last full run | see `STATUS.md` for the figures of the final acceptance run |
| Python | 3.13.18, Linux, pytest 9.2.0, hypothesis 6.170.27, coverage 7.18.0 |
| Duration | about 160 to 245 s depending on machine load; under coverage about 245 s on a loaded machine |

## Coverage

Measured with `coverage.py` 7.18.0, branch coverage enabled, over `src/txengine`, one full run of the suite with thread and multiprocessing concurrency tracing and subprocess collection (`[tool.coverage]` in `pyproject.toml`). Full per-module report: `coverage-report.txt` (generated, not edited).

| Measure | Covered | Total | Percent |
|---|---|---|---|
| Statements (line coverage) | 4,056 | 4,159 | 97.5 |
| Branches | 1,253 | 1,344 | 93.2 |
| Combined (coverage.py `TOTAL`, statements plus branches) | | | 96.5 |

Before this round's additions the same measurement gave 89.1 percent of statements, 83.9 percent of branches and 87.8 percent combined (319 tests). The gaps it showed were in financial and durability paths (settlement exception kinds, velocity amount denial, hold expiry, provider outcome handling, checkpoint rejection paths, the invariant checker's detection branches, the whole CLI) and were closed with `test_closure`, `test_invariants_detect`, `test_store_gaps`, `test_cli` and `test_api_flows`.

What the remaining 3.5 percent of statements is: `__main__.py` (a three-line entry point, executed only as `python -m txengine`), defensive branches for `OSError` during cleanup, state-rebuild failure after a failed commit (`engine.py` lines 97 to 99, 119), the background worker's exception handlers in `api.py`, a few validation messages in `argcheck`, and `canon` guards for unreachable key types. None is a financial decision. They are listed in the report with line numbers.

Limits of the figure: coverage counts executed lines, not verified behaviour (the mutation tests of the invariant checker and the journal mutation tests exist to address that for the most important checks); the kill-test worker process dies by SIGKILL and cannot write its coverage data, so lines executed only there are not counted; one full-suite run showed a statistical guard in `test_fuzz` failing at its old threshold (see defect D-015 in `DOSSIER.md`).

## Known test-suite weaknesses

- Property and fuzz tests are sampled (60 or 300 examples by default). The `thorough` profile and `FUZZ_EXAMPLES` raise this, and a 4,000-example fuzz run was executed once at the previous checkpoint; it was not repeated in this round.
- Wall-clock-dependent tests are avoided (a `ManualClock` is used) except the kill and benchmark harnesses, which wait on process events.
- Concurrency tests use threads in one process; the GIL limits how aggressively real parallel interleavings are produced. The deterministic interleaving explorer compensates for four small scenarios.
- No test runs on a platform other than Linux with Python 3.13, or against real storage hardware.
- Static analysis, lint, type check and pip-audit were run in Round IV; results in `REVIEW.md`.
