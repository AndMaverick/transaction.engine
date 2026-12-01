"""Read models: plain dicts safe to hand to callers (no references into live state)."""
import copy
from dataclasses import asdict

from .money import format_amount


def _copy(o):
    return copy.deepcopy(asdict(o))


def account(a) -> dict:
    d = _copy(a)
    d.update(balance=a.balance, available=a.available, pending=a.pending, normal_side="debit" if a.debit_normal else "credit",
             balance_display=format_amount(a.balance, a.currency))
    return d


def entry(e) -> dict:
    return _copy(e)


def txn(t) -> dict:
    d = _copy(t)
    d["amount_display"] = format_amount(t.amount, t.currency)
    return d


def generic(o) -> dict:
    return _copy(o)
