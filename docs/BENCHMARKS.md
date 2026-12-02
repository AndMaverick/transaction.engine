# Benchmarks

Everything below is copied from one recorded run, `bench/results/2026-12-01-default.json`, produced by `bench/bench.py` at repository commit `28c5f0b`. Nothing is extrapolated. Read the conditions before the numbers.

## Conditions

| | |
|---|---|
| Machine | virtual machine, 2 logical CPUs (Intel Xeon @ 2.30 GHz), 8,023 MB RAM, Linux 6.18 (Firecracker-style guest), CPython 3.13.18 |
| Disk | ext4 on a virtual block device; data on the same filesystem as the repository |
| fsync cost measured at the start of the run | p50 1.19 ms, p99 23.8 ms (300 appends of 1.5 KB each followed by fsync; the same probe measured p50 0.19 to 0.32 ms earlier the same day) |
| Load | **shared machine**: four other build jobs were running. Load average (1, 5, 15 min) was 3.34, 4.42, 3.41 at the start and 3.49, 4.17, 3.48 at the end on 2 CPUs, i.e. the CPUs were oversubscribed throughout |
| Run time | 152.5 s total, 2026-12-01 23:38 UTC |
| Data | all synthetic: seeded generators, simulated providers, 200 wallets of 100,000.00 USD in the transfer workloads |
| Engine settings | `ManualClock`, default segment size (8 MiB), no automatic checkpoints except where stated |

**Consequence of the conditions.** Wall-clock figures on this machine varied by up to three times between executions of the same script on the same day (for example `fsync=always` sequential transfers measured 342, 1,116 and 2,124 operations per second in three executions, and offline verification of the 70,693-event journal took 2.3, 4.2 and 7.2 s; only the last execution of each is recorded in the JSON, the earlier two were observed during development and not saved). Treat the figures as orders of magnitude for a small shared VM, not as the capability of the software on dedicated hardware, which was not measured. Where useful, throughput per CPU-second (`process_time`, which does not grow when other processes compete for the CPUs) is given next to wall-clock throughput.

## Invariants verified during every workload

No benchmark number is reported unless the accounting oracle passed. `bench/bench.py` runs `Oracle.check` inside each workload (excluded from the timed regions): `Engine.check_invariants` (every balance recomputed from the immutable entries; entries balanced; totals; holds; reversals; periods; transactions; batches; outbox), a per-currency zero-sum trial balance, conservation of the total wallet balance in the transfer workloads (money is neither created nor destroyed), and, at the end of each workload, `Engine.verify` (full journal re-derivation: checksums, hash chain, replay). A violation raises and aborts the run. In this run the oracle passed on every check: 7 per transfer scenario, plus the checks inside each concurrent run, settlement (4), reconciliation (2), persistence, recovery and HTTP (2).

## Results

### Transaction throughput (sequential transfers, one thread)

Each transfer is one atomic command: the transaction record, its ledger entry and the state transition (3 events per transfer, about 1.6 KB of WAL per transfer).

| fsync policy | operations | wall ops/s | ops per CPU-second | p50 | p95 | p99 | max |
|---|---|---|---|---|---|---|---|
| `always` | 5,000 | 2,124 | 3,674 | 0.40 ms | 0.80 ms | 1.34 ms | 34.2 ms |
| `batch` (every 64) | 20,000 | 3,982 | 4,949 | 0.18 ms | 0.56 ms | 1.41 ms | 59.4 ms |
| `never` | 20,000 | 2,062 | 4,398 | 0.20 ms | 1.49 ms | 3.59 ms | 295 ms |

The ordering of `batch` and `never` is an artefact of CPU contention (their per-CPU-second rates are within 12 percent of each other, and the fsync cost on this virtual disk was small); do not read it as `never` being slower. Idempotent replays (same key, same body) cost 17,651 per second (p50 0.04 ms) and add nothing to the journal (verified: head unchanged after 10,000 replays).

### Journal persistence

On a seeded dataset of 70,693 events (20,000 transfers, 1,000 payments, two organisations):

| Measure | Result |
|---|---|
| WAL size | 38,863,907 bytes, 549.8 bytes per event |
| Build rate (fsync never, includes payments and settlement) | 4,786 events/s |
| Offline `verify` (checksums, chain, replay, invariants) | 7.17 s, 9,860 events/s |
| Checkpoint write | 1.70 s, 27.3 MB |
| Backup | 1.92 s, 38.9 MB |
| Restore (manifest check, full replay, publish) | 5.94 s; restored head, hash and digest equal the source |

### Concurrent workloads

N threads submit transfers against one engine over overlapping accounts; every tenth key is shared by all threads with an identical body (so concurrent same-key submissions occur). The run asserts exactly-once: the ledger holds exactly the number of distinct keys, every duplicate was an idempotent replay and nothing was refused.

| fsync | threads | ops/s | per CPU-second | p50 | p99 | distinct transactions | idempotent replays |
|---|---|---|---|---|---|---|---|
| never | 1 | 5,002 | 5,839 | 0.15 ms | 0.72 ms | 8,000 | 0 |
| never | 2 | 4,710 | 6,220 | 0.15 ms | 5.2 ms | 7,600 | 400 |
| never | 4 | 6,273 | 6,451 | 0.14 ms | 16.1 ms | 7,400 | 600 |
| never | 8 | 6,113 | 6,200 | 0.15 ms | 28.0 ms | 7,300 | 700 |
| batch | 1 | 5,114 | 5,369 | 0.15 ms | 0.75 ms | 8,000 | 0 |
| batch | 2 | 2,890 | 3,011 | 0.66 ms | 2.1 ms | 7,600 | 400 |
| batch | 4 | 5,811 | 6,129 | 0.15 ms | 12.7 ms | 7,400 | 600 |
| batch | 8 | 5,896 | 6,162 | 0.15 ms | 22.6 ms | 7,300 | 700 |

Throughput is flat from one to eight threads (about 5,000 to 6,000 per second, per-CPU-second 5,400 to 6,500; the 2-thread batch row is a contended outlier), as the single commit lock and the GIL predict (ADR 0003). Tail latency grows with threads because requests queue on the lock.

### Settlement

3,000 payments over the simulated providers: submit (authorise and reserve funds), pump (provider call and capture), then one batch closed, submitted, reconciled with the provider's report and finalized.

| Stage | Result |
|---|---|
| Submit | 5,521 payments/s (p50 0.145 ms, p99 0.55 ms) |
| Pump (provider call, capture, collection into the batch) | 1.04 s for 3,000, 2,890 payments/s |
| Close, submit, reconcile, finalize the batch | 0.03, 0.015, 0.344, 0.038 s |
| Settlement items per second (batch stages together) | 7,025 |
| Outcome | 3,000 items settled, report `ledger_agrees` true, batch settled |

### Reconciliation

One batch of 3,000 items against a provider report with scripted discrepancies (150 each of dropped lines, short-paid amounts, stripped references, duplicated lines, returned items and unknown lines):

| Measure | Result |
|---|---|
| `reconcile_batch` | 0.659 s, 4,551 items/s |
| Exceptions raised | 888: 294 unmatched internal, 150 unmatched external, 150 duplicate external, 150 amount mismatch, 144 ambiguous |
| Redelivery of the same report | 0.050 s, no journal change (verified) |
| Invariants after | passed (including `verify`) |

### Crash recovery

| Scenario | Journal | Result |
|---|---|---|
| Unclean stop, no checkpoint (file handles dropped without close) | 69,860 events | opened in 2.79 s, 25,062 events/s, head identical, invariants and verify pass |
| Unclean stop, checkpoints every 5,000 events (last at 65,016) | 69,860 events | opened in 0.885 s: loaded the 65,016-event checkpoint and replayed 4,844 events; head identical, invariants and verify pass |
| Real `SIGKILL` of a writer process (`fsync=always`), three rounds | 367, 185 and 395 acknowledged commits | recovery in 14 to 26 ms; every acknowledged commit present in each round; no torn tail in these rounds; invariants and verify pass |

The SIGKILL rounds are a measurement of the recovery path at small scale; the exhaustive crash behaviour is established by the tests (`TESTING.md`), not by this benchmark.

### HTTP service

Transfers through `Service` over loopback with a new TCP connection per request, `fsync=never`, including JSON encoding, authentication and routing.

| Mode | Requests | req/s | p50 | p95 | p99 |
|---|---|---|---|---|---|
| Sequential, 1 client | 800 | 1,365 | 0.70 ms | 0.84 ms | 1.04 ms |
| Concurrent, 4 clients | 800 | 657 | 5.6 ms | 11.2 ms | 13.3 ms |

Earlier executions measured 475 to 601 requests per second sequentially; the figure above is the high end of the observed range.

### Memory

Resident memory of a fresh process after opening a dataset, minus its resident set before opening (interpreter baseline 18.7 MB):

| Journal events | Entries | Transactions | State above baseline | Per event |
|---|---|---|---|---|
| 18,302 | 5,402 | 5,250 | 45.0 MB | 2,516 bytes |
| 70,829 | 20,519 | 21,000 | 149.9 MB | 2,168 bytes |

All state is held in memory, so this is the capacity model: roughly 2.2 to 2.5 KB of RAM per journal event on this workload, against 550 bytes per event on disk.

## Not measured

- Dedicated or physical hardware, NVMe or networked storage, and more than two CPUs.
- Payments with real providers (none exist), long-running soak behaviour, memory growth over days, and journals larger than about 70,000 events.
- Latency under a constant request rate (the benchmarks are closed-loop: the next request is sent when the previous returns).
- Throughput of reads (queries) and of audit and event-feed scans.
- Comparison with any other system. No comparison is made or implied.

## Reproducing

```sh
python bench/bench.py                       # default scale, about 2.5 to 3 minutes on the reference machine; writes bench/results/<utc>-default.json
python bench/bench.py --scale small         # smoke run, a few seconds
python bench/bench.py --only transfers,recovery --workdir /path/on/the/disk/to/measure
uptime                                      # note the load before and after; the script records it
```

The workload (which accounts, amounts and keys) is fixed by seeds and identical on every run; only the timings differ. Use `--workdir` on the disk you care about: the fsync probe at the top of the JSON shows what that disk costs.

## Final acceptance rerun (2026-12-02)

Command: `python bench/bench.py --out bench/results/2026-12-02-default.json` (default scale, commit `007cc24`, same 2 vCPU shared machine, 140.8 s). Load average (1 minute): 1.37 at start, 1.90 at end. Accounting invariants were verified in every workload and none was violated. Compared with `bench/results/2026-12-01-default.json` (load 3.3 to 4.6):

| What | 2026-12-02 | 2026-12-01 |
|---|---|---|
| Sequential transfers, fsync always | 1,749 per second (p50 0.53 ms, p99 1.18 ms) | 2,124 per second (p50 0.40 ms, p99 1.34 ms) |
| Transfers, fsync batch | 3,765 per second | 3,982 per second |
| Transfers, fsync never | 4,522 per second | 2,062 per second |
| Concurrent submission, fsync never, 1 / 2 / 4 / 8 threads | 4,420 / 4,670 / 4,473 / 3,752 per second | 5,002 / 4,710 / 6,273 / 6,113 per second |
| Idempotent replay | 13,574 per second | 17,651 per second |
| Settlement pump | 4,163 payments per second | 2,890 payments per second |
| Reconciliation | 7,510 items per second | 4,551 items per second |
| Journal offline verify | 22,819 events per second | 9,860 events per second |
| Recovery, replay only / with checkpoints | 1.88 s / 1.07 s | 2.79 s / 0.89 s |
| WAL bytes per event | 550 | 550 |
| HTTP sequential | 649 requests per second (p50 1.26 ms) | 1,365 requests per second (p50 0.70 ms) |

Agreement: byte counts are identical and the order of magnitude matches in every row. Individual rows move in both directions by up to about 2x, with no consistent direction, which is within the run-to-run variation already documented above for this shared machine. No regression or improvement is claimed.
