"""Ledger state: a deterministic projection of the event history.

`State.apply(event)` is the only way state changes. It is a pure function of
the event and prior state, so replaying the journal always reproduces the same
state (and the same digest). Decision logic lives elsewhere and only emits
events; apply re-checks the structural invariants it depends on and raises
ReplayError rather than accept an event that would corrupt state.
"""
from dataclasses import asdict

from . import fsm
from .canon import GENESIS, digest
from .errors import ReplayError
from .model import (Account, Batch, Dispute, Entry, FxRate, Hold, Message, Org, Period, PrincipalRec,
                    SettlementException, Token, Txn, key)

COLLECTIONS = {
    "orgs": Org, "principals": PrincipalRec, "tokens": Token, "accounts": Account, "entries": Entry,
    "periods": Period, "fx_rates": FxRate, "holds": Hold, "txns": Txn, "outbox": Message,
    "batches": Batch, "exceptions": SettlementException, "disputes": Dispute,
}
VELOCITY_RETENTION_MS = 24 * 3600 * 1000
VELOCITY_EXCLUDED = ("rejected", "failed", "cancelled", "expired")   # states that never moved money for the submitter
TXN_PATCH_KEYS = {"hold_id", "add_entry", "add_settled", "route_index", "provider_ref", "fee", "required_approvals"}


def _need(cond, msg, **detail):
    if not cond:
        raise ReplayError(msg, **detail)


class State:
    def __init__(self):
        self.head_seq = 0
        self.head_hash = GENESIS
        self.last_ts = 0
        for name in COLLECTIONS:
            setattr(self, name, {})
        self.reversals: dict[str, str] = {}     # entry key -> reversing entry key
        self.idem: dict[str, dict[str, str]] = {}   # org -> idempotency key -> txn id
        self.configs: dict[str, dict] = {}      # org -> section -> {"version", "value"}
        self.totals: dict[str, list] = {}       # currency -> [debits, credits] (all orgs)
        self.rebuild_indexes()

    # ---- derived indexes (never serialised) -------------------------
    def rebuild_indexes(self):
        self.children: dict[str, set] = {}
        self.postings: dict[str, list] = {}
        self.velocity: dict[str, list] = {}
        self.token_by_hash: dict[str, str] = {}
        self.pending_outbox: dict[str, None] = {}
        self.open_batches: dict[tuple, str] = {}
        self.org_periods: dict[str, list] = {}
        self.live_txns: dict[str, None] = {}      # non-terminal transactions awaiting a trigger
        self.active_holds: dict[str, None] = {}
        for k, a in self.accounts.items():
            if a.parent:
                self.children.setdefault(key(a.org, a.parent), set()).add(k)
        for k, t in self.tokens.items():
            self.token_by_hash[t.hash] = k
        for k, e in self.entries.items():
            for ln in e.lines:
                ak = key(e.org, ln["account"])
                delta = ln["amount"] if ln["side"] == "D" else -ln["amount"]
                self.postings.setdefault(ak, []).append((e.effective_date, e.seq, delta))
        for k, m in self.outbox.items():
            if set(m.consumers) - set(m.acked):
                self.pending_outbox[k] = None
        for k, b in self.batches.items():
            if b.state == "open":
                self.open_batches[(b.org, b.provider, b.currency)] = k
        for k, p in self.periods.items():
            self.org_periods.setdefault(p.org, []).append(p)
        for lst in self.org_periods.values():
            lst.sort(key=lambda p: p.start)
        for k, t in self.txns.items():
            if t.state not in VELOCITY_EXCLUDED:
                self._note_velocity(t)
            if not fsm.TXN.is_terminal(t.state) and t.state not in ("posted", "partially_settled"):
                self.live_txns[k] = None
        for k, h in self.holds.items():
            if h.state == "active":
                self.active_holds[k] = None
        for lst in self.velocity.values():
            lst.sort()

    def _note_velocity(self, t: Txn):
        src = t.request.get("src")
        if src:
            self.velocity.setdefault(key(t.org, src), []).append((t.submitted_ms, t.amount, t.currency, t.id))

    # ---- snapshot ---------------------------------------------------
    def snapshot(self) -> dict:
        snap = {"head_seq": self.head_seq, "head_hash": self.head_hash, "last_ts": self.last_ts,
                "reversals": self.reversals, "idem": self.idem, "configs": self.configs, "totals": self.totals}
        for name in COLLECTIONS:
            snap[name] = {k: asdict(v) for k, v in getattr(self, name).items()}
        return snap

    @classmethod
    def from_snapshot(cls, snap: dict) -> "State":
        s = cls()
        s.head_seq, s.head_hash, s.last_ts = snap["head_seq"], snap["head_hash"], snap["last_ts"]
        s.reversals, s.idem, s.configs, s.totals = snap["reversals"], snap["idem"], snap["configs"], snap["totals"]
        for name, cls_ in COLLECTIONS.items():
            setattr(s, name, {k: cls_(**v) for k, v in snap[name].items()})
        s.rebuild_indexes()
        return s

    def digest(self) -> str:
        return digest(self.snapshot())

    # ---- apply -------------------------------------------------------
    def apply(self, ev: dict) -> None:
        _need(ev["seq"] == self.head_seq + 1, "event sequence gap", expected=self.head_seq + 1, got=ev["seq"])
        _need(ev["prev"] == self.head_hash, "event does not extend the hash chain", seq=ev["seq"])
        _need(ev["ts"] >= self.last_ts, "event timestamp moves backwards", seq=ev["seq"])
        handler = getattr(self, "_on_" + ev["type"], None)
        _need(handler is not None, "unknown event type", type=ev["type"])
        handler(ev, ev["data"])
        self.head_seq, self.head_hash = ev["seq"], ev["hash"]
        self.last_ts = max(self.last_ts, ev["ts"])

    # lookups used by handlers
    def _get(self, coll: str, org: str, ident: str):
        obj = getattr(self, coll).get(key(org, ident))
        _need(obj is not None, f"{coll[:-1]} not found during apply", id=ident, org=org)
        return obj

    # ---- identity --------------------------------------------------
    def _on_org_created(self, ev, d):
        _need(d["org_id"] not in self.orgs, "org exists")
        self.orgs[d["org_id"]] = Org(d["org_id"], d["name"], ev["seq"])

    def _on_principal_created(self, ev, d):
        _need(d["principal_id"] not in self.principals, "principal exists")
        _need(d["org_id"] is None or d["org_id"] in self.orgs, "principal org missing")
        self.principals[d["principal_id"]] = PrincipalRec(d["principal_id"], d["org_id"], list(d["roles"]))

    def _on_principal_disabled(self, ev, d):
        self.principals[d["principal_id"]].disabled = True

    def _on_token_issued(self, ev, d):
        _need(d["principal_id"] in self.principals, "token principal missing")
        t = Token(d["token_id"], d["principal_id"], d["token_hash"], d["expires_ms"])
        self.tokens[t.id] = t
        self.token_by_hash[t.hash] = t.id

    def _on_token_revoked(self, ev, d):
        self.tokens[d["token_id"]].revoked = True

    # ---- accounts --------------------------------------------------
    def _on_account_opened(self, ev, d):
        org = ev["org"]
        k = key(org, d["account_id"])
        _need(org in self.orgs and k not in self.accounts, "account exists or org missing", id=d["account_id"])
        parent = d["parent_id"]
        if parent:
            p = self._get("accounts", org, parent)
            _need(not self.postings.get(key(org, parent)), "parent account has postings", id=parent)
            self.children.setdefault(key(org, parent), set()).add(k)
            p.version += 1
        self.accounts[k] = Account(d["account_id"], org, d["name"], d["currency"], d["type"], parent,
                                   None if d["allow_negative"] else 0, dict(d["tags"]), opened_seq=ev["seq"])

    def _on_account_restricted(self, ev, d):
        a = self._get("accounts", ev["org"], d["account_id"])
        a.restrictions = sorted(d["restrictions"])
        a.version += 1

    def _on_account_closed(self, ev, d):
        a = self._get("accounts", ev["org"], d["account_id"])
        _need(a.balance == 0 and a.reserved == 0 and a.incoming == 0, "closing non-empty account")
        a.status = "closed"
        a.version += 1

    # ---- periods and fx ---------------------------------------------
    def _on_period_opened(self, ev, d):
        k = key(ev["org"], d["period_id"])
        _need(k not in self.periods, "period exists")
        p = Period(d["period_id"], ev["org"], d["start"], d["end"])
        self.periods[k] = p
        lst = self.org_periods.setdefault(ev["org"], [])
        lst.append(p)
        lst.sort(key=lambda x: x.start)

    def _on_period_closed(self, ev, d):
        p = self._get("periods", ev["org"], d["period_id"])
        p.state = fsm.PERIOD.next(p.state, "close")
        p.trial_balance, p.digest, p.closed_seq = d["trial_balance"], d["digest"], ev["seq"]

    def _on_fx_rate_recorded(self, ev, d):
        k = key(ev["org"], d["rate_id"])
        _need(k not in self.fx_rates, "fx rate exists")
        self.fx_rates[k] = FxRate(d["rate_id"], ev["org"], d["base"], d["quote"], d["rate"], d["valid_from_ms"], d["source"])

    # ---- journal ---------------------------------------------------
    def _on_entry_posted(self, ev, d):
        org = ev["org"]
        k = key(org, d["entry_id"])
        _need(k not in self.entries, "entry exists", id=d["entry_id"])
        sums: dict[str, int] = {}
        touched = {}
        for ln in d["lines"]:
            a = self._get("accounts", org, ln["account"])
            _need(a.currency == ln["currency"] and ln["amount"] > 0 and ln["side"] in ("D", "C"), "bad entry line")
            signed = ln["amount"] if ln["side"] == "D" else -ln["amount"]
            sums[ln["currency"]] = sums.get(ln["currency"], 0) + signed
            touched[ln["account"]] = a
        _need(all(v == 0 for v in sums.values()), "unbalanced journal entry", id=d["entry_id"])
        for ln in d["lines"]:
            a = touched[ln["account"]]
            tot = self.totals.setdefault(ln["currency"], [0, 0])
            if ln["side"] == "D":
                a.debits += ln["amount"]
                tot[0] += ln["amount"]
            else:
                a.credits += ln["amount"]
                tot[1] += ln["amount"]
            self.postings.setdefault(key(org, ln["account"]), []).append(
                (d["effective_date"], ev["seq"], ln["amount"] if ln["side"] == "D" else -ln["amount"]))
        for a in touched.values():
            a.version += 1
        e = Entry(d["entry_id"], org, ev["seq"], ev["ts"], d["txn_id"], d["effective_date"], d["kind"], d["memo"],
                  [dict(x) for x in d["lines"]], d["reverses"], d["fx_rate_id"], ev["actor"], d.get("forced", False))
        self.entries[k] = e
        if d["reverses"]:
            rk = key(org, d["reverses"])
            _need(rk in self.entries and rk not in self.reversals, "invalid reversal target")
            self.reversals[rk] = k

    def _on_hold_placed(self, ev, d):
        org = ev["org"]
        k = key(org, d["hold_id"])
        _need(k not in self.holds, "hold exists")
        a = self._get("accounts", org, d["account_id"])
        _need(a.currency == d["currency"] and d["amount"] > 0, "bad hold")
        self.holds[k] = Hold(d["hold_id"], org, d["account_id"], d["amount"], d["currency"], d["kind"], "active",
                             d["txn_id"], d["expires_ms"])
        self.active_holds[k] = None
        if d["kind"] == "reserve":
            a.reserved += d["amount"]
        else:
            a.incoming += d["amount"]
        a.version += 1

    def _on_hold_closed(self, ev, d):
        org = ev["org"]
        h = self._get("holds", org, d["hold_id"])
        h.state = fsm.HOLD.next(h.state, d["trigger"])
        h.version += 1
        self.active_holds.pop(key(org, h.id), None)
        a = self._get("accounts", org, h.account)
        if h.kind == "reserve":
            a.reserved -= h.amount
        else:
            a.incoming -= h.amount
        _need(a.reserved >= 0 and a.incoming >= 0, "negative hold total")
        a.version += 1

    def _on_config_set(self, ev, d):
        sec = self.configs.setdefault(ev["org"], {})
        cur = sec.get(d["section"], {"version": 0})
        _need(d["version"] == cur["version"] + 1, "config version gap")
        sec[d["section"]] = {"version": d["version"], "value": d["value"]}

    # ---- transactions ----------------------------------------------
    def _on_txn_submitted(self, ev, d):
        org = ev["org"]
        k = key(org, d["txn_id"])
        _need(k not in self.txns and d["idem_key"] not in self.idem.get(org, {}), "txn exists")
        t = Txn(d["txn_id"], org, d["kind"], d["idem_key"], d["fingerprint"], d["request"], "new", ev["actor"],
                ev["ts"], d["request"]["amount"], d["request"]["currency"],
                scheduled_for_ms=d["scheduled_for_ms"], expires_ms=d["expires_ms"],
                route=list(d["route"]), fee=d["fee"])
        self.txns[k] = t
        self.idem.setdefault(org, {})[d["idem_key"]] = d["txn_id"]
        self._track_live(k, t)
        self._note_velocity(t)
        lst = self.velocity.get(key(org, t.request.get("src", "")))
        if lst is not None:
            cutoff = ev["ts"] - VELOCITY_RETENTION_MS
            while lst and lst[0][0] < cutoff:
                lst.pop(0)

    def _on_txn_transitioned(self, ev, d):
        t = self._get("txns", ev["org"], d["txn_id"])
        _need(t.state == d["from"], "transition from wrong state", id=t.id, have=t.state, event=d["from"])
        _need(fsm.TXN.next(t.state, d["trigger"]) == d["to"], "illegal transition in log")
        t.state = d["to"]
        t.version += 1
        t.reason = d.get("reason", "")
        self._track_live(key(t.org, t.id), t)
        if t.state in VELOCITY_EXCLUDED:
            lst = self.velocity.get(key(t.org, t.request.get("src", "")))
            if lst is not None:
                lst[:] = [h for h in lst if h[3] != t.id]
        for pk, pv in d.get("patch", {}).items():
            _need(pk in TXN_PATCH_KEYS, "unknown txn patch key", key=pk)
            if pk == "add_entry":
                t.entry_ids.append(pv)
            elif pk == "add_settled":
                t.settled_amount += pv
            else:
                setattr(t, pk, pv)

    def _track_live(self, k: str, t: Txn):
        if fsm.TXN.is_terminal(t.state) or t.state in ("posted", "partially_settled"):
            self.live_txns.pop(k, None)
        else:
            self.live_txns[k] = None

    def _on_txn_approval(self, ev, d):
        t = self._get("txns", ev["org"], d["txn_id"])
        _need(d["approver"] not in t.approvals, "duplicate approval")
        t.approvals.append(d["approver"])
        t.version += 1

    def _on_txn_attempt(self, ev, d):
        t = self._get("txns", ev["org"], d["txn_id"])
        t.attempts.append({"provider": d["provider"], "outcome": d["outcome"], "ref": d.get("provider_ref"), "ts": ev["ts"]})
        if d["outcome"] == "not_processed":
            t.route_index += 1
        t.version += 1

    # ---- outbox -----------------------------------------------------
    def _on_outbox_enqueued(self, ev, d):
        k = key(ev["org"], d["msg_id"])
        _need(k not in self.outbox, "message exists")
        self.outbox[k] = Message(d["msg_id"], ev["org"], ev["seq"], d["topic"], d["payload"], list(d["consumers"]))
        self.pending_outbox[k] = None

    def _on_outbox_acked(self, ev, d):
        k = key(ev["org"], d["msg_id"])
        m = self.outbox[k]
        _need(d["consumer"] in m.consumers and d["consumer"] not in m.acked, "bad ack")
        m.acked.append(d["consumer"])
        if not set(m.consumers) - set(m.acked):
            self.pending_outbox.pop(k, None)

    # ---- settlement --------------------------------------------------
    def _on_batch_opened(self, ev, d):
        k = key(ev["org"], d["batch_id"])
        _need(k not in self.batches, "batch exists")
        self.batches[k] = Batch(d["batch_id"], ev["org"], d["provider"], d["currency"], "open", created_ms=ev["ts"])
        self.open_batches[(ev["org"], d["provider"], d["currency"])] = k

    def _on_batch_item_added(self, ev, d):
        b = self._get("batches", ev["org"], d["batch_id"])
        _need(b.state == "open" and d["txn_id"] not in b.items, "cannot add item")
        b.items[d["txn_id"]] = {"amount": d["amount"], "fee": d["fee"], "ref": d["ref"], "state": "pending", "settled": 0,
                                "provider_fee": 0, "date": d["date"], "entries": []}
        b.version += 1

    def _on_batch_transitioned(self, ev, d):
        b = self._get("batches", ev["org"], d["batch_id"])
        _need(b.state == d["from"] and fsm.BATCH.next(b.state, d["trigger"]) == d["to"], "illegal batch transition")
        b.state = d["to"]
        b.version += 1
        if d["trigger"] == "close":
            b.closed_ms = ev["ts"]
            self.open_batches.pop((b.org, b.provider, b.currency), None)
        if d.get("report") is not None:
            b.report = d["report"]

    def _on_batch_item_settled(self, ev, d):
        b = self._get("batches", ev["org"], d["batch_id"])
        it = b.items[d["txn_id"]]
        it["settled"] += d["settled"]
        it["provider_fee"] += d["provider_fee"]
        it["state"] = d["status"]
        if d.get("entry_id"):
            it["entries"].append(d["entry_id"])
        b.version += 1

    def _on_batch_item_flagged(self, ev, d):
        b = self._get("batches", ev["org"], d["batch_id"])
        b.items[d["txn_id"]]["state"] = d["status"]
        b.version += 1

    def _on_exception_opened(self, ev, d):
        k = key(ev["org"], d["exception_id"])
        _need(k not in self.exceptions, "exception exists")
        self.exceptions[k] = SettlementException(d["exception_id"], ev["org"], d["batch_id"], d["txn_id"], d["kind"],
                                                 "open", d["expected"], d["actual"], d["detail"])

    def _on_exception_transitioned(self, ev, d):
        x = self._get("exceptions", ev["org"], d["exception_id"])
        _need(x.state == d["from"] and fsm.EXCEPTION.next(x.state, d["trigger"]) == d["to"], "illegal exception transition")
        x.state, x.resolution = d["to"], d.get("resolution", "")
        x.version += 1

    # ---- disputes ----------------------------------------------------
    def _on_dispute_opened(self, ev, d):
        k = key(ev["org"], d["dispute_id"])
        _need(k not in self.disputes, "dispute exists")
        self.disputes[k] = Dispute(d["dispute_id"], ev["org"], d["txn_id"], "opened", d["amount"], d["currency"],
                                   d["reason"], d["hold_id"])

    def _on_dispute_transitioned(self, ev, d):
        x = self._get("disputes", ev["org"], d["dispute_id"])
        _need(x.state == d["from"] and fsm.DISPUTE.next(x.state, d["trigger"]) == d["to"], "illegal dispute transition")
        x.state = d["to"]
        x.version += 1
        if d.get("entry_id"):
            x.outcome_entry = d["entry_id"]

    # ---- queries -----------------------------------------------------
    def balance_as_of(self, org: str, account: str, date: str | None = None, seq: int | None = None) -> int:
        """Natural balance as of an effective date (inclusive) and/or journal sequence."""
        a = self._get("accounts", org, account)
        total = 0
        for eff, s, delta in self.postings.get(key(org, account), ()):
            if (date is None or eff <= date) and (seq is None or s <= seq):
                total += delta
        return total if a.debit_normal else -total
