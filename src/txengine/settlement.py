"""Settlement batches, report application, exceptions and the reconciliation report.

Payments captured by the processor are collected into per-(provider, currency)
batches. A batch is closed, submitted to the provider and later reconciled
against the provider's report using reconcile.match. Differences become
settlement exceptions with their own state machine; money only moves through
ledger entries emitted in the same atomic record as the state change.
"""
from . import fsm, ledger, txn as txnmod
from .canon import digest
from .errors import IllegalTransition, NotFound, ValidationError
from .events import Draft
from .model import check_id, key
from .reconcile import match, within_tolerance
from .routing import calc_fee

MAX_REPORT_LINES = 10_000
ITEM_OPEN = ("pending", "partial")
ITEM_DONE = ("settled", "compensated", "reversed", "requeued")


def get_batch(st, org, batch_id):
    b = st.batches.get(key(org, batch_id))
    if b is None:
        raise NotFound("batch not found", batch=batch_id)
    return b


def _bt(org, b, trigger, report=None) -> Draft:
    return Draft("batch_transitioned", org, {"batch_id": b.id, "trigger": trigger, "from": b.state,
                                             "to": fsm.BATCH.next(b.state, trigger), "report": report})


def _tolerance(st, org):
    return (st.configs.get(org, {}).get("routing", {}).get("value") or {}).get("tolerance", {"abs": 0, "bps": 0, "date_days": 1})


def _settle_cfg(st, org, ccy):
    return st.configs[org]["settlement"]["value"][ccy]


# ---- collection and batch lifecycle ----------------------------------------
def collect_item(st, now, org, txn_id):
    """Add a captured payment to the open batch for its provider and currency."""
    t = txnmod.get_txn(st, org, txn_id)
    if t.kind != "payment" or t.state != "posted":
        return []
    if any(txn_id in b.items for b in st.batches.values() if b.org == org):
        return []
    provider = t.route[t.route_index]
    drafts = []
    bk = st.open_batches.get((org, provider, t.currency))
    if bk is None:
        batch_id = f"b-{digest([org, provider, t.currency, txn_id])[:16]}"
        drafts.append(Draft("batch_opened", org, {"batch_id": batch_id, "provider": provider, "currency": t.currency}))
    else:
        batch_id = st.batches[bk].id
    fees = (st.configs.get(org, {}).get("routing", {}).get("value") or {}).get("provider_fees", {})
    drafts.append(Draft("batch_item_added", org, {"batch_id": batch_id, "txn_id": txn_id, "amount": t.amount,
                                                  "fee": calc_fee(fees.get(provider), t.amount), "ref": t.provider_ref,
                                                  "date": ledger.date_of_ms(now)}))
    return drafts


def close_batch(st, now, org, batch_id):
    b = get_batch(st, org, batch_id)
    if b.state != "open":
        return []
    if not b.items:
        raise ValidationError("cannot close an empty batch")
    return [_bt(org, b, "close")]


def due_batches(st, now, max_items, max_age_ms):
    return [(b.org, b.id) for b in st.batches.values()
            if b.state == "open" and b.items and (len(b.items) >= max_items or now - b.created_ms >= max_age_ms)]


def submit_batch(st, now, org, batch_id):
    b = get_batch(st, org, batch_id)
    if b.state == "submitted":
        return []
    if b.state != "closed":
        raise IllegalTransition("only a closed batch can be submitted", state=b.state)
    return [_bt(org, b, "submit")]


def batch_items_for_provider(b) -> list[dict]:
    """What the provider is told to settle: reference, amount, currency and date, nothing more."""
    return [{"txn_id": tid, "ref": it["ref"], "amount": it["amount"], "currency": b.currency, "date": it["date"]}
            for tid, it in sorted(b.items.items()) if it["state"] in ITEM_OPEN]


# ---- report application ----------------------------------------------------------
def validate_lines(lines) -> list[dict]:
    if not isinstance(lines, list) or len(lines) > MAX_REPORT_LINES:
        raise ValidationError(f"report must be a list of at most {MAX_REPORT_LINES} lines")
    out = []
    for ln in lines:
        if not isinstance(ln, dict) or set(ln) - {"line_id", "ref", "amount", "fee", "currency", "date", "status"}:
            raise ValidationError("report line has unexpected structure")
        if "amount" not in ln:
            raise ValidationError("report line needs an amount")
        for f in ("amount", "fee"):
            v = ln.get(f, 0)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 10**15:
                raise ValidationError(f"report line {f} must be a non-negative integer")
        if ln.get("status") not in ("settled", "partial", "returned"):
            raise ValidationError("report line status must be settled, partial or returned")
        ref = ln.get("ref")
        if ref is not None and (not isinstance(ref, str) or len(ref) > 80):
            raise ValidationError("report line ref must be a short string or null")
        ledger.check_date(ln.get("date"), "line date")
        out.append({"line_id": check_id(ln.get("line_id"), "line_id"), "ref": ref, "amount": ln["amount"],
                    "fee": ln.get("fee", 0), "currency": ln.get("currency"), "date": ln["date"], "status": ln["status"]})
    if len({ln["line_id"] for ln in out}) != len(out):
        raise ValidationError("duplicate line_id within a report")
    return out


def _exc(st, org, batch_id, kind, txn_id, line_id, expected, actual, detail) -> list[Draft]:
    eid = "x-" + digest([batch_id, kind, txn_id or "", line_id or ""])[:20]
    if key(org, eid) in st.exceptions:
        return []
    return [Draft("exception_opened", org, {"exception_id": eid, "batch_id": batch_id, "txn_id": txn_id, "kind": kind,
                                            "expected": expected, "actual": actual, "detail": detail})]


def _settle_entry(st, now, org, b, t, item, outstanding, got, pf, line_id):
    """Ledger entry settling `outstanding` of clearing for a payment of `got` plus provider fee `pf`."""
    cfg = _settle_cfg(st, org, b.currency)
    diff = got - outstanding
    lines = []
    if outstanding:
        lines.append({"account": cfg["clearing"], "side": "D", "amount": outstanding, "currency": b.currency})
    if pf:
        lines.append({"account": cfg["provider_fee_expense"], "side": "D", "amount": pf, "currency": b.currency})
    if got + pf:
        lines.append({"account": cfg["bank"], "side": "C", "amount": got + pf, "currency": b.currency})
    if diff:
        lines.append({"account": cfg["writeoff"], "side": "C" if diff < 0 else "D", "amount": abs(diff), "currency": b.currency})
    eid = "s-" + digest([b.id, t.id, line_id])[:24]
    drafts, _ = ledger.post_entry(st, org, eid, lines, "settlement", ledger.date_of_ms(now),
                                  f"settlement {b.id} {t.id}"[:200], None, None, t.id)
    return eid, drafts


def _apply_settlement(st, now, org, b, tid, outstanding, got, pf, line_id, partial: bool, skip_exception=None):
    t = txnmod.get_txn(st, org, tid)
    it = b.items[tid]
    eid, drafts = _settle_entry(st, now, org, b, t, it, got if partial else outstanding, got, pf, line_id)
    cleared = got if partial else outstanding
    if partial:
        trigger, status = "settle_partial", "partial"
    else:
        trigger = "settle" if t.state == "posted" or got == outstanding else "close_short"
        status = "settled"
    drafts.append(Draft("batch_item_settled", org, {"batch_id": b.id, "txn_id": tid, "settled": cleared, "provider_fee": pf,
                                                    "status": status, "entry_id": eid, "line_id": line_id}))
    drafts.append(txnmod._transition(tid, org, t.state, trigger, f"batch {b.id}", {"add_settled": cleared}))
    if not partial:
        for x in st.exceptions.values():
            if x.org == org and x.txn_id == tid and x.kind == "partial_remainder" and x.state in ("open", "investigating") \
                    and x.id != skip_exception:
                drafts.append(Draft("exception_transitioned", org, {"exception_id": x.id, "trigger": "resolve", "from": x.state,
                                                                    "to": "resolved", "resolution": "settled by a later report"}))
    return drafts


def apply_report(st, now, org, batch_id, raw_lines):
    b = get_batch(st, org, batch_id)
    if b.state not in ("submitted", "reconciled"):
        raise IllegalTransition("a report can only be applied to a submitted batch", state=b.state)
    lines = validate_lines(raw_lines)
    applied = set((b.report or {}).get("line_ids", []))
    fresh = [ln for ln in lines if ln["line_id"] not in applied]
    if not fresh and (lines or b.state == "reconciled"):
        return []                                      # a redelivered report changes nothing
    lines = fresh
    tol = _tolerance(st, org)
    items = {tid: {"ref": it["ref"], "outstanding": it["amount"] - it["settled"], "date": it["date"], "currency": b.currency}
             for tid, it in b.items.items() if it["state"] in ITEM_OPEN}
    res = match(items, lines, tol)
    drafts: list[Draft] = []
    stats = {"matched": 0, "partial": 0, "exceptions": 0, "returned": 0}
    for tid, ln, how in sorted(res.pairs, key=lambda p: p[1]["line_id"]):
        it, outstanding = b.items[tid], items[tid]["outstanding"]
        got, pf, lid = ln["amount"], ln["fee"], ln["line_id"]
        if ln["status"] == "returned":
            if it["settled"]:
                drafts += _exc(st, org, batch_id, "returned_after_settlement", tid, lid, outstanding, got, {"line_id": lid})
                drafts.append(Draft("batch_item_flagged", org, {"batch_id": batch_id, "txn_id": tid, "status": "exception"}))
                stats["exceptions"] += 1
            else:
                drafts += txnmod.compensate(st, now, org, tid, "returned by provider")
                drafts.append(Draft("batch_item_flagged", org, {"batch_id": batch_id, "txn_id": tid, "status": "compensated"}))
                stats["returned"] += 1
            continue
        if ln["currency"] != b.currency:
            drafts += _exc(st, org, batch_id, "currency_mismatch", tid, lid, outstanding, got, {"line_id": lid, "currency": ln["currency"]})
            drafts.append(Draft("batch_item_flagged", org, {"batch_id": batch_id, "txn_id": tid, "status": "exception"}))
            stats["exceptions"] += 1
            continue
        in_tol = within_tolerance(outstanding, got, tol)
        if ln["status"] == "partial" and got < outstanding and not in_tol:
            drafts += _apply_settlement(st, now, org, b, tid, outstanding, got, pf, lid, True)
            drafts += _exc(st, org, batch_id, "partial_remainder", tid, lid, outstanding - got, got, {"line_id": lid})
            stats["partial"] += 1
            continue                                  # the fee is checked when the item is fully settled
        elif in_tol:
            drafts += _apply_settlement(st, now, org, b, tid, outstanding, got, pf, lid, False)
            stats["matched"] += 1
        else:
            kind = "over_settlement" if got > outstanding else "amount_mismatch"
            drafts += _exc(st, org, batch_id, kind, tid, lid, outstanding, got, {"line_id": lid, "fee": pf})
            drafts.append(Draft("batch_item_flagged", org, {"batch_id": batch_id, "txn_id": tid, "status": "exception"}))
            stats["exceptions"] += 1
            continue
        if not within_tolerance(it["fee"], it["provider_fee"] + pf, tol):     # cumulative across partial reports
            drafts += _exc(st, org, batch_id, "fee_mismatch", tid, lid, it["fee"], pf, {"line_id": lid})
            stats["exceptions"] += 1
    for tid in res.unmatched_items:
        drafts += _exc(st, org, batch_id, "unmatched_internal", tid, None, items[tid]["outstanding"], None, {})
        drafts.append(Draft("batch_item_flagged", org, {"batch_id": batch_id, "txn_id": tid, "status": "exception"}))
        stats["exceptions"] += 1
    for ln in res.unmatched_lines:
        drafts += _exc(st, org, batch_id, "unmatched_external", None, ln["line_id"], None, ln["amount"], {"line_id": ln["line_id"], "ref": ln["ref"]})
        stats["exceptions"] += 1
    for ln in res.duplicates:
        drafts += _exc(st, org, batch_id, "duplicate_external", None, ln["line_id"], None, ln["amount"], {"line_id": ln["line_id"], "ref": ln["ref"]})
        stats["exceptions"] += 1
    for ln, cands in res.ambiguous:
        drafts += _exc(st, org, batch_id, "ambiguous", None, ln["line_id"], None, ln["amount"], {"line_id": ln["line_id"], "candidates": cands})
        stats["exceptions"] += 1
    report = {"line_ids": sorted(applied | {ln["line_id"] for ln in lines}), "lines": len(applied) + len(lines),
              "last_digest": digest(lines), **{k: (b.report or {}).get(k, 0) + v for k, v in stats.items()}}
    drafts.append(_bt(org, b, "apply_report", report))
    return drafts


def finalize_batch(st, now, org, batch_id):
    b = get_batch(st, org, batch_id)
    if b.state == "settled":
        return []
    if b.state != "reconciled":
        raise IllegalTransition("only a reconciled batch can be finalized", state=b.state)
    open_x = [x.id for x in st.exceptions.values() if x.org == org and x.batch_id == batch_id and x.state in ("open", "investigating")]
    if open_x:
        raise IllegalTransition("batch has unresolved exceptions", exceptions=sorted(open_x))
    stuck = sorted(tid for tid, it in b.items.items() if it["state"] not in ITEM_DONE)
    if stuck:
        raise IllegalTransition("batch has items that are not settled or disposed", items=stuck)
    return [_bt(org, b, "finalize")]


# ---- exceptions -----------------------------------------------------------------------
def get_exception(st, org, exc_id):
    x = st.exceptions.get(key(org, exc_id))
    if x is None:
        raise NotFound("exception not found", exception=exc_id)
    return x


def investigate(st, org, exc_id):
    x = get_exception(st, org, exc_id)
    if x.state == "investigating":
        return []
    return [Draft("exception_transitioned", org, {"exception_id": exc_id, "trigger": "investigate", "from": x.state,
                                                  "to": fsm.EXCEPTION.next(x.state, "investigate"), "resolution": ""})]


def resolve_exception(st, now, org, exc_id, action, note):
    x = get_exception(st, org, exc_id)
    if x.state in ("resolved", "written_off"):
        return []
    if action not in ("resolve", "accept", "compensate", "requeue"):
        raise ValidationError("action must be resolve, accept, compensate or requeue")
    if not isinstance(note, str) or not 1 <= len(note) <= 300:
        raise ValidationError("a resolution note of 1..300 characters is required")
    b = get_batch(st, org, x.batch_id)
    drafts: list[Draft] = []
    trigger = "resolve"
    it = b.items.get(x.txn_id) if x.txn_id else None
    if action == "accept":
        if x.kind not in ("amount_mismatch", "over_settlement", "partial_remainder") or it is None:
            raise ValidationError("accept applies to amount differences only")
        outstanding = it["amount"] - it["settled"]
        got, pf = (0, 0) if x.kind == "partial_remainder" else (x.actual, x.detail.get("fee", 0))
        drafts += _apply_settlement(st, now, org, b, x.txn_id, outstanding, got, pf, "acc-" + x.id, False, x.id)
        trigger = "write_off"
    elif action == "compensate":
        if it is None or it["settled"] or x.kind not in ("unmatched_internal", "amount_mismatch", "currency_mismatch"):
            raise ValidationError("compensate applies to unsettled items with a reconciliation failure")
        drafts += txnmod.compensate(st, now, org, x.txn_id, f"exception {x.id}: {note}")
        drafts.append(Draft("batch_item_flagged", org, {"batch_id": b.id, "txn_id": x.txn_id, "status": "compensated"}))
    elif action == "requeue":
        if it is None or it["settled"] or x.kind not in ("unmatched_internal", "amount_mismatch", "currency_mismatch"):
            raise ValidationError("requeue applies to unsettled items with a reconciliation failure")
        drafts.append(Draft("batch_item_flagged", org, {"batch_id": b.id, "txn_id": x.txn_id, "status": "requeued"}))
        t = txnmod.get_txn(st, org, x.txn_id)
        provider = t.route[t.route_index]
        bk = st.open_batches.get((org, provider, t.currency))
        if bk is None:
            new_id = f"b-{digest([org, provider, t.currency, t.id, 'requeue', x.id])[:16]}"
            drafts.append(Draft("batch_opened", org, {"batch_id": new_id, "provider": provider, "currency": t.currency}))
        else:
            new_id = st.batches[bk].id
        drafts.append(Draft("batch_item_added", org, {"batch_id": new_id, "txn_id": t.id, "amount": it["amount"], "fee": it["fee"],
                                                      "ref": it["ref"], "date": ledger.date_of_ms(now)}))
    drafts.append(Draft("exception_transitioned", org, {"exception_id": exc_id, "trigger": trigger, "from": x.state,
                                                        "to": fsm.EXCEPTION.next(x.state, trigger), "resolution": f"{action}: {note}"[:300]}))
    return drafts


# ---- reporting -----------------------------------------------------------------------------
def reconciliation_report(st, org, batch_id) -> dict:
    b = get_batch(st, org, batch_id)
    counts: dict[str, int] = {}
    expected = settled = fees = 0
    for it in b.items.values():
        counts[it["state"]] = counts.get(it["state"], 0) + 1
        expected += it["amount"]
        settled += it["settled"]
        fees += it["provider_fee"]
    excs = [{"id": x.id, "kind": x.kind, "state": x.state, "txn_id": x.txn_id, "expected": x.expected, "actual": x.actual,
             "resolution": x.resolution} for x in st.exceptions.values() if x.org == org and x.batch_id == batch_id]
    clearing = _settle_cfg(st, org, b.currency)["clearing"]
    entry_total = sum(ln["amount"] for it in b.items.values() for eid in it["entries"]
                      for ln in st.entries[key(org, eid)].lines if ln["side"] == "D" and ln["account"] == clearing)
    return {"batch_id": b.id, "provider": b.provider, "currency": b.currency, "state": b.state, "items": len(b.items),
            "item_states": counts, "expected_total": expected, "settled_total": settled, "provider_fee_total": fees,
            "outstanding_total": expected - settled, "exceptions": sorted(excs, key=lambda x: x["id"]),
            "open_exceptions": sum(1 for x in excs if x["state"] in ("open", "investigating")),
            "ledger_cleared_total": entry_total, "ledger_agrees": entry_total == settled, "report": b.report}
