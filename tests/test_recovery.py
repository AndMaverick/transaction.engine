import json
import os

import pytest

from helpers import Env, PayEnv
from txengine import wal as walmod
from txengine.canon import canonical
from txengine.engine import Engine
from txengine.errors import CorruptionError, EngineDegraded, Forbidden
from txengine.integrity import invariants, state_at
from txengine.store import restore
from txengine.wal import HEADER_SIZE, Hooks, scan_buffer, encode_record


def workload(env, n=30):
    env.wallet("a", fund=1_000_000)
    env.wallet("b")
    for i in range(n):
        env.transfer(f"w{i}", "a" if i % 2 == 0 else "b", "b" if i % 2 == 0 else "a", f"{i + 1}.00")
        env.clock.advance(1000)


def test_reopen_reproduces_state_exactly(tmp_path):
    env = Env(tmp_path / "d")
    workload(env)
    before = env.engine.head()
    env = env.reopen()
    assert env.engine.head() == before
    assert env.engine.recovery.replayed_events == before["seq"]
    assert invariants(env.engine.state) == []
    env.engine.close()


def test_checkpoint_plus_suffix_equals_full_replay(tmp_path):
    env = Env(tmp_path / "d")
    workload(env, 10)
    env.engine.checkpoint()
    workload_more = [env.transfer(f"x{i}", "a", "b", "1.00") for i in range(5)]
    head = env.engine.head()
    env = env.reopen()
    assert env.engine.recovery.checkpoint_seq > 0 and env.engine.recovery.replayed_events < head["seq"]
    assert env.engine.head() == head
    # a journal-only replay agrees with the checkpointed recovery
    from txengine.store import Store
    full = Store(env.engine.store.path)
    full.wal.open()
    from txengine.state import State
    from txengine.store import RecoveryInfo
    st = State()
    full._replay_into(st, RecoveryInfo())
    assert st.digest() == head["digest"]
    full.close()
    env.engine.close()


def test_corrupt_or_foreign_checkpoints_are_skipped_not_trusted(tmp_path):
    env = Env(tmp_path / "d")
    workload(env, 8)
    path = env.engine.checkpoint()
    head = env.engine.head()
    env.engine.close()
    doc = json.loads(open(path).read())
    doc["state"]["accounts"]["acme/a"]["credits"] += 1            # tamper with the snapshot body
    open(path, "w").write(json.dumps(doc))
    env = Env(tmp_path / "d")
    assert env.engine.head() == head
    assert env.engine.recovery.skipped_checkpoints and env.engine.recovery.checkpoint_seq == 0
    env.engine.close()


def test_checkpoint_from_another_history_is_rejected(tmp_path):
    a, b = Env(tmp_path / "a"), Env(tmp_path / "b")
    workload(a, 6)
    workload(b, 6)
    b.transfer("diverge", "a", "b", "9.99")
    ckpt_b = b.engine.checkpoint()
    a.engine.close()
    b.engine.close()
    os.replace(ckpt_b, os.path.join(tmp_path / "a", "checkpoints", os.path.basename(ckpt_b)))
    a2 = Env(tmp_path / "a")
    assert a2.engine.recovery.checkpoint_seq == 0 and a2.engine.recovery.skipped_checkpoints
    a2.engine.close()


def test_torn_tail_loses_only_the_unacknowledged_command_and_retry_is_safe(tmp_path):
    env = Env(tmp_path / "d", fsync="always")
    workload(env, 6)
    t_ok, _ = env.transfer("last", "a", "b", "1.00")
    seg = env.engine.store.wal.segments()[-1][1]
    env.engine.close()
    data = open(seg, "rb").read()
    recs, good_end, _, _ = scan_buffer(data)
    last_len = len(encode_record(*recs[-1]))
    with open(seg, "r+b") as f:
        f.truncate(len(data) - last_len // 2)                      # crash mid-write of the final record
    env = Env(tmp_path / "d")
    assert env.engine.recovery.truncated_bytes > 0
    assert not any(t.idem_key == "last" for t in env.engine.state.txns.values())
    t_retry, dup = env.transfer("last", "a", "b", "1.00")            # the client retries with the same key
    assert not dup and t_retry["state"] == "posted"
    assert invariants(env.engine.state) == []
    env.engine.close()


def rewrite_record(seg, index, mutate):
    data = open(seg, "rb").read()
    recs, _, _, _ = scan_buffer(data)
    out = bytearray()
    for i, (seq, payload) in enumerate(recs):
        if i == index:
            evs = json.loads(payload)
            mutate(evs)
            payload = canonical(evs)                                # attacker recomputes the CRC
        out += encode_record(seq, payload)
    open(seg, "wb").write(out)


def test_tampering_with_event_content_is_detected_even_with_valid_checksums(tmp_path):
    env = Env(tmp_path / "d")
    workload(env, 6)
    seg = env.engine.store.wal.segments()[0][1]
    env.engine.close()

    def inflate(evs):
        for e in evs:
            if e["type"] == "entry_posted":
                e["data"]["lines"][0]["amount"] += 1
                e["data"]["lines"][1]["amount"] += 1
                return
    recs, _, _, _ = scan_buffer(open(seg, "rb").read())
    idx = next(i for i, (_, p) in enumerate(recs) if b'"entry_posted"' in p)
    rewrite_record(seg, idx, inflate)
    with pytest.raises(CorruptionError):
        Env(tmp_path / "d")


def test_keyed_chain_resists_a_full_rehash_by_an_attacker_without_the_key(tmp_path):
    key = b"k" * 32
    env = Env(tmp_path / "d", audit_key=key)
    workload(env, 4)
    head = env.engine.head()
    env.engine.close()
    # without the key the journal cannot even be opened
    with pytest.raises(CorruptionError):
        Env(tmp_path / "d")
    env = Env(tmp_path / "d", audit_key=key)
    assert env.engine.head() == head
    env.engine.close()


def test_verify_reports_clean_and_detects_damage(tmp_path):
    env = Env(tmp_path / "d")
    workload(env, 12)
    rep = env.engine.verify(env.platform)
    assert rep["ok"] and rep["events"] == env.engine.head()["seq"] and rep["errors"] == []
    with pytest.raises(Forbidden):
        env.engine.verify(env.admin)
    seg = env.engine.store.wal.segments()[0][1]
    env.engine.close()
    recs, _, _, _ = scan_buffer(open(seg, "rb").read())
    rewrite_record(seg, 3, lambda evs: evs[0].update(ts=evs[0]["ts"] + 1))
    from txengine.integrity import verify
    from txengine.store import Store
    s = Store(str(tmp_path / "d"))
    s.wal.open()
    rep = verify(s)
    assert not rep["ok"] and "hash chain" in rep["errors"][0]
    s.close()


def test_backup_restore_roundtrip_and_point_in_time(tmp_path):
    env = Env(tmp_path / "d")
    workload(env, 10)
    mid = env.engine.head()
    workload2 = [env.transfer(f"y{i}", "a", "b", "2.00") for i in range(5)]
    end = env.engine.head()
    m = env.engine.backup(env.platform, str(tmp_path / "bk"))
    assert m["head_seq"] == end["seq"]
    env.engine.close()
    r = restore(str(tmp_path / "bk"), str(tmp_path / "restored"))
    assert r["head_seq"] == end["seq"] and r["state_digest"] == end["digest"]
    again = Env(tmp_path / "restored")
    assert again.engine.head() == end
    again.engine.close()
    pit = restore(str(tmp_path / "bk"), str(tmp_path / "pit"), until_seq=mid["seq"])
    assert pit["head_seq"] == mid["seq"] and pit["state_digest"] == mid["digest"]


def test_restore_refuses_damaged_backups(tmp_path):
    env = Env(tmp_path / "d")
    workload(env, 5)
    env.engine.backup(env.platform, str(tmp_path / "bk"))
    env.engine.close()
    seg = next(p for p in (tmp_path / "bk" / "wal").iterdir())
    data = bytearray(seg.read_bytes())
    data[HEADER_SIZE + 10] ^= 0xFF
    seg.write_bytes(data)
    with pytest.raises(CorruptionError):
        restore(str(tmp_path / "bk"), str(tmp_path / "out"))
    with pytest.raises(CorruptionError):
        restore(str(tmp_path / "nothing"), str(tmp_path / "out2"))


def test_historical_reconstruction_by_sequence(tmp_path):
    env = Env(tmp_path / "d")
    env.wallet("a", fund=1000)
    env.wallet("b")
    seq1 = env.engine.head()["seq"]
    env.transfer("k", "a", "b", "4.00")
    h = env.engine.state_at(env.admin, env.org, seq1)
    assert h["balances"]["a"] == 1000 and h["balances"]["b"] == 0
    now = env.engine.state_at(env.admin, env.org, env.engine.head()["seq"])["balances"]
    assert now["a"] == 600 and now["b"] == 400
    assert state_at(env.engine.store, seq1).head_seq == seq1
    env.engine.close()


def test_audit_trail_and_transaction_reconstruction(penv):
    e = penv.engine
    penv.wallet("cust", fund=100_000)
    t, _ = penv.pay("p1", "cust", "10.00")
    e.pump()
    trail = e.audit_trail(penv.aud, penv.org, "txn", t["id"])
    types = [x["type"] for x in trail]
    assert types[0] == "txn_submitted" and {"hold_placed", "entry_posted", "txn_transitioned", "batch_item_added"} <= set(types)
    assert all(len(x["hash"]) == 64 for x in trail)
    rec = e.reconstruct_txn(penv.aud, penv.org, t["id"])
    assert rec["final_state"] == e.get_txn(penv.ops, penv.org, t["id"])["state"] == "posted"
    assert [h["to"] for h in rec["history"]] == ["authorized", "posted"]
    with pytest.raises(Forbidden):
        e.audit_trail(penv.ops, penv.org, "txn", t["id"])


def test_velocity_decisions_are_identical_after_recovery(tmp_path):
    """Regression D-002: the velocity index must be rebuilt the same way it is maintained live."""
    env = Env(tmp_path / "d")
    env.wallet("a", fund=10_000_000)
    env.wallet("b")
    env.engine.set_policy(env.admin, env.org, {"rules": [{"type": "max_amount", "currency": "USD", "limit": 5000},
                                                         {"type": "velocity", "currency": "USD", "window_ms": 60_000, "max_count": 3}]})
    assert env.transfer("big", "a", "b", "60.00")[0]["state"] == "rejected"
    env.transfer("v1", "a", "b", "1.00")
    env.transfer("v2", "a", "b", "1.00")
    live = {k: list(v) for k, v in env.engine.state.velocity.items()}
    env = env.reopen()
    assert {k: list(v) for k, v in env.engine.state.velocity.items()} == live
    assert env.transfer("v3", "a", "b", "1.00")[0]["state"] == "posted"
    assert env.transfer("v4", "a", "b", "1.00")[0]["state"] == "rejected"
    env.engine.close()


class FailAt(Hooks):
    def __init__(self, point, exc, times=1):
        self.point, self.exc, self.times = point, exc, times

    def hit(self, point, **ctx):
        if point == self.point and self.times > 0:
            self.times -= 1
            raise self.exc


def test_failed_journal_write_rolls_back_memory_and_engine_stays_usable(tmp_path):
    import errno
    hooks = FailAt("wal.append.partial", OSError(errno.ENOSPC, "disk full"), times=0)
    env = Env(tmp_path / "d", hooks=hooks)
    env.wallet("a", fund=1000)
    env.wallet("b")
    head = env.engine.head()
    hooks.times = 1
    with pytest.raises(EngineDegraded):
        env.transfer("k", "a", "b", "1.00")
    assert env.engine.head() == head                  # nothing leaked into memory
    t, dup = env.transfer("k", "a", "b", "1.00")      # the same request now succeeds, exactly once
    assert not dup and t["state"] == "posted" and env.bal("b") == 100
    assert invariants(env.engine.state) == []
    env.engine.close()


def test_fsync_failure_makes_the_engine_read_only(tmp_path):
    import errno
    hooks = FailAt("wal.fsync", OSError(errno.EIO, "io error"), times=0)
    env = Env(tmp_path / "d", hooks=hooks, fsync="always")
    env.wallet("a", fund=1000)
    env.wallet("b")
    hooks.times = 1
    with pytest.raises(EngineDegraded):
        env.transfer("k", "a", "b", "1.00")
    with pytest.raises(EngineDegraded):
        env.transfer("k2", "a", "b", "1.00")
    assert env.bal("a") >= 0                          # reads still work
    env.engine.close()
    again = Env(tmp_path / "d")                       # restart recovers to a consistent state
    assert invariants(again.engine.state) == []
    again.engine.close()


def test_apply_failure_never_reaches_the_journal(tmp_path, monkeypatch):
    env = Env(tmp_path / "d")
    env.wallet("a", fund=1000)
    env.wallet("b")
    head = env.engine.head()
    from txengine.state import State
    orig = State._on_entry_posted
    def buggy(self, ev, d):
        if d["entry_id"].startswith("e-t-"):
            raise RuntimeError("bug")
        return orig(self, ev, d)
    monkeypatch.setattr(State, "_on_entry_posted", buggy)
    with pytest.raises(RuntimeError):
        env.transfer("k", "a", "b", "1.00")
    monkeypatch.setattr(State, "_on_entry_posted", orig)
    assert env.engine.head() == head
    env.engine.close()
    assert Env(tmp_path / "d").engine.head() == head   # the journal never saw the bad batch


def test_schema_from_the_future_is_refused(tmp_path):
    env = Env(tmp_path / "d")
    env.engine.close()
    meta = tmp_path / "d" / "meta.json"
    m = json.loads(meta.read_text())
    m["schema_version"] = 99
    meta.write_text(json.dumps(m))
    with pytest.raises(CorruptionError):
        Env(tmp_path / "d")
