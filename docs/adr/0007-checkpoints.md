# ADR 0007: Checkpoints are an accelerator, never a source of truth

Status: accepted. Applies to version 0.1.0.

## Context

Replaying the whole journal at every start does not scale.

## Decision

A checkpoint is an atomic snapshot of state with a digest and the hash of the event at its sequence number. On open it is accepted only if its own digest matches and its head hash equals the hash of that event in the journal. Otherwise it is skipped (and recorded in `RecoveryInfo.skipped_checkpoints`) and recovery falls back to an older checkpoint or a full replay. The last three checkpoints are kept. Checkpoint files are written with write-temp, fsync, rename, fsync-directory.

## Consequences

- A corrupt or foreign checkpoint cannot change what the engine believes; at worst it costs replay time.
- Recovery time is bounded by the events since the last checkpoint (measured in BENCHMARKS.md).
- Checkpoints do not bound journal size (journal pruning is not implemented).
