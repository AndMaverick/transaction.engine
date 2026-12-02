"""Routing rules, fee calculation and settlement configuration validation."""
from .errors import ValidationError
from .model import check_id
from .money import MAX_MINOR, bps_of, exponent

SETTLEMENT_ACCOUNT_ROLES = ("clearing", "bank", "fee_revenue", "provider_fee_expense", "writeoff")


def _nonneg(d: dict, name: str, default=0) -> int:
    v = d.get(name, default)
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValidationError(f"{name} must be a non-negative integer")
    if v > MAX_MINOR:
        raise ValidationError(f"{name} out of range")
    return v


def validate_fee(f) -> dict:
    if not isinstance(f, dict) or set(f) - {"bps", "fixed", "min", "max"}:
        raise ValidationError("fee schedule allows bps, fixed, min, max")
    out = {k: _nonneg(f, k) for k in f}
    if "max" in out and out.get("min", 0) > out["max"]:
        raise ValidationError("fee min exceeds max")
    return out


def calc_fee(fee: dict | None, amount: int) -> int:
    """fee = round_half_even(amount * bps / 10000) + fixed, clamped to [min, max]."""
    if not fee:
        return 0
    v = bps_of(amount, fee.get("bps", 0)) + fee.get("fixed", 0)
    v = max(v, fee.get("min", 0))
    if "max" in fee:
        v = min(v, fee["max"])
    return v


def validate_routing(value) -> dict:
    if not isinstance(value, dict) or set(value) - {"rules", "provider_fees", "tolerance", "max_attempts"}:
        raise ValidationError("routing allows rules, provider_fees, tolerance, max_attempts")
    rules = value.get("rules", [])
    if not isinstance(rules, list) or len(rules) > 100:
        raise ValidationError("rules must be a list of at most 100")
    out_rules = []
    for r in rules:
        if not isinstance(r, dict) or set(r) - {"name", "match", "providers", "customer_fee"}:
            raise ValidationError("rule allows name, match, providers, customer_fee")
        check_id(r.get("name"), "rule name")
        m = r.get("match", {})
        if not isinstance(m, dict) or set(m) - {"currency", "min_amount", "max_amount", "country"}:
            raise ValidationError("match allows currency, min_amount, max_amount, country")
        for f in ("currency", "country"):
            if f in m and (not isinstance(m[f], list) or not all(isinstance(x, str) for x in m[f])):
                raise ValidationError(f"match.{f} must be a list of strings")
        for c in m.get("currency", ()):
            exponent(c)
        for f in ("min_amount", "max_amount"):
            if f in m:
                _nonneg(m, f)
        provs = r.get("providers")
        if not isinstance(provs, list) or not 1 <= len(provs) <= 5 or len(set(provs)) != len(provs):
            raise ValidationError("providers must be 1..5 distinct names")
        for p in provs:
            check_id(p, "provider")
        out_rules.append({"name": r["name"], "match": m, "providers": provs, "customer_fee": validate_fee(r.get("customer_fee", {}))})
    pf = value.get("provider_fees", {})
    if not isinstance(pf, dict):
        raise ValidationError("provider_fees must be an object")
    tol = value.get("tolerance", {"abs": 0, "bps": 0, "date_days": 1})
    if not isinstance(tol, dict) or set(tol) - {"abs", "bps", "date_days"}:
        raise ValidationError("tolerance allows abs, bps, date_days")
    ma = value.get("max_attempts", 3)
    if isinstance(ma, bool) or not isinstance(ma, int) or not 1 <= ma <= 20:
        raise ValidationError("max_attempts must be 1..20")
    return {"rules": out_rules, "provider_fees": {k: validate_fee(v) for k, v in pf.items()},
            "tolerance": {"abs": _nonneg(tol, "abs"), "bps": _nonneg(tol, "bps"), "date_days": _nonneg(tol, "date_days", 1)},
            "max_attempts": ma}


def select_route(routing: dict | None, amount: int, currency: str, country: str | None):
    """First matching rule wins. Returns (provider names, customer fee schedule, rule name) or None."""
    for r in (routing or {}).get("rules", ()):
        m = r["match"]
        if "currency" in m and currency not in m["currency"]:
            continue
        if "country" in m and country not in m["country"]:
            continue
        if amount < m.get("min_amount", 0) or ("max_amount" in m and amount > m["max_amount"]):
            continue
        return list(r["providers"]), r["customer_fee"], r["name"]
    return None


def validate_settlement_config(value) -> dict:
    if not isinstance(value, dict) or not value:
        raise ValidationError("settlement config maps currency to account roles")
    out = {}
    for ccy, roles in value.items():
        exponent(ccy)
        if not isinstance(roles, dict) or set(roles) != set(SETTLEMENT_ACCOUNT_ROLES):
            raise ValidationError("each currency needs accounts for " + ", ".join(SETTLEMENT_ACCOUNT_ROLES))
        out[ccy] = {r: check_id(a, "account") for r, a in roles.items()}
    return out
