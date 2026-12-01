"""Segmented write-ahead log with checksummed, length-prefixed records.

Record layout (big endian):

    magic   4 bytes  b"TXW1"
    seq     8 bytes  sequence number of the first event in the record
    length  4 bytes  payload length
    crc32   4 bytes  CRC-32 of (seq || length || payload)
    payload `length` bytes

One record is the unit of atomicity: all events of one command share a record
and become durable (or are discarded as a torn tail) together.

Recovery rules for the active (last) segment:
  * an incomplete or checksum-failing record with no valid record after it is a
    torn tail and is truncated away;
  * a damaged record that is followed by a valid record is mid-log corruption
    and raises CorruptionError (nothing is silently dropped);
  * sealed (non-last) segments must be intact.

fsync policies: "always" (a record is durable when append returns), "batch"
(fsync every `batch_every` appends or on sync(); records acknowledged since the
last fsync may be lost on power failure), "never" (tests only).

A failed append rolls the file back to the last good offset. If rollback or
fsync itself fails the WAL is poisoned and refuses further writes, because the
on-disk state is then unknown (an fsync error cannot be retried safely).
"""
import os
import re
import struct
import zlib
from dataclasses import dataclass, field

from .errors import CorruptionError, EngineDegraded

MAGIC = b"TXW1"
HEADER = struct.Struct(">4sQII")
HEADER_SIZE = HEADER.size
MAX_RECORD = 64 * 1024 * 1024
_SEG_RE = re.compile(r"^seg-(\d{16})\.log$")


class InjectedCrash(BaseException):
    """Raised by fault hooks to simulate process death at a named point."""


class Hooks:
    """Fault-injection interface; the default does nothing."""

    def hit(self, point: str, **ctx) -> None:
        return None


def encode_record(seq: int, payload: bytes) -> bytes:
    head = struct.pack(">QI", seq, len(payload))
    crc = zlib.crc32(payload, zlib.crc32(head))
    return HEADER.pack(MAGIC, seq, len(payload), crc) + payload


def _valid_at(buf: bytes, off: int):
    """Return (seq, payload, end) if a valid record starts at `off`, else None."""
    if off + HEADER_SIZE > len(buf):
        return None
    magic, seq, length, crc = HEADER.unpack_from(buf, off)
    if magic != MAGIC or length > MAX_RECORD:
        return None
    end = off + HEADER_SIZE + length
    if end > len(buf):
        return None
    payload = buf[off + HEADER_SIZE:end]
    if zlib.crc32(payload, zlib.crc32(struct.pack(">QI", seq, length))) != crc:
        return None
    return seq, payload, end


def scan_buffer(buf: bytes):
    """Parse records until the first invalid one.

    Returns (records, good_end, tail_damaged, valid_after) where `valid_after`
    reports whether any valid record exists beyond the damage point.
    """
    records, off = [], 0
    while off < len(buf):
        rec = _valid_at(buf, off)
        if rec is None:
            nxt = off + 1
            while True:
                nxt = buf.find(MAGIC, nxt)
                if nxt < 0:
                    return records, off, True, False
                if _valid_at(buf, nxt) is not None:
                    return records, off, True, True
                nxt += 1
        records.append((rec[0], rec[1]))
        off = rec[2]
    return records, off, False, False


@dataclass
class RecoveryReport:
    segments: int = 0
    records: int = 0
    truncated_bytes: int = 0
    tail_reason: str = ""
    notes: list = field(default_factory=list)


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class WAL:
    def __init__(self, directory: str, fsync: str = "always", segment_bytes: int = 8 * 1024 * 1024,
                 batch_every: int = 64, hooks: Hooks | None = None):
        if fsync not in ("always", "batch", "never"):
            raise ValueError("fsync must be always, batch or never")
        self.dir = directory
        self.fsync_policy = fsync
        self.segment_bytes = segment_bytes
        self.batch_every = batch_every
        self.hooks = hooks or Hooks()
        self._fd: int | None = None
        self._size = 0
        self._unsynced = 0
        self._poisoned: str | None = None
        self.last_seq = 0
        os.makedirs(directory, exist_ok=True)

    # ---- discovery -------------------------------------------------
    def segments(self) -> list[tuple[int, str]]:
        out = []
        for name in os.listdir(self.dir):
            m = _SEG_RE.match(name)
            if m:
                out.append((int(m.group(1)), os.path.join(self.dir, name)))
        return sorted(out)

    def _seg_path(self, first_seq: int) -> str:
        return os.path.join(self.dir, f"seg-{first_seq:016d}.log")

    # ---- recovery / open ------------------------------------------
    def open(self) -> RecoveryReport:
        """Validate all segments, truncate a torn tail and prepare for appending."""
        report = RecoveryReport()
        segs = self.segments()
        report.segments = len(segs)
        for idx, (_, path) in enumerate(segs):
            with open(path, "rb") as f:
                buf = f.read()
            records, good_end, damaged, valid_after = scan_buffer(buf)
            report.records += len(records)
            last = idx == len(segs) - 1
            if damaged:
                if not last:
                    raise CorruptionError("sealed WAL segment is damaged", segment=os.path.basename(path), offset=good_end)
                if valid_after:
                    raise CorruptionError("WAL corruption before valid records (not a torn tail)",
                                          segment=os.path.basename(path), offset=good_end)
                report.truncated_bytes = len(buf) - good_end
                report.tail_reason = "incomplete or checksum-failing final record"
                with open(path, "r+b") as f:
                    f.truncate(good_end)
                    f.flush()
                    os.fsync(f.fileno())
                buf_len = good_end
            else:
                buf_len = len(buf)
            if records:
                self.last_seq = records[-1][0]
            if last:
                self._size = buf_len
                self._open_active(path)
        if not segs:
            self._size = 0
        return report

    def _open_active(self, path: str) -> None:
        self._fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        self._active_path = path

    def _new_segment(self, first_seq: int) -> None:
        if self._fd is not None:
            os.fsync(self._fd)
            os.close(self._fd)
            self._fd = None
        path = self._seg_path(first_seq)
        self._fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self._active_path = path
        self._size = 0
        self.hooks.hit("wal.segment.created", seq=first_seq, path=path)
        _fsync_dir(self.dir)
        self.hooks.hit("wal.segment.synced", seq=first_seq, path=path)

    # ---- append ---------------------------------------------------
    def _check(self):
        if self._poisoned:
            raise EngineDegraded(f"WAL poisoned: {self._poisoned}")

    def append(self, seq: int, payload: bytes) -> None:
        self._check()
        if len(payload) > MAX_RECORD:
            raise CorruptionError("record too large")
        if self._fd is None or (self._size >= self.segment_bytes and self._size > 0):
            self._new_segment(seq)
        data = encode_record(seq, payload)
        start = self._size
        try:
            self.hooks.hit("wal.append.begin", seq=seq, path=self._active_path, size=start)
            half = len(data) // 2
            self._write_all(data[:half])
            self.hooks.hit("wal.append.partial", seq=seq)
            self._write_all(data[half:])
            self._size += len(data)
            self.hooks.hit("wal.append.written", seq=seq, path=self._active_path, size=self._size)
        except InjectedCrash:
            raise
        except BaseException:
            self._rollback(start)
            raise
        self._unsynced += 1
        if self.fsync_policy == "always" or (self.fsync_policy == "batch" and self._unsynced >= self.batch_every):
            self.sync()
        self.last_seq = seq
        self.hooks.hit("wal.append.done", seq=seq)

    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self._fd, view)
            view = view[n:]

    def _rollback(self, start: int) -> None:
        try:
            os.ftruncate(self._fd, start)
            self._size = start
        except OSError as exc:
            self._poisoned = f"rollback failed: {exc}"

    def sync(self) -> None:
        if self._fd is None or self._unsynced == 0:
            return
        try:
            self.hooks.hit("wal.fsync", seq=self.last_seq)
            os.fsync(self._fd)
        except InjectedCrash:
            raise
        except OSError as exc:
            self._poisoned = f"fsync failed: {exc}"
            raise EngineDegraded(self._poisoned) from exc
        self._unsynced = 0
        self.hooks.hit("wal.synced", seq=self.last_seq, path=self._active_path, size=self._size)

    def inspect(self) -> list[dict]:
        """Read-only health report per segment; never modifies a file."""
        out = []
        segs = self.segments()
        for idx, (first, path) in enumerate(segs):
            with open(path, "rb") as f:
                buf = f.read()
            records, good_end, damaged, valid_after = scan_buffer(buf)
            out.append({"segment": os.path.basename(path), "records": len(records), "bytes": len(buf), "good_bytes": good_end,
                        "damaged": damaged, "valid_after_damage": valid_after, "last": idx == len(segs) - 1})
        return out

    # ---- reading --------------------------------------------------
    def read_records(self, from_seq: int = 0):
        """Yield (first_seq, payload) for records that may hold events >= from_seq."""
        segs = self.segments()
        start = 0
        for i, (first, _) in enumerate(segs):
            if first <= from_seq:
                start = i
        for idx in range(start, len(segs)):
            path = segs[idx][1]
            with open(path, "rb") as f:
                buf = f.read()
            records, _, damaged, _ = scan_buffer(buf)
            if damaged and idx != len(segs) - 1:
                raise CorruptionError("sealed WAL segment is damaged", segment=os.path.basename(path))
            for seq, payload in records:
                yield seq, payload

    def close(self) -> None:
        if self._fd is not None:
            try:
                if self._unsynced and not self._poisoned:
                    os.fsync(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None

    @property
    def poisoned(self) -> str | None:
        return self._poisoned
