"""The txe command line, driven in process: every subcommand, its output and its exit status."""
import json
import os

import pytest

from txengine.cli import main
from txengine import Engine


def run(capsys, *argv):
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def jrun(capsys, *argv):
    code, out, err = run(capsys, *argv)
    return code, json.loads(out), err


@pytest.fixture
def data(tmp_path, capsys):
    d = str(tmp_path / "data")
    code, out, err = run(capsys, "init", "--data", d)
    assert code == 0 and "cannot be shown again" in err
    return d, out.strip()


def test_init_prints_a_usable_token_once_and_refuses_a_second_bootstrap(data, capsys):
    d, token = data
    e = Engine(d)
    try:
        assert e.principal_info(e.authenticate(token))["roles"] == ["platform_admin"]
    finally:
        e.close()
    code, out, err = run(capsys, "init", "--data", d)
    assert code == 1 and json.loads(err)["error"]["code"] == "forbidden" and out == ""


def populate(d, token):
    e = Engine(d)
    try:
        p = e.authenticate(token)
        e.create_org(p, "acme", "Acme")
        e.create_principal(p, "acme", "adm", ["org_admin"])
        e.create_principal(p, "acme", "ops", ["operator"])
        e.open_period("adm", "acme", "y", "2020-01-01", "2099-12-31")
        e.open_account("adm", "acme", "bank", "bank", "USD", "asset", allow_negative=True)
        e.open_account("adm", "acme", "w1", "w1", "USD", "liability")
        e.open_account("adm", "acme", "w2", "w2", "USD", "liability")
        e.post_entry("adm", "acme", "f1", [{"account": "bank", "side": "D", "amount": 5000, "currency": "USD"},
                                           {"account": "w1", "side": "C", "amount": 5000, "currency": "USD"}], "2026-01-01")
        t, _ = e.submit("ops", "acme", "k1", {"kind": "transfer", "src": "w1", "dst": "w2", "amount": "10.00", "currency": "USD"})
        return t["id"], e.head()
    finally:
        e.close()


def test_verify_recover_checkpoint_and_audit(data, capsys):
    d, token = data
    tid, head = populate(d, token)
    code, rep, _ = jrun(capsys, "verify", "--data", d)
    assert code == 0 and rep["ok"] and rep["head_seq"] == head["seq"] and rep["head_hash"] == head["hash"]
    code, rec, _ = jrun(capsys, "recover", "--data", d)
    assert code == 0 and rec["head"] == head and rec["recovery"]["truncated_bytes"] == 0
    code, ck, _ = jrun(capsys, "checkpoint", "--data", d)
    assert code == 0 and os.path.exists(ck["checkpoint"])
    code, rec2, _ = jrun(capsys, "recover", "--data", d)
    assert rec2["recovery"]["checkpoint_seq"] == head["seq"] and rec2["recovery"]["replayed_events"] == 0 and rec2["head"] == head
    for kind, ident in (("txn", tid), ("txn-history", tid), ("account", "w1"), ("entry", "f1")):
        code, trail, _ = jrun(capsys, "audit", "--data", d, "--org", "acme", "--kind", kind, "--id", ident)
        assert code == 0 and trail


def test_verify_exits_nonzero_on_a_damaged_journal(data, capsys):
    d, token = data
    populate(d, token)
    seg = sorted(os.listdir(os.path.join(d, "wal")))[0]
    path = os.path.join(d, "wal", seg)
    raw = bytearray(open(path, "rb").read())
    raw[len(raw) // 2] ^= 0xFF
    open(path, "wb").write(bytes(raw))
    code, rep, _ = jrun(capsys, "verify", "--data", d)
    assert code == 2 and not rep["ok"] and rep["errors"]


def test_backup_restore_point_in_time_and_refusals(data, capsys, tmp_path):
    d, token = data
    tid, head = populate(d, token)
    bk, r1, r2 = (str(tmp_path / n) for n in ("bk", "r1", "r2"))
    code, man, _ = jrun(capsys, "backup", "--data", d, "--dest", bk)
    assert code == 0 and man["head_seq"] == head["seq"]
    code, res, _ = jrun(capsys, "restore", "--backup", bk, "--dest", r1)
    assert code == 0 and res["head_hash"] == head["hash"] and not res["point_in_time"]
    code, rep, _ = jrun(capsys, "verify", "--data", r1)
    assert code == 0 and rep["ok"]
    code, res, _ = jrun(capsys, "restore", "--backup", bk, "--dest", r2, "--until-seq", "5")
    assert code == 0 and res["point_in_time"] and res["head_seq"] <= 5
    code, out, err = run(capsys, "restore", "--backup", bk, "--dest", r1)         # destination not empty
    assert code == 1 and json.loads(err)["error"]["code"] == "corruption"
    code, out, err = run(capsys, "backup", "--data", d, "--dest", r1)
    assert code == 1


def test_audit_key_file_is_required_for_a_keyed_journal_and_must_be_long_enough(tmp_path, capsys):
    d = str(tmp_path / "keyed")
    key = tmp_path / "key"
    key.write_bytes(b"0123456789abcdef0123456789abcdef\n")
    code, out, _ = run(capsys, "init", "--data", d, "--audit-key-file", str(key))
    assert code == 0
    code, rep, _ = jrun(capsys, "verify", "--data", d, "--audit-key-file", str(key))
    assert code == 0 and rep["ok"]
    code, out, err = run(capsys, "recover", "--data", d)                           # no key: refused, never silently accepted
    assert code == 1 and json.loads(err)["error"]["code"] == "corruption"
    short = tmp_path / "short"
    short.write_bytes(b"tiny")
    with pytest.raises(SystemExit):
        main(["recover", "--data", d, "--audit-key-file", str(short)])


def test_migrate_a_schema_one_directory(tmp_path, capsys):
    import shutil
    src = os.path.join(os.path.dirname(__file__), "fixtures", "v1_data")
    d = str(tmp_path / "v1")
    shutil.copytree(src, d)
    code, out, err = run(capsys, "recover", "--data", d)
    assert code == 1 and json.loads(err)["error"]["code"] == "migration_required"
    code, res, _ = jrun(capsys, "migrate", "--data", d)
    assert code == 0 and res["to_version"] > res["from_version"]
    code, rep, _ = jrun(capsys, "verify", "--data", d)
    assert code == 0 and rep["ok"]


def test_synth_is_deterministic_and_verifies(tmp_path, capsys):
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    args = ("--seed", "3", "--orgs", "2", "--accounts", "6", "--transfers", "40", "--payments", "5")
    code, ra, _ = jrun(capsys, "synth", "--data", a, *args)
    code2, rb, _ = jrun(capsys, "synth", "--data", b, *args)
    assert code == code2 == 0 and ra["head"] == rb["head"] and ra["events"] == rb["events"]
    code, rep, _ = jrun(capsys, "verify", "--data", a)
    assert code == 0 and rep["ok"]


def test_version_and_usage(capsys):
    with pytest.raises(SystemExit) as ex:
        main(["--version"])
    assert ex.value.code == 0 and capsys.readouterr().out.strip() == "0.1.0"
    with pytest.raises(SystemExit) as ex:
        main([])
    assert ex.value.code == 2


def test_audit_is_read_only_and_works_beside_a_live_writer(data, capsys):
    """Regression D-012: `txe audit` used to open the WAL for writing, which truncates a torn tail and would race a live writer."""
    d, token = data
    tid, head = populate(d, token)
    seg = os.path.join(d, "wal", sorted(os.listdir(os.path.join(d, "wal")))[-1])
    with open(seg, "ab") as f:
        f.write(b"TXW1\x00\x00\x00")                                   # the start of a record that has not finished being written
    size, mtime = os.path.getsize(seg), os.stat(seg).st_mtime_ns
    from txengine.store import Store
    holder = Store(d)
    holder._acquire_dir_lock()
    try:
        code, trail, _ = jrun(capsys, "audit", "--data", d, "--org", "acme", "--kind", "txn", "--id", tid)
    finally:
        holder.close()
    assert code == 0 and trail
    assert os.path.getsize(seg) == size and os.stat(seg).st_mtime_ns == mtime     # untouched, torn bytes included
