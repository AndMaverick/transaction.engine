import errno
import os

import pytest

from txengine.errors import CorruptionError, EngineDegraded
from txengine.wal import HEADER_SIZE, Hooks, InjectedCrash, WAL, encode_record, scan_buffer


def fill(path, n=5, size=40, **kw):
    w = WAL(str(path), **kw)
    w.open()
    for i in range(1, n + 1):
        w.append(i, (b"%03d" % i) * (size // 3))
    w.close()
    return w


def payloads(path):
    w = WAL(str(path))
    w.open()
    out = list(w.read_records())
    w.close()
    return out


def test_roundtrip_and_reopen_appends(tmp_path):
    fill(tmp_path, 5)
    assert [s for s, _ in payloads(tmp_path)] == [1, 2, 3, 4, 5]
    w = WAL(str(tmp_path))
    rep = w.open()
    assert rep.records == 5 and rep.truncated_bytes == 0 and w.last_seq == 5
    w.append(6, b"x")
    w.close()
    assert [s for s, _ in payloads(tmp_path)][-1] == 6


def test_segment_rotation_and_read_from_seq(tmp_path):
    fill(tmp_path, 30, size=60, segment_bytes=300)
    w = WAL(str(tmp_path))
    w.open()
    segs = w.segments()
    assert len(segs) > 3
    got = [s for s, _ in w.read_records(20)]
    assert got[0] <= 20 and got[-1] == 30 and 20 in got
    w.close()


@pytest.mark.parametrize("cut", range(1, 56))
def test_torn_tail_at_every_byte_offset_is_truncated(tmp_path, cut):
    fill(tmp_path, 3, size=30)
    seg = WAL(str(tmp_path)).segments()[0][1]
    full = os.path.getsize(seg)
    last_len = len(encode_record(3, b"x" * 30))
    with open(seg, "r+b") as f:
        f.truncate(full - min(cut, last_len))
    w = WAL(str(tmp_path))
    rep = w.open()
    expected = 3 if cut == 0 else 2
    assert rep.records == expected
    assert os.path.getsize(seg) == (full if cut == 0 else full - last_len)
    w.append(w.last_seq + 1, b"after")          # appends after recovery are valid
    w.close()
    assert len(payloads(tmp_path)) == expected + 1


def test_bit_flip_in_final_record_is_torn_tail_but_in_middle_is_corruption(tmp_path):
    fill(tmp_path, 4, size=30)
    seg = WAL(str(tmp_path)).segments()[0][1]
    data = bytearray(open(seg, "rb").read())
    rec = len(encode_record(1, b"x" * 30))
    data[3 * rec + HEADER_SIZE + 5] ^= 0x01               # last record payload
    open(seg, "wb").write(data)
    w = WAL(str(tmp_path))
    assert w.open().records == 3
    w.close()
    data = bytearray(open(seg, "rb").read())
    data[1 * rec + HEADER_SIZE + 5] ^= 0x40               # record 2 of 3: valid records follow
    open(seg, "wb").write(data)
    with pytest.raises(CorruptionError):
        WAL(str(tmp_path)).open()


def test_header_corruption_in_middle_is_detected(tmp_path):
    fill(tmp_path, 4, size=30)
    seg = WAL(str(tmp_path)).segments()[0][1]
    data = bytearray(open(seg, "rb").read())
    rec = len(encode_record(1, b"x" * 30))
    data[rec + 2] ^= 0xFF                                   # magic of record 2
    open(seg, "wb").write(data)
    with pytest.raises(CorruptionError):
        WAL(str(tmp_path)).open()


def test_garbage_tail_and_zero_fill_are_truncated(tmp_path):
    fill(tmp_path, 3)
    seg = WAL(str(tmp_path)).segments()[0][1]
    for junk in (b"\x00" * 100, os.urandom(77), b"TXW1" + b"\x00" * 3):
        size = os.path.getsize(seg)
        with open(seg, "ab") as f:
            f.write(junk)
        w = WAL(str(tmp_path))
        rep = w.open()
        assert rep.truncated_bytes == len(junk) and rep.records == 3
        w.close()
        assert os.path.getsize(seg) == size


def test_damaged_sealed_segment_is_fatal(tmp_path):
    fill(tmp_path, 20, size=60, segment_bytes=300)
    segs = WAL(str(tmp_path)).segments()
    with open(segs[0][1], "r+b") as f:
        f.seek(HEADER_SIZE + 3)
        f.write(b"\xff")
    with pytest.raises(CorruptionError):
        WAL(str(tmp_path)).open()


def test_every_single_bit_flip_invalidates_a_record():
    rec = encode_record(7, b"hello world")
    for i in range(len(rec)):
        for bit in range(8):
            bad = bytearray(rec)
            bad[i] ^= 1 << bit
            records, good_end, damaged, _ = scan_buffer(bytes(bad))
            assert records == [] and damaged and good_end == 0


class Boom(Hooks):
    def __init__(self, point, exc):
        self.point, self.exc = point, exc

    def hit(self, point, **ctx):
        if point == self.point:
            raise self.exc


def test_enospc_during_write_rolls_back_and_wal_stays_usable(tmp_path):
    w = WAL(str(tmp_path), hooks=Boom("wal.append.partial", OSError(errno.ENOSPC, "no space")))
    w.open()
    with pytest.raises(OSError):
        w.append(1, b"a" * 50)
    w.hooks = Hooks()
    w.append(1, b"b" * 50)
    w.close()
    assert payloads(tmp_path) == [(1, b"b" * 50)]


def test_fsync_failure_poisons_the_wal(tmp_path):
    w = WAL(str(tmp_path), hooks=Boom("wal.fsync", OSError(errno.EIO, "io")))
    w.open()
    with pytest.raises(EngineDegraded):
        w.append(1, b"x")
    w.hooks = Hooks()
    assert w.poisoned
    with pytest.raises(EngineDegraded):
        w.append(2, b"y")


def test_injected_crash_leaves_a_recoverable_file(tmp_path):
    for point in ("wal.append.begin", "wal.append.partial", "wal.append.written", "wal.fsync"):
        d = tmp_path / point
        w = WAL(str(d), hooks=Boom(point, InjectedCrash()))
        w.open()
        with pytest.raises(InjectedCrash):
            w.append(1, b"z" * 40)
        r = WAL(str(d))
        rep = r.open()
        assert rep.records in (0, 1)         # either the whole record or none; never a fragment
        r.close()


def test_batch_policy_syncs_every_n(tmp_path):
    calls = []

    class Count(Hooks):
        def hit(self, point, **ctx):
            if point == "wal.synced":
                calls.append(1)

    w = WAL(str(tmp_path), fsync="batch", batch_every=4, hooks=Count())
    w.open()
    for i in range(1, 10):
        w.append(i, b"p")
    assert len(calls) == 2
    w.sync()
    assert len(calls) == 3
    w.close()
