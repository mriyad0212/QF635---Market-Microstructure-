"""
Latency / throughput monitor — the "tick-to-trade" stopwatch a desk lives by.

A market maker's edge is mostly speed: how long from a book update landing to a
quote going out. This module records per-stage latencies in bounded ring buffers
and reports p50/p99/max plus end-to-end throughput, cheaply enough to run on the
hot path. It is pure Python (perf_counter_ns) so it works everywhere, including
the pure-Python Docker demo; the dashboard surfaces it the way a real desk shows
its wire latency.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque


class LatencyMonitor:
    """Bounded per-stage latency samples + throughput, in microseconds."""

    def __init__(self, window: int = 4096, clock=time.monotonic) -> None:
        self._window = window
        self._samples_us: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self._count: dict[str, int] = defaultdict(int)
        self._clock = clock
        self._first_event: float | None = None
        self._last_event: float | None = None
        self._events = 0

    def record(self, stage: str, microseconds: float) -> None:
        self._samples_us[stage].append(microseconds)
        self._count[stage] += 1

    def timer(self, stage: str) -> "_Timer":
        """Context manager: `with monitor.timer("tick_to_decision"): ...`."""
        return _Timer(self, stage)

    def mark_event(self) -> None:
        """Count one processed event (e.g. a book update) for throughput."""
        now = self._clock()
        if self._first_event is None:
            self._first_event = now
        self._last_event = now
        self._events += 1

    def throughput_per_s(self) -> float:
        if self._first_event is None or self._last_event is None:
            return 0.0
        elapsed = self._last_event - self._first_event
        if elapsed <= 0.0:
            return 0.0
        return self._events / elapsed

    def raw_samples(self, stage: str) -> list[float]:
        """Copy of the retained latency samples (µs) for a stage — for plots."""
        return list(self._samples_us[stage])

    def stage_stats(self, stage: str) -> dict[str, float]:
        samples = list(self._samples_us[stage])
        if not samples:
            return {"count": 0, "p50_us": 0.0, "p99_us": 0.0,
                    "mean_us": 0.0, "max_us": 0.0}
        ordered = sorted(samples)
        return {
            "count": self._count[stage],
            "p50_us": _percentile(ordered, 0.50),
            "p99_us": _percentile(ordered, 0.99),
            "mean_us": sum(samples) / len(samples),
            "max_us": ordered[-1],
        }

    def snapshot(self) -> dict:
        return {
            "stages": {stage: self.stage_stats(stage) for stage in self._samples_us},
            "throughput_per_s": self.throughput_per_s(),
            "events": self._events,
        }


class _Timer:
    def __init__(self, monitor: LatencyMonitor, stage: str) -> None:
        self._monitor = monitor
        self._stage = stage
        self._t0 = 0

    def __enter__(self) -> "_Timer":
        self._t0 = time.perf_counter_ns()
        return self

    def __exit__(self, *_exc) -> None:
        elapsed_us = (time.perf_counter_ns() - self._t0) / 1000.0
        self._monitor.record(self._stage, elapsed_us)


def _percentile(ordered: list[float], pct: float) -> float:
    """Nearest-rank-ish percentile of an already-sorted list. pct in [0, 1]."""
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    rank = pct * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac
