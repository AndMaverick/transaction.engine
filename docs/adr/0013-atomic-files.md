# ADR 0013: Atomic file replacement and staged directory publish

Status: accepted. Applies to version 0.1.0.

## Context

Checkpoints, metadata, backups and restores are the files an operator trusts most and touches during incidents.

## Decision

Single files are replaced with write-temp, fsync, rename, fsync-directory. Backups and restores are assembled in a `<dest>.partial` sibling, verified, and renamed into place as the last step, so the destination either does not exist or is complete. Temp files left by a crash are removed on open. Restore verifies every file against the manifest checksums and replays the whole chain before publishing, and supports point-in-time restore to a record boundary.

## Consequences

- A crash at any stage of backup or restore leaves no half-built directory that could open as empty data (defect D-010 was exactly that).
- Backup is a copy of whole WAL records under the commit lock, so it pauses commits for its duration.
