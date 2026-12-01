"""Schema migration: a version 1 data directory (produced by the schema 1 code, see tests/fixtures)."""
import json
import os
import shutil

import pytest

from helpers import PayEnv
from txengine import events
from txengine.engine import Engine
from txengine.errors import CorruptionError, MigrationRequired
from txengine.integrity import invariants, verify
from txengine.store import Store, migrate, restore

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture
def v1(tmp_path):
    dest = tmp_path / "v1"
    shutil.copytree(os.path.join(FIX, "v1_data"), dest)
    return dest, json.load(open(os.path.join(FIX, "v1_expected.json")))


def test_old_schema_is_refused_until_migrated(v1):
    dest, exp = v1
    with pytest.raises(MigrationRequired):
        Engine(str(dest))


def test_migration_preserves_state_history_and_hash_chain(v1):
    dest, exp = v1
    wal_before = {f: open(dest / "wal" / f, "rb").read() for f in os.listdir(dest / "wal")}
    rep = migrate(str(dest))
    assert rep["from_version"] == 1 and rep["to_version"] == events.SCHEMA_VERSION == 2
    assert rep["head_seq"] == exp["head"]["seq"] and rep["head_hash"] == exp["head"]["hash"]
    assert rep["state_digest"] == exp["head"]["digest"]                  # identical state after upgrade on read
    assert {f: open(dest / "wal" / f, "rb").read() for f in os.listdir(dest / "wal")} == wal_before    # journal bytes untouched
    assert json.load(open(dest / "meta.json"))["schema_version"] == 2


def test_migrated_engine_keeps_overdraft_semantics_and_accepts_new_writes(v1):
    dest, exp = v1
    migrate(str(dest))
    env = PayEnv(dest, fsync="never", providers={})
    accts = {a["id"]: a for a in env.engine.list_accounts(env.admin, env.org)}
    assert accts["od"]["overdraft_limit"] is None and accts["cust"]["overdraft_limit"] == 0
    assert {k: [v["balance"], v["overdraft_limit"]] for k, v in accts.items() if k in exp["balances"]} == \
        {k: v for k, v in exp["balances"].items()}
    t, _ = env.transfer("after-migration", "cust", "peer", "1.00")
    assert t["state"] == "posted"
    assert invariants(env.engine.state) == []
    assert env.engine.verify(env.platform)["ok"]
    env.engine.close()


def test_migration_is_idempotent_and_restart_safe(v1):
    dest, exp = v1
    a = migrate(str(dest))
    b = migrate(str(dest))
    assert a["state_digest"] == b["state_digest"] and b["from_version"] == 2


def test_migration_refuses_a_tampered_journal(v1):
    dest, exp = v1
    seg = sorted(os.listdir(dest / "wal"))[1]
    data = bytearray(open(dest / "wal" / seg, "rb").read())
    data[40] ^= 0x01
    open(dest / "wal" / seg, "wb").write(data)
    with pytest.raises(CorruptionError):
        migrate(str(dest))
    assert json.load(open(dest / "meta.json"))["schema_version"] == 1     # a failed migration changes nothing


def test_verify_and_audit_work_on_mixed_version_journals(v1):
    dest, exp = v1
    migrate(str(dest))
    env = PayEnv(dest, fsync="never", providers={})
    env.open_new = env.engine.open_account(env.admin, env.org, "fresh", "fresh", "USD", "liability", overdraft_limit=500)
    rep = env.engine.verify(env.platform)
    assert rep["ok"] and rep["events"] == exp["head"]["seq"] + 1
    trail = env.engine.audit_trail(env.aud, env.org, "account", "od")
    assert trail and trail[0]["type"] == "account_opened"
    env.engine.close()


def test_upcaster_chain_covers_every_changed_event_type():
    for (etype, v), fn in events.UPCASTERS.items():
        assert 1 <= v < events.SCHEMA_VERSION and callable(fn)
    out = events.upcast({"v": 1, "type": "account_opened", "data": {"allow_negative": True, "x": 1}})
    assert out["v"] == 2 and out["data"] == {"overdraft_limit": None, "x": 1}
    with pytest.raises(CorruptionError):
        events.upcast({"v": 3, "type": "x", "data": {}})


def test_bounded_overdraft_limit(tmp_path):
    from helpers import Env
    env = Env(tmp_path / "d")
    env.engine.open_account(env.admin, env.org, "cred", "cred", "USD", "liability", overdraft_limit=5000)
    env.wallet("b")
    assert env.transfer("k1", "cred", "b", "50.00")[0]["state"] == "posted"
    assert env.transfer("k2", "cred", "b", "0.01")[0]["state"] == "failed"
    assert env.bal("cred") == -5000
