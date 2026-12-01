# ADR 0003: One commit lock: serializable commits instead of fine-grained concurrency

Status: accepted. Applies to version 0.1.0.

## Context

A ledger needs a total order over commits. The costs of getting concurrency control wrong (double spend, lost update, a decision made against a state that then changed) outweigh the throughput that finer-grained locking could provide in a single-process Python engine.

## Decision

`Engine._exec` holds one re-entrant lock across authorise, decide, apply and persist. Every command is decided against exactly the state it is applied to. Reads take the same lock briefly and return copies. Provider I/O never happens while the lock is held: the payment processor reads under the lock, calls the provider outside it, and reports the outcome in a second command. Optimistic `expected_version` arguments let clients detect concurrent change to a record they read.

## Consequences

- Commits are serializable by construction. The tests verify this by replaying the commit order observed under eight racing threads on a fresh engine and requiring an identical hash chain, and by a mutation check (removing the lock fails the tests).
- Throughput does not scale with threads. With the GIL and one lock, concurrent submission measures at about the single-thread rate or below (BENCHMARKS.md).
- A slow `fsync` under the lock stalls every command; this is why the fsync policy is a documented operating choice (ADR 0004).
