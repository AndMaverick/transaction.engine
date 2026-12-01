"""Security regression tests: authentication, authorisation, organisation isolation, idempotency abuse, input limits."""
import json
import threading

import pytest

from apihelp import Client, Stack
from test_api import fund, make_accounts


@pytest.fixture
def two_orgs(tmp_path):
    s = Stack(tmp_path / "d")
    a = make_accounts(s, "acme")
    b = make_accounts(s, "globex")
    yield s, a, b
    s.stop()


TXN = {"kind": "transfer", "src": "a", "dst": "b", "amount": "1.00", "currency": "USD"}


def test_missing_malformed_and_unknown_tokens_are_rejected(two_orgs):
    s, a, b = two_orgs
    path = "/v1/orgs/acme/accounts/a"
    c = Client(s.port)
    assert c.get(path)[0] == 401
    for bad in ("", "x", "k-nope.secret", a["ops"].token + "x", a["ops"].token[:-1], "Bearer", "." * 30, "\x00", "k-" + "a" * 500):
        st, body, hdr = c.get(path, token=bad)
        assert st == 401 and hdr.get("WWW-Authenticate") == "Bearer" and body["error"]["code"] == "unauthenticated"
    assert c.call("GET", path, headers={"Authorization": "Basic Zm9vOmJhcg=="}, token=None)[0] == 401
    # the error never says whether the id or the secret was wrong
    msgs = {c.get(path, token=t)[1]["error"]["message"] for t in ("k-nope.secret", a["ops"].token + "x")}
    assert len(msgs) == 1


def test_revoked_expired_and_disabled_credentials(two_orgs):
    s, a, b = two_orgs
    path = "/v1/orgs/acme/accounts/a"
    tok_id = a["aud"].token.split(".")[0]
    assert a["aud"].get(path)[0] == 200
    assert a["admin"].post(f"/v1/tokens/{tok_id}/revoke")[0] == 200
    assert a["aud"].get(path)[0] == 401                                   # revocation is immediate
    # expiry
    st, body, _ = a["admin"].post("/v1/orgs/acme/principals/acme-appr/tokens", {"ttl_ms": 1000})
    short = Client(s.port, body["token"])
    assert short.get(path)[0] == 200
    s.clock.advance(2000)
    assert short.get(path)[0] == 401
    # disabling a principal kills all of its tokens
    s.engine.disable_principal(s.engine.authenticate(s.platform_token), "acme-ops")
    assert a["ops"].get(path)[0] == 401


def test_cross_organisation_access_over_http_is_a_404_everywhere(two_orgs):
    s, a, b = two_orgs
    st, t, _ = a["ops"].post("/v1/orgs/acme/transactions", TXN, headers={"Idempotency-Key": "k1"})
    tid = t["transaction"]["id"]
    probes = [("GET", "/v1/orgs/acme/accounts/a"), ("GET", "/v1/orgs/acme/accounts"), ("GET", f"/v1/orgs/acme/transactions/{tid}"),
              ("GET", "/v1/orgs/acme/entries"), ("GET", "/v1/orgs/acme/events"), ("GET", "/v1/orgs/acme/trial-balance?date=2023-12-31"),
              ("GET", f"/v1/orgs/acme/audit/txn/{tid}"), ("GET", "/v1/orgs/acme/batches"), ("GET", "/v1/orgs/acme/config/policy")]
    ghost = Client(s.port, b["admin"].token)
    for method, path in probes:
        st1, body1, _ = ghost.call(method, path)
        missing = path.replace("acme", "no-such-org")
        st2, body2, _ = ghost.call(method, missing)
        assert (st1, body1["error"]["code"]) == (st2, body2["error"]["code"]) == (404, "not_found"), path
    for path, body in (("/v1/orgs/acme/accounts", {"account_id": "x", "name": "x", "currency": "USD", "type": "asset"}),
                       ("/v1/orgs/acme/transactions", TXN), ("/v1/orgs/acme/principals", {"principal_id": "evil", "roles": ["org_admin"]}),
                       ("/v1/orgs/acme/entries", {"entry_id": "e", "effective_date": "2023-11-14", "lines": []})):
        hdr = {"Idempotency-Key": "z"}
        assert b["admin"].post(path, body, headers=hdr)[0] == 404, path
        assert b["ops"].post(path, body, headers=hdr)[0] == 404, path
    assert s.engine.get_account(s.engine.authenticate(a["admin"].token), "acme", "a")["balance"] == 99_900   # only acme's own 1.00 moved


def test_ids_are_per_organisation_so_the_same_id_never_collides_or_leaks(two_orgs):
    s, a, b = two_orgs
    st, body, _ = b["admin"].get("/v1/orgs/globex/accounts/a")
    assert st == 200 and body["org"] == "globex"
    s1, t1, _ = a["ops"].post("/v1/orgs/acme/transactions", TXN, headers={"Idempotency-Key": "same"})
    s2, t2, _ = b["ops"].post("/v1/orgs/globex/transactions", {**TXN, "amount": "2.00"}, headers={"Idempotency-Key": "same"})
    assert (s1, s2) == (201, 201) and t1["transaction"]["id"] != t2["transaction"]["id"] and t2["transaction"]["amount"] == 200


def test_role_matrix_over_http(two_orgs):
    s, a, b = two_orgs
    org = "/v1/orgs/acme"
    acct = {"account_id": "n", "name": "n", "currency": "USD", "type": "liability"}
    entry = {"entry_id": "adj", "effective_date": "2023-11-14", "lines": [
        {"account": "a", "side": "D", "amount": 1, "currency": "USD"}, {"account": "b", "side": "C", "amount": 1, "currency": "USD"}]}
    expect = {  # role -> {action: status}
        "ops": {"open_account": 403, "entry": 403, "submit": 201, "read": 200, "config": 403, "checkpoint": 403},
        "appr": {"open_account": 403, "entry": 403, "submit": 403, "read": 200, "config": 403, "checkpoint": 403},
        "aud": {"open_account": 403, "entry": 403, "submit": 403, "read": 200, "config": 403, "checkpoint": 403},
        "admin": {"open_account": 201, "entry": 201, "submit": 403, "read": 200, "config": 200, "checkpoint": 403},
    }
    for role, want in expect.items():
        c = a[role]
        got = {"open_account": c.post(f"{org}/accounts", {**acct, "account_id": f"n-{role}"})[0],
               "entry": c.post(f"{org}/entries", {**entry, "entry_id": f"adj-{role}"})[0],
               "submit": c.post(f"{org}/transactions", TXN, headers={"Idempotency-Key": f"k-{role}"})[0],
               "read": c.get(f"{org}/accounts/a")[0],
               "config": c.call("PUT", f"{org}/config/policy", {"rules": []})[0],
               "checkpoint": c.post("/v1/admin/checkpoint")[0]}
        assert got == want, role


def test_platform_administrator_cannot_move_money_or_read_ledgers_without_org_role(two_orgs):
    s, a, b = two_orgs
    p = s.admin
    assert p.post("/v1/orgs/acme/transactions", TXN, headers={"Idempotency-Key": "p"})[0] == 403
    assert p.post("/v1/orgs/acme/accounts", {"account_id": "n", "name": "n", "currency": "USD", "type": "asset"})[0] == 403
    assert p.post("/v1/orgs/acme/entries", {"entry_id": "e", "effective_date": "2023-11-14", "lines": []})[0] == 403
    assert p.get("/v1/orgs/acme/accounts/a")[0] == 200            # read access for operations support
    assert a["admin"].post("/v1/orgs", {"org_id": "new", "name": "n"})[0] == 403
    assert a["admin"].post("/v1/admin/verify")[0] == 403


def test_privilege_escalation_attempts_are_blocked(two_orgs):
    s, a, b = two_orgs
    ad = a["admin"]
    assert ad.post("/v1/orgs/acme/principals", {"principal_id": "root", "roles": ["platform_admin"]})[0] == 403
    assert ad.post("/v1/orgs/globex/principals", {"principal_id": "x", "roles": ["org_admin"]})[0] == 404
    assert ad.post("/v1/orgs/acme/principals", {"principal_id": "x", "roles": ["superuser"]})[0] == 422
    assert ad.post("/v1/orgs/acme/principals", {"principal_id": "x", "roles": []})[0] == 422
    assert ad.post("/v1/orgs/acme/principals/globex-admin/tokens")[0] == 404
    assert a["ops"].post("/v1/orgs/acme/principals", {"principal_id": "y", "roles": ["org_admin"]})[0] == 403
    assert a["ops"].post(f"/v1/tokens/{a['admin'].token.split('.')[0]}/revoke")[0] == 403


def test_cross_org_token_revocation_is_refused(two_orgs):
    s, a, b = two_orgs
    st, body, _ = b["admin"].post(f"/v1/tokens/{a['ops'].token.split('.')[0]}/revoke")
    assert st in (403, 404)
    assert a["ops"].get("/v1/orgs/acme/accounts/a")[0] == 200


def test_idempotency_key_attacks(two_orgs):
    s, a, b = two_orgs
    ops = a["ops"]
    ok = ops.post("/v1/orgs/acme/transactions", TXN, headers={"Idempotency-Key": "victim"})
    assert ok[0] == 201
    # another operator replaying the key with a different body cannot change or read the original
    other = Client(s.port, a["admin"].token)
    assert other.post("/v1/orgs/acme/transactions", {**TXN, "amount": "999.00"}, headers={"Idempotency-Key": "victim"})[0] == 403
    assert ops.post("/v1/orgs/acme/transactions", {**TXN, "amount": "999.00"}, headers={"Idempotency-Key": "victim"})[0] == 409
    # hostile key shapes
    for bad in ("", "a" * 129, "../../etc", "k;DROP", "k\r\nX-Injected: 1", "k k", "%00", "k\x00"):
        try:
            st = ops.post("/v1/orgs/acme/transactions", TXN, headers={"Idempotency-Key": bad})[0]
        except Exception:
            continue                                                 # client-side header rejection is also acceptable
        assert st in (422, 400), bad
    # a key from org A never resolves inside org B
    st, body, _ = b["ops"].post("/v1/orgs/globex/transactions", {**TXN, "amount": "3.00"}, headers={"Idempotency-Key": "victim"})
    assert st == 201 and body["transaction"]["amount"] == 300 and not body["duplicate"]
    assert s.engine.get_account(s.engine.authenticate(a["admin"].token), "acme", "b")["balance"] == 100


def test_concurrent_requests_with_one_key_produce_exactly_one_effect(two_orgs):
    s, a, b = two_orgs
    results = []

    def go():
        results.append(a["ops"].post("/v1/orgs/acme/transactions", TXN, headers={"Idempotency-Key": "race"})[0])
    threads = [threading.Thread(target=go) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results).count(201) == 1 and sorted(results).count(200) == 15
    assert s.engine.get_account(s.engine.authenticate(a["admin"].token), "acme", "b")["balance"] == 100


def test_failed_authentication_is_throttled(two_orgs):
    s, a, b = two_orgs
    c = Client(s.port)
    codes = [c.get("/v1/whoami", token=f"k-x.{i}")[0] for i in range(25)]
    assert codes[:20] == [401] * 20 and set(codes[20:]) == {429}
    assert c.get("/healthz")[0] == 200                                # unauthenticated probes are unaffected


def test_input_hardening(two_orgs):
    s, a, b = two_orgs
    ops = a["ops"]
    hdr = {"Idempotency-Key": "h"}
    url = "/v1/orgs/acme/transactions"
    assert ops.call("POST", url, headers=hdr, raw=b"{not json")[0] == 422
    assert ops.call("POST", url, headers=hdr, raw=b'{"kind": "transfer", "amount": 1.5}')[0] == 422                  # float literal
    assert ops.call("POST", url, headers=hdr, raw=b'{"kind":"transfer","kind":"payment"}')[0] == 422                 # duplicate key
    assert ops.call("POST", url, headers=hdr, raw=b'{"a": NaN}')[0] == 422
    assert ops.call("POST", url, headers=hdr, raw=b"[" * 100000)[0] == 422                                            # nesting bomb
    assert ops.call("POST", url, headers=hdr, raw=b'"just a string"')[0] in (422, 400)
    assert ops.call("POST", url, headers={**hdr, "Content-Type": "text/plain"}, raw=b"{}")[0] == 422
    big = json.dumps({"kind": "transfer", "memo": "x" * (2 * 1024 * 1024)}).encode()
    try:                                   # the server refuses without draining: a reset while sending is also a refusal
        assert ops.call("POST", url, headers=hdr, raw=big)[0] == 422
    except (BrokenPipeError, ConnectionResetError):
        pass
    assert Client(s.port).get("/healthz")[0] == 200
    assert ops.get("/v1/orgs/acme/entries?limit=999999")[0] == 422
    assert ops.get("/v1/orgs/acme/entries?limit=abc")[0] == 422
    assert ops.get("/v1/orgs/acme/accounts/" + "a" * 5000)[0] in (404, 422)
    assert ops.get("/v1/orgs/acme/accounts/%2e%2e%2f")[0] in (404, 422)


def test_secrets_are_not_stored_in_the_journal(two_orgs):
    s, a, b = two_orgs
    blob = b""
    import os
    for root, _, files in os.walk(s.engine.store.path):
        for f in files:
            blob += open(os.path.join(root, f), "rb").read()
    for c in list(a.values()) + list(b.values()) + [s.admin]:
        assert c.token.split(".", 1)[1].encode() not in blob


def test_error_responses_never_leak_internals(two_orgs, monkeypatch):
    s, a, b = two_orgs
    from txengine import engine as engmod
    monkeypatch.setattr(engmod.Engine, "get_account", lambda *x, **k: (_ for _ in ()).throw(RuntimeError("secret path /etc/passwd")))
    st, body, _ = a["ops"].get("/v1/orgs/acme/accounts/a")
    assert st == 500 and "passwd" not in json.dumps(body) and body["error"]["code"] == "internal_error"
