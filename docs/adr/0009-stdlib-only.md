# ADR 0009: Standard library only at runtime

Status: accepted. Applies to version 0.1.0.

## Context

A financial component with a dependency tree inherits its supply chain.

## Decision

The runtime imports only the Python standard library (`http.server` for the service, `json`, `hashlib`, `hmac`, `fractions`, `threading`, `fcntl`). Development tooling (pytest, hypothesis, coverage) is the only third-party code and is not distributed. The CycloneDX SBOM lists the runtime as having zero dependencies and the development tools separately.

## Consequences

- Nothing to patch except the interpreter.
- `http.server` is not a hardened production server: no TLS, no HTTP/2, thread per connection. The service is documented as something to run behind a TLS-terminating proxy on a trusted network (SECURITY.md, DEPLOYMENT.md).
- Requires Python 3.13 or newer (`requires-python`); this is the only version the suite was run on.
