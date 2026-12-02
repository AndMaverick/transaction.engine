# Evolution: defects, design changes and open problems

This document indexes how the implementation changed under test, review and measurement. Every commit hash was checked against `git log` and `git show --stat`; every test name exists in the tree. Where a link between a defect and a commit or a test could not be established from the repository, the entry says so. Sources: `DOSSIER.md` section 7, `docs/REVIEW.md`, `CHANGELOG.md`, `STATUS.md`. All commits are on one branch; the history is unmodified.

## 1. Defect and correction index

### 1.1 The strongest eleven, with why each is hard

| Id | Why it is hard | Symptom | Root cause | Fix commit | Source | Regression tests |
|---|---|---|---|---|---|---|
| D-016 | Protocol framing. Two parsers that disagree about where a request ends is a smuggling primitive; the flaw sits partly in the standard library | A body plus an embedded `GET /healthz` was answered with two responses | Content-Length won over Transfer-Encoding, the first of two Content-Length headers won, and the stdlib header parser silently drops every header after the first malformed line | `196b43c` | `src/txengine/api.py` (`_framing_error`, `_read_body`) | `tests/test_http_framing.py` (21 ambiguous-framing cases, 4 routing-order cases) |
| D-017 | Protocol framing and connection state. The defect is in what the server did not read | A body refused before reading (401, 404, 405, any GET with a body) was parsed as the next request on a keep-alive connection | Early-exit paths left the body in the socket | `196b43c` | `src/txengine/api.py` | `tests/test_http_framing.py` (8 cases, large body, keep-alive preserved) |
| D-020 | Financial correctness invisible to the accounting invariants: the ledger stayed balanced while the payer was refunded twice | A reversal of a transfer with an open or lost dispute (chargeback already returned the funds) | Reversal checked the transaction state only, not the dispute lifecycle | `bcda20b` | `src/txengine/txn.py` (`reverse`) | `tests/test_review_round4.py`: `test_a_transfer_with_a_lost_dispute_cannot_also_be_reversed`, `test_a_transfer_with_an_open_dispute_cannot_be_reversed`, `test_a_withdrawn_dispute_does_not_block_a_reversal` |
| D-022 | Cross-tenant availability. One tenant's data can break serialisation (checkpoint, `head()`, `verify`) for every tenant | Twelve entries of 10^4299 made checkpoints and `verify` fail for the whole engine | `MAX_MINOR` was enforced only on the HTTP transfer path; entry lines, holds and fee fields were unbounded and the sum exceeded the interpreter's integer-to-text limit | `bcda20b` | `src/txengine/ledger.py`, `routing.py`, `txn.py` | `test_entry_line_amounts_are_bounded`, `test_hold_amounts_are_bounded`, `test_oversized_amounts_cannot_make_the_state_unserialisable`, `test_fee_schedules_are_bounded` (all in `test_review_round4.py`) |
| D-024 | Crash and failure semantics. A committed command reported as failed invites a retry of something that already happened | A failed automatic checkpoint after a durable commit surfaced as a command error | Checkpoint exceptions propagated out of the commit path | `bcda20b` | `src/txengine/engine.py` (checkpoint after commit; `checkpoint_failures` metric) | `test_a_failed_automatic_checkpoint_does_not_fail_the_command_that_triggered_it` |
| D-021 | Idempotency. A replay must return the original outcome regardless of later state | A retry of an accepted submission failed with `account_restricted` after an account it names was closed | Replay re-ran account-open checks before the idempotency lookup | `bcda20b` | `src/txengine/txn.py` | `test_replaying_a_submission_after_its_destination_was_closed_returns_the_original`, `..._source_was_closed_...`, `test_a_new_submission_naming_a_closed_account_is_still_refused`, `test_a_replay_with_a_different_body_after_closure_is_still_a_conflict` |
| D-008 | Replay determinism and integrity. Silent tolerance of a repeated record hides corruption | A duplicated journal record was skipped on replay | The skip test compared against the live head sequence, which moves while replaying, so repeated records looked already applied | `ac3b89b` | `src/txengine/store.py` (`_replay_into`: the checkpoint sequence is captured once as `start`) | `tests/test_fuzz.py::test_dropping_reordering_or_duplicating_records_is_refused_but_losing_the_final_record_is_a_valid_prefix` (introduced in `3fa94c2`, the commit before the fix) |
| D-010 | Crash recovery of multi-file artefacts. Every intermediate directory state must be either invisible or refused | A crash in backup or restore left a half-built directory that could open as empty data | Backup and restore wrote into the destination in place | `3fa94c2` | `src/txengine/store.py` (`_stage_dir`, `_publish_dir`, `backup`, `restore`) | `tests/test_crash.py`: `test_a_crash_during_backup_never_leaves_a_half_written_backup_at_the_destination`, `test_a_crash_during_restore_never_leaves_something_that_opens_as_data`, `test_a_failed_restore_leaves_no_destination_behind` |
| D-006 | Crash recovery. Needs fault injection at each write boundary to be found at all | A crash inside an atomic write left `.tmp-*` files forever | No cleanup of temporary files on open | `54db114` | `src/txengine/store.py` (`_remove_stale_temp_files`) | `tests/test_crash.py::test_crash_at_every_hit_recovers_to_the_exact_commit_boundary_and_retry_converges` (asserts no stray temp file at every hit) |
| D-002 | Replay determinism. Live state and recovered state must be byte-identical or decisions diverge after a restart | The velocity index differed between live state and recovery | Not documented beyond the symptom: the live and recovery paths built the index differently | `a197947` (the first commit holding the test; no separate fix commit exists) | `src/txengine/state.py` | `tests/test_recovery.py::test_velocity_decisions_are_identical_after_recovery` |
| D-014 | Crash recovery and parsing. A record that passes its checksum but means nothing must be a refusal, not a crash | A checksum-valid record whose payload was a list of non-objects escaped recovery as `TypeError` | `_decode` checked the list, not its members | `28c5f0b` | `src/txengine/store.py` (`_decode`) | `tests/test_store_gaps.py::test_checksum_valid_but_meaningless_records_refuse_to_open` |

### 1.2 The remaining documented defects

| Id | Symptom | Fix commit | Source | Regression test |
|---|---|---|---|---|
| D-001 | A trailing newline passed `$`-anchored identifier patterns | `a197947` (same caveat as D-002) | `src/txengine/model.py` (`_ID`, `_ORG`) | `tests/test_ledger.py::test_identifier_validation_is_anchored_strictly` |
| D-003 | Partial remainder emitted an illegal second exception transition; journaling happened before apply | Not identifiable: found in Round I before the history records it | Not traced | No test carries the id; `tests/test_settlement.py` covers partial settlement and remainder |
| D-004 | Spurious fee mismatch on partial settlement | Not identifiable (as D-003) | Not traced | `tests/test_settlement.py::test_partial_settlement_then_remainder_in_a_later_report` is the nearest test; not verified as the regression test |
| D-005 | A failed open left the directory lock held | Not identifiable (as D-003) | Not traced (the directory lock is in `src/txengine/store.py`) | No test carries the id |
| D-007 | `check_invariants` and `verify` reported a defect for an account in a currency with no postings | `3fa94c2` (`integrity.py`, one line: `st.totals.get(ccy, [0, 0])`) | `src/txengine/integrity.py` (`invariants`) | Not identified by name |
| D-009 | Wrong-typed arguments raised TypeError, KeyError or ValueError from planners | `3fa94c2` (`argcheck.py` added, `engine.py`) | `src/txengine/argcheck.py` | `tests/test_fuzz.py::test_engine_command_sequences_with_hostile_arguments_fail_cleanly_and_leave_no_trace` |
| D-011 | Seeded synthetic data differed between runs because bootstrap tokens were random | `3fa94c2` (`SeededTokens` in `synth.py`) | `src/txengine/synth.py` | `tests/test_cli.py::test_synth_is_deterministic_and_verifies`, `tests/test_scale.py::test_same_seed_gives_identical_history_across_processes_and_hash_seeds_and_other_seed_differs` |
| D-012 | `txe audit` opened the WAL for writing, truncating a torn tail and able to race a live writer | `28c5f0b` (`cli.py`) | `src/txengine/cli.py` | `tests/test_cli.py::test_audit_is_read_only_and_works_beside_a_live_writer` |
| D-013 | Generated error reference showed the base-class text for most codes | `4948931` (docstrings in `errors.py`) | `src/txengine/errors.py`, `tools/gen_docs.py` | `tests/test_docs.py::test_generated_reference_documents_match_the_code` guards freshness; no test asserts the description text itself |
| D-015 | A statistical guard required at least 8 distinct rejection codes; the count is random (7 to 11 observed). A test defect, not a product defect | `3013dbc` | `tests/test_fuzz.py` | `test_fuzzing_reached_beyond_argument_validation` (now a margin plus a business-rule requirement) |
| D-018 | Non-ASCII digit or very long Content-Length gave HTTP 500 | `196b43c` | `src/txengine/api.py` | `tests/test_http_framing.py` cases `content-length-unicode-digit`, `content-length-thousands-of-digits` |
| D-019 | Malformed request target or more than 20 query fields gave HTTP 500 | `196b43c` | `src/txengine/api.py` | `test_malformed_request_targets_are_client_errors_not_server_errors` |
| D-023 | Settlement report line without `amount` raised KeyError (HTTP 500) | `bcda20b` | `src/txengine/settlement.py` | `test_a_report_line_without_an_amount_is_a_validation_error` |
| D-025 | `\d` in amount, rate and date patterns matched other scripts' digits | `ba4ee20` | `src/txengine/money.py`, `ledger.py` | `test_amounts_and_rates_accept_ascii_digits_only` |

Findings F-1 to F-6 from the Round IV review were documented and deliberately not changed (section 4).

## 2. Architectural evolution

Each entry is an implementation that changed in the history.

1. **Account overdraft model, schema 1 to 2** (`a197947`, `f2bf04f`, fixture `56720e2`). Earlier: a boolean `allow_negative` in the `account_opened` event. Later: a bounded `overdraft_limit` (`None` unlimited, `0` none). The journal is never rewritten: `events.UPCASTERS[("account_opened", 1)]` upgrades events on read so the hash chain stays valid, and `store.migrate` verifies, replays, writes a checkpoint and records the new version in `meta.json`. Why: bounded credit lines without invalidating tamper evidence. The state in `a197947` already carried `overdraft_limit` and derived it from the flag (`None if allow_negative else 0`).
2. **Backup and restore publication** (`a197947`, then `3fa94c2`). Earlier: files written directly into the destination. Later: build in a staging directory, verify, then publish by rename (`_stage_dir`, `_publish_dir`), with crash hooks at each step. Why: D-010.
3. **Replay skip rule** (`ac3b89b`). Earlier: `if evs[-1]["seq"] <= state.head_seq: continue`, which moves as replay progresses. Later: the checkpoint sequence is captured once (`start`) and anything else overlapping applied events is left to `State.apply`, which refuses it. Why: D-008. Five lines.
4. **Crash instrumentation** (`a197947` to `54db114`). Earlier: hook points on the WAL append and sync path. Later: named hits at segment creation, segment sync, append begin, partial write, written, synced, and checkpoint begin, written, pruned, carrying path and size, so a harness can reproduce a crash at each (298 hits in the lifecycle workload, per `CHANGELOG.md`). Why: failures at boundaries cannot be found by unit tests alone.
5. **`txe audit` read path** (`eb5c4f7` to `28c5f0b`). Earlier: `Store.wal.open()` then read. Later: no WAL open, no lock, no truncation; metadata check then scan. Why: D-012.
6. **Checkpoint failure policy** (`bcda20b`). Earlier: an automatic checkpoint exception propagated out of the command. Later: counted (`checkpoint_failures`), logged, retried after another `checkpoint_every` events. Why: D-024.
7. **HTTP request framing** (`196b43c`). Earlier: reliance on the standard-library parser and Content-Length. Later: explicit refusal of ambiguous framing, closing the connection, and draining any validated unread body. 86 changed lines in `api.py`, 272 lines of tests. Why: D-016 to D-019.
8. **Documentation as tested artefact** (`3fa94c2`, `3013dbc`). `tools/gen_docs.py` was added in `3fa94c2` to generate reference documents from the code; `tests/test_docs.py` followed in `3013dbc` and fails when they are stale, a link is dead, a placeholder or em dash is present.

## 3. Distinctive material for study and evaluation

| Area | Where | Exercised by |
|---|---|---|
| Hash-chained event journal with optional HMAC, canonical JSON, floats rejected | `canon.py` (`canonical`, `chain_hash`, `ensure_no_floats`), `events.py` (`seal`, `verify_hash`) | `tests/test_fuzz.py` journal mutation and bit-flip sweeps, `tests/test_wal.py` |
| WAL record framing, torn-tail versus mid-journal corruption discrimination | `wal.py` (`encode_record`, `_valid_at`, `scan_buffer`, `WAL.open`) | `test_torn_tail_at_every_byte_offset_is_truncated`, `test_bit_flip_in_final_record_is_torn_tail_but_in_middle_is_corruption` |
| Recovery from newest valid checkpoint plus journal suffix, with anchor check against the journal | `store.py` (`rebuild_state`, `_load_checkpoint`, `_check_anchor`, `_replay_into`) | `tests/test_store_gaps.py::test_every_kind_of_bad_checkpoint_is_skipped_and_recovery_still_reaches_the_exact_head` |
| Deterministic crash injection at every durability boundary, plus power-loss images with degraded unsynced tails | `wal.py` (`Hooks`, `InjectedCrash`), `tests/crashlib.py` | `tests/test_crash.py`, `tests/test_powerloss.py` |
| Real SIGKILL at random and named boundaries with convergence to an uninterrupted reference run | `tests/killworker.py` | `tests/test_kill.py` |
| Exhaustive small-scope interleaving explorer with oracles | `tests/interleave.py` (`all_schedules`, `run_schedule`, `explore`) | `tests/test_interleavings.py` (double spend and reversal race, retry storm, dual-control approval race, hold race with expiry and pump) |
| Event-sourced state with total replay, state and audit as of any sequence | `state.py` (`apply`, `digest`), `integrity.py` (`state_at`, `audit_trail`, `reconstruct_txn`) | `tests/test_ledger_properties.py::test_replay_reproduces_live_state_and_every_historical_prefix` |
| Invariant checker proven by mutation (20 kinds of damage) | `integrity.py` (`invariants`) | `tests/test_invariants_detect.py` |
| Schema evolution without rewriting a hash chain | `events.py` (`upcast`, `UPCASTERS`), `store.py` (`migrate`) | `tests/test_migration.py`, `tests/test_compat_v1_checkpoint.py` |
| Transactional outbox, unknown-outcome handling, settlement matching with tolerance, disputes | `txn.py`, `processor.py`, `settlement.py`, `reconcile.py`, `disputes.py` | `tests/test_payments.py`, `test_settlement.py`, `test_closure.py`, `test_disputes.py` |
| Concurrency: single commit lock, optimistic versions, exactly-once under shared keys | `engine.py` | `tests/test_concurrency.py` |

## 4. Unresolved engineering challenges kept on purpose

| Item | Reference |
|---|---|
| Single process, single node, single writer; no replication | `docs/LIMITATIONS.md` (Architecture) |
| All state in memory (2.2 to 2.5 KB per event measured); no paging | `docs/LIMITATIONS.md`, `docs/BENCHMARKS.md` |
| One commit lock: no throughput scaling with threads; one slow fsync delays every caller | `docs/LIMITATIONS.md`, `docs/BENCHMARKS.md` |
| Journal never pruned; verify and point-in-time restore need the journal from sequence 1 | `docs/LIMITATIONS.md` |
| F-1: `events`, `audit_trail`, `state_at`, `reconstruct_txn` scan the whole journal under the commit lock; a read path outside the lock is a storage change | `docs/REVIEW.md` |
| F-2: failed-authentication throttle keyed by TCP peer; shared key behind a proxy | `docs/REVIEW.md` |
| F-3: `/readyz` discloses the global head sequence | `docs/REVIEW.md` |
| F-4: derived identifiers computable from organisation and key; collision by a privileged principal | `docs/REVIEW.md` |
| F-5: thread per connection, no connection cap; no slow-client test | `docs/REVIEW.md`, `docs/LIMITATIONS.md` |
| F-6: fsync failure after write reports 503 although the record may exist; retry is idempotent | `docs/REVIEW.md` |
| Tail deletion of the journal is undetectable without an externally stored head hash | `docs/LIMITATIONS.md` |
| No online backup; the service must be stopped | `docs/LIMITATIONS.md` |
| Refactor candidates by decision points: `integrity.invariants` (62), `txn.normalise` (43), `reconcile.match` (30), `routing.validate_routing` (29), `settlement.apply_report` (25) | `DOSSIER.md` section 3 |
| mypy reports 64 errors (unannotated code, attributes created with `setattr`); ruff reports 25 style findings; neither is a gate | `docs/REVIEW.md` |
| Container image, compose file, systemd unit and CI workflow never executed | `STATUS.md` |
| Benchmarks from a shared two-CPU VM; wall-clock varies up to three times | `docs/BENCHMARKS.md` |
| Schema 1 checkpoints are accepted on migration but the repository holds only one old-format fixture family; no schema 1 data with a keyed (HMAC) journal exists | `tests/test_compat_v1_checkpoint.py` |

## 5. Reproducibility

Commands (from `STATUS.md` and `docs/TESTING.md`):

    python3 -m venv .venv && . .venv/bin/activate
    pip install -e . pytest hypothesis coverage
    pytest -o addopts="" -q                       # full suite
    python tools/gen_docs.py --check              # generated reference documents match the code
    pytest -o addopts="" -q tests/test_docs.py    # documentation hygiene
    coverage run -m pytest -o addopts="" -q && coverage combine && coverage report --show-missing
    python bench/bench.py                         # benchmark; see docs/BENCHMARKS.md for options

Recorded results: full suite 479 passed under coverage in 438.8 s, 97 percent combined coverage (Round IV, `docs/REVIEW.md`, `docs/coverage-report.txt`); benchmark figures in `bench/results/2026-12-01-default.json`.

### 5.1 Backward compatibility and interrupted-operation check (this round)

Method: a git worktree of `a197947`, the last commit with `SCHEMA_VERSION = 1`, was used to write a data directory with the old code (`tests/fixtures/make_v1_ckpt.py`): three accounts, transfers, two payments through the outbox, a schema 1 checkpoint at sequence 46, further records to sequence 69, and an old-format backup. The old code's own head hash, state digest and balances were recorded. The current code was then run against copies.

| Check | Result |
|---|---|
| Open the schema 1 directory without migrating | Refused with `MigrationRequired` |
| Recovery uses the schema 1 checkpoint | Loaded at sequence 46, none skipped, suffix replayed to 69 |
| Head hash after migration equals the old code's | Equal |
| State digest after migration equals the old code's | Equal |
| Balances and overdraft limits equal the old code's | Equal |
| `verify` and `invariants` after migration, a new transfer, a checkpoint and a reopen | Ok, no violations, transfer posted |
| Restore of the old-format backup, then open, then migrate | Restore succeeded; open refused until migrated; head hash equal after migration |
| Final journal record cut in half (an append interrupted in the old code) | Migration dropped the torn record: head 68 instead of 69; `verify` ok, no violations |
| Stale `.tmp-` checkpoint file beside a valid old checkpoint | Migration succeeded, head hash equal, temporary file removed |

No failure was found. These are now the seven tests in `tests/test_compat_v1_checkpoint.py`. Not covered: schema 1 data with an HMAC audit key, a segment boundary inside the torn record, any version other than `a197947`, and a crash during migration itself (the existing `test_migration_refuses_a_tampered_journal` covers a failed migration leaving `meta.json` unchanged).

### 5.2 Documentation checks (this round)

`python tools/gen_docs.py --check`: all five generated documents up to date (exit 0). `pytest tests/test_docs.py tests/test_compat_v1_checkpoint.py tests/test_migration.py`: 23 passed in 0.77 s. The full suite was not rerun (479 passed at Round IV).
