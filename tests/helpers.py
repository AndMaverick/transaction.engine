"""Shared test fixtures. All amounts here are synthetic test data."""
from txengine import Engine
from txengine.clock import ManualClock

PERIOD = ("2023", "2023-01-01", "2023-12-31")


class Env:
    """An engine with one organisation, its principals and a 2023 period open."""

    def __init__(self, path, org="acme", fsync="never", providers=None, **kw):
        self.clock = ManualClock()           # 2023-11-14
        self.engine = Engine(str(path), clock=self.clock, fsync=fsync, providers=providers, **kw)
        e = self.engine
        self.org = org
        if not e.state.principals:
            self.platform = e.authenticate(e.bootstrap())
            e.create_org(self.platform, org, "Acme Test Org")
            for pid, role in (("admin", "org_admin"), ("ops", "operator"), ("ops2", "operator"), ("appr", "approver"),
                              ("appr2", "approver"), ("aud", "auditor")):
                e.create_principal(self.platform, org, pid, [role])
            e.open_period("admin", org, *PERIOD)
        else:
            self.platform = next(p.id for p in e.state.principals.values() if p.org is None)
        self.admin, self.ops, self.appr, self.aud = "admin", "ops", "appr", "aud"

    def wallet(self, acct, ccy="USD", fund=0, limit_negative=False):
        self.engine.open_account(self.admin, self.org, acct, acct, ccy, "liability", allow_negative=limit_negative)
        if fund:
            self.fund(acct, fund, ccy)

    def system_accounts(self, ccy="USD"):
        e = self.engine
        if f"bank-{ccy}" not in {a.id for a in e.state.accounts.values()}:
            e.open_account(self.admin, self.org, f"bank-{ccy}", "bank", ccy, "asset", allow_negative=True)
        return f"bank-{ccy}"

    def fund(self, acct, minor, ccy="USD", entry_id=None):
        bank = self.system_accounts(ccy)
        eid = entry_id or f"fund-{acct}-{self.engine.state.head_seq}"
        self.engine.post_entry(self.admin, self.org, eid,
                               [{"account": bank, "side": "D", "amount": minor, "currency": ccy},
                                {"account": acct, "side": "C", "amount": minor, "currency": ccy}],
                               "2023-11-14", "synthetic funding")

    def transfer(self, key, src, dst, amount, **extra):
        return self.engine.submit(self.ops, self.org, key,
                                  {"kind": "transfer", "src": src, "dst": dst, "amount": amount, "currency": "USD", **extra})

    def bal(self, acct):
        return self.engine.get_account(self.admin, self.org, acct)["balance"]

    def reopen(self, **kw):
        self.engine.close()
        return Env(self.engine.store.path, self.org, **kw)


class PayEnv(Env):
    """Env plus settlement accounts, routing rules and simulated providers (all synthetic)."""

    def __init__(self, path, providers=None, tolerance=None, **kw):
        from txengine.providers import SimulatedProvider
        providers = providers if providers is not None else {"alpha": SimulatedProvider("alpha", fee={"bps": 30, "fixed": 5}),
                                                             "beta": SimulatedProvider("beta", fee={"bps": 40})}
        super().__init__(path, providers=providers, **kw)
        e, a, o = self.engine, self.admin, self.org
        if not e.state.configs.get(o, {}).get("settlement"):
            e.open_account(a, o, "clearing", "clearing", "USD", "liability", allow_negative=True)
            e.open_account(a, o, "fee-rev", "fees", "USD", "revenue", allow_negative=True)
            e.open_account(a, o, "prov-fee", "provider fees", "USD", "expense", allow_negative=True)
            e.open_account(a, o, "writeoff", "writeoff", "USD", "expense", allow_negative=True)
            bank = self.system_accounts()
            e.set_settlement_accounts(a, o, {"USD": {"clearing": "clearing", "bank": bank, "fee_revenue": "fee-rev",
                                                     "provider_fee_expense": "prov-fee", "writeoff": "writeoff"}})
            e.set_routing(a, o, {"rules": [{"name": "default", "match": {"currency": ["USD"]}, "providers": ["alpha", "beta"],
                                            "customer_fee": {"bps": 50, "fixed": 10, "min": 10, "max": 5000}}],
                                 "provider_fees": {"alpha": {"bps": 30, "fixed": 5}, "beta": {"bps": 40}},
                                 "tolerance": tolerance or {"abs": 1, "bps": 0, "date_days": 1}, "max_attempts": 3})

    def pay(self, key, src, amount, ref="dest-1", **extra):
        return self.engine.submit(self.ops, self.org, key, {"kind": "payment", "src": src, "amount": amount, "currency": "USD",
                                                              "destination": {"country": "US", "reference": ref}, **extra})

    def reopen(self, **kw):
        self.engine.close()
        return PayEnv(self.engine.store.path, providers=kw.pop("providers", self.engine.providers), **kw)
