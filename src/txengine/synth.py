"""Seeded generator of SYNTHETIC financial activity.

Everything produced here is fabricated test data: names, accounts and amounts are
drawn from a deterministic pseudo-random generator and correspond to no real
person, institution or payment. The same seed always yields the same dataset.
"""
import random

from .clock import ManualClock
from .engine import Engine
from .errors import TxError
from .providers import ReportFaults, SimulatedProvider

START_MS = 1_700_000_000_000          # 2023-11-14, synthetic clock origin


class SeededTokens:
    """Predictable credentials so that one seed always yields one byte-identical journal. SYNTHETIC DATA ONLY: never use for real tokens."""

    def __init__(self, seed: int):
        self._rng = random.Random(seed ^ 0x5EED)

    def token_hex(self, n: int) -> str:
        return self._rng.randbytes(n).hex()

    def token_urlsafe(self, n: int) -> str:
        import base64
        return base64.urlsafe_b64encode(self._rng.randbytes(n)).rstrip(b"=").decode()


def build(path: str, seed: int = 1, orgs: int = 2, accounts_per_org: int = 20, transfers: int = 500, payments: int = 50,
          fsync: str = "never", checkpoint_every: int = 0, segment_bytes: int = 8 * 1024 * 1024) -> dict:
    """Create a synthetic multi-organisation dataset in `path`; returns summary counters."""
    rng = random.Random(seed)
    clock = ManualClock(START_MS)
    providers = {"alpha": SimulatedProvider("alpha", seed=seed, fee={"bps": 30, "fixed": 5}),
                 "beta": SimulatedProvider("beta", seed=seed + 1, fee={"bps": 40})}
    e = Engine(path, clock=clock, providers=providers, fsync=fsync, checkpoint_every=checkpoint_every, segment_bytes=segment_bytes,
               token_source=SeededTokens(seed))
    summary = {"seed": seed, "orgs": orgs, "transfers_submitted": 0, "payments_submitted": 0, "states": {}}
    plat = e.authenticate(e.bootstrap())
    org_ids = [f"synth-org-{i + 1}" for i in range(orgs)]
    for org in org_ids:
        e.create_org(plat, org, f"Synthetic Org {org[-1]}")
        for pid, role in (("admin", "org_admin"), ("ops", "operator"), ("appr", "approver"), ("aud", "auditor")):
            e.create_principal(plat, org, f"{org}-{pid}", [role])
    for org in org_ids:
        adm, ops = f"{org}-admin", f"{org}-ops"
        e.open_period(adm, org, "y2023", "2023-01-01", "2023-12-31")
        e.open_period(adm, org, "y2024", "2024-01-01", "2024-12-31")
        e.open_account(adm, org, "bank", "Synthetic bank", "USD", "asset", allow_negative=True)
        for aid, typ in (("clearing", "liability"), ("fee-rev", "revenue"), ("prov-fee", "expense"), ("writeoff", "expense")):
            e.open_account(adm, org, aid, aid, "USD", typ, allow_negative=True)
        e.set_settlement_accounts(adm, org, {"USD": {"clearing": "clearing", "bank": "bank", "fee_revenue": "fee-rev",
                                                     "provider_fee_expense": "prov-fee", "writeoff": "writeoff"}})
        e.set_routing(adm, org, {"rules": [{"name": "usd", "match": {"currency": ["USD"]}, "providers": ["alpha", "beta"],
                                            "customer_fee": {"bps": 50, "fixed": 10, "min": 10, "max": 5000}}],
                                 "provider_fees": {"alpha": {"bps": 30, "fixed": 5}, "beta": {"bps": 40}},
                                 "tolerance": {"abs": 1, "bps": 0, "date_days": 2}, "max_attempts": 3})
        e.set_policy(adm, org, {"rules": [{"type": "max_amount", "currency": "USD", "limit": 5_000_000},
                                          {"type": "approval", "currency": "USD", "above": 1_000_000, "approvals": 1}]})
        for i in range(accounts_per_org):
            aid = f"w{i:03d}"
            e.open_account(adm, org, aid, f"Synthetic wallet {i}", "USD", "liability")
            amt = rng.randrange(100_000, 5_000_000)
            e.post_entry(adm, org, f"seed-{aid}", [{"account": "bank", "side": "D", "amount": amt, "currency": "USD"},
                                                    {"account": aid, "side": "C", "amount": amt, "currency": "USD"}],
                         "2023-11-14", "synthetic opening balance", "adjustment")
    for n in range(transfers):
        org = rng.choice(org_ids)
        a, b = rng.sample(range(accounts_per_org), 2)
        minor = rng.randrange(1, 400_000)
        e.submit(f"{org}-ops", org, f"tx-{n}", {"kind": "transfer", "src": f"w{a:03d}", "dst": f"w{b:03d}",
                                               "amount": f"{minor // 100}.{minor % 100:02d}", "currency": "USD"})
        summary["transfers_submitted"] += 1
        clock.advance(rng.randrange(1, 2000))
    for n in range(payments):
        org = rng.choice(org_ids)
        a = rng.randrange(accounts_per_org)
        minor = rng.randrange(100, 200_000)
        try:
            e.submit(f"{org}-ops", org, f"pay-{n}", {"kind": "payment", "src": f"w{a:03d}", "amount": f"{minor // 100}.{minor % 100:02d}",
                                                    "currency": "USD", "destination": {"country": "US", "reference": f"synthetic-dest-{n}"}})
            summary["payments_submitted"] += 1
        except TxError:
            pass
        clock.advance(rng.randrange(1, 2000))
    e.pump()
    for org in org_ids:
        for t in list(e.state.txns.values()):
            if t.org == org and t.state == "pending_approval":
                e.approve(f"{org}-appr", org, t.id)
    e.pump()
    for org in org_ids:
        for b in e.list_batches(f"{org}-ops", org):
            if b["state"] == "open":
                e.close_batch(f"{org}-ops", org, b["id"])
                e.submit_batch(f"{org}-ops", org, b["id"])
                e.reconcile_batch(f"{org}-ops", org, b["id"])
    for t in e.state.txns.values():
        summary["states"][t.state] = summary["states"].get(t.state, 0) + 1
    summary["head"] = e.head()
    summary["events"] = e.state.head_seq
    e.close()
    return summary
