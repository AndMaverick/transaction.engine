"""Durability and recovery refusal paths that coverage showed were unexercised: every way a checkpoint can be wrong, records that
are checksum-valid but semantically wrong, restore and backup failure cleanup, and atomic write failure cleanup.

In every case the engine must either recover to the exact journal head or refuse with CorruptionError; it must never open on a
state that the journal does not justify.
"""
import json
import os
import shutil

import pytest

from helpers import Env
from txengine import store as storemod
from txengine.canon import canonical, digest
from txengine.engine import Engine
from txengine.errors import CorruptionError, ReplayError
from txengine.events import Draft
from txengine.integrity import invariants
from txengine.wal import encode_record, scan_buffer


def build(path, n=20, checkpoint_at=(8, 14)):
    env = Env(path)
    env.wallet("a", fund=1_000_000)
    env.wallet("b")
    for i in range(n):
        env.transfer(f"k{i}", "a", "b", f"{i + 1}.00")
        env.clock.advance(1000)
        if i in checkpoint_at:
            env.engine.checkpoint()
    head = env.engine.head()
    env.engine.close()
    return head


def ckpts(path):
    d = os.path.join(path, "checkpoints")
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.startswith("ckpt-"))


def reopen(path, **kw):
    e = Engine(str(path), **kw)
    return e


def test_every_kind_of_bad_checkpoint_is_skipped_and_recovery_still_reaches_the_exact_head(tmp_path):
    d = str(tmp_path / "d")
    head = build(d)
    newest = ckpts(d)[-1]
    original = open(newest, "rb").read()
    doc = json.loads(original)

    def put(obj):
        with open(newest, "wb") as f:
            f.write(canonical(obj) if not isinstance(obj, bytes) else obj)

    variants = {}
    bad = json.loads(original)
    bad["state"]["accounts"][next(iter(bad["state"]["accounts"]))]["debits"] += 1
    variants["state altered, digest stale"] = bad
    bad = json.loads(original)
    bad["seq"] += 1
    variants["file sequence disagrees with its name"] = bad
    bad = json.loads(original)
    bad["state"]["head_seq"] -= 1
    bad["state_digest"] = digest(bad["state"])
    variants["state head disagrees with the file"] = bad
    bad = json.loads(original)
    bad["state"]["head_hash"] = "0" * 64
    bad["state_digest"] = digest(bad["state"])
    variants["state from another journal (head hash differs)"] = bad
    variants["not json"] = b"{ this is not json"
    variants["wrong format number"] = {**doc, "format": 99}
    for name, v in variants.items():
        put(v)
        e = reopen(d)
        try:
            assert e.head() == head, name
            assert e.recovery.skipped_checkpoints and e.recovery.skipped_checkpoints[0]["seq"] == doc["seq"], name
            assert e.recovery.checkpoint_seq < doc["seq"], name           # fell back to an older checkpoint or full replay
            assert invariants(e.state) == [], name
        finally:
            e.abandon()
    # junk in the checkpoint directory is ignored, not trusted
    put(original)
    open(os.path.join(d, "checkpoints", "ckpt-notanumber.json"), "w").write("{}")
    e = reopen(d)
    assert e.recovery.checkpoint_seq == doc["seq"] and not e.recovery.skipped_checkpoints and e.head() == head
    e.close()


def test_checkpoint_ahead_of_the_journal_is_refused(tmp_path):
    long_dir, short_dir = str(tmp_path / "long"), str(tmp_path / "short")
    build(long_dir, n=20)
    build(short_dir, n=5, checkpoint_at=())                              # same start, far fewer events
    shutil.copy(ckpts(long_dir)[-1], os.path.join(short_dir, "checkpoints"))
    e = reopen(short_dir)
    try:
        assert e.recovery.skipped_checkpoints and "ahead" in e.recovery.skipped_checkpoints[0]["reason"]
        assert e.recovery.checkpoint_seq == 0 and invariants(e.state) == []
    finally:
        e.abandon()


def last_segment(path):
    d = os.path.join(path, "wal")
    return os.path.join(d, sorted(os.listdir(d))[-1])


def append_record(path, payload: bytes, seq=None):
    seg = last_segment(path)
    buf = open(seg, "rb").read()
    records, _, _, _ = scan_buffer(buf)
    first = records[-1][0] + 1 if seq is None else seq
    with open(seg, "ab") as f:
        f.write(encode_record(first, payload))


@pytest.mark.parametrize("payload", [b"not json at all", b"[]", b"{}", b'{"a":1}', b"[1,2]", b"[null]", b"[[]]", b"[{}]", b'[{"seq":"x"}]', b'[{"seq":true}]'])
def test_checksum_valid_but_meaningless_records_refuse_to_open(tmp_path, payload):
    """Regression D-014: a list of non-objects used to escape recovery as a TypeError instead of a CorruptionError."""
    d = str(tmp_path / "d")
    head = build(d, n=6, checkpoint_at=())
    append_record(d, payload, seq=head["seq"] + 1)
    with pytest.raises(CorruptionError):
        Engine(d)


def test_record_header_that_disagrees_with_its_first_event_refuses_to_open(tmp_path):
    d = str(tmp_path / "d")
    head = build(d, n=6, checkpoint_at=())
    seg = last_segment(d)
    records, _, _, _ = scan_buffer(open(seg, "rb").read())
    seq, payload = records[-1]
    raw = open(seg, "rb").read()
    cut = len(raw) - len(encode_record(seq, payload))
    with open(seg, "wb") as f:
        f.write(raw[:cut] + encode_record(seq + 7, payload))              # valid checksum, wrong header sequence
    with pytest.raises(CorruptionError):
        Engine(d)


def test_hash_valid_event_that_cannot_be_applied_is_a_replay_error_not_a_crash(tmp_path):
    d = str(tmp_path / "d")
    env = Env(d)
    env.wallet("a", fund=1000)
    st = env.engine.state
    events = env.engine.store.seal(st, [Draft("account_closed", env.org, {})], "system", st.last_ts + 1)   # correct chain, missing data
    env.engine.store.write(events)                                       # bypass apply, as a buggy writer or a hostile editor could
    env.engine.close()
    with pytest.raises(ReplayError):
        Engine(d)


def test_restore_refuses_a_manifest_that_does_not_describe_the_journal(tmp_path):
    d, bk = str(tmp_path / "d"), str(tmp_path / "bk")
    env = Env(d)
    env.wallet("a", fund=1000)
    env.wallet("b")
    env.transfer("t1", "a", "b", "1.00")
    env.engine.backup(env.platform, bk)
    env.engine.close()
    man_path = os.path.join(bk, "MANIFEST.json")
    man = json.load(open(man_path))
    man["state_digest"] = "f" * 64
    json.dump(man, open(man_path, "w"))
    dest = str(tmp_path / "restored")
    with pytest.raises(CorruptionError):
        storemod.restore(bk, dest)
    assert not os.path.exists(dest) and not os.path.exists(dest + ".partial")        # nothing half-built is left behind
    man["state_digest"] = json.load(open(man_path))["state_digest"]
    os.unlink(man_path)
    with pytest.raises(CorruptionError):
        storemod.restore(bk, dest)                                                    # no manifest at all


def test_failed_backup_leaves_no_destination_and_no_partial_directory(tmp_path, monkeypatch):
    d, bk = str(tmp_path / "d"), str(tmp_path / "bk")
    env = Env(d)
    env.wallet("a", fund=1000)

    def boom(self, src, dst, state):
        raise OSError("disk full")
    monkeypatch.setattr(storemod.Store, "_copy_prefix", boom)
    with pytest.raises(OSError):
        env.engine.backup(env.platform, bk)
    assert not os.path.exists(bk) and not os.path.exists(bk + ".partial")
    monkeypatch.undo()
    assert env.engine.backup(env.platform, bk)["head_seq"] == env.engine.state.head_seq     # and a retry works
    env.engine.close()


def test_backup_into_a_non_empty_directory_is_refused_and_an_empty_one_is_accepted(tmp_path):
    d = str(tmp_path / "d")
    env = Env(d)
    env.wallet("a", fund=1000)
    occupied, empty = tmp_path / "occupied", tmp_path / "empty"
    occupied.mkdir()
    (occupied / "x").write_text("x")
    empty.mkdir()
    with pytest.raises(CorruptionError):
        env.engine.backup(env.platform, str(occupied))
    assert env.engine.backup(env.platform, str(empty))["head_seq"] == env.engine.state.head_seq
    env.engine.close()


def test_atomic_write_failure_leaves_the_old_file_and_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "meta.json"
    storemod.atomic_write(str(target), b"old")

    def boom(a, b):
        raise OSError("rename failed")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        storemod.atomic_write(str(target), b"new")
    monkeypatch.undo()
    assert target.read_bytes() == b"old" and [p.name for p in tmp_path.iterdir()] == ["meta.json"]
