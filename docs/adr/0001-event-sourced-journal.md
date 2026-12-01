# ADR 0001: Event-sourced journal as the only source of truth

Status: accepted. Applies to version 0.1.0.

## Context

The engine moves money. The questions an operator, an auditor or a reviewer asks after an incident are "what exactly happened, in what order, and can I reproduce the balances from it". A design that stores balances as mutable rows and logs changes on the side answers them with a second system that can disagree with the first.

## Decision

All state changes are events appended to one totally ordered journal. In-memory state (`state.py`) is a deterministic projection: `State.apply(event)` is the only mutator and is a pure function of the prior state and the event. Command logic (`ledger.py`, `txn.py`, `settlement.py`, `disputes.py`) decides and returns draft events but never mutates state. Replaying the journal from the first event always yields the same state and the same state digest. A balance is never trusted: `integrity.invariants` recomputes every account from the immutable entries and compares with the cached figure.

## Consequences

- Any historical point can be reconstructed (`state_at`, `audit_trail`, `reconstruct_txn`, point-in-time `restore`).
- Recovery is replay. Cost is proportional to journal length unless a checkpoint is available (ADR 0007). Measured figures are in BENCHMARKS.md.
- The journal is never pruned in this version (see LIMITATIONS.md), so it grows without bound.
- Every defect class that corrupts state is detectable by replay, which the test suite exploits: tests replay live state and every historical prefix and compare.
