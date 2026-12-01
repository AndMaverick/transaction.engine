"""Crash injection at every journal, segment and checkpoint boundary of a full workload.

The workload (crashlib.workload) is first run once with a recorder that logs every
fault-injection point it passes and the durable state after each commit. Then, for
each recorded hit, a fresh copy of the base directory is run again and the process
"dies" at exactly that hit (InjectedCrash, file handles dropped without a flush).
Recovery must land on the exact commit boundary the hit position implies, verify
clean, and finishing the workload by retrying the interrupted command must produce
the same final hash-chain head and state digest as the crash-free run.
"""
import os
import random
import shutil

import pytest

import crashlib as cl
from txengine.clock import ManualClock

PRE_WRITE = {"wal.append.begin", "wal.append.partial", "store.before_append", "wal.segment.created", "wal.segment.synced"}
EXPECTED_POINTS = PRE_WRITE | {"wal.append.written", "wal.fsync", "wal.synced", "wal.append.done", "store.after_append",
                               "ckpt.begin", "atomic.begin", "atomic.tmp_synced", "atomic.replaced", "ckpt.written", "ckpt.pruned"}


@pytest.fixture(scope="module")
def recorded(tmp_path_factory):
    root = tmp_path_factory.mktemp("crash")
    base = str(root / "base")
    cl.build_base(base)
    ops = cl.workload()
    rec = cl.Recorder()
    d = str(root / "recording")
    cl.copy_base(base, d)
    clock = ManualClock()
    e = cl.open_engine(d, clock, cl.make_providers(), hooks=rec)
    rec.prime(e)
    cl.run_ops(e, clock, ops)
    final = e.head()
    states = {t.state for t in e.state.txns.values()}
    e.close()
    shutil.rmtree(d)
    return {"base": base, "ops": ops, "rec": rec, "final": final, "root": root, "states": states}


def one_case(recorded, n, tmp):
    rec, ops, final = recorded["rec"], recorded["ops"], recorded["final"]
    d = os.path.join(tmp, f"case{n}")
    cl.copy_base(recorded["base"], d)
    clock, providers, hooks, progress = ManualClock(), cl.make_providers(), cl.CrashAt(n), [0]
    e = cl.open_engine(d, clock, providers, hooks=hooks)
    try:
        cl.run_ops(e, clock, ops, 0, progress)
    except cl.InjectedCrash:
        pass
    else:
        raise AssertionError(f"hit {n} was never reached; the workload is not deterministic")
    e.abandon()
    point, expected_head = rec.hits[n - 1]
    assert hooks.point == point, f"hit {n}: replay diverged ({hooks.point} != {point})"
    e2 = cl.open_engine(d, clock, providers)
    head = e2.head()
    assert head["seq"] == expected_head, f"hit {n} {point}: recovered seq {head['seq']}, expected {expected_head}"
    assert head["digest"] == rec.digests[expected_head], f"hit {n} {point}: recovered state is not the committed state"
    assert (e2.recovery.truncated_bytes > 0) == (point == "wal.append.partial"), f"hit {n} {point}: torn tail handling"
    assert e2.verify(cl.PLATFORM)["ok"], f"hit {n} {point}: verification failed"
    assert e2.check_invariants(cl.PLATFORM) == []
    for dirpath, _, files in os.walk(d):
        assert not [f for f in files if f.startswith(".tmp-")], f"hit {n} {point}: stray temp file survived recovery"
    cl.run_ops(e2, clock, ops, progress[0])          # the client retries the in-flight command, then carries on
    assert e2.head() == final, f"hit {n} {point}: retry diverged from the crash-free run"
    assert e2.verify(cl.PLATFORM)["ok"]
    e2.close()
    shutil.rmtree(d)
    return point


def test_recording_run_covers_every_injection_point(recorded):
    seen = {p for p, _ in recorded["rec"].hits}
    assert EXPECTED_POINTS <= seen, EXPECTED_POINTS - seen
    assert len(recorded["rec"].hits) > 250
    assert {"posted", "reversed", "settled", "expired", "rejected"} & recorded["states"]   # the workload exercised real lifecycles


def test_crash_at_every_hit_recovers_to_the_exact_commit_boundary_and_retry_converges(recorded, tmp_path):
    total = len(recorded["rec"].hits)
    points = {}
    for n in range(1, total + 1):
        p = one_case(recorded, n, str(tmp_path))
        points[p] = points.get(p, 0) + 1
    assert sum(points.values()) == total
    assert EXPECTED_POINTS <= set(points)
    print(f"crash cases run: {total}; per point: {dict(sorted(points.items()))}")


def test_segment_rolls_and_checkpoints_happened_during_the_sweep(recorded):
    pts = [p for p, _ in recorded["rec"].hits]
    assert pts.count("wal.segment.created") >= 5
    assert pts.count("ckpt.written") == 2


# ---- randomised workloads with a crash at a random hit (hypothesis picks both) -------------
from hypothesis import given, settings, strategies as st  # noqa: E402


@settings(max_examples=15, deadline=None)
@given(data=st.data())
def test_random_transfer_scripts_survive_a_crash_at_any_hit(data, tmp_path_factory):
    root = tmp_path_factory.mktemp("rnd")
    base = str(root / "base")
    cl.build_base(base)
    wallets = ["w0", "w1", "w2", "w3"]
    script = data.draw(st.lists(st.tuples(st.sampled_from(wallets), st.sampled_from(wallets), st.integers(1, 90_000),
                                          st.integers(0, 5)), min_size=3, max_size=10))
    ops = [(lambda c, i=i, s=s, d_=d_, a=a: c.tr(f"r-{k}-{s}-{d_}-{a}", s, d_, f"{a // 100}.{a % 100:02d}") if s != d_ else None)
           for i, (s, d_, a, k) in enumerate(script)]
    ops.append(lambda c: c.e.checkpoint())

    def run(hooks):
        d = str(root / f"run{random.random()}")
        cl.copy_base(base, d)
        clock = ManualClock()
        e = cl.open_engine(d, clock, cl.make_providers(), hooks=hooks)
        if isinstance(hooks, cl.Recorder):
            hooks.prime(e)
        prog = [0]
        try:
            cl.run_ops(e, clock, ops, 0, prog)
            return d, e, clock, prog, False
        except cl.InjectedCrash:
            e.abandon()
            return d, e, clock, prog, True

    rec = cl.Recorder()
    d, e, clock, _, crashed = run(rec)
    assert not crashed
    final = e.head()
    e.close()
    n = data.draw(st.integers(1, len(rec.hits)))
    hooks = cl.CrashAt(n)
    d, e, clock, prog, crashed = run(hooks)
    assert crashed
    point, expected_head = rec.hits[n - 1]
    e2 = cl.open_engine(d, clock, cl.make_providers())
    assert e2.head()["seq"] == expected_head and e2.head()["digest"] == rec.digests[expected_head]
    # providers are not involved in this workload, so a fresh provider set is equivalent
    cl.run_ops(e2, clock, ops, prog[0])
    assert e2.head() == final
    assert e2.check_invariants(cl.PLATFORM) == []
    e2.close()
    shutil.rmtree(root, ignore_errors=True)


# ---- backup and restore are crash-safe: the destination appears complete or not at all -------------
class CrashOn(cl.Hooks):
    def __init__(self, point):
        self.point = point

    def hit(self, point, **ctx):
        if point == self.point:
            raise cl.InjectedCrash(point)


@pytest.mark.parametrize("point", ["backup.copied", "atomic.begin", "atomic.tmp_synced", "atomic.replaced", "publish.before_rename",
                                   "publish.renamed"])
def test_a_crash_during_backup_never_leaves_a_half_written_backup_at_the_destination(recorded, tmp_path, point):
    from txengine.store import restore
    d = str(tmp_path / "live")
    cl.copy_base(recorded["base"], d)
    clock = ManualClock()
    hooks = CrashOn(point)
    hooks.point = "never"                                       # arm after the workload so only the backup is interrupted
    e = cl.open_engine(d, clock, cl.make_providers(), hooks=hooks)
    cl.run_ops(e, clock, recorded["ops"])
    head = e.head()
    hooks.point = point
    dest = str(tmp_path / "bk")
    with pytest.raises(cl.InjectedCrash):
        e.backup(cl.PLATFORM, dest)
    e.abandon()
    if os.path.exists(dest) and os.listdir(dest):               # only possible after the atomic rename: then it must be whole
        assert point == "publish.renamed"
        assert restore(dest, str(tmp_path / "r0"))["head_seq"] == head["seq"]
    else:
        assert not os.path.exists(os.path.join(dest, "MANIFEST.json"))
    e2 = cl.open_engine(d, clock, cl.make_providers())          # the live engine recovers and a fresh attempt succeeds
    if os.path.exists(dest):
        shutil.rmtree(dest)
    m = e2.backup(cl.PLATFORM, dest)
    assert m["head_seq"] == head["seq"] and e2.head() == head
    assert restore(dest, str(tmp_path / "r1"))["state_digest"] == head["digest"]
    e2.close()


@pytest.mark.parametrize("point", ["restore.copied", "restore.verified", "publish.before_rename", "publish.renamed"])
def test_a_crash_during_restore_never_leaves_something_that_opens_as_data(recorded, tmp_path, point):
    from txengine.store import restore
    d = str(tmp_path / "live")
    cl.copy_base(recorded["base"], d)
    clock = ManualClock()
    e = cl.open_engine(d, clock, cl.make_providers())
    cl.run_ops(e, clock, recorded["ops"])
    head = e.head()
    bk = str(tmp_path / "bk")
    e.backup(cl.PLATFORM, bk)
    e.close()
    dest = str(tmp_path / "restored")
    with pytest.raises(cl.InjectedCrash):
        restore(bk, dest, hooks=CrashOn(point))
    if os.path.exists(dest):                                    # present only after the atomic rename, and then complete
        assert point == "publish.renamed"
        e3 = cl.open_engine(dest, ManualClock(), cl.make_providers(), fsync="never")
        assert e3.head() == head
        e3.close()
        shutil.rmtree(dest)
    r = restore(bk, dest)                                       # a retry cleans the scratch directory and succeeds
    assert r["state_digest"] == head["digest"] and not os.path.exists(dest + ".partial")


def test_a_failed_restore_leaves_no_destination_behind(recorded, tmp_path):
    from txengine.errors import CorruptionError
    from txengine.store import restore
    d = str(tmp_path / "live")
    cl.copy_base(recorded["base"], d)
    clock = ManualClock()
    e = cl.open_engine(d, clock, cl.make_providers())
    cl.run_ops(e, clock, recorded["ops"])
    bk = str(tmp_path / "bk")
    e.backup(cl.PLATFORM, bk)
    e.close()
    seg = os.path.join(bk, "wal", sorted(os.listdir(os.path.join(bk, "wal")))[0])
    with open(seg, "r+b") as f:
        f.seek(40)
        f.write(b"\xff")
    dest = str(tmp_path / "restored")
    with pytest.raises(CorruptionError):
        restore(bk, dest)
    assert not os.path.exists(dest) and not os.path.exists(dest + ".partial")
    os.makedirs(dest)
    open(os.path.join(dest, "x"), "w").close()
    with pytest.raises(CorruptionError):
        restore(bk, dest)                                       # a non-empty destination is refused and untouched
    assert os.listdir(dest) == ["x"]
