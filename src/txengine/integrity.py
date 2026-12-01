"""Integrity verification, journal reconciliation and audit reconstruction.

`verify` re-derives everything from the journal bytes: record checksums, the
hash chain, sequence continuity, a full replay from the first event and the
accounting invariants of the resulting state. `invariants` is also usable on
live state and never trusts any cached balance: it recomputes every account
from the immutable entries.
"""
from . import fsm
from .errors import CorruptionError, TxError
from .model import key
from .state import State
from .store import Store


def invariants(st: State) -> list[str]:
    errs: list[str] = []
    debits, credits = {}, {}
    sums_d, sums_c = {}, {}
    for e in st.entries.values():
        per_ccy = {}
        for ln in e.lines:
            ak = key(e.org, ln["account"])
            a = st.accounts.get(ak)
            if a is None or a.currency != ln["currency"] or ln["amount"] <= 0 or ln["side"] not in ("D", "C"):
                errs.append(f"entry {e.id}: invalid line")
                continue
            d = sums_d if ln["side"] == "D" else sums_c
            d[ak] = d.get(ak, 0) + ln["amount"]
            per_ccy[ln["currency"]] = per_ccy.get(ln["currency"], 0) + (ln["amount"] if ln["side"] == "D" else -ln["amount"])
        if any(v for v in per_ccy.values()):
            errs.append(f"entry {e.id}: unbalanced")
    tot = {}
    for k, a in st.accounts.items():
        if a.debits != sums_d.get(k, 0) or a.credits != sums_c.get(k, 0):
            errs.append(f"account {k}: cached balance differs from the journal")
        t = tot.setdefault(a.currency, [0, 0])
        t[0] += sums_d.get(k, 0)
        t[1] += sums_c.get(k, 0)
        if a.overdraft_limit is not None and a.balance < -a.overdraft_limit and not _forced_below(st, k):
            errs.append(f"account {k}: balance below its overdraft limit")
    for ccy, (d, c) in tot.items():
        if d != c:
            errs.append(f"currency {ccy}: debits {d} != credits {c}")
        if st.totals.get(ccy, [0, 0]) != [d, c]:
            errs.append(f"currency {ccy}: running totals differ from the journal")
    for ccy in st.totals:
        if ccy not in tot:
            errs.append(f"currency {ccy}: totals without accounts")
    reserved, incoming = {}, {}
    for h in st.holds.values():
        if h.state == "active":
            m = reserved if h.kind == "reserve" else incoming
            m[key(h.org, h.account)] = m.get(key(h.org, h.account), 0) + h.amount
    for k, a in st.accounts.items():
        if a.reserved != reserved.get(k, 0) or a.incoming != incoming.get(k, 0):
            errs.append(f"account {k}: hold totals differ from active holds")
        if a.reserved < 0 or a.incoming < 0:
            errs.append(f"account {k}: negative hold total")
    for rk, revk in st.reversals.items():
        o, r = st.entries.get(rk), st.entries.get(revk)
        if o is None or r is None or r.reverses != o.id:
            errs.append(f"reversal {revk}: dangling")
            continue
        flip = sorted((ln["account"], "C" if ln["side"] == "D" else "D", ln["amount"]) for ln in o.lines)
        if flip != sorted((ln["account"], ln["side"], ln["amount"]) for ln in r.lines):
            errs.append(f"reversal {r.id}: does not mirror {o.id}")
    for p in st.periods.values():
        if p.state == "closed":
            from .ledger import trial_balance_as_of
            from .canon import digest
            tb, nets = trial_balance_as_of(st, p.org, p.end)
            if digest(nets) != p.digest or tb != p.trial_balance:
                errs.append(f"period {p.id}: closed balances no longer match the journal")
    for k, t in st.txns.items():
        if st.idem.get(t.org, {}).get(t.idem_key) != t.id:
            errs.append(f"txn {t.id}: missing idempotency record")
        if t.state in ("posted", "partially_settled", "settled") and not t.entry_ids:
            errs.append(f"txn {t.id}: {t.state} without a ledger entry")
        if t.state == "reversed" and not all(key(t.org, e) in st.reversals for e in t.entry_ids):
            errs.append(f"txn {t.id}: reversed without reversing entries")
        if t.state == "authorized" and (t.hold_id is None or st.holds[key(t.org, t.hold_id)].state != "active"):
            errs.append(f"txn {t.id}: authorized without an active hold")
        if t.state != "authorized" and t.hold_id and st.holds[key(t.org, t.hold_id)].state == "active" and fsm.TXN.is_terminal(t.state):
            errs.append(f"txn {t.id}: terminal with an active hold")
    for b in st.batches.values():
        for tid, it in b.items.items():
            if it["settled"] > it["amount"] or it["settled"] < 0:
                errs.append(f"batch {b.id}: item {tid} settled more than its amount")
    for k in st.pending_outbox:
        m = st.outbox[k]
        if not set(m.consumers) - set(m.acked):
            errs.append(f"message {m.id}: pending but fully acknowledged")
    return errs


def _forced_below(st: State, account_key: str) -> bool:
    """A balance under the limit is legitimate only if an administrator forced the entry."""
    return any(e.forced for e in st.entries.values() if any(key(e.org, ln["account"]) == account_key for ln in e.lines))


def verify(store: Store, live: State | None = None) -> dict:
    """Full verification of a data directory. Read-only; safe to run on a live store."""
    report = {"ok": False, "errors": [], "events": 0, "records": 0, "head_seq": 0, "head_hash": None}
    for seg in store.wal.inspect():
        if seg["damaged"] and (not seg["last"] or seg["valid_after_damage"]):
            report["errors"].append(f"segment {seg['segment']} is damaged at byte {seg['good_bytes']}")
        elif seg["damaged"]:
            report.setdefault("warnings", []).append(
                f"segment {seg['segment']} has {seg['bytes'] - seg['good_bytes']} torn tail bytes; recovery will truncate them")
    st = State()
    try:
        first = True
        for _, payload in store.wal.read_records(0):
            report["records"] += 1
            for e in store._decode(payload):
                if first:
                    first = False
                    if e["seq"] != 1:
                        report["errors"].append("journal does not start at sequence 1 (archived segments are not verified here)")
                        raise CorruptionError("partial journal")
                store._verify_and_apply(st, e)
                report["events"] += 1
    except CorruptionError as exc:
        report["errors"].append(f"{exc.code}: {exc.message} {exc.detail}")
        return report
    except TxError as exc:
        report["errors"].append(f"{exc.code}: {exc.message}")
        return report
    report["head_seq"], report["head_hash"] = st.head_seq, st.head_hash
    report["errors"] += invariants(st)
    report["state_digest"] = st.digest()
    if live is not None and (live.head_seq != st.head_seq or live.digest() != report["state_digest"]):
        report["errors"].append("live state differs from a fresh replay of the journal")
    report["ok"] = not report["errors"]
    return report


def state_at(store: Store, until_seq: int) -> State:
    """Historical reconstruction: replay the verified journal up to and including `until_seq`."""
    st = State()
    for _, payload in store.wal.read_records(0):
        for e in store._decode(payload):
            if e["seq"] > until_seq:
                return st
            store._verify_and_apply(st, e)
    return st


def audit_trail(store: Store, org: str, kind: str, ident: str) -> list[dict]:
    """Every journal event that touched an entity, with actor, time and hash."""
    out = []
    for e in store.iter_events(1):
        if e["org"] != org:
            continue
        d = e["data"]
        hit = False
        if kind == "txn":
            hit = d.get("txn_id") == ident
        elif kind == "account":
            hit = d.get("account_id") == ident or any(ln["account"] == ident for ln in d.get("lines", ()))
        elif kind == "entry":
            hit = d.get("entry_id") == ident or d.get("reverses") == ident
        elif kind == "batch":
            hit = d.get("batch_id") == ident
        elif kind == "dispute":
            hit = d.get("dispute_id") == ident
        if hit:
            out.append({"seq": e["seq"], "ts": e["ts"], "type": e["type"], "actor": e["actor"], "hash": e["hash"],
                        "summary": {k: d[k] for k in ("trigger", "from", "to", "reason", "approver", "outcome", "kind") if k in d}})
    return out


def reconstruct_txn(store: Store, org: str, txn_id: str) -> dict:
    """Rebuild a transaction's state history from events alone and check it against the machine."""
    state, history = "new", []
    for e in store.iter_events(1):
        if e["org"] != org or e["data"].get("txn_id") != txn_id:
            continue
        if e["type"] == "txn_transitioned":
            d = e["data"]
            if d["from"] != state:
                raise CorruptionError("transition does not start from the reconstructed state", seq=e["seq"])
            state = fsm.TXN.next(state, d["trigger"])
            history.append({"seq": e["seq"], "ts": e["ts"], "trigger": d["trigger"], "to": state, "actor": e["actor"]})
    return {"txn_id": txn_id, "final_state": state, "history": history}
