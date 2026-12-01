"""A deterministic, resumable workload run in its own process so that tests can SIGKILL it.

    python killworker.py DATA ACKFILE START COUNT [POINT:NTH]

Operation i is a pure function of i, so any process may re-run any range: commands
already committed come back as duplicates and add no events. Each completed operation
is appended to ACKFILE (one write call, so the parent sees exactly what the process
believed it had acknowledged). With POINT:NTH the process sends itself SIGKILL on the
NTH pass through that fault-injection point.
"""
import json
import os
import random
import signal
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from txengine import Engine                      # noqa: E402
from txengine.clock import ManualClock           # noqa: E402
from txengine.errors import TxError              # noqa: E402
from txengine.txn import txn_id_for              # noqa: E402
from txengine.wal import Hooks                   # noqa: E402

START_MS = 1_700_000_000_000
ORG = "acme"
WALLETS = [f"w{i}" for i in range(8)]
SEGMENT_BYTES = 16 * 1024


def prepare(path):
    """Create the shared starting directory (organisation, principals, funded wallets)."""
    from helpers import Env
    env = Env(path, fsync="never")
    for w in WALLETS:
        env.wallet(w, fund=2_000_000)
    env.engine.close()


class SelfKill(Hooks):
    def __init__(self, point, nth):
        self.point, self.nth, self.n = point, nth, 0

    def hit(self, point, **ctx):
        if point == self.point:
            self.n += 1
            if self.n == self.nth:
                os.kill(os.getpid(), signal.SIGKILL)


def op(engine, clock, i):
    clock.set(START_MS + (i + 1) * 10)
    rng = random.Random(i)
    a, b = rng.sample(WALLETS, 2)
    minor = rng.randrange(1, 60_000)
    amount = f"{minor // 100}.{minor % 100:02d}"
    outcome = "ok"
    try:
        engine.submit("ops", ORG, f"k{i}", {"kind": "transfer", "src": a, "dst": b, "amount": amount, "currency": "USD"})
        if i % 11 == 10:
            engine.place_hold("ops", ORG, f"h{i}", a, 100 + i % 50)
        if i % 13 == 12 and i >= 40:
            engine.reverse_txn("admin", ORG, txn_id_for(ORG, f"k{i - 30}"), "synthetic reversal")
        if i % 150 == 149:
            engine.checkpoint()
    except TxError as exc:
        outcome = "err:" + exc.code
    return outcome


def main(argv):
    data, ack, start, count = argv[0], argv[1], int(argv[2]), int(argv[3])
    hooks = SelfKill(*(argv[4].split(":")[0], int(argv[4].split(":")[1]))) if len(argv) > 4 else None
    clock = ManualClock(START_MS)
    engine = Engine(data, clock=clock, fsync="always", segment_bytes=SEGMENT_BYTES, hooks=hooks)
    recovered = {"truncated_bytes": engine.recovery.truncated_bytes, "replayed": engine.recovery.replayed_events}
    fd = os.open(ack, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, f"recovered {json.dumps(recovered)}\n".encode())
    for i in range(start, start + count):
        outcome = op(engine, clock, i)
        os.write(fd, f"{i} {outcome}\n".encode())
    head = engine.head()
    engine.close()
    print(json.dumps(head))


if __name__ == "__main__":
    main(sys.argv[1:])
