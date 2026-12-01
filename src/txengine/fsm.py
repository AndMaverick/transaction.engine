"""Explicit finite state machines.

Every stateful entity (transaction, settlement batch, exception, dispute,
period, hold) is governed by a table of (state, trigger) -> state. The same
table is used to decide commands, to validate events during replay and to
render the documentation diagrams, so the documented machines cannot drift
from the executed ones.
"""
from .errors import IllegalTransition


class StateMachine:
    def __init__(self, name: str, initial: str, table: dict[str, dict[str, str]]):
        self.name = name
        self.initial = initial
        self.table = table
        targets = {t for row in table.values() for t in row.values()}
        self.states = set(table) | targets
        self.terminal = {s for s in self.states if not table.get(s)}

    def next(self, state: str, trigger: str) -> str:
        try:
            return self.table[state][trigger]
        except KeyError:
            raise IllegalTransition(
                f"{self.name}: trigger '{trigger}' is not valid in state '{state}'",
                machine=self.name, state=state, trigger=trigger,
            ) from None

    def can(self, state: str, trigger: str) -> bool:
        return trigger in self.table.get(state, {})

    def triggers(self, state: str) -> list[str]:
        return sorted(self.table.get(state, {}))

    def is_terminal(self, state: str) -> bool:
        return state in self.terminal

    def to_mermaid(self) -> str:
        lines = ["stateDiagram-v2", f"    [*] --> {self.initial}"]
        for s in sorted(self.table):
            for trig, t in sorted(self.table[s].items()):
                lines.append(f"    {s} --> {t}: {trig}")
        for s in sorted(self.terminal):
            lines.append(f"    {s} --> [*]")
        return "\n".join(lines)


TXN = StateMachine("transaction", "new", {
    "new": {
        "schedule": "scheduled", "require_approval": "pending_approval", "authorize": "authorized",
        "post": "posted", "reject": "rejected", "fail": "failed",
    },
    "scheduled": {
        "require_approval": "pending_approval", "authorize": "authorized", "post": "posted",
        "reject": "rejected", "fail": "failed", "cancel": "cancelled", "expire": "expired",
    },
    "pending_approval": {
        "approve_post": "posted", "approve_authorize": "authorized", "reject": "rejected",
        "fail": "failed", "cancel": "cancelled", "expire": "expired",
    },
    "authorized": {"capture": "posted", "decline": "failed", "fail": "failed", "expire": "expired"},
    "posted": {
        "settle_partial": "partially_settled", "settle": "settled",
        "reverse": "reversed", "compensate": "compensated",
    },
    "partially_settled": {"settle_partial": "partially_settled", "settle": "settled", "close_short": "settled"},
    "settled": {}, "rejected": {}, "failed": {}, "cancelled": {}, "expired": {}, "reversed": {}, "compensated": {},
})

BATCH = StateMachine("settlement_batch", "open", {
    "open": {"close": "closed"},
    "closed": {"submit": "submitted"},
    "submitted": {"apply_report": "reconciled"},
    "reconciled": {"apply_report": "reconciled", "finalize": "settled"},
    "settled": {},
})

EXCEPTION = StateMachine("settlement_exception", "open", {
    "open": {"investigate": "investigating", "resolve": "resolved", "write_off": "written_off"},
    "investigating": {"resolve": "resolved", "write_off": "written_off"},
    "resolved": {}, "written_off": {},
})

DISPUTE = StateMachine("dispute", "opened", {
    "opened": {"request_evidence": "evidence_requested", "review": "under_review", "withdraw": "withdrawn", "expire": "expired"},
    "evidence_requested": {"submit_evidence": "under_review", "withdraw": "withdrawn", "expire": "expired"},
    "under_review": {"win": "won", "lose": "lost", "withdraw": "withdrawn"},
    "won": {}, "lost": {}, "withdrawn": {}, "expired": {},
})

PERIOD = StateMachine("period", "open", {"open": {"close": "closed"}, "closed": {}})

HOLD = StateMachine("hold", "active", {
    "active": {"capture": "captured", "release": "released", "expire": "expired"},
    "captured": {}, "released": {}, "expired": {},
})

MACHINES = {m.name: m for m in (TXN, BATCH, EXCEPTION, DISPUTE, PERIOD, HOLD)}
