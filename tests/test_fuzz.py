"""Fuzzing: hostile input at the engine API, the HTTP surface, the parsers and the journal bytes.

Properties checked everywhere: only the documented error taxonomy (TxError) ever
escapes; a rejected command leaves no trace; accepted commands keep the accounting
invariants; damaged storage is either refused (CorruptionError) or recovered to a
real commit boundary and never silently accepted as something else.
"""
import json
import os
import random
import shutil
import socket
import struct

import pytest
from hypothesis import HealthCheck, Phase, given, settings, strategies as st

import crashlib as cl
from apihelp import Client, Stack
from helpers import Env, PayEnv
from txengine import wal
from txengine.canon import canonical, loads_strict
from txengine.clock import ManualClock
from txengine.errors import CorruptionError, TxError, ValidationError

# ---- value generators ------------------------------------------------------------------------
scalars = st.one_of(st.none(), st.booleans(), st.integers(-2**70, 2**70), st.floats(allow_nan=True, allow_infinity=True),
                    st.text(max_size=30), st.binary(max_size=8),
                    st.sampled_from(["", "USD", "EUR", "JPY", "w0", "w1", "acme", "1.00", "-1.00", "0", "1e3", "1.005", "9" * 40,
                                     "2023-11-14", "2023-02-30", "frozen", "transfer", "payment", "\n", "\x00", "a" * 300, "bank-USD"]))
junk = st.recursive(scalars, lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=8), c, max_size=4), max_leaves=14)
json_values = st.recursive(st.none() | st.booleans() | st.integers(-2**63, 2**63) | st.text(max_size=20),
                           lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=8), c, max_size=4), max_leaves=14)

VALID_TRANSFER = {"kind": "transfer", "src": "w0", "dst": "w1", "amount": "1.00", "currency": "USD", "memo": "m"}
VALID_LINES = [{"account": "w0", "side": "D", "amount": 100, "currency": "USD"}, {"account": "w1", "side": "C", "amount": 100, "currency": "USD"}]


def mutate(template, data):
    """Replace, delete or add one field of a valid structure with hostile content."""
    out = json.loads(json.dumps(template))
    if isinstance(out, dict) and out:
        k = data.draw(st.sampled_from(sorted(out)))
        action = data.draw(st.sampled_from(["replace", "delete", "add"]))
        if action == "replace":
            out[k] = data.draw(junk)
        elif action == "delete":
            del out[k]
        else:
            out[data.draw(st.text(max_size=8))] = data.draw(junk)
    elif isinstance(out, list) and out:
        i = data.draw(st.integers(0, len(out) - 1))
        out[i] = mutate(out[i], data) if data.draw(st.booleans()) else data.draw(junk)
    return out


OUTCOMES: dict = {}       # command -> [accepted, rejected]
REJECTIONS: dict = {}     # error code -> count


def V(d, choices, p_junk=0.12):
    """A plausible value most of the time, hostile content occasionally."""
    if d.draw(st.integers(0, 99)) < p_junk * 100:
        return d.draw(junk)
    return d.draw(st.one_of(st.just(choices[0]), st.sampled_from(choices)))     # the first choice is the well-formed default


def live(e, attr):
    return sorted({getattr(x, "id") for x in getattr(e.state, attr).values()}) or ["none"]


ACCTS = ["w0", "w1", "w2", "bank-USD", "clearing", "fx1"]
AMOUNTS = ["0.01", "1.00", "25.50", "5.00", "10.00", "300.00", "999999.99", "2000.00", "0", "-5.00", "1.001", "100000000000000.00"]
DATES = ["2023-11-14", "2023-12-31", "2024-01-01", "2022-12-31", "2023-02-29"]


def lines(d):
    n = d.draw(st.integers(2, 4))
    out = [{"account": d.draw(st.sampled_from(ACCTS)), "side": d.draw(st.sampled_from(["D", "C"])), "amount": d.draw(st.integers(-5, 3000)),
            "currency": d.draw(st.sampled_from(["USD", "USD", "EUR"]))} for _ in range(n)]
    if d.draw(st.booleans()):                       # often make them balance so the deeper rules run
        tot = sum(x["amount"] * (1 if x["side"] == "D" else -1) for x in out[:-1] if x["currency"] == "USD")
        out[-1] = {"account": d.draw(st.sampled_from(ACCTS)), "side": "C" if tot > 0 else "D", "amount": abs(tot) or 1, "currency": "USD"}
        for x in out[:-1]:
            x["currency"] = "USD"
    return out if d.draw(st.integers(0, 9)) else mutate(out, d)


def policy(d):
    rules = [d.draw(st.sampled_from([{"type": "max_amount", "currency": "USD", "limit": d.draw(st.integers(-1, 10**7))},
                                     {"type": "velocity", "currency": "USD", "window_ms": d.draw(st.integers(0, 10**9)), "max_count": d.draw(st.integers(0, 9))},
                                     {"type": "approval", "currency": "USD", "above": d.draw(st.integers(0, 10**6)), "approvals": d.draw(st.integers(0, 7))}]))
             for _ in range(d.draw(st.integers(0, 3)))]
    return mutate({"rules": rules}, d) if d.draw(st.integers(0, 3)) == 0 else {"rules": rules}


def tx_request(d, kind):
    base = dict(VALID_TRANSFER) if kind == "transfer" else {"kind": "payment", "src": "w0", "amount": "5.00", "currency": "USD",
                                                             "destination": {"country": "US", "reference": "r"}}
    base["src"] = d.draw(st.sampled_from(ACCTS[:3]))
    if kind == "transfer":
        base["dst"] = d.draw(st.sampled_from(ACCTS))
    base["amount"] = d.draw(st.sampled_from(AMOUNTS))
    if d.draw(st.booleans()):
        base["scheduled_for_ms"] = d.draw(st.integers(0, 2 * 10**12))
    if d.draw(st.booleans()):
        base["expires_ms"] = d.draw(st.integers(0, 2 * 10**12))
    return mutate(base, d) if d.draw(st.integers(0, 2)) == 0 else base


COMMANDS = [
    ("submit", lambda e, o, d: e.submit("ops", o, V(d, ["k", "k2", "k3", "k4"]), tx_request(d, "transfer"))),
    ("submit_payment", lambda e, o, d: e.submit("ops", o, V(d, ["pk", "pk2", "pk3"]), tx_request(d, "payment"))),
    ("post_entry", lambda e, o, d: e.post_entry("admin", o, V(d, ["fe1", "fe2", "fe3"]), lines(d), V(d, DATES), V(d, ["", "memo"]),
                                                V(d, ["adjustment", "standard", "reversal"]), V(d, [None, "nope"]), V(d, [False, True]))),
    ("open_account", lambda e, o, d: e.open_account("admin", o, V(d, ["na1", "na2", "w1", "bank-USD"]), V(d, ["name", ""]), V(d, ["USD", "EUR", "XXX"]),
                                                    V(d, ["asset", "liability", "equity", "bogus"]), V(d, [None, "w0", "na1", "ghost"]), V(d, [False, True]),
                                                    V(d, [None, {}, {"a": "b"}]), V(d, [0, 5, None, -1]))),
    ("place_hold", lambda e, o, d: e.place_hold("ops", o, V(d, ["ph1", "ph2", "ph3"]), V(d, ACCTS[:3]), V(d, [1, 100, 10**9, 0, -1]),
                                                V(d, ["reserve", "incoming", "other"]), V(d, [None, 1, 10**13]))),
    ("release_hold", lambda e, o, d: e.release_hold("ops", o, V(d, ["ph1", "ph2", "ph3", "ghost"]))),
    ("set_policy", lambda e, o, d: e.set_policy("admin", o, policy(d))),
    ("set_routing", lambda e, o, d: e.set_routing("admin", o, mutate({"rules": [{"name": "default", "match": {"currency": ["USD"]}, "providers": ["alpha", "beta"],
                                                                                "customer_fee": {"bps": 50, "fixed": 10}}],
                                                                       "provider_fees": {"alpha": {"bps": 30}}, "tolerance": {"abs": 1, "bps": 0, "date_days": 1},
                                                                       "max_attempts": 3}, d))),
    ("set_settlement", lambda e, o, d: e.set_settlement_accounts("admin", o, mutate({"USD": {"clearing": "clearing", "bank": "bank-USD", "fee_revenue": "fee-rev",
                                                                                       "provider_fee_expense": "prov-fee", "writeoff": "writeoff"}}, d))),
    ("set_fx", lambda e, o, d: e.set_fx_accounts("admin", o, mutate({"USD": "clearing"}, d))),
    ("fx_rate", lambda e, o, d: e.record_fx_rate("admin", o, V(d, ["r1", "r2"]), V(d, ["USD", "EUR"]), V(d, ["EUR", "USD", "JPY"]),
                                                 V(d, ["1.10", "0", "-1", "1/3", "0.0000001", "1e5", "9" * 30]), V(d, [None, 0, 1_700_000_000_000]), V(d, ["manual", "x" * 200]))),
    ("restrict", lambda e, o, d: e.restrict_account("admin", o, V(d, ACCTS[:3]), V(d, [[], ["frozen"], ["no_debit"], ["no_credit", "frozen"], ["bogus"]]), V(d, [None, 1, 99]))),
    ("open_period", lambda e, o, d: e.open_period("admin", o, V(d, ["p1", "p2", "2023"]), V(d, DATES), V(d, DATES))),
    ("close_period", lambda e, o, d: e.close_period("admin", o, V(d, ["p1", "p2", "2023"]))),
    ("reverse_txn", lambda e, o, d: e.reverse_txn("admin", o, V(d, live(e, "txns")), V(d, ["why", ""]), V(d, [None, "2023-11-20", "2020-01-01"]), V(d, [False, True]), V(d, [None, 1, 2]))),
    ("reverse_entry", lambda e, o, d: e.reverse_entry("admin", o, V(d, live(e, "entries")), V(d, ["rv1", "rv2"]), V(d, DATES), V(d, ["why"]), V(d, [False, True]))),
    ("approve", lambda e, o, d: e.approve("appr", o, V(d, live(e, "txns")), V(d, [None, 1, 2, 3]))),
    ("reject", lambda e, o, d: e.reject("appr", o, V(d, live(e, "txns")), V(d, ["no", ""]))),
    ("cancel", lambda e, o, d: e.cancel("ops", o, V(d, live(e, "txns")), V(d, ["x", ""]))),
    ("dispute", lambda e, o, d: e.open_dispute("ops", o, V(d, ["d1", "d2", "d3"]), V(d, live(e, "txns")), V(d, ["fraud", ""]), V(d, [None, 1, 100, 10**9]))),
    ("advance_dispute", lambda e, o, d: e.advance_dispute("admin", o, V(d, ["d1", "d2", "d3"]), V(d, ["review", "request_evidence", "submit_evidence", "win", "lose", "withdraw", "bogus"]), V(d, [False, True]))),
    ("batch_close", lambda e, o, d: e.close_batch("ops", o, V(d, live(e, "batches")))),
    ("batch_submit", lambda e, o, d: e.submit_batch("ops", o, V(d, live(e, "batches")))),
    ("reconcile", lambda e, o, d: e.reconcile_batch("ops", o, V(d, live(e, "batches")), d.draw(st.one_of(st.none(), st.lists(junk, max_size=3))))),
    ("finalize", lambda e, o, d: e.finalize_batch("ops", o, V(d, live(e, "batches")))),
    ("resolve", lambda e, o, d: e.resolve_exception("admin", o, V(d, live(e, "exceptions")), V(d, ["compensate", "writeoff", "bogus"]), V(d, ["note"]))),
    ("create_principal", lambda e, o, d: e.create_principal("admin", V(d, [o, None, "globex"]), V(d, ["fz1", "fz2", "ops"]), V(d, [["operator"], ["auditor"], ["platform_admin"], []]))),
    ("create_org", lambda e, o, d: e.create_org("platform-admin", V(d, ["org2", "acme", "Bad Org"]), V(d, ["Name", ""]))),
    ("issue_token", lambda e, o, d: e.issue_token("admin", V(d, ["ops", "appr", "platform-admin", "ghost"]), V(d, [None, 1000, -1, 0]))),
    ("pump", lambda e, o, d: (e.pump(), e.run_scheduled(), e.expire_due())),
    ("tick_batches", lambda e, o, d: e.tick_batches(V(d, [1, 5, 0, -1]), V(d, [0, 1000]))),
    ("clock", lambda e, o, d: fuzz_clock(e, d.draw(st.sampled_from([1_000, 60_000, 10**7])))),
    ("checkpoint", lambda e, o, d: e.checkpoint("admin" if d.draw(st.booleans()) else "platform-admin")),
    ("balance_as_of", lambda e, o, d: e.balance_as_of("admin", o, V(d, ACCTS[:3]), V(d, [None, "2023-11-14", "2030-01-01"]), V(d, [None, 0, 5, 10**6]))),
    ("trial_balance", lambda e, o, d: e.trial_balance("admin", o, V(d, DATES))),
    ("audit_trail", lambda e, o, d: e.audit_trail("aud", o, V(d, ["txn", "entry", "account", "bogus"]), V(d, live(e, "txns") + ["w0"]))),
    ("events", lambda e, o, d: e.events("aud", o, V(d, [0, 3, 10**6]), V(d, [1, 50, 0]))),
    ("state_at", lambda e, o, d: e.state_at("aud", o, V(d, [0, 5, 10**6, -1]))),
    ("reads", lambda e, o, d: (e.list_accounts("admin", o), e.list_txns("admin", o, V(d, [None, "posted"]), V(d, [1, 5])), e.list_entries("admin", o, V(d, [None, "w0"]), V(d, [1, 5])),
                               e.rollup("admin", o, V(d, ACCTS[:3])), e.get_config("admin", o, V(d, ["policy", "routing", "bogus"])))),
]


def fuzz_clock(e, ms):
    e.clock.advance(ms)


def prelude(env):
    """Give the fuzzer live targets: a posted transfer, a pending approval, a hold, an open batch and a submitted batch."""
    e, o = env.engine, env.org
    for w, amt in (("w0", 5_000_000), ("w1", 0), ("w2", 500)):
        env.wallet(w, fund=amt)
    e.set_policy("admin", o, {"rules": [{"type": "approval", "currency": "USD", "above": 100_000, "approvals": 1}]})
    env.transfer("pre1", "w0", "w1", "10.00")
    env.transfer("pre2", "w0", "w1", "2000.00")                      # waits for approval
    e.place_hold("ops", o, "ph1", "w0", 500)
    env.pay("ppre", "w0", "20.00")
    e.pump()
    e.tick_batches(max_items=1)                                       # closes the first batch
    e.submit_batch("ops", o, sorted(b.id for b in e.state.batches.values())[0])
    env.pay("ppre2", "w0", "30.00")
    e.pump()


FUZZ_N = int(os.environ.get("FUZZ_EXAMPLES", "300"))
PHASES = tuple(Phase) if not os.environ.get("FUZZ_NO_SHRINK") else (Phase.explicit, Phase.reuse, Phase.generate)


@settings(max_examples=FUZZ_N, deadline=None, suppress_health_check=list(HealthCheck), phases=PHASES)
@given(data=st.data())
def test_engine_command_sequences_with_hostile_arguments_fail_cleanly_and_leave_no_trace(data):
    """Each example is a fresh engine and a random sequence of 1-14 plausible-or-hostile commands."""
    import tempfile
    root = tempfile.mkdtemp(prefix="txe-fuzz-")
    env = PayEnv(root + "/d")
    try:
        prelude(env)
        e, org = env.engine, env.org
        for _ in range(data.draw(st.integers(1, 14))):
            name, call = data.draw(st.sampled_from(COMMANDS))
            before = e.head()
            try:
                call(e, org, data)
                OUTCOMES.setdefault(name, [0, 0])[0] += 1
            except TxError as exc:
                OUTCOMES.setdefault(name, [0, 0])[1] += 1
                REJECTIONS[exc.code] = REJECTIONS.get(exc.code, 0) + 1
                assert e.head() == before, f"{name}: a rejected command changed state ({exc.code})"
            except RecursionError:
                pytest.fail(f"{name}: unbounded recursion on hostile input")
            except Exception as exc:
                if os.environ.get("FUZZ_LOG"):
                    import traceback
                    fr = [f for f in traceback.extract_tb(exc.__traceback__) if "txengine" in f.filename and "tests" not in f.filename]
                    with open(os.environ["FUZZ_LOG"], "a") as lg:
                        lg.write(f"{name} | {type(exc).__name__}: {str(exc)[:70]} | {os.path.basename(fr[-1].filename)}:{fr[-1].lineno if fr else 0}\n")
                raise
            errs = e.check_invariants("platform-admin")
            assert errs == [], (name, errs)
        assert e.store.rebuild_state().digest() == e.state.digest()
        assert e.verify("platform-admin")["ok"]
        e.submit("ops", org, "after-fuzz", VALID_TRANSFER)                  # still fully usable
        digest = e.state.digest()
        env.engine.close()
        again = PayEnv(root + "/d")
        assert again.engine.state.digest() == digest
        again.engine.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_fuzzing_reached_beyond_argument_validation():
    """Guard against a fuzzer that only ever hits the first check: many commands must have been accepted or failed deep."""
    accepted = sum(a for a, _ in OUTCOMES.values())
    assert accepted > 100, OUTCOMES
    # The number of distinct codes seen is a random variable (observed range 7 to 11 over repeated runs; a threshold of 8 failed
    # one of three full-suite runs). The guard asserts what it exists to assert: the fuzzer got past argument validation and reached
    # several different business-rule refusals, with a margin below the observed minimum.
    business = {"insufficient_funds", "account_restricted", "period_not_open", "unbalanced_entry", "illegal_transition",
                "duplicate_entity", "idempotency_key_reuse", "version_conflict", "policy_denied", "rule_violation"}
    assert len(REJECTIONS) >= 5, REJECTIONS
    assert len(business & set(REJECTIONS)) >= 2, REJECTIONS
    assert sum(1 for a, _ in OUTCOMES.values() if a) >= 15, OUTCOMES          # most commands succeeded at least once
    print(f"fuzz outcomes (accepted, rejected): {OUTCOMES}; rejection codes: {REJECTIONS}")


# ---- parsers ------------------------------------------------------------------------------------
@settings(max_examples=300, deadline=None)
@given(raw=st.binary(max_size=200))
def test_strict_json_parser_only_raises_validation_errors(raw):
    try:
        loads_strict(raw)
    except ValidationError:
        pass


@settings(max_examples=200, deadline=None)
@given(v=json_values)
def test_canonical_encoding_roundtrips_and_is_deterministic(v):
    assert loads_strict(canonical(v)) == v
    assert canonical(loads_strict(canonical(v))) == canonical(v)


@settings(max_examples=300, deadline=None)
@given(buf=st.binary(max_size=400))
def test_wal_scanner_never_raises_on_arbitrary_bytes(buf):
    records, good_end, damaged, valid_after = wal.scan_buffer(buf)
    assert 0 <= good_end <= len(buf)
    assert damaged or good_end == len(buf)
    assert not (valid_after and not damaged)


@settings(max_examples=200, deadline=None)
@given(payloads=st.lists(st.binary(max_size=60), min_size=1, max_size=6), cut=st.integers(0, 400), noise=st.binary(max_size=30))
def test_wal_records_roundtrip_and_any_suffix_damage_leaves_a_valid_prefix(payloads, cut, noise):
    buf = b"".join(wal.encode_record(i + 1, p) for i, p in enumerate(payloads))
    recs, end, damaged, _ = wal.scan_buffer(buf)
    assert [p for _, p in recs] == payloads and not damaged and end == len(buf)
    cut = min(cut, len(buf))
    recs2, end2, _, _ = wal.scan_buffer(buf[:cut] + noise)
    assert [p for _, p in recs2] == payloads[:len(recs2)]                  # whatever survives is an exact prefix


# ---- journal mutation: valid checksums, altered meaning ------------------------------------------
@pytest.fixture(scope="module")
def journal(tmp_path_factory):
    root = tmp_path_factory.mktemp("jr")
    base = str(root / "base")
    cl.build_base(base)
    d = str(root / "journal")
    cl.copy_base(base, d)
    clock = ManualClock()
    e = cl.open_engine(d, clock, cl.make_providers(), fsync="never")
    cl.run_ops(e, clock, cl.workload())
    digest, head = e.state.digest(), e.head()
    e.close()
    return {"dir": d, "digest": digest, "head": head, "root": root}


def read_records(d):
    out = []
    for first, path in sorted((int(n[4:20]), os.path.join(d, "wal", n)) for n in os.listdir(os.path.join(d, "wal"))):
        with open(path, "rb") as f:
            recs, _, damaged, _ = wal.scan_buffer(f.read())
        assert not damaged
        out.append((os.path.basename(path), [(s, json.loads(p)) for s, p in recs]))
    return out


def write_records(d, segments):
    for name, recs in segments:
        with open(os.path.join(d, "wal", name), "wb") as f:
            for seq, events in recs:
                f.write(wal.encode_record(seq, canonical(events)))


def expect_refused(d):
    with pytest.raises(CorruptionError):
        cl.open_engine(d, ManualClock(), cl.make_providers(), fsync="never").close()


def tampered_copy(journal, tmp_path):
    d = str(tmp_path / "t")
    if os.path.exists(d):
        shutil.rmtree(d)
    shutil.copytree(journal["dir"], d, ignore=shutil.ignore_patterns("LOCK"))
    shutil.rmtree(os.path.join(d, "checkpoints"))             # force a full replay so every event is verified
    os.makedirs(os.path.join(d, "checkpoints"))
    return d


def test_every_field_of_every_event_is_covered_by_the_hash_chain(journal, tmp_path):
    segs = read_records(journal["dir"])
    flat = [(si, ri, ei) for si, (_, recs) in enumerate(segs) for ri, (_, evs) in enumerate(recs) for ei in range(len(evs))]
    rng = random.Random(5)
    total = 0
    for si, ri, ei in flat:
        for field in ("ts", "type", "org", "actor", "data", "v"):
            d = tampered_copy(journal, tmp_path)
            segs = read_records(d)
            ev = segs[si][1][ri][1][ei]
            if field == "ts":
                ev["ts"] += 1
            elif field == "type":
                ev["type"] += "x"
            elif field == "org":
                ev["org"] = "evil" if ev["org"] != "evil" else "acme"
            elif field == "actor":
                ev["actor"] += "x"
            elif field == "v":
                ev["v"] = 1 if ev["v"] != 1 else 2
            else:
                ev["data"] = {**ev["data"], "tamper": rng.randrange(10**6)}
            write_records(d, segs)
            expect_refused(d)
            total += 1
    assert total == len(flat) * 6 and total > 500


def test_dropping_reordering_or_duplicating_records_is_refused_but_losing_the_final_record_is_a_valid_prefix(journal, tmp_path):
    segs = read_records(journal["dir"])
    recs = [(si, ri) for si, (_, rs) in enumerate(segs) for ri in range(len(rs))]
    last = recs[-1]
    for si, ri in recs:
        d = tampered_copy(journal, tmp_path)
        segs = read_records(d)
        removed = segs[si][1].pop(ri)
        write_records(d, segs)
        if (si, ri) == last:
            eng = cl.open_engine(d, ManualClock(), cl.make_providers(), fsync="never")          # indistinguishable from "not yet written"
            assert eng.head()["seq"] == removed[0] - 1
            eng.close()
        else:
            expect_refused(d)
        if ri + 1 < len(segs[si][1]) + 1 and ri + 1 < len(read_records(journal["dir"])[si][1]):
            d = tampered_copy(journal, tmp_path)
            segs = read_records(d)
            rs = segs[si][1]
            rs[ri], rs[ri + 1] = rs[ri + 1], rs[ri]
            write_records(d, segs)
            expect_refused(d)
        d = tampered_copy(journal, tmp_path)
        segs = read_records(d)
        segs[si][1].insert(ri, segs[si][1][ri])
        write_records(d, segs)
        expect_refused(d)


def test_bit_flip_sweep_every_outcome_is_refusal_or_a_committed_prefix(journal, tmp_path):
    """Flip one bit at (a sample of, or with BITFLIP_ALL=1 every) byte offset of every segment."""
    segs = sorted(os.listdir(os.path.join(journal["dir"], "wal")))
    stride = 1 if os.environ.get("BITFLIP_ALL") else 11
    refused = prefixes = 0
    rec = cl.Recorder()
    # committed boundaries of the journal under test, from a clean replay
    boundary_digests = {}
    from txengine.store import Store
    s = Store(journal["dir"], fsync="never")
    state = s.open()
    s.close()
    from txengine.state import State
    probe, boundaries = State(), {0: State().digest()}
    s2 = Store(journal["dir"], fsync="never")
    s2.wal.open()
    for _, payload in s2.wal.read_records(0):
        for ev in json.loads(payload):
            probe.apply(ev)
        boundaries[probe.head_seq] = probe.digest()
    s2.close()
    for name in segs:
        size = os.path.getsize(os.path.join(journal["dir"], "wal", name))
        for off in list(range(0, size, stride)) + ([size - 1] if stride > 1 else []):
            d = tampered_copy(journal, tmp_path)
            p = os.path.join(d, "wal", name)
            with open(p, "r+b") as f:
                f.seek(off)
                b = f.read(1)[0]
                f.seek(off)
                f.write(bytes([b ^ (1 << (off % 8))]))
            try:
                eng = cl.open_engine(d, ManualClock(), cl.make_providers(), fsync="never")
            except CorruptionError:
                refused += 1
                continue
            head = eng.head()
            assert eng.recovery.truncated_bytes > 0, f"{name}@{off}: a damaged byte was accepted without any recovery action"
            assert head["seq"] in boundaries and head["digest"] == boundaries[head["seq"]], f"{name}@{off}: recovered a non-prefix state"
            prefixes += 1
            eng.close()
    assert refused > 0 and prefixes > 0
    print(f"bit flips: refused {refused}, recovered to a committed prefix {prefixes}, silently accepted 0")


# ---- raw HTTP --------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    s = Stack(tmp_path_factory.mktemp("httpfuzz") / "d")
    clients = s.provision("acme")
    yield s, clients
    s.stop()


METHODS = ["GET", "POST", "PUT", "DELETE", "HEAD", "PATCH", "OPTIONS", "TRACE", "G\x00T", "get", "", "A" * 300]
PATHS = ["/", "/healthz", "/readyz", "/metrics", "/v1/whoami", "/v1/orgs", "/v1/orgs/acme/accounts", "/v1/orgs/acme/transactions",
         "/v1/orgs/acme/transactions/zzz", "/v1/orgs/acme/accounts/w0/balance?as_of=2023-01-01", "/v1/orgs/acme/events?after=-1&limit=99999999999",
         "/v1/orgs/acme/audit/txn-history/x", "/v1/orgs/acme/entries", "/v1/orgs/acme/config/policy", "/v1/orgs/%00/accounts", "/v1/orgs/../../etc/passwd",
         "/v1/admin/verify", "/v1/orgs/acme/batches/b/close", "/v1/orgs/acme/holds", "/v1/orgs/acme/trial-balance?date=%ff", "//", "/%", "/v1/" + "a" * 5000]


@settings(max_examples=250, deadline=None, suppress_health_check=list(HealthCheck))
@given(method=st.sampled_from(METHODS), path=st.one_of(st.sampled_from(PATHS), st.text(max_size=40).map(lambda s: "/v1/" + s)),
       auth=st.sampled_from(["admin", "ops", "none", "garbage", "platform"]), ctype=st.sampled_from(["application/json", "text/plain", "", "application/json; charset=\x00"]),
       body=st.one_of(st.binary(max_size=120), json_values.map(lambda v: json.dumps(v).encode())), lie=st.sampled_from([None, 0, 5, 10**6, -1]),
       extra=st.lists(st.tuples(st.sampled_from(["X-Request-Id", "Idempotency-Key", "Transfer-Encoding", "Expect", "Connection", "Host"]),
                                st.text(max_size=40)), max_size=3))
def test_raw_http_fuzz_never_produces_a_server_error_and_the_server_survives(stack, method, path, auth, ctype, body, lie, extra):
    s, clients = stack
    tok = {"admin": clients["admin"].token, "ops": clients["ops"].token, "platform": s.platform_token, "garbage": "k-x.y", "none": None}[auth]
    length = len(body) if lie is None else lie
    head = f"{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {max(length, 0) if lie != -1 else -1}\r\nConnection: close\r\n"
    if ctype:
        head += f"Content-Type: {ctype}\r\n"
    if tok:
        head += f"Authorization: Bearer {tok}\r\n"
    for k, v in extra:
        if k in ("Host", "Connection", "Transfer-Encoding", "Expect"):
            continue
        head += f"{k}: {v}\r\n".replace("\n\n", "")
    raw = head.encode("utf-8", "replace") + b"\r\n" + body
    with socket.create_connection(("127.0.0.1", s.port), timeout=5) as sock:
        try:
            sock.sendall(raw)
            sock.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except (ConnectionError, socket.timeout):
            data = b""
    if data:
        status = int(data.split(b" ", 2)[1])
        assert status < 500 or status in (501, 503), f"server error {status} for {method} {path[:60]!r}"
    assert Client(s.port).get("/healthz")[0] == 200


def test_http_fuzz_left_the_ledger_consistent(stack):
    s, _ = stack
    assert s.engine.check_invariants("platform-admin") == [] and s.engine.verify("platform-admin")["ok"]
