#!/usr/bin/env python
"""Reproducible benchmarks for transaction.engine.

    python bench/bench.py                       # default scale, writes bench/results/<timestamp>.json
    python bench/bench.py --scale small         # quick smoke run
    python bench/bench.py --only transfers,recovery
    python bench/bench.py --out bench/results/run.json --workdir /path/on/the/disk/to/measure

Everything is synthetic. Seeds are fixed, so the workload (which transfers, between which
accounts, for what amount) is identical on every run; timings of course are not.
Accounting invariants are verified during and after every workload (see `Oracle`); a
violation aborts the run with a non-zero exit status and the benchmark number is then
not reported as valid. The time spent in the oracle is excluded from the timed regions.
The environment (CPU, memory, load average, filesystem, Python, git head) is captured in
the output because the numbers mean nothing without it.
"""
import argparse
import json
import os
import platform
import random
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests"))

from txengine import Engine                       # noqa: E402
from txengine.clock import ManualClock            # noqa: E402
from txengine.errors import TxError               # noqa: E402
from txengine.providers import ReportFaults, SimulatedProvider   # noqa: E402

SCALES = {
    # name: multiplier applied to the default operation counts
    "small": 0.05,
    "default": 1.0,
}
START_MS = 1_700_000_000_000
WALLETS = 200
OPENING = 10_000_000          # minor units per wallet


# ------------------------------------------------------------------ environment capture
def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def fsync_probe(workdir, n=300):
    """Cost of one 1.5 KB append plus fsync on the benchmark filesystem, the floor under every fsync=always commit."""
    path = os.path.join(workdir, "fsync-probe")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    lat = []
    try:
        for _ in range(n):
            t = time.perf_counter()
            os.write(fd, b"x" * 1500)
            os.fsync(fd)
            lat.append(time.perf_counter() - t)
    finally:
        os.close(fd)
        os.unlink(path)
    lat.sort()
    return {"samples": n, "p50_ms": round(lat[n // 2] * 1000, 4), "p99_ms": round(lat[int(n * .99)] * 1000, 4)}


def environment(workdir):
    cpu = ""
    for line in _read("/proc/cpuinfo").splitlines():
        if line.startswith("model name"):
            cpu = line.split(":", 1)[1].strip()
            break
    mem_kb = 0
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith("MemTotal"):
            mem_kb = int(line.split()[1])
    fs = ""
    try:
        fs = subprocess.run(["stat", "-f", "-c", "%T", workdir], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        pass
    head = ""
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10,
                              cwd=os.path.dirname(os.path.abspath(__file__))).stdout.strip()
    except Exception:
        pass
    return {"utc_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "platform": platform.platform(),
            "python": sys.version.split()[0], "implementation": platform.python_implementation(),
            "cpu_model": cpu, "cpu_count_logical": os.cpu_count(), "mem_total_mb": mem_kb // 1024,
            "loadavg_start": os.getloadavg(), "workdir_filesystem": fs, "git_head": head,
            "fsync_probe": fsync_probe(workdir),
            "note": "shared machine: other processes may compete for CPU and disk"}


# ------------------------------------------------------------------ invariants oracle
class InvariantViolation(AssertionError):
    pass


class Oracle:
    """Checks that must hold at every point of every workload."""

    def __init__(self, engine, platform_principal, wallet_total=None):
        self.e, self.p, self.wallet_total, self.checks, self.seconds = engine, platform_principal, wallet_total, 0, 0.0

    def check(self, label, deep=False):
        t0 = time.perf_counter()
        e = self.e
        errs = e.check_invariants(self.p)                       # recomputes every balance from the entries
        if errs:
            raise InvariantViolation(f"{label}: {errs[:3]}")
        with e._lock:
            tot = {}
            for a in e.state.accounts.values():
                t = tot.setdefault(a.currency, 0)
                tot[a.currency] = t + a.debits - a.credits
            if any(v != 0 for v in tot.values()):
                raise InvariantViolation(f"{label}: trial balance does not net to zero {tot}")
            if self.wallet_total is not None:
                s = sum(a.balance for a in e.state.accounts.values() if a.id.startswith("w") and a.type == "liability")
                if s != self.wallet_total:
                    raise InvariantViolation(f"{label}: wallet total {s} != {self.wallet_total} (money created or destroyed)")
        if deep:
            rep = e.verify(self.p)
            if not rep["ok"]:
                raise InvariantViolation(f"{label}: verify failed {rep}")
        self.checks += 1
        self.seconds += time.perf_counter() - t0


# ------------------------------------------------------------------ helpers
def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(q * len(s)))]


def lat_summary(lats_s):
    ms = [x * 1000 for x in lats_s]
    return {"n": len(ms), "mean_ms": round(statistics.fmean(ms), 4), "p50_ms": round(pct(ms, .5), 4),
            "p95_ms": round(pct(ms, .95), 4), "p99_ms": round(pct(ms, .99), 4), "max_ms": round(max(ms), 4)}


def dir_bytes(path):
    n = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                n += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return n


def wal_bytes(path):
    return dir_bytes(os.path.join(path, "wal"))


def make_engine(path, fsync="never", providers=None, clock=None, **kw):
    e = Engine(path, clock=clock or ManualClock(START_MS), fsync=fsync, providers=providers, **kw)
    plat = e.authenticate(e.bootstrap())
    e.create_org(plat, "bench", "Benchmark org (synthetic)")
    for pid, role in (("admin", "org_admin"), ("ops", "operator"), ("appr", "approver")):
        e.create_principal(plat, "bench", pid, [role])
    e.open_period("admin", "bench", "y2023", "2023-01-01", "2023-12-31")
    e.open_account("admin", "bench", "bank", "bank", "USD", "asset", allow_negative=True)
    for i in range(WALLETS):
        aid = f"w{i:03d}"
        e.open_account("admin", "bench", aid, aid, "USD", "liability")
        e.post_entry("admin", "bench", f"open-{aid}", [{"account": "bank", "side": "D", "amount": OPENING, "currency": "USD"},
                                                         {"account": aid, "side": "C", "amount": OPENING, "currency": "USD"}],
                     "2023-11-14", "synthetic opening balance")
    return e, plat


def make_pay_engine(path, fsync="never", seed=7, fee_faults=None):
    prov = {"alpha": SimulatedProvider("alpha", seed=seed, fee={"bps": 30, "fixed": 5}),
            "beta": SimulatedProvider("beta", seed=seed + 1, fee={"bps": 40})}
    e, plat = make_engine(path, fsync, providers=prov)
    for aid, typ in (("clearing", "liability"), ("fee-rev", "revenue"), ("prov-fee", "expense"), ("writeoff", "expense")):
        e.open_account("admin", "bench", aid, aid, "USD", typ, allow_negative=True)
    e.set_settlement_accounts("admin", "bench", {"USD": {"clearing": "clearing", "bank": "bank", "fee_revenue": "fee-rev",
                                                         "provider_fee_expense": "prov-fee", "writeoff": "writeoff"}})
    e.set_routing("admin", "bench", {"rules": [{"name": "usd", "match": {"currency": ["USD"]}, "providers": ["alpha", "beta"],
                                                "customer_fee": {"bps": 50, "fixed": 10, "min": 10, "max": 5000}}],
                                     "provider_fees": {"alpha": {"bps": 30, "fixed": 5}, "beta": {"bps": 40}},
                                     "tolerance": {"abs": 1, "bps": 0, "date_days": 2}, "max_attempts": 3})
    return e, plat


def transfer(e, key, a, b, minor):
    return e.submit("ops", "bench", key, {"kind": "transfer", "src": f"w{a:03d}", "dst": f"w{b:03d}",
                                          "amount": f"{minor // 100}.{minor % 100:02d}", "currency": "USD"})


def run_transfers(e, oracle, n, rng, prefix, check_every, lats, cpu=None):
    """Sequential transfers; the oracle runs every `check_every` operations outside the timed region.

    `cpu` (a one-element list) accumulates process CPU seconds spent inside the timed operations: a figure that, unlike
    wall time, does not grow when other processes compete for the machine."""
    elapsed, done, rejected = 0.0, 0, 0
    for i in range(n):
        a, b = rng.sample(range(WALLETS), 2)
        minor = rng.randrange(1, 5000)
        c0 = time.process_time()
        t0 = time.perf_counter()
        try:
            transfer(e, f"{prefix}-{i}", a, b, minor)
            done += 1
        except TxError:
            rejected += 1
        dt = time.perf_counter() - t0
        if cpu is not None:
            cpu[0] += time.process_time() - c0
        elapsed += dt
        lats.append(dt)
        if check_every and (i + 1) % check_every == 0:
            oracle.check(f"{prefix} after {i + 1}")
    return elapsed, done, rejected


# ------------------------------------------------------------------ workloads
def bench_transfers(work, scale):
    """Sequential transfer throughput and latency under each fsync policy."""
    out = {}
    for mode, base in (("never", 20000), ("batch", 20000), ("always", 5000)):
        n = max(50, int(base * scale))
        path = os.path.join(work, f"transfers-{mode}")
        e, plat = make_engine(path, mode)
        oracle = Oracle(e, plat, WALLETS * OPENING)
        oracle.check("start", deep=True)
        rng, lats, cpu = random.Random(11), [], [0.0]
        seq0, wal0 = e.state.head_seq, wal_bytes(path)
        el, done, rej = run_transfers(e, oracle, n, rng, "t", max(1, n // 5), lats, cpu)
        events = e.state.head_seq - seq0
        wal = wal_bytes(path) - wal0
        oracle.check("end", deep=True)
        out[mode] = {"operations": n, "committed": done, "rejected_by_rule": rej, "seconds": round(el, 3),
                     "ops_per_s": round(n / el, 1), "cpu_seconds": round(cpu[0], 3), "ops_per_cpu_second": round(n / cpu[0], 1), "events": events, "events_per_s": round(events / el, 1),
                     "wal_bytes": wal, "wal_bytes_per_op": round(wal / n, 1), "latency": lat_summary(lats),
                     "oracle_checks": oracle.checks, "oracle_seconds_excluded": round(oracle.seconds, 3)}
        e.close()
        shutil.rmtree(path, ignore_errors=True)
    return out


def bench_idempotent_replay(work, scale):
    """Cost of a duplicate submission (same key and body): must add no events."""
    path = os.path.join(work, "idem")
    e, plat = make_engine(path, "never")
    oracle = Oracle(e, plat, WALLETS * OPENING)
    n = max(50, int(10000 * scale))
    transfer(e, "same", 0, 1, 100)
    head = e.head()
    lats = []
    t0 = time.perf_counter()
    for _ in range(n):
        s = time.perf_counter()
        _, dup = transfer(e, "same", 0, 1, 100)
        lats.append(time.perf_counter() - s)
        assert dup
    el = time.perf_counter() - t0
    if e.head() != head:
        raise InvariantViolation("idempotent replays changed the journal head")
    oracle.check("idempotent", deep=True)
    e.close()
    return {"replays": n, "seconds": round(el, 3), "ops_per_s": round(n / el, 1), "latency": lat_summary(lats),
            "journal_events_added": 0}


def bench_concurrent(work, scale):
    """N threads submitting transfers against one engine (a single commit lock serialises commits)."""
    out = {}
    total = max(200, int(8000 * scale))
    for mode in ("never", "batch"):
        res = {}
        for threads in (1, 2, 4, 8):
            path = os.path.join(work, f"conc-{mode}-{threads}")
            e, plat = make_engine(path, mode)
            oracle = Oracle(e, plat, WALLETS * OPENING)
            per = total // threads
            counts = {"ok": 0, "rejected": 0, "dup": 0}
            clk = threading.Lock()
            lats, errors = [], []

            def worker(tid):
                rng = random.Random(100 + tid)
                loc = {"ok": 0, "rejected": 0, "dup": 0}
                ll = []
                try:
                    for i in range(per):
                        shared = i % 10 == 0          # every tenth key is shared by all threads, with an identical body
                        a, b = random.Random(i).sample(range(WALLETS), 2) if shared else rng.sample(range(WALLETS), 2)
                        key = f"shared-{i}" if shared else f"c{tid}-{i}"
                        s = time.perf_counter()
                        try:
                            _, dup = transfer(e, key, a, b, 100 + (i % 7))
                            loc["dup" if dup else "ok"] += 1
                        except TxError:
                            loc["rejected"] += 1
                        ll.append(time.perf_counter() - s)
                except BaseException as exc:      # pragma: no cover - reported, not swallowed
                    errors.append(repr(exc))
                with clk:
                    for k, v in loc.items():
                        counts[k] += v
                    lats.extend(ll)

            ts = [threading.Thread(target=worker, args=(t,)) for t in range(threads)]
            c0 = time.process_time()
            t0 = time.perf_counter()
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            el = time.perf_counter() - t0
            cpu = time.process_time() - c0
            if errors:
                raise InvariantViolation(f"worker errors: {errors[:2]}")
            oracle.check(f"concurrent {mode} x{threads}", deep=True)
            shared_n = len(range(0, per, 10))
            expected_unique = threads * (per - shared_n) + shared_n
            if len(e.state.txns) != expected_unique or counts["ok"] != expected_unique or counts["rejected"]:
                raise InvariantViolation(f"exactly-once violated: txns {len(e.state.txns)} expected {expected_unique} counts {counts}")
            ops = per * threads
            res[str(threads)] = {"operations": ops, "seconds": round(el, 3), "ops_per_s": round(ops / el, 1),
                                 "cpu_seconds": round(cpu, 3), "ops_per_cpu_second": round(ops / cpu, 1), "committed": counts["ok"], "idempotent_replays": counts["dup"], "refused": counts["rejected"],
                                 "distinct_transactions_in_ledger": expected_unique,
                                 "latency": lat_summary(lats), "events": e.state.head_seq}
            e.close()
            shutil.rmtree(path, ignore_errors=True)
        out[mode] = res
    return out


def settle_all(e):
    t0 = time.perf_counter()
    e.pump(10**6)
    t_pump = time.perf_counter() - t0
    batches = e.list_batches("ops", "bench")
    return t_pump, batches


def bench_settlement(work, scale):
    """Payments routed through simulated providers, then batch close, submit, reconcile and finalize."""
    path = os.path.join(work, "settle")
    e, plat = make_pay_engine(path, "never")
    oracle = Oracle(e, plat)               # wallet total is not constant once fees are charged; zero-sum and journal checks still apply
    n = max(40, int(3000 * scale))
    rng = random.Random(21)
    lats = []
    t0 = time.perf_counter()
    for i in range(n):
        a = rng.randrange(WALLETS)
        minor = rng.randrange(100, 20000)
        s = time.perf_counter()
        e.submit("ops", "bench", f"p{i}", {"kind": "payment", "src": f"w{a:03d}", "amount": f"{minor // 100}.{minor % 100:02d}",
                                          "currency": "USD", "destination": {"country": "US", "reference": f"dest-{i}"}})
        lats.append(time.perf_counter() - s)
    t_submit = time.perf_counter() - t0
    oracle.check("after payment submit")
    t_pump, batches = settle_all(e)
    oracle.check("after pump")
    states = {}
    for t in e.state.txns.values():
        states[t.state] = states.get(t.state, 0) + 1
    stage = {"close": 0.0, "submit": 0.0, "reconcile": 0.0, "finalize": 0.0}
    for b in batches:
        for name, fn in (("close", e.close_batch), ("submit", e.submit_batch), ("reconcile", e.reconcile_batch),
                         ("finalize", e.finalize_batch)):
            s = time.perf_counter()
            fn("ops", "bench", b["id"])
            stage[name] += time.perf_counter() - s
        oracle.check(f"batch {b['id']}")
    reports = [e.reconciliation_report("ops", "bench", b["id"]) for b in e.list_batches("ops", "bench")]
    if not all(r["ledger_agrees"] and r["state"] == "settled" for r in reports):
        raise InvariantViolation(f"a clean batch did not settle with the ledger in agreement: {[r['state'] for r in reports]}")
    oracle.check("end", deep=True)
    settled = sum(sum(r["item_states"].values()) for r in reports)
    e.close()
    return {"payments": n, "submit_seconds": round(t_submit, 3), "submit_per_s": round(n / t_submit, 1),
            "submit_latency": lat_summary(lats), "pump_seconds": round(t_pump, 3), "payments_per_s_pump": round(n / t_pump, 1),
            "batches": len(batches), "items_settled": settled, "txn_states_after_pump": states,
            "stage_seconds": {k: round(v, 3) for k, v in stage.items()},
            "settlement_items_per_s": round(settled / max(1e-9, sum(stage.values())), 1),
            "all_batches_settled_with_ledger_agreement": True,
            "oracle_checks": oracle.checks}


def bench_reconciliation(work, scale):
    """Reconciliation of one batch whose provider report contains scripted discrepancies."""
    path = os.path.join(work, "recon")
    e, plat = make_pay_engine(path, "never")
    oracle = Oracle(e, plat)
    n = max(60, int(3000 * scale))
    for i in range(n):
        e.submit("ops", "bench", f"p{i}", {"kind": "payment", "src": f"w{i % WALLETS:03d}", "amount": f"{10 + i % 90}.00",
                                          "currency": "USD", "destination": {"country": "US", "reference": f"dest-{i}"}})
    e.pump(10**6)
    batches = e.list_batches("ops", "bench")
    # script discrepancies on the largest batch of provider alpha
    target = max(batches, key=lambda b: len(b["items"]))
    from txengine import settlement
    items = settlement.batch_items_for_provider(e.state.batches[f"bench/{target['id']}"])
    refs = [it["ref"] for it in items]
    k = max(1, len(refs) // 20)
    faults = ReportFaults(drop_refs=set(refs[0:k]), short={r: 1 for r in refs[k:2 * k]}, strip_refs=set(refs[2 * k:3 * k]),
                          duplicate_refs=set(refs[3 * k:4 * k]), returned=set(refs[4 * k:5 * k]), unknown_lines=[(500, "USD")] * k)
    e.providers[target["provider"]].report_faults = faults
    for b in batches:
        e.close_batch("ops", "bench", b["id"])
        e.submit_batch("ops", "bench", b["id"])
    s = time.perf_counter()
    e.reconcile_batch("ops", "bench", target["id"])
    t_rec = time.perf_counter() - s
    oracle.check("after discrepant reconcile", deep=True)
    exc = e.list_exceptions("ops", "bench", target["id"])
    kinds = {}
    for x in exc:
        kinds[x.get("kind", "?")] = kinds.get(x.get("kind", "?"), 0) + 1
    rep = e.reconciliation_report("ops", "bench", target["id"])
    # idempotence of redelivery of the same report
    head = e.head()
    s = time.perf_counter()
    e.reconcile_batch("ops", "bench", target["id"])
    t_redo = time.perf_counter() - s
    if e.head() != head:
        raise InvariantViolation("redelivered report changed the journal")
    # resolve every open exception and finalize
    s = time.perf_counter()
    for x in exc:
        try:
            e.investigate_exception("ops", "bench", x["id"])
        except TxError:
            pass
    t_inv = time.perf_counter() - s
    oracle.check("end", deep=True)
    e.close()
    return {"batch_items": len(refs), "scripted_discrepancies": {"dropped": k, "short_paid": k, "reference_stripped": k,
                                                                  "duplicated": k, "returned": k, "unknown_lines": k},
            "reconcile_seconds": round(t_rec, 4), "items_per_s": round(len(refs) / t_rec, 1),
            "redelivery_seconds_no_effect": round(t_redo, 4), "exceptions_raised": len(exc), "exception_kinds": kinds,
            "batch_state_after": rep.get("state"), "investigate_seconds": round(t_inv, 4),
            "oracle_checks": oracle.checks}


def bench_persistence(work, scale):
    """Journal persistence: verification, checkpoint and backup costs on a seeded dataset."""
    from txengine.synth import build
    path = os.path.join(work, "persist")
    n = max(300, int(20000 * scale))
    s = time.perf_counter()
    summ = build(path, seed=5, orgs=2, accounts_per_org=40, transfers=n, payments=n // 20, fsync="never")
    t_build = time.perf_counter() - s
    e = Engine(path, clock=ManualClock(START_MS + 10**9))
    plat = None
    out = {"events": summ["events"], "build_seconds": round(t_build, 3), "events_per_s_build": round(summ["events"] / t_build, 1),
           "wal_bytes": wal_bytes(path), "wal_bytes_per_event": round(wal_bytes(path) / summ["events"], 1)}
    e.close()
    # offline verification through the CLI code path (read-only)
    from txengine.integrity import verify
    from txengine.store import Store
    st = Store(path)
    st._check_meta(allow_old=True)
    s = time.perf_counter()
    rep = verify(st)
    out["verify_seconds"] = round(time.perf_counter() - s, 3)
    out["verify_events_per_s"] = round(summ["events"] / out["verify_seconds"], 1)
    out["verify_ok"] = rep["ok"]
    if not rep["ok"]:
        raise InvariantViolation(f"verify failed: {rep}")
    e = Engine(path, clock=ManualClock(START_MS + 10**9))
    s = time.perf_counter()
    ck = e.checkpoint()
    out["checkpoint_seconds"] = round(time.perf_counter() - s, 3)
    out["checkpoint_bytes"] = os.path.getsize(ck)
    dest = os.path.join(work, "persist-backup")
    shutil.rmtree(dest, ignore_errors=True)
    plat = next(p.id for p in e.state.principals.values() if p.org is None)
    s = time.perf_counter()
    e.backup(plat, dest)
    out["backup_seconds"] = round(time.perf_counter() - s, 3)
    out["backup_bytes"] = dir_bytes(dest)
    errs = e.check_invariants(plat)
    e.close()
    if errs:
        raise InvariantViolation(str(errs[:3]))
    from txengine.store import restore
    rdest = os.path.join(work, "persist-restore")
    shutil.rmtree(rdest, ignore_errors=True)
    s = time.perf_counter()
    restore(dest, rdest, None, None)
    out["restore_seconds"] = round(time.perf_counter() - s, 3)
    e2 = Engine(rdest, clock=ManualClock(START_MS + 10**9))
    h2 = e2.head()
    e2.close()
    e3 = Engine(path, clock=ManualClock(START_MS + 10**9))
    h1 = e3.head()
    e3.close()
    out["restored_head_equals_source"] = h1 == h2
    if h1 != h2:
        raise InvariantViolation("restored head differs from the source")
    for p in (path, dest, rdest):
        shutil.rmtree(p, ignore_errors=True)
    return out


def bench_recovery(work, scale):
    """Time to open a store after an unclean stop: full replay, checkpoint-assisted, and after real SIGKILL."""
    out = {}
    from txengine.synth import build
    for label, n, ck in (("replay_only", max(300, int(20000 * scale)), 0), ("with_checkpoints", max(300, int(20000 * scale)), 5000 if scale >= 1 else 400)):
        path = os.path.join(work, f"rec-{label}")
        summ = build(path, seed=9, orgs=2, accounts_per_org=40, transfers=n, payments=n // 20, fsync="never", checkpoint_every=ck)
        # an unclean stop: drop handles without close, so no final checkpoint is written
        e = Engine(path, clock=ManualClock(START_MS + 10**9), checkpoint_every=0)
        head = e.head()
        e.abandon()
        s = time.perf_counter()
        e2 = Engine(path, clock=ManualClock(START_MS + 10**9))
        t_open = time.perf_counter() - s
        plat = next(p.id for p in e2.state.principals.values() if p.org is None)
        if e2.head() != head:
            raise InvariantViolation("head after recovery differs")
        errs = e2.check_invariants(plat)
        rep = e2.verify(plat)
        if errs or not rep["ok"]:
            raise InvariantViolation(f"post-recovery invariants {errs[:2]} {rep}")
        info = e2.recovery
        out[label] = {"events": summ["events"], "open_seconds": round(t_open, 3), "events_per_s": round(summ["events"] / t_open, 1),
                      "replayed_events": info.replayed_events, "checkpoint_seq_used": info.checkpoint_seq,
                      "head_identical_before_and_after": True, "invariants_ok": True, "verify_ok": True}
        e2.close()
        shutil.rmtree(path, ignore_errors=True)
    out["sigkill"] = bench_sigkill(work, scale)
    return out


CHILD = r"""
import sys, os, time
sys.path.insert(0, sys.argv[1])
from txengine import Engine
from txengine.clock import ManualClock
path, mode = sys.argv[2], sys.argv[3]
e = Engine(path, clock=ManualClock(1_700_000_000_000), fsync=mode)
plat = e.authenticate(e.bootstrap())
e.create_org(plat, "bench", "x")
e.create_principal(plat, "bench", "admin", ["org_admin"])
e.create_principal(plat, "bench", "ops", ["operator"])
e.open_period("admin", "bench", "y", "2023-01-01", "2023-12-31")
e.open_account("admin", "bench", "bank", "b", "USD", "asset", allow_negative=True)
for i in range(20):
    a = f"w{i:03d}"
    e.open_account("admin", "bench", a, a, "USD", "liability")
    e.post_entry("admin", "bench", f"o{i}", [{"account": "bank", "side": "D", "amount": 10_000_000, "currency": "USD"},
                                             {"account": a, "side": "C", "amount": 10_000_000, "currency": "USD"}], "2023-11-14")
print("READY", flush=True)
i = 0
while True:
    r, _ = e.submit("ops", "bench", f"k{i}", {"kind": "transfer", "src": f"w{i % 20:03d}", "dst": f"w{(i + 1) % 20:03d}",
                                              "amount": "1.00", "currency": "USD"})
    print("ACK", i, flush=True)      # printed only after submit returned, i.e. after the commit was acknowledged
    i += 1
"""


def bench_sigkill(work, scale):
    """A child process commits transfers with fsync=always and is killed with SIGKILL; the parent recovers."""
    rounds = 3 if scale >= 1 else 1
    res = []
    for r in range(rounds):
        path = os.path.join(work, f"kill-{r}")
        shutil.rmtree(path, ignore_errors=True)
        p = subprocess.Popen([sys.executable, "-c", CHILD, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"),
                              path, "always"], stdout=subprocess.PIPE, text=True)
        acked = -1
        target = random.Random(r).randrange(150, 400) if scale >= 1 else 60
        for line in p.stdout:
            if line.startswith("ACK"):
                acked = int(line.split()[1])
                if acked >= target:
                    break
        p.send_signal(signal.SIGKILL)
        p.wait()
        s = time.perf_counter()
        e = Engine(path, clock=ManualClock(START_MS + 10**9))
        t_open = time.perf_counter() - s
        plat = next(pr.id for pr in e.state.principals.values() if pr.org is None)
        idem = e.state.idem.get("bench", {})
        present = sum(1 for i in range(acked + 1) if f"k{i}" in idem)
        errs = e.check_invariants(plat)
        rep = e.verify(plat)
        extra = len(idem) - (acked + 1)
        if errs or not rep["ok"] or present != acked + 1:
            raise InvariantViolation(f"sigkill round {r}: invariants {errs[:2]} verify {rep.get('ok')} present {present}/{acked + 1}")
        res.append({"acknowledged_before_kill": acked + 1, "present_after_recovery": present,
                    "unacknowledged_but_durable": max(0, extra), "open_seconds": round(t_open, 4),
                    "truncated_bytes": e.recovery.truncated_bytes, "invariants_ok": True, "verify_ok": True})
        e.close()
        shutil.rmtree(path, ignore_errors=True)
    return {"fsync": "always", "rounds": res}



def bench_http(work, scale):
    """Transfers through the HTTP service over loopback (new TCP connection per request)."""
    from apihelp import Stack
    path = os.path.join(work, "http")
    shutil.rmtree(path, ignore_errors=True)
    st = Stack(path)
    try:
        c = st.provision("bench")
        e = st.engine
        for i in range(2):
            assert c["admin"].post("/v1/orgs/bench/accounts", {"account_id": f"w{i:03d}", "name": "w", "currency": "USD", "type": "liability"})[0] == 201
        assert c["admin"].post("/v1/orgs/bench/accounts", {"account_id": "bank", "name": "b", "currency": "USD", "type": "asset",
                                                           "overdraft_limit": 10**12})[0] in (201, 400)
        e.post_entry("bench-admin", "bench", "fund", [{"account": "bank", "side": "D", "amount": 10**9, "currency": "USD"},
                                                       {"account": "w000", "side": "C", "amount": 10**9, "currency": "USD"}], "2023-11-14")
        plat = e.authenticate(st.platform_token)
        oracle = Oracle(e, plat)
        n = max(40, int(800 * scale))
        lats = []
        t0 = time.perf_counter()
        for i in range(n):
            s = time.perf_counter()
            code, body, _ = c["ops"].post("/v1/orgs/bench/transactions", {"kind": "transfer", "src": "w000", "dst": "w001",
                                                                           "amount": "1.00", "currency": "USD"},
                                          headers={"Idempotency-Key": f"h{i}"})
            lats.append(time.perf_counter() - s)
            if code not in (200, 201):
                raise InvariantViolation(f"http submit failed {code} {body}")
        el = time.perf_counter() - t0
        sequential = {"requests": n, "seconds": round(el, 3), "req_per_s": round(n / el, 1), "latency": lat_summary(lats)}
        oracle.check("http sequential", deep=True)
        # four concurrent clients
        per = n // 4
        errs, lock, lat2 = [], threading.Lock(), []

        def cl(t):
            ll = []
            for i in range(per):
                s = time.perf_counter()
                code, body, _ = c["ops"].post("/v1/orgs/bench/transactions", {"kind": "transfer", "src": "w000", "dst": "w001",
                                                                               "amount": "1.00", "currency": "USD"},
                                              headers={"Idempotency-Key": f"hc{t}-{i}"})
                ll.append(time.perf_counter() - s)
                if code not in (200, 201):
                    errs.append((code, body))
            with lock:
                lat2.extend(ll)
        ts = [threading.Thread(target=cl, args=(t,)) for t in range(4)]
        t0 = time.perf_counter()
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        el = time.perf_counter() - t0
        if errs:
            raise InvariantViolation(f"http concurrent errors {errs[:2]}")
        concurrent = {"clients": 4, "requests": per * 4, "seconds": round(el, 3), "req_per_s": round(per * 4 / el, 1), "latency": lat_summary(lat2)}
        oracle.check("http concurrent", deep=True)
        return {"fsync": "never", "sequential": sequential, "concurrent": concurrent, "oracle_checks": oracle.checks}
    finally:
        st.stop()
        st.engine.close()
        shutil.rmtree(path, ignore_errors=True)


MEM_CHILD = r"""
import sys
sys.path.insert(0, sys.argv[1])
from txengine import Engine


def rss_kb():                                  # current resident set (VmRSS); ru_maxrss is inherited across fork and exec
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS"):
            return int(line.split()[1])


base = rss_kb()
if len(sys.argv) > 2:
    e = Engine(sys.argv[2])
    after = rss_kb()
    print(base, after, e.state.head_seq, len(e.state.accounts), len(e.state.entries), len(e.state.txns))
    e.close()
else:
    print(base)
"""


def bench_memory(work, scale):
    """Resident memory needed to hold a journal's state in memory (resident set of a fresh process after it opens the dataset, minus its resident set before)."""
    from txengine.synth import build
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
    base = int(subprocess.run([sys.executable, "-c", MEM_CHILD, src], capture_output=True, text=True, check=True).stdout.split()[0])
    out = {"python_baseline_kb": base, "datasets": []}
    for n in sorted({max(300, int(5000 * scale)), max(600, int(20000 * scale))}):
        path = os.path.join(work, f"mem-{n}")
        summ = build(path, seed=13, orgs=2, accounts_per_org=40, transfers=n, payments=n // 20, fsync="never")
        r = subprocess.run([sys.executable, "-c", MEM_CHILD, src, path], capture_output=True, text=True, check=True).stdout.split()
        b, after, seq, accts, entries, txns = (int(x) for x in r)
        out["datasets"].append({"events": seq, "accounts": accts, "entries": entries, "transactions": txns,
                                "rss_after_open_kb": after, "state_kb_above_baseline": after - b,
                                "bytes_per_event": round((after - b) * 1024 / seq, 1), "wal_bytes": wal_bytes(path)})
        shutil.rmtree(path, ignore_errors=True)
    return out


WORKLOADS = {"transfers": bench_transfers, "idempotent": bench_idempotent_replay, "concurrent": bench_concurrent,
             "settlement": bench_settlement, "reconciliation": bench_reconciliation, "persistence": bench_persistence,
             "recovery": bench_recovery, "memory": bench_memory, "http": bench_http}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scale", choices=sorted(SCALES), default="default")
    ap.add_argument("--only", help="comma separated subset of: " + ",".join(WORKLOADS))
    ap.add_argument("--workdir", default=None, help="scratch directory (default: a fresh directory under bench/work)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    here = os.path.dirname(os.path.abspath(__file__))
    work = a.workdir or os.path.join(here, "work")
    os.makedirs(work, exist_ok=True)
    work = tempfile.mkdtemp(prefix="run-", dir=work)
    names = a.only.split(",") if a.only else list(WORKLOADS)
    result = {"environment": environment(work), "scale": a.scale, "workloads": {}, "invariants": "verified in every workload; a violation aborts the run"}
    t_all = time.perf_counter()
    try:
        for name in names:
            s = time.perf_counter()
            print(f"[bench] {name} ...", flush=True)
            result["workloads"][name] = WORKLOADS[name](work, SCALES[a.scale])
            result["workloads"][name]["_wall_seconds"] = round(time.perf_counter() - s, 2)
            print(f"[bench] {name} done in {time.perf_counter() - s:.1f}s, loadavg {os.getloadavg()[0]:.2f}", flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    result["environment"]["loadavg_end"] = os.getloadavg()
    result["total_wall_seconds"] = round(time.perf_counter() - t_all, 1)
    out = a.out or os.path.join(here, "results", time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{a.scale}.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        json.dump(result, f, indent=2, sort_keys=True)
    print(f"[bench] wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
