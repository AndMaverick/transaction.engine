"""Ledger decisions: validate commands against state and return events.

Nothing here mutates state. Each planner returns a list of Drafts (possibly
empty, meaning an idempotent no-op) and is called while the engine holds the
commit lock, so the state it reads is the state the events will apply to.
"""
import datetime as _dt
import re

from .canon import digest
from .errors import (AccountRestricted, DuplicateEntity, InsufficientFunds, NotFound, PeriodClosed, UnbalancedEntry,
                     ValidationError, ConcurrencyConflict)
from .events import Draft
from .model import ACCOUNT_TYPES, RESTRICTIONS, check_id, key
from .money import check_minor, convert, exponent, parse_rate
from .state import State

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z", re.ASCII)
MAX_LINES = 200
MAX_MEMO = 500
ENTRY_KINDS = ("standard", "adjustment", "fx", "reversal", "transfer", "payment", "settlement", "chargeback", "writeoff")


def check_date(value, what="date") -> str:
    if not isinstance(value, str) or not _DATE.match(value):
        raise ValidationError(f"{what} must be YYYY-MM-DD")
    try:
        _dt.date.fromisoformat(value)
    except ValueError:
        raise ValidationError(f"{what} is not a valid calendar date") from None
    return value


def date_of_ms(ms: int) -> str:
    return _dt.datetime.fromtimestamp(ms // 1000, _dt.UTC).strftime("%Y-%m-%d")


def get_account(st: State, org: str, account_id: str):
    a = st.accounts.get(key(org, account_id))
    if a is None:
        raise NotFound("account not found", account=account_id)
    return a


def check_version(obj, expected, what: str):
    if expected is not None and obj.version != expected:
        raise ConcurrencyConflict(f"{what} version changed", id=obj.id, expected=expected, actual=obj.version)


# ---- accounts ----------------------------------------------------------
def open_account(st, org, account_id, name, currency, type_, parent=None, overdraft_limit=0, tags=None):
    check_id(account_id, "account_id")
    exponent(currency)
    if type_ not in ACCOUNT_TYPES:
        raise ValidationError("unknown account type", type=str(type_)[:20])
    if not isinstance(name, str) or not 1 <= len(name) <= 120:
        raise ValidationError("account name must be 1..120 characters")
    if overdraft_limit is not None and (isinstance(overdraft_limit, bool) or not isinstance(overdraft_limit, int)
                                        or not 0 <= overdraft_limit <= 10**15):
        raise ValidationError("overdraft_limit must be null (unlimited) or a non-negative integer of minor units")
    tags = {} if tags is None else tags
    if not isinstance(tags, dict) or len(tags) > 16 or any(not isinstance(k, str) or not isinstance(v, str) or len(k) > 40 or len(v) > 120 for k, v in tags.items()):
        raise ValidationError("tags must be at most 16 short string pairs")
    tags = dict(tags)
    data = {"account_id": account_id, "name": name, "currency": currency, "type": type_, "parent_id": parent,
            "overdraft_limit": overdraft_limit, "tags": tags}
    existing = st.accounts.get(key(org, account_id))
    if existing:
        same = (existing.name, existing.currency, existing.type, existing.parent, existing.overdraft_limit, existing.tags) == \
               (name, currency, type_, parent, overdraft_limit, tags)
        if not same:
            raise DuplicateEntity("account id already used with different attributes", account=account_id)
        return [], existing
    if parent is not None:
        p = get_account(st, org, check_id(parent, "parent_id"))
        if st.postings.get(key(org, parent)):
            raise ValidationError("cannot add a child to an account that has postings", parent=parent)
        if p.status != "open":
            raise ValidationError("parent account is closed")
    return [Draft("account_opened", org, data)], None


def restrict_account(st, org, account_id, restrictions, expected_version=None):
    a = get_account(st, org, account_id)
    check_version(a, expected_version, "account")
    if not isinstance(restrictions, list) or any(r not in RESTRICTIONS for r in restrictions):
        raise ValidationError("restrictions must be a list drawn from " + ",".join(RESTRICTIONS))
    new = sorted(set(restrictions))
    if new == a.restrictions:
        return []
    return [Draft("account_restricted", org, {"account_id": account_id, "restrictions": new})]


def close_account(st, org, account_id):
    a = get_account(st, org, account_id)
    if a.status == "closed":
        return []
    if st.children.get(key(org, account_id)):
        raise ValidationError("account has child accounts")
    if a.balance != 0 or a.reserved or a.incoming:
        raise ValidationError("account must have zero balance and no holds to close")
    return [Draft("account_closed", org, {"account_id": account_id})]


# ---- periods and rates -------------------------------------------------
def open_period(st, org, period_id, start, end):
    check_id(period_id, "period_id")
    check_date(start, "start")
    check_date(end, "end")
    if start > end:
        raise ValidationError("period start is after end")
    existing = st.periods.get(key(org, period_id))
    if existing:
        if (existing.start, existing.end) != (start, end):
            raise DuplicateEntity("period id already used with different dates")
        return []
    for p in st.org_periods.get(org, ()):
        if not (end < p.start or start > p.end):
            raise ValidationError("period overlaps an existing period", other=p.id)
    return [Draft("period_opened", org, {"period_id": period_id, "start": start, "end": end})]


def period_covering(st: State, org: str, date: str):
    for p in st.org_periods.get(org, ()):
        if p.start <= date <= p.end:
            return p
    raise PeriodClosed("no financial period covers the effective date", date=date)


def trial_balance_as_of(st: State, org: str, date: str) -> tuple[dict, dict]:
    """Per-currency debit/credit totals and per-account net (debit positive) as of `date`."""
    nets, tb = {}, {}
    for k, a in st.accounts.items():
        if a.org != org:
            continue
        net = 0
        for eff, _s, delta in st.postings.get(k, ()):
            if eff <= date:
                net += delta
                t = tb.setdefault(a.currency, {"debits": 0, "credits": 0})
                t["debits" if delta > 0 else "credits"] += abs(delta)
        if net:
            nets[a.id] = net
    return tb, nets


def close_period(st, org, period_id):
    p = st.periods.get(key(org, period_id))
    if p is None:
        raise NotFound("period not found", period=period_id)
    if p.state == "closed":
        return [], p
    for other in st.org_periods.get(org, ()):
        if other.start < p.start and other.state != "closed":
            raise ValidationError("earlier periods must be closed first", open_period=other.id)
    tb, nets = trial_balance_as_of(st, org, p.end)
    for ccy, t in tb.items():
        if t["debits"] != t["credits"]:
            raise UnbalancedEntry("trial balance does not balance; refusing to close", currency=ccy)
    return [Draft("period_closed", org, {"period_id": period_id, "trial_balance": tb, "digest": digest(nets)})], None


def record_fx_rate(st, org, rate_id, base, quote, rate, valid_from_ms, source):
    check_id(rate_id, "rate_id")
    exponent(base)
    exponent(quote)
    if base == quote:
        raise ValidationError("base and quote currencies must differ")
    parse_rate(rate)
    if not isinstance(valid_from_ms, int) or isinstance(valid_from_ms, bool) or valid_from_ms < 0:
        raise ValidationError("valid_from_ms must be a non-negative integer")
    if not isinstance(source, str) or not 1 <= len(source) <= 80:
        raise ValidationError("source must be 1..80 characters")
    data = {"rate_id": rate_id, "base": base, "quote": quote, "rate": rate, "valid_from_ms": valid_from_ms, "source": source}
    ex = st.fx_rates.get(key(org, rate_id))
    if ex:
        if (ex.base, ex.quote, ex.rate, ex.valid_from_ms, ex.source) != (base, quote, rate, valid_from_ms, source):
            raise DuplicateEntity("rate id already used with different values")
        return []
    return [Draft("fx_rate_recorded", org, data)]


# ---- journal entries -----------------------------------------------------
def normalise_lines(lines) -> list[dict]:
    if not isinstance(lines, list) or not 2 <= len(lines) <= MAX_LINES:
        raise ValidationError(f"an entry needs 2..{MAX_LINES} lines")
    out = []
    for ln in lines:
        if not isinstance(ln, dict) or set(ln) != {"account", "side", "amount", "currency"}:
            raise ValidationError("each line needs exactly account, side, amount, currency")
        amt = ln["amount"]
        if isinstance(amt, bool) or not isinstance(amt, int) or amt <= 0:
            raise ValidationError("line amount must be a positive integer of minor units")
        check_minor(amt, "line amount")
        if ln["side"] not in ("D", "C"):
            raise ValidationError("line side must be D or C")
        exponent(ln["currency"])
        out.append({"account": check_id(ln["account"], "account"), "side": ln["side"], "amount": amt, "currency": ln["currency"]})
    return out


def natural_delta(account, side: str, amount: int) -> int:
    return amount if (side == "D") == account.debit_normal else -amount


def validate_entry(st: State, org, lines, kind, effective_date, fx_rate_id=None, released=None, forced=False):
    """Raise unless `lines` may be posted now. `released` maps account id -> reserve being captured."""
    if kind not in ENTRY_KINDS:
        raise ValidationError("unknown entry kind", kind=str(kind)[:20])
    check_date(effective_date, "effective_date")
    sums: dict[str, int] = {}
    deltas: dict[str, int] = {}
    accts = {}
    for ln in lines:
        a = get_account(st, org, ln["account"])
        if a.currency != ln["currency"]:
            raise ValidationError("line currency does not match the account currency", account=a.id)
        if a.status != "open":
            raise AccountRestricted("account is closed", account=a.id)
        if st.children.get(key(org, a.id)):
            raise ValidationError("cannot post to an account that has child accounts", account=a.id)
        if "frozen" in a.restrictions or ("no_debit" in a.restrictions and ln["side"] == "D") or \
           ("no_credit" in a.restrictions and ln["side"] == "C"):
            raise AccountRestricted("account restriction forbids this posting", account=a.id, side=ln["side"])
        sums[ln["currency"]] = sums.get(ln["currency"], 0) + (ln["amount"] if ln["side"] == "D" else -ln["amount"])
        deltas[a.id] = deltas.get(a.id, 0) + natural_delta(a, ln["side"], ln["amount"])
        accts[a.id] = a
    if any(v != 0 for v in sums.values()):
        raise UnbalancedEntry("debits and credits differ", imbalance={c: v for c, v in sums.items() if v})
    if len(sums) > 1:
        _check_fx(st, org, lines, sums, fx_rate_id)
    period = period_covering(st, org, effective_date)
    if period.state != "open":
        raise PeriodClosed("financial period is closed", period=period.id)
    if not forced:
        released = released or {}
        for aid, nd in deltas.items():
            a = accts[aid]
            if nd < 0 and a.overdraft_limit is not None:
                reserved = a.reserved - released.get(aid, 0)
                if a.balance + nd - reserved < -a.overdraft_limit:
                    raise InsufficientFunds("insufficient available funds", account=aid, available=a.balance - reserved,
                                            required=-nd)


def _check_fx(st, org, lines, sums, fx_rate_id):
    if len(sums) != 2 or not fx_rate_id:
        raise ValidationError("multi-currency entries must involve exactly two currencies and cite an FX rate")
    rate = st.fx_rates.get(key(org, fx_rate_id))
    if rate is None:
        raise NotFound("fx rate not found", rate=fx_rate_id)
    if set(sums) != {rate.base, rate.quote}:
        raise ValidationError("fx rate currencies do not match the entry")
    debit = {c: 0 for c in sums}
    for ln in lines:
        if ln["side"] == "D":
            debit[ln["currency"]] += ln["amount"]
    if convert(debit[rate.base], rate.base, rate.quote, parse_rate(rate.rate)) != debit[rate.quote]:
        raise ValidationError("entry amounts do not match the cited FX rate", rate=fx_rate_id)


def _entry_fingerprint(lines, kind, effective_date, memo, reverses, fx_rate_id, txn_id):
    return digest({"lines": lines, "kind": kind, "date": effective_date, "memo": memo, "reverses": reverses,
                   "fx": fx_rate_id, "txn": txn_id})


def post_entry(st, org, entry_id, lines, kind="standard", effective_date=None, memo="", reverses=None,
               fx_rate_id=None, txn_id=None, released=None, forced=False, expected_versions=None):
    """Plan a journal entry. Re-posting the same id with identical content is a no-op."""
    check_id(entry_id, "entry_id")
    lines = normalise_lines(lines)
    if not isinstance(memo, str) or len(memo) > MAX_MEMO:
        raise ValidationError("memo too long")
    existing = st.entries.get(key(org, entry_id))
    if existing:
        if _entry_fingerprint(existing.lines, existing.kind, existing.effective_date, existing.memo, existing.reverses,
                              existing.fx_rate_id, existing.txn_id) != \
           _entry_fingerprint(lines, kind, effective_date, memo, reverses, fx_rate_id, txn_id):
            raise DuplicateEntity("entry id already used with different content", entry=entry_id)
        return [], existing
    for aid, ver in (expected_versions or {}).items():
        check_version(get_account(st, org, aid), ver, "account")
    validate_entry(st, org, lines, kind, effective_date, fx_rate_id, released, forced)
    data = {"entry_id": entry_id, "txn_id": txn_id, "effective_date": effective_date, "kind": kind, "memo": memo,
            "lines": lines, "reverses": reverses, "fx_rate_id": fx_rate_id}
    if forced:
        data["forced"] = True
    return [Draft("entry_posted", org, data)], None


def reversal_entry(st, org, entry_id, reversal_id, effective_date, reason, forced=False, txn_id=None):
    orig = st.entries.get(key(org, entry_id))
    if orig is None:
        raise NotFound("entry not found", entry=entry_id)
    if orig.kind == "reversal":
        raise ValidationError("a reversal cannot itself be reversed; post a new entry instead")
    existing_rev = st.reversals.get(key(org, entry_id))
    if existing_rev:
        if existing_rev == key(org, reversal_id):
            return [], st.entries[existing_rev]
        raise DuplicateEntity("entry has already been reversed", entry=entry_id)
    flipped = [{"account": ln["account"], "side": "C" if ln["side"] == "D" else "D", "amount": ln["amount"],
                "currency": ln["currency"]} for ln in orig.lines]
    return post_entry(st, org, reversal_id, flipped, "reversal", effective_date, f"reversal of {entry_id}: {reason}"[:MAX_MEMO],
                      entry_id, orig.fx_rate_id, txn_id, None, forced)


# ---- holds -----------------------------------------------------------------
def place_hold(st, org, hold_id, account_id, amount, kind="reserve", txn_id=None, expires_ms=None):
    check_id(hold_id, "hold_id")
    a = get_account(st, org, account_id)
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise ValidationError("hold amount must be a positive integer of minor units")
    check_minor(amount, "hold amount")
    if kind not in ("reserve", "incoming"):
        raise ValidationError("hold kind must be reserve or incoming")
    if expires_ms is not None and (isinstance(expires_ms, bool) or not isinstance(expires_ms, int)):
        raise ValidationError("expires_ms must be an integer")
    ex = st.holds.get(key(org, hold_id))
    if ex:
        if (ex.account, ex.amount, ex.kind, ex.txn_id, ex.expires_ms) != (account_id, amount, kind, txn_id, expires_ms):
            raise DuplicateEntity("hold id already used with different attributes")
        return [], ex
    if a.status != "open" or "frozen" in a.restrictions:
        raise AccountRestricted("account cannot take a hold", account=account_id)
    if kind == "reserve" and a.overdraft_limit is not None and a.available - amount < -a.overdraft_limit:
        raise InsufficientFunds("insufficient available funds for hold", account=account_id, available=a.available, required=amount)
    return [Draft("hold_placed", org, {"hold_id": hold_id, "account_id": account_id, "amount": amount, "currency": a.currency,
                                       "kind": kind, "txn_id": txn_id, "expires_ms": expires_ms})], None


def close_hold(st, org, hold_id, trigger):
    h = st.holds.get(key(org, hold_id))
    if h is None:
        raise NotFound("hold not found", hold=hold_id)
    if h.state != "active":
        return []
    return [Draft("hold_closed", org, {"hold_id": hold_id, "trigger": trigger})]
