# ADR 0010: Authorisation is enforced in the engine; platform administrators cannot move money

Status: accepted. Applies to version 0.1.0.

## Context

If authorisation lives in the HTTP layer, the library API and the service can disagree and every new front end must re-implement it.

## Decision

Every public `Engine` method takes a principal and authorises inside the commit lock against roles stored in ledger state, never roles supplied by the caller. Roles: `platform_admin` (organisations, credentials, system operations; no ledger permissions), `org_admin`, `operator`, `approver`, `auditor`. A principal belonging to an organisation sees any other organisation as non-existent (the same 404 as a missing one), so organisation existence is not an oracle. Identifiers are namespaced per organisation (`org/id`). Tokens are `id.secret`; only a SHA-256 of the secret is journaled and comparison is constant time. Public `Engine` methods validate argument types (`argcheck.py`) so only `TxError` escapes.

## Consequences

- Separation of duties (the platform administrator holds no ledger permissions) is a property of the permission table and is tested over HTTP for every role.
- Tokens are bearer secrets with optional expiry and revocation; there is no rotation workflow beyond issue and revoke.
