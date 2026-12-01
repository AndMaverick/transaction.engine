"""Minimal Prometheus-text metrics registry (no dependency)."""
import threading

BUCKETS_MS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 50, 100, 250, 500, 1000)


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.counters: dict[tuple, int] = {}
        self.gauges: dict[str, int] = {}
        self.hist: dict[str, list] = {}

    def inc(self, name: str, n: int = 1, **labels):
        k = (name, tuple(sorted(labels.items())))
        with self._lock:
            self.counters[k] = self.counters.get(k, 0) + n

    def set(self, name: str, value: int):
        with self._lock:
            self.gauges[name] = value

    def observe_ms(self, name: str, ms: float):
        with self._lock:
            h = self.hist.setdefault(name, [[0] * (len(BUCKETS_MS) + 1), 0.0, 0])
            for i, b in enumerate(BUCKETS_MS):
                if ms <= b:
                    h[0][i] += 1
                    break
            else:
                h[0][-1] += 1
            h[1] += ms
            h[2] += 1

    def render(self) -> str:
        out = []
        with self._lock:
            for (name, labels), v in sorted(self.counters.items()):
                lab = "{" + ",".join(f'{k}="{val}"' for k, val in labels) + "}" if labels else ""
                out.append(f"txe_{name}_total{lab} {v}")
            for name, v in sorted(self.gauges.items()):
                out.append(f"txe_{name} {v}")
            for name, (buckets, total, count) in sorted(self.hist.items()):
                cum = 0
                for i, b in enumerate(BUCKETS_MS):
                    cum += buckets[i]
                    out.append(f'txe_{name}_ms_bucket{{le="{b}"}} {cum}')
                out.append(f'txe_{name}_ms_bucket{{le="+Inf"}} {count}')
                out.append(f"txe_{name}_ms_sum {total:.3f}")
                out.append(f"txe_{name}_ms_count {count}")
        return "\n".join(out) + "\n"
