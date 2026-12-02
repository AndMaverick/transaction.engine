"""Transaction processing decisions: submission, approval, execution, reversal, expiry.

Every planner returns events that move a transaction along its explicit state
machine (fsm.TXN) together with the ledger effects of that move, so a state
change and its financial effect are always one atomic journal record.
"""
import re
from fractions import Fraction

from . import fsm, ledger, risk
from .canon import digest
from .errors import (AccountRestricted, Conflict, Forbidden, IdempotencyConflict, IllegalTransition, InsufficientFunds,
                     NotFound, PeriodClosed, ValidationError)
from .events import Draft
from .model import check_id, key
from .money import convert, exponent, parse_amount, parse_rate
from .routing import calc_fee, select_route

_IDEM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
KINDS = ("transfer", "payment")
COMMON_FIELDS = {"kind", "amount", "currency", "memo", "effective_date", "scheduled_for_ms", "expires_ms", "metadata"}
FIELDS = {"transfer": COMMON_FIELDS | {"src", "dst", "fx_rate_id"},
          "payment": COMMON_FIELDS | {"src", "destination"}}
BUSINESS_FAILURES = (InsufficientFunds, AccountRestricted, PeriodClosed)


def txn_id_for(org: str, idem_key: str) -> str:
    return "t-" + digest([org, idem_key])[:24]


def get_txn(st, org, txn_id):
    t = st.txns.get(key(org, txn_id))
    if t is None:
        raise NotFound("transaction not found", txn=txn_id)
    return t


def _transition(t_id, org, from_state, trigger, reason="", patch=None) -> Draft:
    return Draft("txn_transitioned", org, {"txn_id": t_id, "trigger": trigger, "from": from_state,
                                           "to": fsm.TXN.next(from_state, trigger), "reason": reason[:300],
                                           "patch": patch or {}})


def _outbox(org, topic, txn_id, consumers) -> Draft:
    return Draft("outbox_enqueued", org, {"msg_id": f"{topic}:{txn_id}", "topic": topic,
                                          "payload": {"txn_id": txn_id}, "consumers": consumers})


# ---- request validation ---------------------------------------------------
def normalise(st, org, raw: dict, now: int, replay: bool = False):
    """Validate a client request. Returns (fingerprint, stored_request).

    The fingerprint covers only what the client sent (amounts as minor units), so
    a retry made on a later day with the same body produces the same fingerprint.
    With `replay` the request has already been accepted once under its idempotency key: whether the
    accounts are still open is then no longer a question about the request, only about the world, and
    is not asked, so a retry returns the original result instead of an error.
    """
    if not isinstance(raw, dict):
        raise ValidationError("request must be an object")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise ValidationError("kind must be one of " + ", ".join(KINDS))
    extra = set(raw) - FIELDS[kind]
    if extra:
        raise ValidationError("unexpected fields", fields=sorted(extra))
    src = ledger.get_account(st, org, check_id(raw.get("src"), "src"))
    if src.status != "open" and not replay:
        raise AccountRestricted("source account is closed")
    ccy = raw.get("currency")
    if ccy != src.currency:
        raise ValidationError("request currency must equal the source account currency")
    amount = parse_amount(raw.get("amount"), ccy)
    if amount <= 0:
        raise ValidationError("amount must be positive")
    memo = raw.get("memo", "")
    if not isinstance(memo, str) or len(memo) > 300:
        raise ValidationError("memo must be a string up to 300 characters")
    meta = raw.get("metadata", {})
    if not isinstance(meta, dict) or len(meta) > 16 or not all(isinstance(k, str) and isinstance(v, str) and len(v) <= 200 for k, v in meta.items()):
        raise ValidationError("metadata must be at most 16 short string pairs")
    for f in ("scheduled_for_ms", "expires_ms"):
        v = raw.get(f)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
            raise ValidationError(f"{f} must be a non-negative integer")
    eff = raw.get("effective_date")
    if eff is not None:
        ledger.check_date(eff, "effective_date")
    req = {"kind": kind, "src": src.id, "amount": amount, "currency": ccy, "memo": memo, "metadata": meta,
           "effective_date": eff, "scheduled_for_ms": raw.get("scheduled_for_ms"), "expires_ms": raw.get("expires_ms")}
    if kind == "transfer":
        dst = ledger.get_account(st, org, check_id(raw.get("dst"), "dst"))
        if dst.id == src.id:
            raise ValidationError("source and destination must differ")
        if dst.status != "open" and not replay:
            raise AccountRestricted("destination account is closed")
        if dst.debit_normal != src.debit_normal:
            raise ValidationError("transfer endpoints must share a normal balance side; post an explicit entry instead")
        req["dst"] = dst.id
        req["fx_rate_id"] = raw.get("fx_rate_id")
        if dst.currency != ccy:
            rate = st.fx_rates.get(key(org, str(req["fx_rate_id"])))
            if rate is None or {rate.base, rate.quote} != {ccy, dst.currency}:
                raise ValidationError("cross-currency transfers need an fx_rate_id covering both currencies")
            req["dst_amount"] = _convert(amount, ccy, dst.currency, rate)
        elif req["fx_rate_id"] is not None:
            raise ValidationError("fx_rate_id given for a same-currency transfer")
    else:
        dest = raw.get("destination")
        if not isinstance(dest, dict) or set(dest) - {"country", "tags", "reference"}:
            raise ValidationError("destination allows country, tags, reference")
        if not isinstance(dest.get("reference"), str) or not 1 <= len(dest["reference"]) <= 80:
            raise ValidationError("destination.reference is required (1..80 characters)")
        if src.debit_normal:
            raise ValidationError("payments must originate from a credit-normal (liability) account")
        tags = dest.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(x, str) and len(x) <= 40 for x in tags) or len(tags) > 8:
            raise ValidationError("destination.tags must be up to 8 short strings")
        if "country" in dest and not (isinstance(dest["country"], str) and len(dest["country"]) <= 8):
            raise ValidationError("destination.country must be a short string")
        req["destination"] = {"country": dest.get("country"), "tags": sorted(tags), "reference": dest["reference"]}
    fp = digest({k: v for k, v in req.items() if k != "dst_amount"})
    return fp, req


def _convert(amount, src_ccy, dst_ccy, rate):
    r = parse_rate(rate.rate)
    if rate.base == src_ccy:
        return convert(amount, src_ccy, dst_ccy, r)
    return convert(amount, src_ccy, dst_ccy, Fraction(r.denominator, r.numerator))


def check_idem_key(k):
    if not isinstance(k, str) or not _IDEM.match(k):
        raise ValidationError("idempotency key must be 1..128 characters of [A-Za-z0-9_.:-]")
    return k


# ---- submission ------------------------------------------------------------
def submit(st, now, org, actor, idem_key, raw):
    """Plan a new transaction. Returns (drafts, existing_or_None, txn_id)."""
    check_idem_key(idem_key)
    existing_id = st.idem.get(org, {}).get(idem_key)
    fp, req = normalise(st, org, raw, now, replay=existing_id is not None)
    if existing_id:
        t = st.txns[key(org, existing_id)]
        if t.fingerprint != fp:
            raise IdempotencyConflict("idempotency key was already used with a different request", key=idem_key)
        return [], t, t.id
    t_id = txn_id_for(org, idem_key)
    route, fee, fee_sched = [], 0, None
    if req["kind"] == "payment":
        cfg = st.configs.get(org, {})
        if req["currency"] not in cfg.get("settlement", {}).get("value", {}):
            raise ValidationError("settlement accounts are not configured for this currency")
        sel = select_route(cfg.get("routing", {}).get("value"), req["amount"], req["currency"], req["destination"].get("country"))
        if sel is None:
            raise ValidationError("no routing rule matches this payment")
        route, fee_sched, _ = sel
        fee = calc_fee(fee_sched, req["amount"])
    req["effective_date"] = req["effective_date"] or ledger.date_of_ms(now)
    drafts = [Draft("txn_submitted", org, {"txn_id": t_id, "kind": req["kind"], "idem_key": idem_key, "fingerprint": fp,
                                           "request": req, "scheduled_for_ms": req["scheduled_for_ms"],
                                           "expires_ms": req["expires_ms"], "route": route, "fee": fee})]
    if req["scheduled_for_ms"] is not None and req["scheduled_for_ms"] > now:
        drafts.append(_transition(t_id, org, "new", "schedule", "scheduled"))
    else:
        drafts += advance(st, now, org, t_id, req, "new", fee, False)
    return drafts, None, t_id


def advance(st, now, org, t_id, req, from_state, fee, approved):
    """Policy evaluation then execution: the events that take a transaction out of `from_state`."""
    approving = from_state == "pending_approval"
    if not approved:
        policy = st.configs.get(org, {}).get("policy", {}).get("value")
        history = [h for h in st.velocity.get(key(org, req["src"]), ()) if h[3] != t_id]
        dec = risk.evaluate(policy, {**req, "now_ms": now}, history)
        if dec.outcome == "deny":
            return [_transition(t_id, org, from_state, "reject", "; ".join(dec.reasons))]
        if dec.outcome == "approve":
            return [_transition(t_id, org, from_state, "require_approval", "; ".join(dec.reasons),
                                {"required_approvals": dec.approvals})]
    try:
        if req["kind"] == "transfer":
            return _execute_transfer(st, now, org, t_id, req, from_state, approving)
        return _authorize_payment(st, now, org, t_id, req, from_state, fee, approving)
    except BUSINESS_FAILURES as exc:
        return [_transition(t_id, org, from_state, "fail", exc.message)]


def _transfer_lines(st, org, req):
    src, dst = ledger.get_account(st, org, req["src"]), ledger.get_account(st, org, req["dst"])
    amt = req["amount"]
    s_side = "C" if src.debit_normal else "D"
    d_side = "D" if dst.debit_normal else "C"
    flip = {"D": "C", "C": "D"}
    if src.currency == dst.currency:
        return [{"account": src.id, "side": s_side, "amount": amt, "currency": src.currency},
                {"account": dst.id, "side": d_side, "amount": amt, "currency": dst.currency}]
    fx = st.configs.get(org, {}).get("fx", {}).get("value", {})
    ca, cb = fx.get(src.currency), fx.get(dst.currency)
    if not ca or not cb:
        raise ValidationError("fx clearing accounts are not configured for these currencies")
    amt_b = req["dst_amount"]
    return [{"account": src.id, "side": s_side, "amount": amt, "currency": src.currency},
            {"account": ca, "side": flip[s_side], "amount": amt, "currency": src.currency},
            {"account": cb, "side": flip[d_side], "amount": amt_b, "currency": dst.currency},
            {"account": dst.id, "side": d_side, "amount": amt_b, "currency": dst.currency}]


def _execute_transfer(st, now, org, t_id, req, from_state, approving):
    lines = _transfer_lines(st, org, req)
    kind = "fx" if len({ln["currency"] for ln in lines}) > 1 else "transfer"
    eid = f"e-{t_id}"
    drafts, _ = ledger.post_entry(st, org, eid, lines, kind, req["effective_date"], req["memo"], None,
                                  req.get("fx_rate_id"), t_id)
    trig = "approve_post" if approving else "post"
    return drafts + [_transition(t_id, org, from_state, trig, "", {"add_entry": eid})]


def _authorize_payment(st, now, org, t_id, req, from_state, fee, approving):
    total = req["amount"] + fee
    hold_id = f"h-{t_id}"
    t = st.txns.get(key(org, t_id))
    expires = t.expires_ms if t else req.get("expires_ms")
    drafts, _ = ledger.place_hold(st, org, hold_id, req["src"], total, "reserve", t_id, expires)
    trig = "approve_authorize" if approving else "authorize"
    return drafts + [_transition(t_id, org, from_state, trig, "", {"hold_id": hold_id}),
                     _outbox(org, "txn.authorized", t_id, ["processor"])]


# ---- approval workflow -------------------------------------------------------
def approve(st, now, org, actor, txn_id, expected_version=None):
    t = get_txn(st, org, txn_id)
    ledger.check_version(t, expected_version, "transaction")
    if actor in t.approvals:
        return []
    if t.state != "pending_approval":
        raise IllegalTransition("transaction is not awaiting approval", state=t.state)
    if actor == t.submitted_by:
        raise Forbidden("the submitter cannot approve their own transaction")
    drafts = [Draft("txn_approval", org, {"txn_id": txn_id, "approver": actor})]
    if len(t.approvals) + 1 >= t.required_approvals:
        drafts += advance(st, now, org, txn_id, t.request, "pending_approval", t.fee, True)
    return drafts


def reject(st, now, org, actor, txn_id, reason):
    t = get_txn(st, org, txn_id)
    if t.state == "rejected":
        return []
    if t.state != "pending_approval":
        raise IllegalTransition("only a transaction awaiting approval can be rejected", state=t.state)
    return [_transition(txn_id, org, t.state, "reject", reason or "rejected by approver")]


def cancel(st, now, org, actor, txn_id, is_admin, reason="cancelled"):
    t = get_txn(st, org, txn_id)
    if t.state == "cancelled":
        return []
    if t.submitted_by != actor and not is_admin:
        raise Forbidden("only the submitter or an administrator can cancel")
    if t.state not in ("scheduled", "pending_approval"):
        raise IllegalTransition("only scheduled or pending transactions can be cancelled", state=t.state)
    return [_transition(txn_id, org, t.state, "cancel", reason)]


# ---- scheduling and expiry ---------------------------------------------------
def release_scheduled(st, now, org, txn_id):
    t = get_txn(st, org, txn_id)
    if t.state != "scheduled" or t.scheduled_for_ms > now:
        return []
    return advance(st, now, org, txn_id, t.request, "scheduled", t.fee, False)


def due_scheduled(st, now) -> list[tuple[str, str]]:
    return [(t.org, t.id) for k in list(st.live_txns) if (t := st.txns[k]).state == "scheduled" and t.scheduled_for_ms <= now]


def has_unknown_attempt(t) -> bool:
    return any(a["outcome"] == "unknown" for a in t.attempts)


def expire(st, now, org, txn_id):
    """Expire a live transaction whose deadline passed. An authorised payment with an
    unresolved provider outcome is never expired: releasing its funds could pay twice."""
    t = get_txn(st, org, txn_id)
    if t.state not in ("scheduled", "pending_approval", "authorized") or t.expires_ms is None or t.expires_ms > now:
        return []
    if t.state == "authorized":
        if has_unknown_attempt(t):
            return []
        return [Draft("hold_closed", org, {"hold_id": t.hold_id, "trigger": "expire"}),
                _transition(txn_id, org, t.state, "expire", "deadline passed", {"hold_id": None})]
    return [_transition(txn_id, org, t.state, "expire", "deadline passed")]


def due_expiry(st, now) -> list[tuple[str, str]]:
    out = []
    for k in list(st.live_txns):
        t = st.txns[k]
        if t.expires_ms is not None and t.expires_ms <= now:
            out.append((t.org, t.id))
    return out


# ---- payment lifecycle driven by the provider processor ------------------------
def record_attempt(st, org, txn_id, provider, outcome, ref=None):
    t = get_txn(st, org, txn_id)
    if t.state != "authorized":
        return []
    return [Draft("txn_attempt", org, {"txn_id": txn_id, "provider": provider, "outcome": outcome, "provider_ref": ref})]


def capture_payment(st, now, org, txn_id, provider_ref):
    t = get_txn(st, org, txn_id)
    if t.state == "posted" or t.state in ("partially_settled", "settled"):
        return []
    if t.state != "authorized":
        raise IllegalTransition("payment is not awaiting capture", state=t.state)
    cfg = st.configs[org]["settlement"]["value"][t.currency]
    hold = st.holds[key(org, t.hold_id)]
    lines = [{"account": t.request["src"], "side": "D", "amount": t.amount + t.fee, "currency": t.currency},
             {"account": cfg["clearing"], "side": "C", "amount": t.amount, "currency": t.currency}]
    if t.fee:
        lines.append({"account": cfg["fee_revenue"], "side": "C", "amount": t.fee, "currency": t.currency})
    eid = f"e-{txn_id}-cap"
    drafts, _ = ledger.post_entry(st, org, eid, lines, "payment", ledger.date_of_ms(now), f"payment {txn_id}", None, None, txn_id,
                                  {t.request["src"]: hold.amount})
    return [Draft("hold_closed", org, {"hold_id": t.hold_id, "trigger": "capture"})] + drafts + [
        _transition(txn_id, org, "authorized", "capture", "provider approved",
                    {"add_entry": eid, "hold_id": None, "provider_ref": provider_ref}),
        _outbox(org, "txn.posted", txn_id, ["settlement"])]


def fail_payment(st, now, org, txn_id, trigger, reason):
    t = get_txn(st, org, txn_id)
    if t.state == "failed":
        return []
    if t.state != "authorized":
        raise IllegalTransition("payment is not awaiting a provider outcome", state=t.state)
    return [Draft("hold_closed", org, {"hold_id": t.hold_id, "trigger": "release"}),
            _transition(txn_id, org, "authorized", trigger, reason, {"hold_id": None})]


# ---- reversal and compensation -------------------------------------------------
def reverse(st, now, org, actor, txn_id, reason, effective_date, forced, expected_version=None):
    t = get_txn(st, org, txn_id)
    ledger.check_version(t, expected_version, "transaction")
    if t.state == "reversed":
        return []
    if t.state != "posted":
        raise IllegalTransition("only a posted, unsettled transaction can be reversed; settled funds need a dispute or adjustment",
                                state=t.state)
    if t.kind == "payment":
        for b in st.batches.values():
            if b.org == org and txn_id in b.items and b.state != "open":
                raise IllegalTransition("payment is already in a submitted settlement batch", batch=b.id)
    for dsp in st.disputes.values():
        # An open dispute may still be lost (its chargeback returns the funds), and a lost one already has:
        # reversing as well would refund the same money twice.
        if dsp.org == org and dsp.txn_id == txn_id and (dsp.state == "lost" or not fsm.DISPUTE.is_terminal(dsp.state)):
            raise IllegalTransition("transaction has an open or lost dispute; resolve the dispute instead", dispute=dsp.id, state=dsp.state)
    drafts = []
    for eid in t.entry_ids:
        d, _ = ledger.reversal_entry(st, org, eid, f"r-{eid}", effective_date or ledger.date_of_ms(now), reason, forced, txn_id)
        drafts += d
    drafts += _flag_batch_items(st, org, txn_id, "reversed")
    return drafts + [_transition(txn_id, org, "posted", "reverse", reason, {})]


def _flag_batch_items(st, org, txn_id, status):
    out = []
    for b in st.batches.values():
        if b.org == org and txn_id in b.items and b.state == "open":
            out.append(Draft("batch_item_flagged", org, {"batch_id": b.id, "txn_id": txn_id, "status": status}))
    return out


def compensate(st, now, org, txn_id, reason):
    """Undo a posted payment after the provider reports it did not complete."""
    t = get_txn(st, org, txn_id)
    if t.state == "compensated":
        return []
    if t.state != "posted":
        raise IllegalTransition("only a posted transaction can be compensated", state=t.state)
    drafts = []
    for eid in t.entry_ids:
        d, _ = ledger.reversal_entry(st, org, eid, f"c-{eid}", ledger.date_of_ms(now), reason, True, txn_id)
        drafts += d
    return drafts + [_transition(txn_id, org, "posted", "compensate", reason, {})]
