# ADR 0011: Transactional outbox with at-least-once delivery and idempotent consumers

Status: accepted. Applies to version 0.1.0.

## Context

The engine must tell a payment provider about a decision and must survive a crash between the decision and the call, and between the call and the recording of its result.

## Decision

A transaction state change that needs external work writes an outbox message in the same atomic record. `processor.pump` delivers messages, calls the provider outside the lock and acknowledges delivery with a journal event. A crash re-delivers; every consumer effect is guarded by the transaction state and the provider is idempotent on the request id, so re-delivery has no second effect. An unknown outcome (timeout) is resolved by lookup before any retry. Providers in this repository are simulations with scripted or seeded faults; no real payment rail exists.

## Consequences

- Exactly-once effect is achieved by at-least-once delivery plus idempotency, and tested with scripted provider faults and crash injection.
- Integration with a real provider is out of scope and unverified.
