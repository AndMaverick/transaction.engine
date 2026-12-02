"""Regenerates v1_ckpt_data, v1_ckpt_backup and v1_ckpt_expected.json with the schema 1 code.

Usage, from a checkout of commit a197947 (the last commit whose SCHEMA_VERSION is 1):

    PYTHONPATH=<checkout>/src:<checkout>/tests python make_v1_ckpt.py <output directory>

The script refuses to run against any tree whose schema version is not 1. The committed
fixtures were produced exactly this way and are not edited by hand.
"""
import json
import os
import sys

from helpers import PayEnv
from txengine import events

assert events.SCHEMA_VERSION == 1, events.SCHEMA_VERSION
out = sys.argv[1]
env = PayEnv(os.path.join(out, "v1_ckpt"), fsync="always")
e = env.engine
env.wallet("cust", fund=100000)
env.wallet("peer")
env.wallet("od", limit_negative=True)
for i in range(6):
    env.transfer(f"pre-{i}", "cust", "peer", "10.00")
env.transfer("od-1", "od", "peer", "5.00")
env.pay("pay-pre", "cust", "20.00")
ckpt = e.checkpoint()                       # a schema 1 checkpoint, followed by journal records after it
mid = e.head()["seq"]
for i in range(6):
    env.transfer(f"post-{i}", "peer", "cust", "1.00")
env.pay("pay-post", "cust", "7.00")
e.open_account(env.admin, env.org, "late", "late", "USD", "liability", allow_negative=False)
e.backup(env.platform, os.path.join(out, "v1_backup"))
head = e.head()
bals = {a.id: [a.balance, a.overdraft_limit] for a in e.state.accounts.values()}
e.close()
json.dump({"checkpoint_seq": mid, "checkpoint_file": os.path.basename(ckpt), "head": head, "balances": bals},
          open(os.path.join(out, "old_expected.json"), "w"), indent=1, sort_keys=True)
