import pytest

from txengine.errors import (Conflict, ConcurrencyConflict, Forbidden, IdempotencyConflict, IllegalTransition, NotFound,
                             ValidationError)


def test_idempotent_submission_returns_the_original_and_changes_nothing(env):
    env.wallet("a", fund=10000)
    env.wallet("b")
    t1, dup1 = env.transfer("key-1", "a", "b", "25.00")
    head = env.engine.head()
    t2, dup2 = env.transfer("key-1", "a", "b", "25.00")
    assert (dup1, dup2) == (False, True) and t1["id"] == t2["id"]
    assert env.engine.head() == head and env.bal("b") == 2500


def test_key_reuse_with_a_different_payload_is_a_conflict(env):
    env.wallet("a", fund=10000)
    env.wallet("b")
    env.wallet("c")
    env.transfer("key-1", "a", "b", "25.00")
    for changed in (("a", "b", "25.01"), ("a", "c", "25.00"), ("b", "a", "25.00")):
        with pytest.raises(IdempotencyConflict):
            env.transfer("key-1", *changed)
    with pytest.raises(IdempotencyConflict):
        env.transfer("key-1", "a", "b", "25.00", memo="different memo")
    assert env.bal("b") == 2500


def test_retry_on_a_later_day_is_still_the_same_request(env):
    env.wallet("a", fund=10000)
    env.wallet("b")
    env.transfer("k", "a", "b", "1.00")
    env.clock.advance(3 * 86400 * 1000)
    _, dup = env.transfer("k", "a", "b", "1.00")
    assert dup


def test_idempotency_keys_are_scoped_to_the_organisation(tmp_path):
    from helpers import Env
    e = Env(tmp_path / "d")
    e.engine.create_org(e.platform, "other", "Other")
    e.engine.create_principal(e.platform, "other", "oadmin", ["org_admin"])
    e.engine.create_principal(e.platform, "other", "oops", ["operator"])
    e.engine.open_period("oadmin", "other", "2023", "2023-01-01", "2023-12-31")
    for org, adm in (("acme", "admin"), ("other", "oadmin")):
        e.engine.open_account(adm, org, "a", "a", "USD", "liability", allow_negative=True)
        e.engine.open_account(adm, org, "b", "b", "USD", "liability")
    t1, d1 = e.engine.submit("ops", "acme", "same-key", {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD"})
    t2, d2 = e.engine.submit("oops", "other", "same-key", {"kind": "transfer", "src": "a", "dst": "b", "amount": "9.00", "currency": "USD"})
    assert not d1 and not d2 and t1["id"] != t2["id"] and t2["amount"] == 900
    e.engine.close()


@pytest.mark.parametrize("bad_key", ["", " ", "a b", "x" * 129, "k/../1", "k\n", "é", None, 5])
def test_malformed_idempotency_keys_are_rejected(env, bad_key):
    env.wallet("a", fund=100)
    env.wallet("b")
    with pytest.raises(ValidationError):
        env.transfer(bad_key, "a", "b", "1.00")


def test_submit_validation(env):
    env.wallet("a", fund=10000)
    env.wallet("b")
    env.wallet("e", ccy="EUR")
    bad = [
        {"kind": "transfer", "src": "a", "dst": "b", "amount": "0.00", "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": "-1.00", "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": 1.5, "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": 100, "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.001", "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "a", "amount": "1.00", "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "e", "amount": "1.00", "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "EUR"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD", "surprise": 1},
        {"kind": "wire", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD"},
        {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD", "metadata": {"k": 5}},
        "not an object",
    ]
    for i, req in enumerate(bad):
        with pytest.raises(ValidationError):
            env.engine.submit(env.ops, env.org, f"bad-{i}", req)
    with pytest.raises(NotFound):
        env.transfer("ghost", "a", "nope", "1.00")
    assert env.engine.list_txns(env.ops, env.org) == []         # nothing was recorded


def test_transfer_between_different_normal_sides_needs_an_explicit_entry(env):
    env.wallet("a", fund=100)
    env.system_accounts()
    with pytest.raises(ValidationError):
        env.transfer("k", "a", "bank-USD", "1.00")


def test_approval_workflow_dual_control(env):
    e = env.engine
    env.wallet("a", fund=1_000_000)
    env.wallet("b")
    e.set_policy(env.admin, env.org, {"rules": [{"type": "approval", "currency": "USD", "above": 100_000, "approvals": 2}]})
    small, _ = env.transfer("s", "a", "b", "1000.00")
    assert small["state"] == "posted"
    big, _ = env.transfer("big", "a", "b", "1000.01")
    assert big["state"] == "pending_approval" and big["required_approvals"] == 2 and env.bal("b") == 100000
    with pytest.raises(Forbidden):
        e.approve(env.ops, env.org, big["id"])                       # operators cannot approve
    v = e.approve("appr", env.org, big["id"])
    assert v["state"] == "pending_approval" and v["approvals"] == ["appr"]
    assert e.approve("appr", env.org, big["id"])["approvals"] == ["appr"]      # duplicate approval is a no-op
    v = e.approve("appr2", env.org, big["id"])
    assert v["state"] == "posted" and env.bal("b") == 100000 + 100001


def test_submitter_cannot_approve_own_transaction(env):
    e = env.engine
    e.create_principal(env.platform, env.org, "both", ["operator", "approver"])
    env.wallet("a", fund=1_000_000)
    env.wallet("b")
    e.set_policy(env.admin, env.org, {"rules": [{"type": "approval", "currency": "USD", "above": 0, "approvals": 1}]})
    t, _ = e.submit("both", env.org, "k", {"kind": "transfer", "src": "a", "dst": "b", "amount": "5.00", "currency": "USD"})
    assert t["state"] == "pending_approval"
    with pytest.raises(Forbidden):
        e.approve("both", env.org, t["id"])
    assert e.approve("appr", env.org, t["id"])["state"] == "posted"


def test_reject_and_cancel_paths(env):
    e = env.engine
    env.wallet("a", fund=1_000_000)
    env.wallet("b")
    e.set_policy(env.admin, env.org, {"rules": [{"type": "approval", "currency": "USD", "above": 0, "approvals": 1}]})
    t1, _ = env.transfer("k1", "a", "b", "5.00")
    t2, _ = env.transfer("k2", "a", "b", "6.00")
    assert e.reject("appr", env.org, t1["id"], "suspicious")["state"] == "rejected"
    assert e.cancel("ops", env.org, t2["id"])["state"] == "cancelled"
    with pytest.raises(IllegalTransition):
        e.approve("appr", env.org, t2["id"])
    assert env.bal("b") == 0 and env.bal("a") == 1_000_000
    with pytest.raises(Forbidden):
        t3, _ = env.transfer("k3", "a", "b", "7.00")
        e.cancel("ops2", env.org, t3["id"])                          # a different operator may not cancel it


def test_policy_limits_and_velocity(env):
    e = env.engine
    env.wallet("a", fund=10_000_000)
    env.wallet("b")
    e.set_policy(env.admin, env.org, {"rules": [
        {"type": "max_amount", "currency": "USD", "limit": 50_000},
        {"type": "velocity", "currency": "USD", "window_ms": 60_000, "max_count": 3, "max_amount": 80_000}]})
    assert env.transfer("big", "a", "b", "500.01")[0]["state"] == "rejected"
    for i in range(3):
        assert env.transfer(f"v{i}", "a", "b", "10.00")[0]["state"] == "posted"
    t = env.transfer("v3", "a", "b", "10.00")[0]
    assert t["state"] == "rejected" and "velocity" in t["reason"]
    env.clock.advance(61_000)
    assert env.transfer("v4", "a", "b", "10.00")[0]["state"] == "posted"
    assert env.transfer("v5", "a", "b", "700.00")[0]["state"] == "rejected"     # exceeds max_amount
    assert env.transfer("dup-ok", "a", "b", "10.00")[0]["state"] == "posted"
    with pytest.raises(ValidationError):
        e.set_policy(env.admin, env.org, {"rules": [{"type": "velocity", "currency": "USD", "window_ms": 10**12, "max_count": 1}]})
    with pytest.raises(ValidationError):
        e.set_policy(env.admin, env.org, {"rules": [{"type": "max_amount", "currency": "USD", "limit": 1.5}]})


def test_blocked_destination_policy(env):
    e = env.engine
    e.set_policy(env.admin, env.org, {"rules": [{"type": "blocked_destination", "countries": ["XX"], "tags": ["sanctioned"]}]})
    from helpers import PayEnv
    # payments need settlement config; covered in test_payments. Here we only validate the rule evaluation.
    from txengine import risk
    pol = risk.validate_policy({"rules": [{"type": "blocked_destination", "countries": ["XX"], "tags": ["s"]}]})
    req = {"now_ms": 1, "amount": 1, "currency": "USD", "destination": {"country": "XX"}}
    assert risk.evaluate(pol, req, []).outcome == "deny"
    req["destination"] = {"country": "US", "tags": ["s"]}
    assert risk.evaluate(pol, req, []).outcome == "deny"
    req["destination"] = {"country": "US", "tags": []}
    assert risk.evaluate(pol, req, []).outcome == "allow"


def test_scheduled_transactions_release_when_due(env):
    e = env.engine
    env.wallet("a", fund=10_000)
    env.wallet("b")
    due = env.clock.now_ms() + 3_600_000
    t, _ = env.transfer("s1", "a", "b", "10.00", scheduled_for_ms=due)
    assert t["state"] == "scheduled" and env.bal("b") == 0
    assert e.run_scheduled() == 0
    env.clock.advance(3_600_001)
    assert e.run_scheduled() == 1
    assert e.get_txn(env.ops, env.org, t["id"])["state"] == "posted" and env.bal("b") == 1000
    assert e.run_scheduled() == 0


def test_scheduled_transaction_that_cannot_fund_fails_at_release(env):
    env.wallet("a", fund=500)
    env.wallet("b")
    t, _ = env.transfer("s1", "a", "b", "10.00", scheduled_for_ms=env.clock.now_ms() + 1000)
    env.clock.advance(2000)
    env.engine.run_scheduled()
    assert env.engine.get_txn(env.ops, env.org, t["id"])["state"] == "failed"


def test_expiry_of_pending_and_scheduled(env):
    e = env.engine
    env.wallet("a", fund=100_000)
    env.wallet("b")
    e.set_policy(env.admin, env.org, {"rules": [{"type": "approval", "currency": "USD", "above": 0, "approvals": 1}]})
    t, _ = env.transfer("p", "a", "b", "10.00", expires_ms=env.clock.now_ms() + 5000)
    assert e.expire_due() == 0
    env.clock.advance(6000)
    assert e.expire_due() == 1
    assert e.get_txn(env.ops, env.org, t["id"])["state"] == "expired"
    with pytest.raises(IllegalTransition):
        e.approve("appr", env.org, t["id"])


def test_transaction_reversal_restores_balances_and_is_idempotent(env):
    e = env.engine
    env.wallet("a", fund=5000)
    env.wallet("b")
    t, _ = env.transfer("k", "a", "b", "20.00")
    v = e.reverse_txn(env.admin, env.org, t["id"], "customer request")
    assert v["state"] == "reversed" and env.bal("a") == 5000 and env.bal("b") == 0
    assert e.reverse_txn(env.admin, env.org, t["id"], "customer request")["state"] == "reversed"
    assert len([x for x in e.list_entries(env.admin, env.org) if x["kind"] == "reversal"]) == 1
    assert e.get_entry(env.admin, env.org, f"e-{t['id']}")["reversed_by"]
    with pytest.raises(Forbidden):
        e.reverse_txn(env.ops, env.org, t["id"], "x")


def test_reverse_requires_current_version(env):
    e = env.engine
    env.wallet("a", fund=5000)
    env.wallet("b")
    t, _ = env.transfer("k", "a", "b", "20.00")
    with pytest.raises(ConcurrencyConflict):
        e.reverse_txn(env.admin, env.org, t["id"], "r", expected_version=t["version"] + 7)
    e.reverse_txn(env.admin, env.org, t["id"], "r", expected_version=t["version"])


def test_cross_organisation_access_is_indistinguishable_from_absence(tmp_path):
    from helpers import Env
    e = Env(tmp_path / "d")
    e.engine.create_org(e.platform, "other", "Other")
    e.engine.create_principal(e.platform, "other", "oadmin", ["org_admin"])
    e.engine.create_principal(e.platform, "other", "oops", ["operator"])
    e.wallet("a", fund=500)
    e.wallet("b")
    t, _ = e.transfer("k", "a", "b", "1.00")
    eng = e.engine
    for call in (lambda: eng.get_account("oadmin", "acme", "a"), lambda: eng.get_txn("oops", "acme", t["id"]),
                 lambda: eng.submit("oops", "acme", "x", {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD"})):
        with pytest.raises(NotFound):
            call()
    with pytest.raises(NotFound):
        eng.get_account("oadmin", "no-such-org", "a")
    # within their own org the same ids simply do not exist
    with pytest.raises(NotFound):
        eng.get_account("oadmin", "other", "a")
    with pytest.raises(NotFound):
        eng.get_txn("oops", "other", t["id"])
    eng.close()
