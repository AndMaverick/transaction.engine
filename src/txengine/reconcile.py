"""Matching of provider settlement report lines to expected batch items.

Pass 1 matches on the provider reference (exact). Pass 2 matches the remaining
lines to the remaining items on currency, amount within tolerance and date
within a window. A line that fits several items equally well is reported as
ambiguous instead of being guessed. Duplicate references are reported, never
silently double counted. Pure function: the same inputs give the same output.
"""
from dataclasses import dataclass, field
import datetime as _dt


@dataclass
class MatchResult:
    pairs: list = field(default_factory=list)          # (txn_id, line, method)
    unmatched_items: list = field(default_factory=list)  # txn ids
    unmatched_lines: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)
    ambiguous: list = field(default_factory=list)      # (line, [txn ids])


def within_tolerance(expected: int, actual: int, tol: dict) -> bool:
    diff = abs(expected - actual)
    return diff <= tol.get("abs", 0) or diff * 10_000 <= expected * tol.get("bps", 0)


def _days(a: str, b: str) -> int:
    return abs((_dt.date.fromisoformat(a) - _dt.date.fromisoformat(b)).days)


def match(items: dict, lines: list, tol: dict) -> MatchResult:
    """`items` maps txn_id -> {"ref", "outstanding", "date", "currency"}; lines are provider report dicts."""
    res = MatchResult()
    by_ref = {}
    for tid, it in sorted(items.items()):
        by_ref.setdefault(it["ref"], []).append(tid)
    free_items = set(items)
    seen_refs, rest = set(), []
    for ln in sorted(lines, key=lambda x: x["line_id"]):
        ref = ln.get("ref")
        if ref is not None and ref in seen_refs:
            res.duplicates.append(ln)
            continue
        cands = [t for t in by_ref.get(ref, ()) if t in free_items] if ref is not None else []
        if len(cands) == 1:
            seen_refs.add(ref)
            free_items.discard(cands[0])
            res.pairs.append((cands[0], ln, "reference"))
        elif len(cands) > 1:
            seen_refs.add(ref)
            res.ambiguous.append((ln, sorted(cands)))
        else:
            rest.append(ln)
    window = tol.get("date_days", 1)
    scored = []
    for ln in rest:
        for tid in free_items:
            it = items[tid]
            if it["currency"] != ln["currency"] or not within_tolerance(it["outstanding"], ln["amount"], tol):
                continue
            dd = _days(it["date"], ln["date"])
            if dd <= window:
                scored.append((abs(it["outstanding"] - ln["amount"]), dd, tid, ln["line_id"], ln))
    scored.sort(key=lambda s: s[:4])
    by_line: dict[str, list] = {}
    by_item: dict[str, list] = {}
    for s in scored:
        by_line.setdefault(s[3], []).append(s)
        by_item.setdefault(s[2], []).append(s)
    assigned_lines, ambiguous_lines = set(), set()
    for diff, dd, tid, lid, ln in scored:
        if lid in assigned_lines or lid in ambiguous_lines or tid not in free_items:
            continue
        best = [s for s in by_line[lid] if s[2] in free_items and s[:2] == (diff, dd)]
        rivals = [s for s in by_item[tid] if s[3] not in assigned_lines and s[3] != lid and s[:2] == (diff, dd)]
        if len(best) > 1 or rivals:
            ambiguous_lines.add(lid)
            res.ambiguous.append((ln, sorted({s[2] for s in best} | {tid})))
            continue
        assigned_lines.add(lid)
        free_items.discard(tid)
        res.pairs.append((tid, ln, "fuzzy"))
    amb_ids = {a[0]["line_id"] for a in res.ambiguous}
    res.unmatched_lines = [ln for ln in rest if ln["line_id"] not in assigned_lines and ln["line_id"] not in amb_ids]
    res.unmatched_items = sorted(free_items)
    return res
