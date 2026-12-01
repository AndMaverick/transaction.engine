"""Disputes on posted transfers.

Opening a dispute reserves the disputed amount on the payee account so it cannot
be spent while the dispute is open. Winning (for the payee) releases the
reserve. Losing captures the reserve and posts a chargeback entry that returns
the funds to the payer. Disputes never edit the original entries.
"""
from . import fsm, ledger, txn as txnmod
from .errors import IllegalTransition, NotFound, ValidationError
from .events import Draft
from .model import check_id, key

ACTIVE = ("opened", "evidence_requested", "under_review")


def get_dispute(st, org, dispute_id):
    d = st.disputes.get(key(org, dispute_id))
    if d is None:
        raise NotFound("dispute not found", dispute=dispute_id)
    return d


def open_dispute(st, now, org, dispute_id, txn_id, amount, reason):
    check_id(dispute_id, "dispute_id")
    t = txnmod.get_txn(st, org, txn_id)
    if not isinstance(reason, str) or not 1 <= len(reason) <= 300:
        raise ValidationError("reason must be 1..300 characters")
    existing = st.disputes.get(key(org, dispute_id))
    if existing:
        if (existing.txn_id, existing.amount, existing.reason) != (txn_id, amount if amount is not None else t.amount, reason):
            raise ValidationError("dispute id already used with different attributes")
        return []
    if t.kind != "transfer" or t.state != "posted" or t.request["currency"] != st.accounts[key(org, t.request["dst"])].currency:
        raise IllegalTransition("only posted same-currency transfers can be disputed", state=t.state)
    amount = t.amount if amount is None else amount
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 < amount <= t.amount:
        raise ValidationError("dispute amount must be between 1 and the transfer amount")
    for d in st.disputes.values():
        if d.org == org and d.txn_id == txn_id and (d.state in ACTIVE or d.state == "lost"):
            raise IllegalTransition("transaction already has an active or lost dispute", dispute=d.id)
    dst = st.accounts[key(org, t.request["dst"])]
    hold_amount = amount if dst.overdraft_limit is None else min(amount, max(dst.available, 0))
    hold_id, drafts = None, []
    if hold_amount > 0:
        hold_id = f"h-{dispute_id}"
        drafts, _ = ledger.place_hold(st, org, hold_id, dst.id, hold_amount, "reserve", txn_id, None)
    return drafts + [Draft("dispute_opened", org, {"dispute_id": dispute_id, "txn_id": txn_id, "amount": amount,
                                                   "currency": t.currency, "reason": reason, "hold_id": hold_id})]


def transition(st, now, org, dispute_id, trigger, forced=False):
    d = get_dispute(st, org, dispute_id)
    to = fsm.DISPUTE.next(d.state, trigger)
    drafts: list[Draft] = []
    entry_id = None
    hold_active = d.hold_id and st.holds[key(org, d.hold_id)].state == "active"
    if trigger == "lose":
        t = st.txns[key(org, d.txn_id)]
        req = {"src": t.request["dst"], "dst": t.request["src"], "amount": d.amount, "currency": d.currency}
        lines = txnmod._transfer_lines(st, org, req)
        entry_id = f"cb-{dispute_id}"
        released = {t.request["dst"]: st.holds[key(org, d.hold_id)].amount} if hold_active else {}
        if hold_active:
            drafts.append(Draft("hold_closed", org, {"hold_id": d.hold_id, "trigger": "capture"}))
        post, _ = ledger.post_entry(st, org, entry_id, lines, "chargeback", ledger.date_of_ms(now),
                                    f"chargeback for dispute {dispute_id}", None, None, d.txn_id, released, forced)
        drafts += post
    elif trigger in ("win", "withdraw", "expire") and hold_active:
        drafts.append(Draft("hold_closed", org, {"hold_id": d.hold_id, "trigger": "release"}))
    drafts.append(Draft("dispute_transitioned", org, {"dispute_id": dispute_id, "trigger": trigger, "from": d.state,
                                                      "to": to, "entry_id": entry_id}))
    return drafts
