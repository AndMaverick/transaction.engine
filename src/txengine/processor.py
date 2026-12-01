"""Outbox dispatcher and the payment processor / settlement collector consumers.

Delivery is at-least-once: a message stays pending until every consumer has
acknowledged it, and the acknowledgement is a journal event. A crash between a
consumer's effect and its acknowledgement re-delivers the message, so every
consumer effect is guarded by the transaction state (a capture of an already
captured payment is a no-op) and by provider idempotency on request id.
"""
from . import settlement, txn as txnmod
from .errors import ProviderError, ProviderTimeout, TxError
from .events import Draft
from .model import key

SYSTEM = "system"


def _ack(engine, org, msg_id, consumer):
    def plan(st, now):
        m = st.outbox.get(key(org, msg_id))
        if m is None or consumer in m.acked:
            return [], None
        return [Draft("outbox_acked", org, {"msg_id": msg_id, "consumer": consumer})], None
    engine._exec(SYSTEM, None, org, plan)


def pump(engine, max_messages: int = 100, max_rounds: int = 20) -> dict:
    """Deliver pending messages until quiescent (consumers may enqueue follow-up messages)."""
    stats = {"delivered": 0, "stuck": 0}
    for _ in range(max_rounds):
        with engine._lock:
            pending = [(m.org, m.id, m.payload["txn_id"], [c for c in m.consumers if c not in m.acked])
                       for k in list(engine.state.pending_outbox)[:max_messages] for m in [engine.state.outbox[k]]]
        delivered, stuck = 0, 0
        for org, msg_id, txn_id, consumers in pending:
            for consumer in consumers:
                done = _process(engine, org, txn_id) if consumer == "processor" else _collect(engine, org, txn_id)
                if done:
                    _ack(engine, org, msg_id, consumer)
                    delivered += 1
                else:
                    stuck += 1
        stats["delivered"] += delivered
        stats["stuck"] = stuck
        if delivered == 0:
            break
    engine.metrics.set("outbox_pending", len(engine.state.pending_outbox))
    return stats


def _collect(engine, org, txn_id) -> bool:
    engine._exec(SYSTEM, None, org, lambda st, now: (settlement.collect_item(st, now, org, txn_id), None))
    return True


def _routing_cfg(state, org) -> dict:
    return state.configs.get(org, {}).get("routing", {}).get("value") or {}


def _process(engine, org, txn_id) -> bool:
    """Drive one authorised payment to a definite outcome. Returns False when the outcome is still unknown."""
    max_attempts = _routing_cfg(engine.state, org).get("max_attempts", 3)
    for _ in range(max_attempts * 5 + 5):
        with engine._lock:
            t = engine.state.txns.get(key(org, txn_id))
            if t is None or t.state != "authorized":
                return True
            if t.route_index >= len(t.route):
                snap = None
            else:
                snap = (t.route[t.route_index], t.amount, t.currency, t.request["destination"],
                        sum(1 for a in t.attempts if a["provider"] == t.route[t.route_index] and a["outcome"] == "unknown"))
        if snap is None:
            engine._exec(SYSTEM, None, org, lambda st, now: (txnmod.fail_payment(st, now, org, txn_id, "fail", "all providers exhausted"), None))
            return True
        pname, amount, ccy, dest, unknown = snap
        provider = engine.providers.get(pname)
        request_id = f"{org}:{txn_id}:{pname}"
        if provider is None:
            _attempt(engine, org, txn_id, pname, "not_processed")
            continue
        try:
            if unknown >= max_attempts:
                found = provider.lookup(request_id)          # settle the doubt by asking, never by guessing
                if found is None:
                    _attempt(engine, org, txn_id, pname, "not_processed")
                    continue
                res = found
            else:
                res = provider.authorize(request_id, amount, ccy, dest)
        except ProviderTimeout:
            if unknown >= max_attempts:      # even the status lookup failed: leave it for a later pump
                return False
            _attempt(engine, org, txn_id, pname, "unknown")
            engine.metrics.inc("provider_unknown_outcomes")
            continue
        except ProviderError as exc:
            if exc.processed is False:
                _attempt(engine, org, txn_id, pname, "not_processed")
                continue
            if unknown < max_attempts:
                _attempt(engine, org, txn_id, pname, "unknown")
            return False
        if res.status == "approved":
            engine._exec(SYSTEM, None, org, lambda st, now: (txnmod.capture_payment(st, now, org, txn_id, res.ref), None))
        else:
            _attempt(engine, org, txn_id, pname, "declined", res.ref)
            engine._exec(SYSTEM, None, org, lambda st, now: (txnmod.fail_payment(st, now, org, txn_id, "decline", "declined by provider"), None))
        return True
    return False


def _attempt(engine, org, txn_id, provider, outcome, ref=None):
    engine._exec(SYSTEM, None, org, lambda st, now: (txnmod.record_attempt(st, org, txn_id, provider, outcome, ref), None))
