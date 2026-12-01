"""Large seeded synthetic datasets: reproducibility, verification, recovery and isolation at volume.

All data comes from txengine.synth, which fabricates every name, account and amount
from a seeded generator. SCALE_TRANSFERS raises the volume (default keeps the suite light).
"""
import json
import os
import subprocess
import sys
import time

import pytest

from txengine import Engine, synth
from txengine.clock import ManualClock
from txengine.integrity import invariants

N = int(os.environ.get("SCALE_TRANSFERS", "12000"))
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("scale") / "d")
    t0 = time.perf_counter()
    summary = synth.build(d, seed=42, orgs=3, accounts_per_org=60, transfers=N, payments=N // 20, checkpoint_every=4000,
                          segment_bytes=1024 * 1024)
    summary["build_seconds"] = round(time.perf_counter() - t0, 2)
    return d, summary


def reopen(d):
    return Engine(d, clock=ManualClock(synth.START_MS + 10**9), fsync="never")


def test_dataset_has_the_advertised_volume_and_variety(dataset):
    d, s = dataset
    assert s["events"] > N * 2 and s["transfers_submitted"] == N
    assert {"posted", "settled"} <= set(s["states"]) or {"posted", "partially_settled"} <= set(s["states"]) or "posted" in s["states"]
    print(f"scale dataset: {s['events']} events, states {s['states']}, built in {s['build_seconds']} s")
    wal_dir = os.path.join(d, "wal")
    assert len(os.listdir(wal_dir)) >= 3                               # the journal really spans several segments
    assert os.listdir(os.path.join(d, "checkpoints"))


def test_full_verification_of_the_large_journal(dataset):
    d, s = dataset
    e = reopen(d)
    try:
        assert e.head() == s["head"]
        rep = e.verify("platform-admin")
        assert rep["ok"] and rep["events"] == s["events"], rep
        assert invariants(e.state) == []
        assert e.state.digest() == e.store.rebuild_state().digest()
    finally:
        e.close()


def test_checkpoint_assisted_recovery_equals_full_replay_and_replays_less(dataset, tmp_path):
    d, s = dataset
    e = reopen(d)
    with_ckpt = e.recovery
    e.close()
    import shutil
    full = str(tmp_path / "full")
    shutil.copytree(d, full)
    shutil.rmtree(os.path.join(full, "checkpoints"))
    os.makedirs(os.path.join(full, "checkpoints"))
    e2 = reopen(full)
    assert e2.head() == s["head"]
    assert with_ckpt.checkpoint_seq > 0 and with_ckpt.replayed_events < e2.recovery.replayed_events == s["events"]
    print(f"recovery: full replay {e2.recovery.replayed_events} events in {e2.recovery.duration_ms:.0f} ms; "
          f"checkpoint at {with_ckpt.checkpoint_seq} + {with_ckpt.replayed_events} events in {with_ckpt.duration_ms:.0f} ms")
    e2.close()


def test_organisations_stay_separate_and_each_trial_balance_balances(dataset):
    d, s = dataset
    e = reopen(d)
    try:
        for i in (1, 2, 3):
            org, adm = f"synth-org-{i}", f"synth-org-{i}-admin"
            tb = e.trial_balance(adm, org, "2024-12-31")
            assert tb["balanced"]
            mine = {a["id"] for a in e.list_accounts(adm, org)}
            assert "w000" in mine and len(mine) == 60 + 5
        other = e.state.accounts["synth-org-2/w000"]
        assert other.org == "synth-org-2"
        from txengine.errors import NotFound
        with pytest.raises(NotFound):
            e.get_account("synth-org-1-admin", "synth-org-2", "w000")
        reports = [e.reconciliation_report("synth-org-1-ops", "synth-org-1", b["id"]) for b in e.list_batches("synth-org-1-ops", "synth-org-1")]
        assert reports and all(r["ledger_agrees"] for r in reports if r["state"] == "settled")
    finally:
        e.close()


def test_same_seed_gives_identical_history_across_processes_and_hash_seeds_and_other_seed_differs(tmp_path):
    code = ("import sys, json; sys.path.insert(0, %r); from txengine import synth; "
            "s = synth.build(sys.argv[1], seed=int(sys.argv[2]), orgs=2, accounts_per_org=12, transfers=700, payments=60); "
            "print(json.dumps(s['head']))" % SRC)
    heads = []
    for name, seed, hashseed in (("a", 7, "1"), ("b", 7, "12345"), ("c", 8, "1")):
        out = subprocess.run([sys.executable, "-I", "-c", code, str(tmp_path / name), str(seed)], capture_output=True, text=True,
                             env={"PYTHONHASHSEED": hashseed, "PATH": os.environ.get("PATH", "")}, timeout=120)
        assert out.returncode == 0, out.stderr
        heads.append(json.loads(out.stdout))
    assert heads[0] == heads[1], "same seed produced different histories"
    assert heads[0]["hash"] != heads[2]["hash"]
