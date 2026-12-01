# ADR 0005: Hash-chained events with an optional keyed (HMAC) chain

Status: accepted. Applies to version 0.1.0.

## Context

Checksums detect accidental damage. They do not make deliberate edits detectable, because an editor can recompute them.

## Decision

Each event carries `prev` (the hash of the previous event) and `hash` over its canonical encoding plus `prev`. Encoding is canonical JSON (sorted keys, no whitespace, ASCII only, floats rejected). With an audit key file the hash is an HMAC, so someone who can write the journal but does not hold the key cannot forge a consistent chain. Verification (`txe verify`, `Engine.verify`) re-derives checksums, the chain, sequence continuity, a full replay and the accounting invariants.

## Consequences

- Editing, dropping, duplicating or reordering any record is refused on open or verify; the journal mutation tests cover every field of every event.
- Deleting the final record (or the last few) is indistinguishable from a command that was never written, so the chain alone cannot detect tail deletion. An externally stored head hash would. This is a documented limitation, not a hidden one (LIMITATIONS.md).
- Without an audit key the chain is tamper-evident only against someone who does not recompute it.
