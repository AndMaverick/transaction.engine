# Architecture

transaction.engine is a single-process, event-sourced, double-entry ledger with a payment lifecycle on top of it, a verified durable journal underneath it, and an HTTP/JSON service and a command line around it. This document describes what is implemented in version 0.1.0. Decisions and their costs are in `adr/`; known gaps are in `LIMITATIONS.md`.

## Components

```mermaid
flowchart TB
    subgraph clients["Callers"]
        lib["Python library<br/>Engine API"]
        http["HTTP/JSON clients"]
        cli["txe command line"]
    end
    subgraph service["Service layer (api.py)"]
        router["router, auth, throttle,<br/>JSON limits, request ids,<br/>metrics, structured logs"]
        worker["background worker<br/>pump, scheduled, expiry, batch tick"]
    end
    subgraph engine["Engine (engine.py)"]
        authz["authz.py<br/>roles, org separation"]
        argcheck["argcheck.py<br/>boundary validation"]
        lock(["commit lock<br/>(RLock)"])
        planners["Planners (pure decisions)<br/>ledger, txn, risk, routing,<br/>settlement, reconcile, disputes"]
        state["State (state.py)<br/>deterministic projection,<br/>apply(event)"]
        fsm["fsm.py<br/>transition tables"]
    end
    subgraph storage["Durable store (store.py, wal.py)"]
        wal["segmented WAL<br/>checksummed records"]
        ckpt["checkpoints<br/>digest + chain anchored"]
        integ["integrity.py<br/>verify, invariants, audit"]
    end
    proc["processor.py<br/>outbox pump"]
    prov["providers.py<br/>simulated providers"]
    lib --> argcheck
    http --> router --> argcheck
    cli --> engine
    argcheck --> authz --> lock --> planners --> state
    planners --> fsm
    state --> fsm
    lock --> wal
    state -.snapshot.-> ckpt
    wal --> integ
    ckpt --> integ
    worker --> proc --> prov
    proc --> engine
```

### Module map

| Module | Responsibility |
|---|---|
| `engine.py` | The facade. Authorise, decide, apply, persist under one lock; the public command and query set. |
| `ledger.py` | Accounts, periods, FX rates, entries, reversals, holds. Pure decisions that return draft events. |
| `txn.py` | Transaction lifecycle: submit, approve, execute, schedule, expire, reverse, payment capture and failure. |
| `risk.py`, `routing.py` | Policy evaluation (limits, velocity, approval thresholds, blocked destinations); provider routing and fee calculation. |
| `settlement.py`, `reconcile.py` | Batches, provider report application, exceptions, the reconciliation report; the matching algorithm. |
| `disputes.py` | Dispute lifecycle with a reserve on the payee. |
| `processor.py`, `providers.py` | Outbox dispatch and consumers; simulated providers with injectable faults. |
| `state.py`, `model.py`, `fsm.py` | The projection, entity dataclasses, transition tables. |
| `events.py`, `canon.py` | Event envelope, hash chain, canonical encoding, schema upcasting. |
| `wal.py`, `store.py` | Journal file format, recovery, checkpoints, backup, restore, migration, directory lock. |
| `integrity.py` | Full verification, balance recomputation, audit trails, point-in-time state. |
| `authz.py`, `argcheck.py` | Role table and organisation separation; type and shape validation of public arguments. |
| `api.py`, `cli.py` | HTTP service; `txe` command line. |
| `money.py`, `clock.py`, `metrics.py`, `views.py`, `errors.py`, `synth.py` | Minor-unit arithmetic; injectable clock; Prometheus text metrics; output copies; error taxonomy; seeded SYNTHETIC data. |

## The commit path

Every state change, whatever its origin, goes through `Engine._exec`:

```mermaid
sequenceDiagram
    participant C as Caller
    participant E as Engine._exec
    participant A as authz
    participant P as Planner
    participant S as State
    participant W as WAL
    C->>E: command(principal, org, args)
    E->>E: take commit lock
    E->>E: refuse if degraded or WAL poisoned
    E->>A: authorize(principal, action, org)
    E->>P: plan(state, now)
    P-->>E: drafts (events) or none
    alt drafts present
        E->>E: seal: sequence numbers, prev hash, event hash
        E->>S: apply each event
        E->>W: append ONE record (all events of the command)
        W-->>E: durable per fsync policy
    else nothing to do (idempotent replay)
        E->>E: no journal write
    end
    E-->>C: view of the result
    Note over E,S: if apply or write fails, state is rebuilt from the journal and the error propagates
```

Properties that follow:

- A command is decided against the exact state it is applied to; there is no window between decision and apply.
- All events of a command are one WAL record, so a command is durable in full or discarded in full.
- A command that decides nothing (a repeated idempotency key with the same body, a repeated report) writes nothing.
- Provider calls happen outside the lock (see the payment path).

## Data on disk

```text
<data>/
  LOCK                      exclusive flock: one writer process per directory
  meta.json                 schema version, format
  wal/seg-<first seq>.log   journal segments; roll at segment_bytes (default 8 MiB)
  checkpoints/ckpt-<seq>.json   atomic snapshots, last 3 kept
```

WAL record: `magic "TXW1" | first seq (8) | length (4) | crc32 (4) | payload`. The payload is the canonical JSON array of the events of one command. Each event is `{seq, ts, v, type, org, actor, data, prev, hash}`, with `hash` over the canonical encoding of everything but `prev` chained to `prev` (an HMAC if an audit key is configured).

## Recovery

```mermaid
flowchart TD
    open["Store.open"] --> lock["take directory flock"]
    lock --> meta["check meta.json schema version"]
    meta --> tmp["remove stale .tmp-* files"]
    tmp --> scan["scan WAL segments"]
    scan --> torn{"damaged final record,<br/>nothing valid after it?"}
    torn -- yes --> trunc["truncate torn tail,<br/>report truncated_bytes"]
    torn -- no, damage before valid data --> fail["CorruptionError: refuse to open"]
    torn -- no damage --> ck
    trunc --> ck["newest checkpoint:<br/>digest valid and head hash equals<br/>journal event at that seq?"]
    ck -- no --> older["skip, record reason,<br/>try older, else empty state"]
    ck -- yes --> replay
    older --> replay["replay journal suffix:<br/>verify each hash, apply each event"]
    replay --> done["state at head,<br/>RecoveryInfo reported"]
```

A checkpoint can only shorten recovery; it can never change what the engine believes, because it is accepted only when it matches the journal.

## The payment path

```mermaid
stateDiagram-v2
    [*] --> new
    new --> pending_approval: risk policy requires approval
    new --> authorized: payment, funds reserved by a hold
    new --> posted: transfer, entry posted atomically
    new --> rejected: policy denies
    new --> failed: business rule fails
    pending_approval --> authorized: approve (payment)
    pending_approval --> posted: approve (transfer)
    authorized --> posted: provider captures, hold captured
    authorized --> failed: provider declines
    posted --> partially_settled: report pays part
    posted --> settled: report pays in full
    partially_settled --> settled
    posted --> reversed: reversal entry
    posted --> compensated: compensating entry after exception
```

This is a simplified view; the complete tables for transactions, batches, exceptions, disputes, periods and holds, generated from the code, are in `generated/STATE_MACHINES.md`.

1. `submit` validates the request, evaluates the risk policy, and either posts a transfer atomically or authorises a payment by reserving funds with a hold, writing an outbox message in the same record.
2. `pump` reads outbox messages under the lock, calls the provider outside it (idempotent on the request id), then records the outcome as a command. A timeout is an unknown outcome, resolved by lookup before any retry.
3. A captured payment (state `posted`) is collected by the settlement consumer into the open batch for its (provider, currency). A batch is closed, submitted, reconciled against the provider report and finalized. Each step is a command that emits ledger entries in the same record as the state change.
4. Reconciliation matches report lines to items by provider reference and then by amount within tolerance and date window; ambiguity and duplicates become settlement exceptions with their own state machine and are never guessed.

## Concurrency model

One re-entrant lock serialises authorise, decide, apply and persist (ADR 0003). The HTTP service uses a thread per connection; handlers queue on the lock. The background worker runs `pump`, scheduled release, expiry and batch ticks at a fixed interval and reports health to `/readyz`.

## Integrity model

- Every event is hash-chained; every WAL record is CRC protected.
- `Engine.verify` / `txe verify` re-derive checksums, chain, continuity, a full replay and the invariants from the journal bytes alone.
- `integrity.invariants` recomputes each account from the immutable entries and checks: every entry balances per currency; cached debits and credits equal recomputed; currency totals net to zero; no account below its overdraft limit unless a recorded forced entry explains it; hold totals equal active holds; reversal links are consistent.
- Entries are never edited. A reversal is a new entry that references the original.

## Boundaries of this design

Single process, single data directory, whole state in memory, no TLS, simulated providers only, journal never pruned. See `LIMITATIONS.md`.
