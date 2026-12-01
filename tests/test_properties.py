"""Property-based verification of the financial invariants.

A hypothesis RuleBasedStateMachine drives the engine through random sequences of
transfers (with duplicate and conflicting idempotency keys), reversals, holds,
funding, scheduled transactions, payments with injected provider faults,
settlement, checkpoints and full restarts. After every step the accounting
invariants are recomputed from the journal and compared with live state.
"""
import shutil
import tempfile

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from helpers import PayEnv
from txengine.canon import digest
from txengine.errors import IdempotencyConflict, IllegalTransition, InsufficientFunds, TxError
from txengine.integrity import invariants
from txengine.providers import SimulatedProvider

WALLETS = [f"w{i}" for i in range(5)]
ALL = WALLETS + ["od"]


def wallet_total(state, org):
    return sum(a.balance for a in state.accounts.values() if a.org == org and (a.id in ALL))


class LedgerMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.dir = tempfile.mkdtemp(prefix="txe-prop-")
        self.providers = {"alpha": SimulatedProvider("alpha", fee={"bps": 30, "fixed": 5}), "beta": SimulatedProvider("beta")}
        self.env = PayEnv(self.dir + "/d", providers=self.providers)
        self.keys: dict[str, tuple] = {}
        self.entry_digests: dict[str, str] = {}
        self.funded = 0
        self.n = 0
        e = self.env
        for w in WALLETS:
            e.wallet(w)
        e.engine.open_account(e.admin, e.org, "od", "od", "USD", "liability", overdraft_limit=2000)
        for w in WALLETS[:3]:
            e.fund(w, 50_000)
            self.funded += 50_000

    def teardown(self):
        try:
            self.env.engine.close()
        finally:
            shutil.rmtree(self.dir, ignore_errors=True)

    @property
    def eng(self):
        return self.env.engine

    # ---- operations -------------------------------------------------------
    @rule(key=st.sampled_from([f"k{i}" for i in range(6)]), src=st.sampled_from(ALL), dst=st.sampled_from(ALL),
          minor=st.integers(min_value=1, max_value=40_000), sched=st.booleans())
    def transfer(self, key, src, dst, minor, sched):
        if src == dst:
            return
        payload = (src, dst, minor, sched)
        req = {"kind": "transfer", "src": src, "dst": dst, "amount": f"{minor // 100}.{minor % 100:02d}", "currency": "USD"}
        if sched:
            req["scheduled_for_ms"] = self.env.clock.now_ms() + 5000
        before_total = wallet_total(self.eng.state, self.env.org)
        before_head = self.eng.state.head_seq
        if key in self.keys and self.keys[key] != payload:
            try:
                self.eng.submit(self.env.ops, self.env.org, key, req)
            except IdempotencyConflict:
                assert self.eng.state.head_seq == before_head          # a rejected reuse changes nothing
                return
            raise AssertionError("key reuse with a different payload was accepted")
        view, dup = self.eng.submit(self.env.ops, self.env.org, key, req)
        if key in self.keys:
            assert dup and self.eng.state.head_seq == before_head      # duplicate request, no new effect
        self.keys[key] = payload
        assert wallet_total(self.eng.state, self.env.org) == before_total   # transfers neither create nor destroy funds

    @rule(w=st.sampled_from(WALLETS), minor=st.integers(min_value=1, max_value=30_000))
    def fund(self, w, minor):
        self.n += 1
        self.env.fund(w, minor, entry_id=f"prop-fund-{self.n}")
        self.funded += minor

    @rule(data=st.data())
    def reverse_a_transaction(self, data):
        posted = [t for t in self.eng.state.txns.values() if t.state == "posted" and t.kind == "transfer"]
        if not posted:
            return
        t = data.draw(st.sampled_from(sorted(posted, key=lambda x: x.id)))
        before = wallet_total(self.eng.state, self.env.org)
        try:
            self.eng.reverse_txn(self.env.admin, self.env.org, t.id, "property test")
        except InsufficientFunds:
            assert self.eng.state.txns[f"{self.env.org}/{t.id}"].state == "posted"
            return
        assert wallet_total(self.eng.state, self.env.org) == before

    @rule(w=st.sampled_from(ALL), minor=st.integers(min_value=1, max_value=20_000), release=st.booleans())
    def hold(self, w, minor, release):
        self.n += 1
        hid = f"ph{self.n}"
        try:
            self.eng.place_hold(self.env.ops, self.env.org, hid, w, minor)
        except InsufficientFunds:
            return
        a = self.eng.state.accounts[f"{self.env.org}/{w}"]
        assert a.available >= -(a.overdraft_limit or 0)
        if release:
            self.eng.release_hold(self.env.ops, self.env.org, hid)

    @rule(ms=st.integers(min_value=1, max_value=20_000))
    def tick(self, ms):
        self.env.clock.advance(ms)
        self.eng.run_scheduled()
        self.eng.expire_due()

    @rule(w=st.sampled_from(WALLETS), minor=st.integers(min_value=100, max_value=20_000),
          fault=st.sampled_from(["none", "none", "none", "timeout_after", "timeout_before", "error_before", "decline"]))
    def payment(self, w, minor, fault):
        self.n += 1
        self.providers["alpha"]._script.extend([fault] if fault != "none" else [])
        try:
            self.env.pay(f"pay{self.n}", w, f"{minor // 100}.{minor % 100:02d}")
        except TxError:
            return
        self.eng.pump()

    @rule()
    def settle_everything(self):
        self.eng.pump()
        for b in list(self.eng.state.batches.values()):
            try:
                if b.state == "open" and b.items:
                    self.eng.close_batch(self.env.ops, self.env.org, b.id)
                if self.eng.state.batches[f"{b.org}/{b.id}"].state == "closed":
                    self.eng.submit_batch(self.env.ops, self.env.org, b.id)
                if self.eng.state.batches[f"{b.org}/{b.id}"].state == "submitted":
                    self.eng.reconcile_batch(self.env.ops, self.env.org, b.id)
            except (IllegalTransition, TxError):
                pass

    @rule()
    def checkpoint(self):
        self.eng.checkpoint()

    @rule()
    def restart(self):
        head = self.eng.head()
        self.env = self.env.reopen(providers=self.providers)
        assert self.eng.head() == head

    # ---- invariants ---------------------------------------------------------
    @invariant()
    def accounting_invariants_hold(self):
        assert invariants(self.eng.state) == []

    @invariant()
    def debits_equal_credits_per_currency(self):
        tot = {}
        for a in self.eng.state.accounts.values():
            tot[a.currency] = tot.get(a.currency, 0) + a.debits - a.credits
        assert all(v == 0 for v in tot.values())

    @invariant()
    def no_unauthorised_overdraft(self):
        for a in self.eng.state.accounts.values():
            if a.overdraft_limit is not None:
                assert a.balance >= -a.overdraft_limit, a.id
                assert a.reserved >= 0 and a.available >= -a.overdraft_limit, a.id

    @invariant()
    def journal_entries_are_immutable(self):
        for k, e in self.eng.state.entries.items():
            d = digest([e.lines, e.effective_date, e.kind, e.reverses, e.memo])
            assert self.entry_digests.setdefault(k, d) == d

    @invariant()
    def one_transaction_per_distinct_key(self):
        mine = [t for t in self.eng.state.txns.values() if t.idem_key.startswith("k")]
        assert len(mine) == len(self.keys)

    @invariant()
    def replay_reproduces_live_state(self):
        if self.eng.state.head_seq % 7 == 0:        # a full rebuild is O(journal): sample it
            assert self.eng.store.rebuild_state().digest() == self.eng.state.digest()

    @invariant()
    def authorised_payments_hold_exactly_their_funds(self):
        for t in self.eng.state.txns.values():
            if t.state == "authorized":
                h = self.eng.state.holds[f"{t.org}/{t.hold_id}"]
                assert h.state == "active" and h.amount == t.amount + t.fee


TestLedgerMachine = LedgerMachine.TestCase
TestLedgerMachine.settings = settings(max_examples=40, stateful_step_count=30, deadline=None)
