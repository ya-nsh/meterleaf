"""Linux CPU and network activity sampling.

Uses only the Python standard library and the kernel's ``/proc`` files:

* ``/proc/stat`` provides cumulative CPU jiffies for the aggregate ``cpu`` line.
* ``/proc/net/dev`` provides per-interface cumulative RX/TX byte counters.

Rates are computed between successive :meth:`Sampler.sample` calls using a
monotonic clock, so wall-clock adjustments do not affect the results.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, Optional

PROC_STAT = "/proc/stat"
PROC_NET_DEV = "/proc/net/dev"

LOOPBACK_INTERFACE = "lo"

# Number of CPU time fields (user, nice, system, idle, iowait, irq, softirq,
# steal) that count toward total CPU time.  guest/guest_nice are excluded
# because they are already accounted for in user/nice.
_CPU_TIME_FIELDS = 8
_CPU_IDLE_INDEX = 3
_CPU_IOWAIT_INDEX = 4

# Column offsets in the data portion of a /proc/net/dev line.
_RX_BYTES_INDEX = 0
_TX_BYTES_INDEX = 8


class Sampler:
    """Samples system-wide CPU usage and non-loopback network throughput.

    The first call to :meth:`sample` only establishes a baseline: rates are
    ``None``.  Every later call reports the interval since the previous call.

    ``proc_stat``, ``proc_net_dev`` and ``clock`` may be overridden, which is
    primarily useful for tests.
    """

    def __init__(
        self,
        *,
        proc_stat: str = PROC_STAT,
        proc_net_dev: str = PROC_NET_DEV,
        clock=time.monotonic,
    ) -> None:
        self._proc_stat = proc_stat
        self._proc_net_dev = proc_net_dev
        self._clock = clock
        self._lock = threading.Lock()
        self._have_baseline = False
        self._last_time = 0.0
        self._last_cpu_busy = 0
        self._last_cpu_total = 0
        self._last_rx_bytes = 0
        self._last_tx_bytes = 0

    def sample(self) -> Dict[str, Optional[float]]:
        """Return a flat snapshot of CPU and network activity.

        Keys:

        ``cpu_percent``
            System-wide CPU utilisation in percent, or ``None`` before a
            baseline exists.
        ``rx_rate`` / ``tx_rate``
            Bytes per second received/sent across non-loopback interfaces,
            or ``None`` before a baseline exists.
        ``rx_bytes`` / ``tx_bytes``
            Cumulative bytes received/sent across non-loopback interfaces.
        """
        with self._lock:
            now = self._clock()
            cpu_busy, cpu_total = _read_cpu_times(self._proc_stat)
            rx_bytes, tx_bytes = _read_net_bytes(self._proc_net_dev)

            if not self._have_baseline:
                cpu_percent = None
                rx_rate = None
                tx_rate = None
            else:
                elapsed = now - self._last_time
                if elapsed > 0.0:
                    cpu_percent = _cpu_percent(
                        cpu_busy,
                        cpu_total,
                        self._last_cpu_busy,
                        self._last_cpu_total,
                    )
                else:
                    cpu_percent = 0.0
                rx_rate = _rate(rx_bytes, self._last_rx_bytes, elapsed)
                tx_rate = _rate(tx_bytes, self._last_tx_bytes, elapsed)

            self._have_baseline = True
            self._last_time = now
            self._last_cpu_busy = cpu_busy
            self._last_cpu_total = cpu_total
            self._last_rx_bytes = rx_bytes
            self._last_tx_bytes = tx_bytes

            return {
                "cpu_percent": cpu_percent,
                "rx_rate": rx_rate,
                "tx_rate": tx_rate,
                "rx_bytes": rx_bytes,
                "tx_bytes": tx_bytes,
            }


def _read_cpu_times(path: str):
    """Return ``(busy_jiffies, total_jiffies)`` from the aggregate cpu line."""
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            if not line.startswith("cpu "):
                continue
            fields = line.split()[1:]
            try:
                values = [int(field) for field in fields]
            except ValueError as exc:
                raise RuntimeError("malformed cpu line in %s" % path) from exc
            if len(values) <= _CPU_IDLE_INDEX:
                raise RuntimeError("short cpu line in %s" % path)
            # Ignore guest/guest_nice so they are not counted twice.
            counted = values[:_CPU_TIME_FIELDS]
            total = sum(counted)
            idle = counted[_CPU_IDLE_INDEX]
            if len(counted) > _CPU_IOWAIT_INDEX:
                idle += counted[_CPU_IOWAIT_INDEX]
            return max(0, total - idle), total
    raise RuntimeError("no aggregate cpu line found in %s" % path)


def _read_net_bytes(path: str):
    """Return cumulative ``(rx_bytes, tx_bytes)`` for non-loopback interfaces."""
    rx_total = 0
    tx_total = 0
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            if ":" not in line:
                continue  # header lines
            name, _, data = line.partition(":")
            if name.strip() == LOOPBACK_INTERFACE:
                continue
            fields = data.split()
            if len(fields) <= _TX_BYTES_INDEX:
                continue  # truncated or malformed row
            rx_total += int(fields[_RX_BYTES_INDEX])
            tx_total += int(fields[_TX_BYTES_INDEX])
    return rx_total, tx_total


def _rate(current: int, previous: int, elapsed: float) -> float:
    """Bytes per second between two cumulative readings."""
    if elapsed <= 0.0 or current < previous:
        # Counters can move backwards when an interface is removed/reset; the
        # new reading still becomes the baseline for the next interval.
        return 0.0
    return (current - previous) / elapsed


def _cpu_percent(
    busy: int, total: int, previous_busy: int, previous_total: int
) -> float:
    """CPU utilisation in percent between two cumulative readings."""
    total_delta = total - previous_total
    busy_delta = busy - previous_busy
    if total_delta <= 0 or busy_delta < 0:
        return 0.0
    percent = 100.0 * busy_delta / total_delta
    return max(0.0, min(100.0, percent))
