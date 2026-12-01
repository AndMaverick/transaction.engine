# Operations runbook

Everything here refers to behaviour that is implemented and covered by the tests named in `TESTING.md`. Where something is not possible with this version (online backup through the CLI, for example) it says so.

## Processes and files

| Item | Detail |
|---|---|
| Service | `txe serve --data DIR [--host 127.0.0.1] [--port 8080] [--fsync always\|batch\|never] [--checkpoint-every 5000] [--audit-key-file FILE]` |
| Writers | One process per data directory. A second process fails with `conflict: data directory is in use by another process`. |
| Signals | SIGTERM and SIGINT start a graceful stop: stop accepting, drain in-flight requests (new ones get 503), stop the worker, write a checkpoint, close the journal. A SIGKILL is also safe by design (see Crash recovery). |
| Logs | One JSON object per line on standard error: `ts, level, logger, request_id, method, route, status, ms, principal`. Secrets are never logged. |
| Worker | A background thread (every 0.2 s) runs outbox delivery, scheduled release, expiry and batch ticks. `/readyz` turns 503 if it stalls for more than 5 s. |

### Choosing the fsync policy

| Policy | Meaning | Use |
|---|---|---|
| `always` (default) | A command is durable when it is acknowledged. | Anything that matters. |
| `batch` | fsync every 64 commits and on close. A power failure can lose acknowledged commits since the last fsync; a process crash cannot. | Only if the loss window is acceptable. |
| `never` | No fsync. | Tests and synthetic data only. |

Commits take the one commit lock, so the cost of fsync is paid serially; see `BENCHMARKS.md` for measured numbers on the reference machine and always measure on the target disk.

## Health, readiness and metrics

- `GET /healthz`: 200 while the process serves HTTP.
- `GET /readyz`: 200 when the engine is writable and the worker is alive; 503 if the engine is degraded (a journal write failed; it is read-only until restarted) or the worker stalled. Body: `{"ready", "degraded", "head_seq"}`.
- `GET /metrics` (platform administrator token): Prometheus text. Counters: `txe_commits_total`, `txe_events_total`, `txe_commit_failures_total`, `txe_command_errors_total{code}`, `txe_http_requests_total{route,status}`, `txe_idempotent_replays_total`, `txe_auth_failures_total`, `txe_checkpoints_total`, `txe_provider_unknown_outcomes_total`. Gauges: `txe_head_seq`, `txe_outbox_pending`, `txe_recovery_replayed_events`. Histograms: `txe_commit_ms`, `txe_http_request_ms`.

Alerting suggestions that follow from these: `readyz` not 200; `txe_commit_failures_total` increasing; `txe_outbox_pending` not draining; `txe_provider_unknown_outcomes_total` increasing (payments with unknown outcomes block expiry until resolved).

## Backup and restore

The CLI backup opens the data directory, so it needs the exclusive lock: **stop the service first** (there is no online backup command or API route in this version).

```sh
kill -TERM <pid>                                      # graceful stop, writes a checkpoint
txe backup  --data /var/lib/txe --dest /backups/2026-12-01      # destination must not exist or be empty
txe verify  --data /backups/2026-12-01                          # a backup is a data directory plus MANIFEST.json
```

`backup` copies whole WAL records, writes `MANIFEST.json` (head sequence, head hash, state digest, SHA-256 per file) and renames the finished directory into place, so a crash leaves no half-built backup. Restore into an empty directory:

```sh
txe restore --backup /backups/2026-12-01 --dest /var/lib/txe-restored                 # full
txe restore --backup /backups/2026-12-01 --dest /var/lib/txe-at-seq --until-seq 12345  # point in time, at a record boundary
txe verify  --data /var/lib/txe-restored
```

Restore verifies every file against the manifest, replays and verifies the entire chain in a staging directory, and only then renames it into place. A failed restore leaves nothing at the destination.

Online alternatives (not exercised here): a filesystem or volume snapshot of the data directory is equivalent to a crash at that instant, which recovery handles (the crash and power-loss tests establish this for process death and a torn tail, not for any particular snapshot technology). Snapshot the whole directory in one operation, then `txe verify` a copy.

Practice the restore: an unrestored backup is an untested one.

## Crash recovery

Nothing to do: opening the data directory recovers. The CLI shows what it did:

```sh
txe recover --data /var/lib/txe
```

Output: `recovery.checkpoint_seq` (checkpoint used, 0 for none), `replayed_events`, `truncated_bytes` and `tail_reason` (a torn final record that was discarded: the command it belonged to was not acknowledged), `skipped_checkpoints` (any rejected, with reason), `duration_ms`, and the head `{seq, hash, digest}`.

- `truncated_bytes > 0` after a crash is normal for a process killed mid-write.
- With `fsync=always` every acknowledged command survives. With `batch`, commits acknowledged since the last fsync may be absent after a power failure.
- The client contract after an ambiguous failure: retry the same request with the same idempotency key. If the command committed, the retry returns it with `duplicate: true`; if not, it commits.
- Recovery time is checkpoint load plus replay of the events after it. Measured figures are in `BENCHMARKS.md`; keep `--checkpoint-every` such that the replay tail is acceptable.

## Verification

```sh
txe verify --data /var/lib/txe        # read-only, safe while the service runs; exit 0 ok, 2 not ok
curl -X POST -H "Authorization: Bearer $PLATFORM" localhost:8080/v1/admin/verify
```

Verify re-derives record checksums, the hash chain, sequence continuity, a full replay and every accounting invariant from the journal bytes; the API form also compares the live state with a fresh replay. Run it on a schedule and after any restore. On a 70,693-event journal it took 4.2 s on the reference machine (see `BENCHMARKS.md`); it is O(journal).

Tail-deletion check: record `head_seq` and the head hash somewhere the engine cannot write (`txe recover` prints it) and compare after incidents; see `SECURITY.md`.

## Upgrades and schema migration

- The data directory stores its schema version. A newer binary opening an older directory refuses with `migration_required`; run `txe migrate --data DIR` (verifies the chain, replays, writes a checkpoint, updates `meta.json`; the journal is not rewritten). Take a backup first.
- An older binary refuses a newer directory (`corruption`: written by a newer schema version). Do not downgrade in place.
- Only one migration exists (schema 1 to 2), tested against a fixture journal.

## Keyed (HMAC) journals

Create with `txe init --data DIR --audit-key-file KEY` (at least 16 bytes) and pass the same file to every command and to `serve`. A keyed journal cannot be opened without the key. The key is not stored in the data directory; losing it makes the journal unverifiable and unopenable, so back it up separately.

## Capacity planning

- The whole ledger state lives in memory. Measured on the reference machine: about 2.7 KB of resident memory per journal event (`BENCHMARKS.md`), against about 550 bytes of WAL per event. Size memory to the journal, not to the traffic.
- The journal is never pruned and grows without bound; checkpoints bound recovery time, not disk. Segments are 8 MiB files.
- A failed commit rebuilds state from the journal (ADR 0006), so a journal write error causes a pause proportional to recovery time. After an I/O error the engine is read-only until restarted.
- Throughput is bounded by the single commit lock; extra threads do not add throughput (`BENCHMARKS.md`).

## Routine procedures

| Task | Command |
|---|---|
| Create credentials | `POST /v1/orgs/{org}/principals` then `.../principals/{pid}/tokens` (tokens are shown once; use `ttl_ms`) |
| Revoke a credential | `POST /v1/tokens/{token_id}/revoke` (token id is the part before the dot) |
| Force a checkpoint | `POST /v1/admin/checkpoint` or `txe checkpoint --data DIR` (service stopped) |
| Drive the outbox by hand | `POST /v1/admin/pump` (the worker does this every 0.2 s) |
| Reconstruct a transaction's history | `GET /v1/orgs/{org}/audit/txn-history/{id}` or `txe audit --kind txn-history` |
| Balances as of a past point | `GET .../accounts/{id}/balance?seq=N` or `?as_of=YYYY-MM-DD`; `GET .../state-at?seq=N` |
