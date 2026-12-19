"""Metrics: counters, gauges and histograms, in the Prometheus model (V7, Part 31).

* A **counter** only goes up (requests served, errors). Rates come from
  comparing two readings.
* A **gauge** is a reading now (queue depth, replica lag).
* A **histogram** counts observations into buckets (latency). Percentiles
  (P50, P95, P99) are *estimated* from the buckets, exactly as Prometheus's
  ``histogram_quantile`` does: find the bucket that holds the q-th
  observation and interpolate inside it. The estimate is only as good as the
  buckets, so put a bucket boundary at every SLO threshold (here 300 ms for
  balance reads and 2,000 ms for move money): then "how many requests were
  under the threshold" is an exact count, not an estimate.

Labels split a metric (route, status class). Keep their values few: one
label holding an account id would create a series per customer.

``Registry.render()`` writes the Prometheus text format that ``GET /metrics``
serves; any Prometheus server can scrape it. No Prometheus client package is
installed here; with OpenTelemetry the same three instruments are Counter,
UpDownCounter or ObservableGauge, and Histogram.
"""

from __future__ import annotations

import bisect
import math
import threading
from dataclasses import dataclass, field

# Milliseconds. 300 and 2,000 are SLO thresholds (Part 3): keep them as boundaries.
LATENCY_BUCKETS_MS = (1, 2, 5, 10, 25, 50, 100, 200, 300, 500, 1000, 2000, 5000, 10000)

Labels = tuple[str, ...]


@dataclass
class _Metric:
    name: str
    help: str
    labelnames: tuple[str, ...]
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _key(self, labels: dict[str, str]) -> Labels:
        if set(labels) != set(self.labelnames):
            raise ValueError(f"{self.name} needs labels {self.labelnames}, got {tuple(labels)}")
        return tuple(str(labels[name]) for name in self.labelnames)

    def _label_text(self, key: Labels, extra: str = "") -> str:
        parts = [f'{n}="{_escape(v)}"' for n, v in zip(self.labelnames, key)]
        if extra:
            parts.append(extra)
        return "{" + ",".join(parts) + "}" if parts else ""


@dataclass
class Counter(_Metric):
    values: dict[Labels, float] = field(default_factory=dict)

    def inc(self, amount: float = 1, **labels: str) -> None:
        if amount < 0:
            raise ValueError("a counter only goes up")
        key = self._key(labels)
        with self.lock:
            self.values[key] = self.values.get(key, 0) + amount

    def get(self, **labels: str) -> float:
        return self.values.get(self._key(labels), 0)

    def total(self, **match: str) -> float:
        """Sum over every series whose labels include ``match``."""
        index = {n: i for i, n in enumerate(self.labelnames)}
        return sum(v for k, v in list(self.values.items())
                   if all(k[index[n]] == str(val) for n, val in match.items()))

    def render(self) -> list[str]:
        return [f"{self.name}_total{self._label_text(k)} {_num(v)}" for k, v in sorted(self.values.items())]


@dataclass
class Gauge(_Metric):
    values: dict[Labels, float] = field(default_factory=dict)

    def set(self, value: float, **labels: str) -> None:
        with self.lock:
            self.values[self._key(labels)] = value

    def get(self, **labels: str) -> float:
        return self.values.get(self._key(labels), 0)

    def render(self) -> list[str]:
        return [f"{self.name}{self._label_text(k)} {_num(v)}" for k, v in sorted(self.values.items())]


@dataclass
class _Series:
    counts: list[int]
    total: float = 0.0
    count: int = 0


@dataclass
class Histogram(_Metric):
    buckets: tuple[float, ...] = LATENCY_BUCKETS_MS
    series: dict[Labels, _Series] = field(default_factory=dict)

    def observe(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self.lock:
            s = self.series.setdefault(key, _Series([0] * (len(self.buckets) + 1)))
            s.counts[bisect.bisect_left(self.buckets, value)] += 1
            s.total += value
            s.count += 1

    def _merged(self, match: dict[str, str]) -> _Series:
        index = {n: i for i, n in enumerate(self.labelnames)}
        merged = _Series([0] * (len(self.buckets) + 1))
        for key, s in list(self.series.items()):
            if all(key[index[n]] == str(v) for n, v in match.items()):
                merged.counts = [a + b for a, b in zip(merged.counts, s.counts)]
                merged.total += s.total
                merged.count += s.count
        return merged

    def count(self, **match: str) -> int:
        return self._merged(match).count

    def count_at_or_below(self, threshold: float, **match: str) -> int:
        """Exact when ``threshold`` is a bucket boundary (it should be: see above)."""
        s = self._merged(match)
        upto = bisect.bisect_right(self.buckets, threshold)
        return sum(s.counts[:upto])

    def quantile(self, q: float, **match: str) -> float | None:
        """Estimated q-quantile (0.99 for P99), like Prometheus's histogram_quantile."""
        s = self._merged(match)
        if s.count == 0:
            return None
        rank = q * s.count
        seen = 0
        for i, n in enumerate(s.counts):
            if seen + n >= rank and n > 0:
                if i == len(self.buckets):          # above the last bucket: no upper bound
                    return float(self.buckets[-1])
                lower = 0.0 if i == 0 else float(self.buckets[i - 1])
                upper = float(self.buckets[i])
                return lower + (upper - lower) * (rank - seen) / n
            seen += n
        return float(self.buckets[-1])

    def render(self) -> list[str]:
        lines = []
        for key, s in sorted(self.series.items()):
            running = 0
            for bound, n in zip([*self.buckets, math.inf], s.counts):
                running += n
                le = "+Inf" if bound == math.inf else _num(bound)
                le_label = 'le="' + le + '"'
                lines.append(f"{self.name}_bucket{self._label_text(key, le_label)} {running}")
            lines.append(f"{self.name}_sum{self._label_text(key)} {_num(s.total)}")
            lines.append(f"{self.name}_count{self._label_text(key)} {s.count}")
        return lines


class Registry:
    def __init__(self) -> None:
        self.metrics: dict[str, _Metric] = {}
        self._kinds: dict[str, str] = {}

    def counter(self, name: str, help: str, labelnames: tuple[str, ...] = ()) -> Counter:
        return self._add(Counter(name, help, labelnames), "counter")

    def gauge(self, name: str, help: str, labelnames: tuple[str, ...] = ()) -> Gauge:
        return self._add(Gauge(name, help, labelnames), "gauge")

    def histogram(self, name: str, help: str, labelnames: tuple[str, ...] = (),
                  buckets: tuple[float, ...] = LATENCY_BUCKETS_MS) -> Histogram:
        return self._add(Histogram(name, help, labelnames, buckets=buckets), "histogram")

    def _add(self, metric, kind: str):
        if metric.name in self.metrics:
            return self.metrics[metric.name]
        self.metrics[metric.name] = metric
        self._kinds[metric.name] = kind
        return metric

    def render(self) -> str:
        """The Prometheus text exposition format (version 0.0.4)."""
        lines: list[str] = []
        for name, metric in self.metrics.items():
            lines.append(f"# HELP {name} {metric.help}")
            lines.append(f"# TYPE {name} {self._kinds[name]}")
            lines.extend(metric.render())
        return "\n".join(lines) + "\n"


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
