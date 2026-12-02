"""Backward compatibility and interrupted-operation recovery against data written by genuine schema 1 code.

Fixtures (`tests/fixtures/v1_ckpt_*`) were written by commit a197947, the last commit with schema
version 1, using `tests/fixtures/make_v1_ckpt.py`. Unlike `v1_data` (journal only), this directory
holds a schema 1 checkpoint with journal records after it, and there is an old-format backup.
The expected head hash, state digest and balances were taken from the old code, not from this one.
"""
import json
import os
import shutil

import pytest

from txengine import events
from txengine.clock import ManualClock
from txengine.engine import Engine
from txengine.errors import MigrationRequired
from txengine.integrity import invariants
from txengine.store import Store, migrate, restore

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
EXP = json.load(open(os.path.join(FIX, "v1_ckpt_expected.json")))


@pytest.fixture
def v1(tmp_path):
    dest = tmp_path / "v1"
    shutil.copytree(os.path.join(FIX, "v1_ckpt_data"), dest)
    return str(dest)


def _platform(engine):
    return next(p.id for p in engine.state.principals.values() if p.org is None)


def test_fixture_is_schema_1_with_a_checkpoint_and_a_journal_suffix(v1):
    assert json.load(open(os.path.join(v1, "meta.json")))["schema_version"] == 1 != events.SCHEMA_VERSION
    assert os.listdir(os.path.join(v1, "checkpoints")) == [EXP["checkpoint_file"]]
    assert EXP["checkpoint_seq"] < EXP["head"]["seq"]


def test_schema_1_checkpoint_is_refused_until_migrated(v1):
    with pytest.raises(MigrationRequired):
        Engine(v1)


def test_schema_1_checkpoint_is_trusted_not_skipped_and_the_suffix_is_replayed(v1):
    st = Store(v1)
    state = st.open(allow_old=True)
    try:
        assert st.info.checkpoint_seq == EXP["checkpoint_seq"] and st.info.skipped_checkpoints == []
        assert state.head_seq == EXP["head"]["seq"] and state.head_hash == EXP["head"]["hash"]
    finally:
        st.close()


def test_migrated_state_equals_the_state_the_old_code_computed(v1):
    rep = migrate(v1)
    assert rep["from_version"] == 1 and rep["head_hash"] == EXP["head"]["hash"]
    assert rep["state_digest"] == EXP["head"]["digest"]
    e = Engine(v1, fsync="never", clock=ManualClock())
    try:
        assert {a.id: [a.balance, a.overdraft_limit] for a in e.state.accounts.values()} == EXP["balances"]
        assert e.verify(_platform(e))["ok"] and invariants(e.state) == []
        t, _ = e.submit("ops", "acme", "after-mig", {"kind": "transfer", "src": "cust", "dst": "peer", "amount": "1.00", "currency": "USD"})
        assert t["state"] == "posted" and invariants(e.state) == []
        e.checkpoint()
    finally:
        e.close()
    e = Engine(v1, fsync="never", clock=ManualClock())
    try:
        assert e.verify(_platform(e))["ok"]
    finally:
        e.close()


def test_a_schema_1_backup_restores_and_then_migrates(tmp_path):
    dest = str(tmp_path / "restored")
    restore(os.path.join(FIX, "v1_ckpt_backup"), dest)
    with pytest.raises(MigrationRequired):
        Engine(dest)
    assert migrate(dest)["head_hash"] == EXP["head"]["hash"]


def test_a_torn_final_record_written_by_the_old_code_is_dropped_on_migration(v1):
    segs = sorted(os.listdir(os.path.join(v1, "wal")))
    seg = os.path.join(v1, "wal", segs[-1])
    with open(seg, "r+b") as f:
        f.truncate(os.path.getsize(seg) - 25)           # an append interrupted part way through its last record
    rep = migrate(v1)
    assert rep["head_seq"] == EXP["head"]["seq"] - 1    # the torn record was never complete, so it is not applied
    e = Engine(v1, fsync="never", clock=ManualClock())
    try:
        assert e.verify(_platform(e))["ok"] and invariants(e.state) == []
    finally:
        e.close()


def test_a_stale_temp_file_from_an_interrupted_checkpoint_does_not_block_migration(v1):
    stale = os.path.join(v1, "checkpoints", f".tmp-ckpt-{EXP['head']['seq']:016d}.json")
    open(stale, "wb").write(b'{"format":')
    assert migrate(v1)["head_hash"] == EXP["head"]["hash"]
    assert not os.path.exists(stale)
