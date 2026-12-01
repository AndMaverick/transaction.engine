"""Real SIGKILL tests: a separate process is killed and the data directory is recovered.

Two kinds of kill are used: at a random moment (the kernel stops the process wherever
it happens to be) and at a named fault-injection point (the process kills itself the
Nth time it reaches it, so every journal, segment and checkpoint boundary is hit by a
genuine signal, not a simulated exception). After each kill the directory is reopened,
verified, and the same deterministic workload is resumed. The final hash-chain head
must equal that of an uninterrupted run, and every operation the dying process had
acknowledged must be present.
"""
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time

import pytest

import killworker as kw
from txengine import Engine
from txengine.clock import ManualClock
from txengine.txn import txn_id_for

HERE = os.path.dirname(os.path.abspath(__file__))
COUNT = int(os.environ.get("KILL_COUNT", "900"))
CYCLES = int(os.environ.get("KILL_CYCLES", "5"))


def spawn(data, ack, start, count, kill=None):
    cmd = [sys.executable, "-I", os.path.join(HERE, "killworker.py"), data, ack, str(start), str(count)] + ([kill] if kill else [])
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONHASHSEED": "random"}
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)


def read_acks(ack):
    done, recovered = {}, []
    if os.path.exists(ack):
        for line in open(ack).read().splitlines():
            if line.startswith("recovered "):
                recovered.append(json.loads(line[10:]))
            else:
                i, outcome = line.split(" ", 1)
                done[int(i)] = outcome
    return done, recovered


def check_acked_present(engine, acked):
    for i, outcome in acked.items():
        present = f"{kw.ORG}/{txn_id_for(kw.ORG, f'k{i}')}" in engine.state.txns
        assert present == (outcome == "ok"), f"op {i} acknowledged as {outcome} but present={present}"


@pytest.fixture(scope="module")
def reference(tmp_path_factory):
    root = tmp_path_factory.mktemp("kill")
    base = str(root / "base")
    kw.prepare(base)
    ref = str(root / "ref")
    shutil.copytree(base, ref)
    p = spawn(ref, str(root / "ref.ack"), 0, COUNT)
    out, err = p.communicate(timeout=300)
    assert p.returncode == 0, err.decode()
    return {"root": root, "base": base, "head": json.loads(out), "acks": read_acks(str(root / "ref.ack"))[0]}


def fresh(reference, name):
    d = str(reference["root"] / name)
    shutil.copytree(reference["base"], d)
    return d, str(reference["root"] / (name + ".ack"))


def recover_and_check(data, ack):
    eng = Engine(data, clock=ManualClock(kw.START_MS), fsync="always", segment_bytes=kw.SEGMENT_BYTES)
    done, _ = read_acks(ack)
    check_acked_present(eng, done)
    assert eng.verify("platform-admin")["ok"] and eng.check_invariants("platform-admin") == []
    torn = eng.recovery.truncated_bytes
    eng.close()
    return torn, done


def test_reference_run_is_deterministic_across_processes_and_hash_seeds(reference):
    d, ack = fresh(reference, "again")
    p = spawn(d, ack, 0, COUNT)
    out, err = p.communicate(timeout=300)
    assert p.returncode == 0, err.decode()
    assert json.loads(out) == reference["head"]
    assert "ok" in set(reference["acks"].values()) and len(reference["acks"]) == COUNT


def test_random_moment_sigkill_cycles_then_completion_matches_the_uninterrupted_run(reference):
    data, ack = fresh(reference, "random")
    rng = random.Random(20260101)
    torn_seen, progress = 0, 0
    for cycle in range(CYCLES):
        p = spawn(data, ack, max(progress - 5, 0), COUNT - max(progress - 5, 0))
        time.sleep(rng.uniform(0.3, 0.9))
        p.send_signal(signal.SIGKILL)
        p.wait()
        assert p.returncode == -signal.SIGKILL or p.returncode == 0
        torn, done = recover_and_check(data, ack)
        torn_seen += torn > 0
        progress = max(done, default=0)
    final = spawn(data, ack, max(progress - 5, 0), COUNT - max(progress - 5, 0))
    out, err = final.communicate(timeout=300)
    assert final.returncode == 0, err.decode()
    assert json.loads(out) == reference["head"], "after repeated kills the final state differs from the uninterrupted run"
    done, recovered = read_acks(ack)
    assert len(recovered) == CYCLES + 1
    print(f"random kills: {CYCLES}, recoveries that truncated a torn tail: {torn_seen}, progress at last kill: {progress}")


KILL_POINTS = [("wal.append.begin", 20), ("wal.append.partial", 20), ("wal.append.written", 57),
               ("wal.fsync", 101), ("wal.synced", 9), ("wal.segment.created", 3), ("wal.segment.synced", 4),
               ("store.after_append", 410), ("atomic.begin", 1), ("atomic.tmp_synced", 2), ("atomic.replaced", 1),
               ("ckpt.written", 2), ("ckpt.pruned", 1)]


@pytest.mark.parametrize("point,nth", KILL_POINTS)
def test_sigkill_at_a_named_boundary_recovers_and_converges(reference, point, nth):
    data, ack = fresh(reference, f"{point}-{nth}")
    p = spawn(data, ack, 0, COUNT, f"{point}:{nth}")
    p.communicate(timeout=300)
    assert p.returncode == -signal.SIGKILL, f"worker was not killed at {point}:{nth} (exit {p.returncode}); raise COUNT"
    torn, done = recover_and_check(data, ack)
    assert (torn > 0) == (point == "wal.append.partial")
    progress = max(done, default=0)
    final = spawn(data, ack, max(progress - 5, 0), COUNT - max(progress - 5, 0))
    out, err = final.communicate(timeout=300)
    assert final.returncode == 0, err.decode()
    assert json.loads(out) == reference["head"]
    shutil.rmtree(data)
