"""Entities held in ledger state. Plain dataclasses, serialised via dataclasses.asdict."""
import re
from dataclasses import dataclass, field

from .errors import ValidationError

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
_ORG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}\Z")

DEBIT_NORMAL = ("asset", "expense")
ACCOUNT_TYPES = ("asset", "liability", "equity", "revenue", "expense")
RESTRICTIONS = ("frozen", "no_debit", "no_credit")


def check_id(value, what: str = "id") -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise ValidationError(f"invalid {what}", **{what: str(value)[:80]})
    return value


def check_org(value) -> str:
    if not isinstance(value, str) or not _ORG.match(value):
        raise ValidationError("invalid org id", org=str(value)[:80])
    return value


def check_int(value, what: str, lo: int, hi: int) -> int:
    """A bounded integer argument (bool is not an integer here)."""
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValidationError(f"{what} must be an integer between {lo} and {hi}")
    return value


def key(org: str, ident: str) -> str:
    """Storage key. Ids are unique per organisation, never across organisations."""
    return f"{org}/{ident}"


@dataclass
class Org:
    id: str
    name: str
    created_seq: int


@dataclass
class PrincipalRec:
    id: str
    org: str | None
    roles: list
    disabled: bool = False


@dataclass
class Token:
    id: str
    principal: str
    hash: str
    expires_ms: int | None
    revoked: bool = False


@dataclass
class Account:
    id: str
    org: str
    name: str
    currency: str
    type: str
    parent: str | None
    overdraft_limit: int | None   # None means unlimited; 0 means no overdraft
    tags: dict
    restrictions: list = field(default_factory=list)
    status: str = "open"
    debits: int = 0
    credits: int = 0
    reserved: int = 0
    incoming: int = 0
    version: int = 1
    opened_seq: int = 0

    @property
    def debit_normal(self) -> bool:
        return self.type in DEBIT_NORMAL

    @property
    def balance(self) -> int:
        """Natural balance: positive when the account holds its normal side."""
        return self.debits - self.credits if self.debit_normal else self.credits - self.debits

    @property
    def available(self) -> int:
        return self.balance - self.reserved

    @property
    def pending(self) -> int:
        return self.incoming


@dataclass
class Entry:
    id: str
    org: str
    seq: int
    ts: int
    txn_id: str | None
    effective_date: str
    kind: str
    memo: str
    lines: list          # [{"account": id, "side": "D"|"C", "amount": int, "currency": str}]
    reverses: str | None
    fx_rate_id: str | None
    actor: str
    forced: bool = False


@dataclass
class Period:
    id: str
    org: str
    start: str
    end: str
    state: str = "open"
    trial_balance: dict | None = None
    digest: str | None = None
    closed_seq: int | None = None


@dataclass
class FxRate:
    id: str
    org: str
    base: str
    quote: str
    rate: str
    valid_from_ms: int
    source: str


@dataclass
class Hold:
    id: str
    org: str
    account: str
    amount: int
    currency: str
    kind: str            # "reserve" lowers available; "incoming" is a pending credit
    state: str
    txn_id: str | None
    expires_ms: int | None
    version: int = 1


@dataclass
class Txn:
    id: str
    org: str
    kind: str
    idem_key: str
    fingerprint: str
    request: dict
    state: str
    submitted_by: str
    submitted_ms: int
    amount: int
    currency: str
    version: int = 1
    scheduled_for_ms: int | None = None
    expires_ms: int | None = None
    required_approvals: int = 0
    approvals: list = field(default_factory=list)
    hold_id: str | None = None
    entry_ids: list = field(default_factory=list)
    route: list = field(default_factory=list)
    route_index: int = 0
    attempts: list = field(default_factory=list)
    fee: int = 0
    settled_amount: int = 0
    provider_ref: str | None = None
    reason: str = ""


@dataclass
class Message:
    id: str
    org: str
    seq: int
    topic: str
    payload: dict
    consumers: list
    acked: list = field(default_factory=list)


@dataclass
class Batch:
    id: str
    org: str
    provider: str
    currency: str
    state: str
    items: dict = field(default_factory=dict)   # txn_id -> item dict
    created_ms: int = 0
    closed_ms: int | None = None
    report: dict | None = None
    version: int = 1


@dataclass
class SettlementException:
    id: str
    org: str
    batch_id: str
    txn_id: str | None
    kind: str
    state: str
    expected: int | None
    actual: int | None
    detail: dict
    resolution: str = ""
    version: int = 1


@dataclass
class Dispute:
    id: str
    org: str
    txn_id: str
    state: str
    amount: int
    currency: str
    reason: str
    hold_id: str | None
    version: int = 1
    outcome_entry: str | None = None
