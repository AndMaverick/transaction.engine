"""Risk policy: limits, velocity checks, approval thresholds and destination blocks.

A policy is a versioned list of rules stored per organisation. Evaluation is a
pure function of (policy, request, recent history) so it replays identically.
"""
from dataclasses import dataclass, field

from .errors import ValidationError
from .money import exponent

RULE_TYPES = ("max_amount", "velocity", "approval", "blocked_destination")
MAX_RULES = 50
MAX_WINDOW_MS = 24 * 3600 * 1000


@dataclass
class Decision:
    outcome: str = "allow"          # allow | deny | approve
    approvals: int = 0
    reasons: list = field(default_factory=list)


def _int(rule, name, minimum=1):
    v = rule.get(name)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise ValidationError(f"rule field {name} must be an integer >= {minimum}")
    return v


def validate_policy(value) -> dict:
    if not isinstance(value, dict) or set(value) - {"rules"} or not isinstance(value.get("rules", []), list):
        raise ValidationError("policy must be an object with a rules list")
    rules = value.get("rules", [])
    if len(rules) > MAX_RULES:
        raise ValidationError("too many policy rules")
    out = []
    for r in rules:
        if not isinstance(r, dict) or r.get("type") not in RULE_TYPES:
            raise ValidationError("unknown rule type", allowed=list(RULE_TYPES))
        t = r["type"]
        if t == "max_amount":
            allowed = {"type", "currency", "limit"}
            exponent(r.get("currency"))
            _int(r, "limit")
        elif t == "velocity":
            allowed = {"type", "currency", "window_ms", "max_count", "max_amount"}
            exponent(r.get("currency"))
            if _int(r, "window_ms") > MAX_WINDOW_MS:
                raise ValidationError("velocity window exceeds retention")
            if "max_count" not in r and "max_amount" not in r:
                raise ValidationError("velocity rule needs max_count or max_amount")
            for f in ("max_count", "max_amount"):
                if f in r:
                    _int(r, f, 0)
        elif t == "approval":
            allowed = {"type", "currency", "above", "approvals"}
            exponent(r.get("currency"))
            _int(r, "above", 0)
            if not 1 <= _int(r, "approvals") <= 5:
                raise ValidationError("approvals must be between 1 and 5")
        else:
            allowed = {"type", "countries", "tags"}
            for f in ("countries", "tags"):
                if f in r and (not isinstance(r[f], list) or not all(isinstance(x, str) and len(x) <= 40 for x in r[f])):
                    raise ValidationError(f"{f} must be a list of short strings")
        if set(r) - allowed:
            raise ValidationError("unexpected rule field", fields=sorted(set(r) - allowed))
        out.append(dict(r))
    return {"rules": out}


def evaluate(policy: dict | None, request: dict, history: list) -> Decision:
    """`history` is the source account's recent (ts_ms, amount, currency) tuples, newest last."""
    d = Decision()
    if not policy:
        return d
    now, amount, ccy = request["now_ms"], request["amount"], request["currency"]
    dest = request.get("destination") or {}
    for r in policy["rules"]:
        t = r["type"]
        if t == "max_amount" and r["currency"] == ccy and amount > r["limit"]:
            d.outcome = "deny"
            d.reasons.append(f"amount exceeds limit {r['limit']} {ccy}")
        elif t == "velocity" and r["currency"] == ccy:
            recent = [h for h in history if h[2] == ccy and h[0] > now - r["window_ms"]]
            if "max_count" in r and len(recent) + 1 > r["max_count"]:
                d.outcome = "deny"
                d.reasons.append(f"velocity: more than {r['max_count']} transactions in {r['window_ms']} ms")
            if "max_amount" in r and sum(h[1] for h in recent) + amount > r["max_amount"]:
                d.outcome = "deny"
                d.reasons.append(f"velocity: more than {r['max_amount']} {ccy} in {r['window_ms']} ms")
        elif t == "blocked_destination":
            if dest.get("country") in r.get("countries", ()) or set(dest.get("tags", ())) & set(r.get("tags", ())):
                d.outcome = "deny"
                d.reasons.append("destination blocked by policy")
        elif t == "approval" and r["currency"] == ccy and amount > r["above"]:
            d.approvals = max(d.approvals, r["approvals"])
            d.reasons.append(f"approval required above {r['above']} {ccy}")
    if d.outcome != "deny" and d.approvals:
        d.outcome = "approve"
    return d
