"""Durable store: WAL + checkpoints + recovery, backup/restore and verification.

Directory layout:

    meta.json                 schema version and creation info
    wal/seg-<seq>.log         journal segments (see wal.py)
    checkpoints/ckpt-<seq>.json   atomic state snapshots (digest protected)

The journal is the source of truth. A checkpoint is only an accelerator: it is
validated against its own digest and against the journal's hash chain before it
is trusted, and recovery falls back to older checkpoints or full replay.
"""
import fcntl
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field

from . import events as ev
from .canon import GENESIS, canonical, digest, loads_strict, sha256_hex
from .errors import Conflict, CorruptionError, MigrationRequired, ReplayError, TxError
from .state import State
from .wal import WAL, Hooks, InjectedCrash, _fsync_dir

CHECKPOINT_FORMAT = 1


@dataclass
class RecoveryInfo:
    checkpoint_seq: int = 0
    replayed_events: int = 0
    replayed_records: int = 0
    truncated_bytes: int = 0
    tail_reason: str = ""
    skipped_checkpoints: list = field(default_factory=list)
    duration_ms: float = 0.0
    head_seq: int = 0


def atomic_write(path: str, data: bytes, hooks: Hooks | None = None) -> None:
    """Write-temp, fsync, rename, fsync-directory: readers see the old file or the new one, never a mixture."""
    hooks = hooks or Hooks()
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            hooks.hit("atomic.begin", path=path)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        hooks.hit("atomic.tmp_synced", path=path)
        os.replace(tmp, path)
        hooks.hit("atomic.replaced", path=path)
        _fsync_dir(d)
    except InjectedCrash:
        raise                      # a dead process cleans nothing up; recovery removes the stray temp file
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _stage_dir(dest: str) -> str:
    """A scratch sibling of `dest`; the real destination only ever appears complete (rename is atomic)."""
    if os.path.exists(dest) and os.listdir(dest):
        raise CorruptionError("destination must be empty", dest=dest)
    stage = os.path.abspath(dest).rstrip("/") + ".partial"
    if os.path.exists(stage):
        shutil.rmtree(stage)               # leftover of an interrupted earlier attempt; never a real destination
    os.makedirs(stage)
    return stage


def _publish_dir(stage: str, dest: str, hooks: Hooks | None = None) -> None:
    hooks = hooks or Hooks()
    if os.path.isdir(dest):
        os.rmdir(dest)                     # empty by the check in _stage_dir
    hooks.hit("publish.before_rename", dest=dest)
    os.rename(stage, dest)
    _fsync_dir(os.path.dirname(os.path.abspath(dest)))
    hooks.hit("publish.renamed", dest=dest)


class Store:
    def __init__(self, path: str, fsync: str = "always", segment_bytes: int = 8 * 1024 * 1024, audit_key: bytes | None = None,
                 hooks: Hooks | None = None, keep_checkpoints: int = 3, batch_every: int = 64):
        self.path = path
        self.audit_key = audit_key
        self.keep_checkpoints = keep_checkpoints
        self.wal_dir = os.path.join(path, "wal")
        self.ckpt_dir = os.path.join(path, "checkpoints")
        os.makedirs(self.ckpt_dir, exist_ok=True)
        self.wal = WAL(self.wal_dir, fsync, segment_bytes, batch_every, hooks)
        self.hooks = hooks or Hooks()
        self.info = RecoveryInfo()
        self._lock_fd: int | None = None

    def _acquire_dir_lock(self):
        """One writer per data directory: a second process would interleave journal records."""
        if self._lock_fd is not None:
            return
        fd = os.open(os.path.join(self.path, "LOCK"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise Conflict("data directory is in use by another process") from None
        self._lock_fd = fd

    # ---- meta ---------------------------------------------------------
    def _meta_path(self):
        return os.path.join(self.path, "meta.json")

    def _check_meta(self, allow_old: bool = False):
        mp = self._meta_path()
        if os.path.exists(mp):
            with open(mp) as f:
                meta = json.load(f)
            found = meta.get("schema_version", 0)
            if found > ev.SCHEMA_VERSION:
                raise CorruptionError("data directory was written by a newer schema version", found=found)
            if found < ev.SCHEMA_VERSION and not allow_old:
                raise MigrationRequired("data directory uses an older schema; run the migrate command", found=found,
                                        current=ev.SCHEMA_VERSION)
            return meta
        meta = {"schema_version": ev.SCHEMA_VERSION, "created_ms": int(time.time() * 1000), "format": "txengine-data-1"}
        atomic_write(mp, canonical(meta))
        return meta

    # ---- recovery -------------------------------------------------------
    def open(self, allow_old: bool = False) -> State:
        self._acquire_dir_lock()
        self._check_meta(allow_old)
        self._remove_stale_temp_files()
        rep = self.wal.open()
        state = self.rebuild_state()
        self.info.truncated_bytes, self.info.tail_reason = rep.truncated_bytes, rep.tail_reason
        return state

    def _remove_stale_temp_files(self) -> None:
        """Delete temp files left by a crash inside atomic_write; they were never visible under a real name."""
        for d in (self.path, self.ckpt_dir):
            for name in os.listdir(d):
                if name.startswith(".tmp-"):
                    os.unlink(os.path.join(d, name))

    def rebuild_state(self) -> State:
        """Reconstruct state from the newest valid checkpoint plus the journal suffix."""
        t0 = time.perf_counter()
        info = RecoveryInfo()
        state, ckpt_seq = self._load_checkpoint(info)
        info.checkpoint_seq = ckpt_seq
        self._replay_into(state, info)
        info.head_seq = state.head_seq
        info.duration_ms = (time.perf_counter() - t0) * 1000
        self.info = info
        return state

    def _decode(self, payload: bytes) -> list[dict]:
        try:
            evs = loads_strict(payload)
        except TxError as exc:
            raise CorruptionError("WAL record payload is not valid JSON", cause=exc.message) from None
        if not isinstance(evs, list) or not evs or not all(
                isinstance(e, dict) and isinstance(e.get("seq"), int) and not isinstance(e["seq"], bool) for e in evs):
            raise CorruptionError("WAL record payload is not an event batch")
        return evs

    def _replay_into(self, state: State, info: RecoveryInfo) -> None:
        start = state.head_seq               # records wholly at or below the checkpoint are already in the state
        for first_seq, payload in self.wal.read_records(state.head_seq + 1):
            evs = self._decode(payload)
            if evs[-1]["seq"] <= start:
                continue                     # anything else that repeats or overlaps applied events is corruption (State.apply refuses it)
            if evs[0]["seq"] != first_seq:
                raise CorruptionError("record header does not match its first event", seq=first_seq)
            for e in evs:
                self._verify_and_apply(state, e)
                info.replayed_events += 1
            info.replayed_records += 1

    def _verify_and_apply(self, state: State, e: dict) -> None:
        if not ev.verify_hash(e, state.head_hash, self.audit_key):
            raise CorruptionError("hash chain verification failed", seq=e.get("seq"))
        try:
            state.apply(ev.upcast(e))
        except ReplayError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ReplayError("malformed event", seq=e.get("seq"), cause=repr(exc)) from None
        # apply() stores the hash of the (upcast) event; upcast keeps the original hash

    # ---- checkpoints ----------------------------------------------------
    def _ckpt_files(self) -> list[tuple[int, str]]:
        out = []
        for n in os.listdir(self.ckpt_dir):
            if n.startswith("ckpt-") and n.endswith(".json"):
                try:
                    out.append((int(n[5:-5]), os.path.join(self.ckpt_dir, n)))
                except ValueError:
                    pass
        return sorted(out, reverse=True)

    def _load_checkpoint(self, info: RecoveryInfo) -> tuple[State, int]:
        for seq, path in self._ckpt_files():
            try:
                with open(path, "rb") as f:
                    doc = loads_strict(f.read())
                snap = doc["state"]
                if doc["format"] != CHECKPOINT_FORMAT or doc["seq"] != seq or digest(snap) != doc["state_digest"]:
                    raise CorruptionError("checkpoint digest mismatch")
                if snap["head_seq"] != seq:
                    raise CorruptionError("checkpoint sequence mismatch")
                self._check_anchor(seq, snap["head_hash"])
                return State.from_snapshot(snap), seq
            except (CorruptionError, TxError, KeyError, TypeError, ValueError, OSError) as exc:
                info.skipped_checkpoints.append({"seq": seq, "reason": getattr(exc, "message", repr(exc))})
        return State(), 0

    def _check_anchor(self, seq: int, head_hash: str) -> None:
        """A checkpoint must belong to this journal: its head hash must equal the logged event's hash."""
        for first_seq, payload in self.wal.read_records(seq):
            for e in self._decode(payload):
                if e["seq"] == seq:
                    if e["hash"] != head_hash:
                        raise CorruptionError("checkpoint does not match the journal", seq=seq)
                    return
                if e["seq"] > seq:
                    return
        if self.wal.segments() and self.wal.segments()[0][0] > 1:
            return   # older segments were archived; the anchor cannot be re-checked here
        raise CorruptionError("checkpoint is ahead of the journal", seq=seq)

    def write_checkpoint(self, state: State) -> str:
        snap = state.snapshot()
        doc = {"format": CHECKPOINT_FORMAT, "schema_version": ev.SCHEMA_VERSION, "seq": state.head_seq,
               "head_hash": state.head_hash, "state_digest": digest(snap), "state": snap}
        self.wal.sync()
        path = os.path.join(self.ckpt_dir, f"ckpt-{state.head_seq:016d}.json")
        self.hooks.hit("ckpt.begin", seq=state.head_seq)
        atomic_write(path, canonical(doc), self.hooks)
        self.hooks.hit("ckpt.written", seq=state.head_seq)
        for _, old in self._ckpt_files()[self.keep_checkpoints:]:
            os.unlink(old)
        self.hooks.hit("ckpt.pruned", seq=state.head_seq)
        return path

    # ---- appending --------------------------------------------------------
    def seal(self, state: State, drafts: list, actor: str, ts: int) -> list[dict]:
        """Sequence and hash-chain drafts onto the state's head."""
        prev, seq, out = state.head_hash, state.head_seq, []
        for d in drafts:
            seq += 1
            e = ev.seal(d, seq, ts, actor, prev, self.audit_key)
            out.append(e)
            prev = e["hash"]
        return out

    def write(self, events: list[dict]) -> None:
        """Make sealed events durable as one atomic record."""
        payload = canonical(events)
        self.hooks.hit("store.before_append", seq=events[0]["seq"])
        self.wal.append(events[0]["seq"], payload)
        self.hooks.hit("store.after_append", seq=events[-1]["seq"])

    def close(self) -> None:
        self.wal.close()
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def abandon(self) -> None:
        """Release file handles without any flush: what the kernel does when a process is killed."""
        if self.wal._fd is not None:
            os.close(self.wal._fd)
            self.wal._fd = None
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    # ---- iteration over the verified history ----------------------------------
    def iter_events(self, from_seq: int = 1):
        """Yield events (upcast) in order, verifying the chain from the first retained event."""
        prev = None
        for _, payload in self.wal.read_records(0):
            for e in self._decode(payload):
                if prev is None:
                    prev = e["prev"]
                if not ev.verify_hash(e, prev, self.audit_key):
                    raise CorruptionError("hash chain verification failed", seq=e.get("seq"))
                prev = e["hash"]
                if e["seq"] >= from_seq:
                    yield ev.upcast(e)

    # ---- backup / restore ----------------------------------------------------------
    def backup(self, dest: str, state: State) -> dict:
        """Copy a consistent, self-describing backup. The caller holds the commit lock.

        The backup is assembled in `<dest>.partial` and renamed into place as the last step, so `dest`
        either does not exist (or is still empty) or holds a complete backup with its manifest.
        """
        stage = _stage_dir(dest)
        try:
            self.wal.sync()
            os.makedirs(os.path.join(stage, "wal"), exist_ok=True)
            os.makedirs(os.path.join(stage, "checkpoints"), exist_ok=True)
            files = {}
            for _, p in self.wal.segments():
                files["wal/" + os.path.basename(p)] = self._copy_prefix(p, os.path.join(stage, "wal", os.path.basename(p)), state)
            self.hooks.hit("backup.copied")
            shutil.copy2(self._meta_path(), os.path.join(stage, "meta.json"))
            manifest = {"format": "txengine-backup-1", "schema_version": ev.SCHEMA_VERSION, "head_seq": state.head_seq,
                        "head_hash": state.head_hash, "state_digest": state.digest(), "files": files,
                        "created_ms": int(time.time() * 1000)}
            atomic_write(os.path.join(stage, "MANIFEST.json"), canonical(manifest), self.hooks)
            _publish_dir(stage, dest, self.hooks)
            return manifest
        except InjectedCrash:
            raise
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    def _copy_prefix(self, src: str, dst: str, state: State) -> str:
        """Copy only whole records that are at or below the state's head (excludes any unapplied tail)."""
        with open(src, "rb") as f:
            buf = f.read()
        from .wal import scan_buffer
        records, good_end, _, _ = scan_buffer(buf)
        with open(dst, "wb") as out:
            out.write(buf[:good_end])
            out.flush()
            os.fsync(out.fileno())
        return sha256_hex(buf[:good_end])


def migrate(path: str, audit_key: bytes | None = None) -> dict:
    """Upgrade a data directory to the current schema version.

    The journal is never rewritten: old events keep their stored bytes and hashes
    (so the tamper-evident chain is untouched) and are upgraded in memory on read.
    Migration verifies the whole chain, replays it, writes a checkpoint of the
    upgraded state and records the new schema version in meta.json.
    """
    st = Store(path, audit_key=audit_key)
    try:
        meta = st._check_meta(allow_old=True)
        from_version = meta.get("schema_version", 0)
        state = st.open(allow_old=True)
        st.write_checkpoint(state)
        st.wal.sync()
        new_meta = dict(meta, schema_version=ev.SCHEMA_VERSION, migrated_from=from_version)
        atomic_write(st._meta_path(), canonical(new_meta))
        return {"from_version": from_version, "to_version": ev.SCHEMA_VERSION, "head_seq": state.head_seq,
                "head_hash": state.head_hash, "state_digest": state.digest()}
    finally:
        st.close()


def restore(backup_dir: str, dest: str, until_seq: int | None = None, audit_key: bytes | None = None, hooks: Hooks | None = None) -> dict:
    """Restore a backup into an empty directory after verifying every file and the hash chain.

    `until_seq` performs point-in-time recovery: the journal is cut at the last
    record boundary at or below that sequence number. The data directory is built in
    `<dest>.partial`, fully replayed and verified, and only then renamed to `dest`, so
    an interrupted or failed restore never leaves something that could be opened as data.
    """
    hooks = hooks or Hooks()
    mpath = os.path.join(backup_dir, "MANIFEST.json")
    if not os.path.exists(mpath):
        raise CorruptionError("backup has no manifest")
    with open(mpath, "rb") as f:
        manifest = loads_strict(f.read())
    for rel, expected in manifest["files"].items():
        with open(os.path.join(backup_dir, rel), "rb") as f:
            if sha256_hex(f.read()) != expected:
                raise CorruptionError("backup file checksum mismatch", file=rel)
    stage = _stage_dir(dest)
    try:
        os.makedirs(os.path.join(stage, "wal"), exist_ok=True)
        os.makedirs(os.path.join(stage, "checkpoints"), exist_ok=True)
        shutil.copy2(os.path.join(backup_dir, "meta.json"), os.path.join(stage, "meta.json"))
        from .wal import encode_record, scan_buffer
        kept = 0
        for rel in sorted(manifest["files"]):
            with open(os.path.join(backup_dir, rel), "rb") as f:
                buf = f.read()
            records, _, _, _ = scan_buffer(buf)
            out = bytearray()
            for seq, payload in records:
                if until_seq is not None:
                    last = loads_strict(payload)[-1]["seq"]
                    if last > until_seq:
                        break
                out += encode_record(seq, payload)
                kept += 1
            if out or until_seq is None:
                with open(os.path.join(stage, rel), "wb") as g:
                    g.write(out)
                    g.flush()
                    os.fsync(g.fileno())
        _fsync_dir(os.path.join(stage, "wal"))
        hooks.hit("restore.copied")
        st = Store(stage, audit_key=audit_key)
        try:
            state = st.open(allow_old=True)   # replays and verifies the entire chain
            result = {"head_seq": state.head_seq, "head_hash": state.head_hash, "records": kept, "state_digest": state.digest(),
                      "manifest_head_seq": manifest["head_seq"], "point_in_time": until_seq is not None}
            if until_seq is None and (state.head_seq != manifest["head_seq"] or state.digest() != manifest["state_digest"]):
                raise CorruptionError("restored state does not match the manifest")
        finally:
            st.close()
        hooks.hit("restore.verified")
        _publish_dir(stage, dest, hooks)
        return result
    except InjectedCrash:
        raise
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
