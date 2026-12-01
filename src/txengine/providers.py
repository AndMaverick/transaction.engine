"""Simulated payment providers with injectable failure.

No network and no real payment rail is involved. A provider is idempotent on
`request_id` exactly as real providers are required to be, which is what makes
retrying an unknown outcome safe. Faults are scripted (a list consumed in call
order) or random from a seeded generator, so every failure run is reproducible.
"""
import random
import threading
from dataclasses import dataclass, field

from .errors import ProviderError, ProviderTimeout
from .routing import calc_fee

FAULTS = ("none", "timeout_before", "timeout_after", "error_before", "decline")


@dataclass
class ProviderResult:
    status: str          # "approved" | "declined"
    ref: str


@dataclass
class ReportFaults:
    drop_refs: set = field(default_factory=set)             # provider omits these items
    short: dict = field(default_factory=dict)               # ref -> paid amount (status settled, amount differs)
    partial: dict = field(default_factory=dict)             # ref -> paid amount (status partial)
    returned: set = field(default_factory=set)
    strip_refs: set = field(default_factory=set)            # reference lost; matcher must use amount and date
    duplicate_refs: set = field(default_factory=set)
    fee_delta: dict = field(default_factory=dict)
    unknown_lines: list = field(default_factory=list)       # extra (amount, currency) lines


class SimulatedProvider:
    def __init__(self, name: str, seed: int = 0, script: list | None = None, fault_ppm: int = 0,
                 fee: dict | None = None, report_faults: ReportFaults | None = None):
        self.name = name
        self._rng = random.Random(seed)
        self._script = list(script or [])
        self._rate_ppm = fault_ppm   # parts per million; integer arithmetic keeps the draw reproducible
        self.fee = fee or {}
        self.report_faults = report_faults or ReportFaults()
        self._processed: dict[str, ProviderResult] = {}
        self._lock = threading.Lock()
        self.calls = 0
        self.lookup_down = False       # when True, status lookups time out as well
        self.processed_count = 0

    def _next_fault(self) -> str:
        if self._script:
            return self._script.pop(0)
        if self._rate_ppm and self._rng.randrange(1_000_000) < self._rate_ppm:
            return self._rng.choice(["timeout_before", "timeout_after", "error_before", "decline"])
        return "none"

    def authorize(self, request_id: str, amount: int, currency: str, destination: dict) -> ProviderResult:
        with self._lock:
            self.calls += 1
            fault = self._next_fault()
            if fault == "timeout_before":
                raise ProviderTimeout()
            if fault == "error_before":
                raise ProviderError("provider rejected the request before processing", processed=False)
            res = self._processed.get(request_id)
            if res is None:
                res = ProviderResult("declined" if fault == "decline" else "approved", f"{self.name}-{len(self._processed) + 1:08d}")
                self._processed[request_id] = res
                self.processed_count += 1
            if fault == "timeout_after":
                raise ProviderTimeout()
            return res

    def lookup(self, request_id: str) -> ProviderResult | None:
        with self._lock:
            if self.lookup_down:
                raise ProviderTimeout()
            return self._processed.get(request_id)

    def settlement_report(self, batch_id: str, items: list[dict]) -> list[dict]:
        rf, out, n = self.report_faults, [], 0
        for it in items:
            ref = it["ref"]
            if ref in rf.drop_refs:
                continue
            amount, status = it["amount"], "settled"
            if ref in rf.short:
                amount = rf.short[ref]
            if ref in rf.partial:
                amount, status = rf.partial[ref], "partial"
            if ref in rf.returned:
                status = "returned"
            fee = calc_fee(self.fee, amount) + rf.fee_delta.get(ref, 0)
            n += 1
            line = {"line_id": f"{batch_id[:20]}-{n:05d}", "ref": None if ref in rf.strip_refs else ref, "amount": amount,
                    "fee": max(fee, 0), "currency": it["currency"], "date": it["date"], "status": status}
            out.append(line)
            if ref in rf.duplicate_refs:
                n += 1
                out.append({**line, "line_id": f"{batch_id[:20]}-{n:05d}"})
        for amount, ccy in rf.unknown_lines:
            n += 1
            out.append({"line_id": f"{batch_id[:20]}-{n:05d}", "ref": f"unknown-{n}", "amount": amount, "fee": 0,
                        "currency": ccy, "date": items[0]["date"] if items else "2026-01-01", "status": "settled"})
        return out
