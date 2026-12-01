"""Deterministic interleaving explorer.

Every engine command is atomic (one commit lock), so the schedules that can occur
between concurrent clients are exactly the orderings of their commands. This module
enumerates those orderings (all of them for small scenarios, a seeded sample for
larger ones), runs each on a fresh copy of a prepared data directory, checks the
invariants after every single step and compares the outcome with an oracle.
"""
import itertools
import os
import random
import shutil

from txengine.errors import TxError


def all_schedules(lengths):
    """Every distinct merge of clients with the given step counts, as lists of client indices."""
    ids = [i for i, n in enumerate(lengths) for _ in range(n)]
    seen = set()
    for perm in itertools.permutations(ids):
        if perm not in seen:
            seen.add(perm)
            yield list(perm)


def sampled_schedules(lengths, count, seed):
    rng = random.Random(seed)
    ids = [i for i, n in enumerate(lengths) for _ in range(n)]
    seen = set()
    while len(seen) < count:
        rng.shuffle(ids)
        seen.add(tuple(ids))
    return [list(s) for s in sorted(seen)]


def run_schedule(base_dir, work_dir, open_env, clients, schedule, step_check):
    """Execute one schedule. Returns (env, trace) where trace is [(client, step, outcome)]."""
    if os.path.exists(work_dir):
        shutil.rmtree(work_dir)
    shutil.copytree(base_dir, work_dir, ignore=shutil.ignore_patterns("LOCK"))
    env = open_env(work_dir)
    cursor = [0] * len(clients)
    trace = []
    for c in schedule:
        step = clients[c][cursor[c]]
        cursor[c] += 1
        try:
            out = ("ok", step(env))
        except TxError as exc:
            out = ("err", exc.code)
        trace.append((c, cursor[c] - 1, out))
        step_check(env)
    return env, trace


def explore(base_dir, work_dir, open_env, clients, step_check, final_check, schedules, determinism_every=10):
    n, heads = 0, set()
    for sched in schedules:
        env, trace = run_schedule(base_dir, work_dir, open_env, clients, sched, step_check)
        final_check(env, trace, sched)
        head = env.engine.head()
        if n % determinism_every == 0:                       # the same schedule must reproduce the same chain
            env.engine.close()
            env2, _ = run_schedule(base_dir, work_dir, open_env, clients, sched, step_check)
            assert env2.engine.head() == head, f"schedule {sched} is not reproducible"
            env2.engine.close()
        else:
            env.engine.close()
        heads.add(head["hash"])
        n += 1
    return n, len(heads)
