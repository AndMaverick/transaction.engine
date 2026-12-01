"""Power-loss simulation: what survives when the unsynced tail of the journal is lost or damaged.

A process kill keeps everything written; a power failure keeps only what was fsynced
(plus an arbitrary prefix of, or garbage in place of, the unsynced bytes). After every
commit of the full workload an image of the data directory is taken and degraded in
six ways. Each image must recover to a real commit boundary no older than the last
fsync and no newer than the commit, with a verified chain and intact invariants.
"""
import os
import random
import shutil

import pytest

import crashlib as cl
from txengine.clock import ManualClock


class PowerImages(cl.Recorder):
    def __init__(self, data_dir, tmp):
        super().__init__()
        self.data_dir, self.tmp = data_dir, tmp
        self.active = None
        self.synced = {}          # segment path -> bytes known durable
        self.sync_boundary = 0    # durable boundary (commit head) at the last fsync
        self.images = []          # (dir, variant, sync_boundary, commit_boundary)
        self.rng = random.Random(7)

    def hit(self, point, **ctx):
        super().hit(point, **ctx)
        if "path" in ctx:
            self.active = ctx["path"]
        if point in ("wal.segment.synced",):
            self.synced[ctx["path"]] = 0
            self.sync_boundary = self.boundary           # previous segment was fsynced when it was sealed
        if point == "wal.synced":
            self.synced[ctx["path"]] = ctx["size"]
            self.sync_boundary = self.boundary
        if point == "wal.append.done":
            self._snapshot()

    def _snapshot(self):
        size = os.path.getsize(self.active)
        lo = self.synced.get(self.active, 0)
        variants = {"lose_all_unsynced": ("trunc", lo), "keep_third": ("trunc", lo + (size - lo) // 3),
                    "keep_two_thirds": ("trunc", lo + 2 * (size - lo) // 3), "keep_all": ("trunc", size),
                    "zero_filled": ("fill0", lo), "garbage_filled": ("garbage", lo)}
        for name, (mode, keep) in variants.items():
            img = os.path.join(self.tmp, f"img{len(self.images)}")
            shutil.copytree(self.data_dir, img, ignore=shutil.ignore_patterns("LOCK"))
            f = os.path.join(img, "wal", os.path.basename(self.active))
            if mode == "trunc":
                os.truncate(f, keep)
            else:
                with open(f, "r+b") as fh:
                    fh.seek(keep)
                    fh.write(b"\0" * (size - keep) if mode == "fill0" else
                             bytes(self.rng.choice([b for b in range(256) if b != 0x54]) for _ in range(size - keep)))
            self.images.append((img, name, self.sync_boundary, self.boundary))


@pytest.mark.parametrize("policy,batch_every", [("always", 1), ("batch", 3)])
def test_every_degraded_image_recovers_to_a_commit_boundary_not_older_than_the_last_fsync(tmp_path, policy, batch_every):
    base = str(tmp_path / "base")
    cl.build_base(base)
    live = str(tmp_path / "live")
    cl.copy_base(base, live)
    imgs = str(tmp_path / "imgs")
    os.makedirs(imgs)
    rec = PowerImages(live, imgs)
    clock = ManualClock()
    e = cl.open_engine(live, clock, cl.make_providers(), hooks=rec, fsync=policy, batch_every=batch_every)
    rec.prime(e)
    rec.sync_boundary = rec.boundary
    cl.run_ops(e, clock, cl.workload())
    e.close()
    assert len(rec.images) > 100
    lost_something, kept_all = 0, 0
    for img, variant, sync_b, commit_b in rec.images:
        eng = cl.open_engine(img, ManualClock(), cl.make_providers(), fsync="never")
        head = eng.head()
        assert head["seq"] in rec.digests and head["digest"] == rec.digests[head["seq"]], f"{variant}: not a commit boundary"
        assert sync_b <= head["seq"] <= commit_b, f"{variant}: head {head['seq']} outside [{sync_b}, {commit_b}]"
        if variant in ("lose_all_unsynced", "zero_filled", "garbage_filled"):
            assert head["seq"] == sync_b, f"{variant}: expected exactly the fsynced prefix"
        if variant == "keep_all":
            assert head["seq"] == commit_b
        assert eng.verify(cl.PLATFORM)["ok"] and eng.check_invariants(cl.PLATFORM) == []
        lost_something += head["seq"] < commit_b
        kept_all += head["seq"] == commit_b
        eng.close()
        shutil.rmtree(img)
    if policy == "always":
        assert lost_something == 0, "with fsync=always an acknowledged commit must never be lost"
    else:
        assert lost_something > 0 and kept_all > 0       # batch mode really does trade the unsynced window for speed
