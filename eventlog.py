"""In-memory event log for the Meterleaf GTK monitor.

The module is independent of GTK and uses only the Python standard library.
:class:`EventLog` keeps a bounded, newest-first list of :class:`LogEntry`
records, produces periodic sample summaries, and reports resource pressure
with hysteresis so warnings are neither repeated nor flapping.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import csv

__all__ = ["EventLog", "LogEntry", "export_csv"]

MAX_ENTRIES = 1000
SUMMARY_INTERVAL = 10

LEVELS = ("Info", "Warning", "Error")

# Pressure thresholds are percentages.  A warning is raised at the *_WARN
# level and cleared only once usage falls to or below the *_CLEAR level.
# Keeping a gap between the two prevents warnings from flapping around a
# single threshold.
CPU_WARN = 85.0
CPU_CLEAR = 75.0
RAM_WARN = 85.0
RAM_CLEAR = 75.0
STORAGE_WARN = 90.0
STORAGE_CLEAR = 80.0
SWAP_WARN = 80.0
SWAP_CLEAR = 70.0


@dataclass(frozen=True)
class LogEntry:
    """A single event log record."""

    time: str
    level: str
    source: str
    message: str
    timestamp: str
    preview: str = ""


def _format_bytes(value):
    """Format a byte count compactly using binary units."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if number < 0:
        number = 0.0
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if number < 1024.0 or unit == "PiB":
            if unit == "B":
                return f"{number:.0f} B"
            return f"{number:.1f} {unit}"
        number /= 1024.0
    return f"{number:.1f} PiB"


def _ratio_percent(used, total):
    """Return a clamped percentage, or None when total is unusable."""
    try:
        used = float(used)
        total = float(total)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    percent = 100.0 * used / total
    return max(0.0, min(100.0, percent))


def _clamp_percent(value):
    if value is None:
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(100.0, percent))


def _size_pair(used, total):
    """Format ``used/total (percent)`` for a resource summary."""
    percent = _ratio_percent(used, total)
    if percent is None:
        return "n/a"
    return (
        f"{_format_bytes(used)}/{_format_bytes(total)} "
        f"({percent:.1f}%)"
    )


def _format_rate(value):
    if value is None:
        return "n/a"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if value < 0:
        value = 0.0
    return f"{_format_bytes(value)}/s"


def _csv_safe(value):
    """Neutralise spreadsheet formula injection in a CSV cell."""
    text = "" if value is None else str(value)
    if not text:
        return text
    stripped = text.lstrip()
    if text[0] in "=+-@\t\r\n" or stripped[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


class EventLog:
    """Bounded, newest-first event log with pressure monitoring."""

    def __init__(self, *, clock=None):
        self.entries = deque(maxlen=MAX_ENTRIES)
        self._clock = clock or datetime.now
        self._observations = 0
        self._pressure = {
            "CPU": False,
            "RAM": False,
            "Storage": False,
            "Swap": False,
        }

    def _now(self):
        moment = self._clock()
        if moment.tzinfo is not None:
            moment = moment.astimezone()
        return moment

    def add(self, level, source, message, preview=""):
        """Append an entry and return it.

        ``level`` must be one of ``Info``, ``Warning`` or ``Error``
        (case-insensitive).
        """
        normalized = str(level).strip().capitalize()
        if normalized not in LEVELS:
            raise ValueError(f"invalid log level: {level!r}")
        now = self._now()
        entry = LogEntry(
            time=now.strftime("%H:%M:%S"),
            level=normalized,
            source=str(source),
            message=str(message),
            timestamp=now.isoformat(timespec="seconds"),
            preview=preview,
        )
        self.entries.appendleft(entry)
        return entry

    def observe(self, data):
        """Inspect one merged metrics/activity sample.

        Emits a compact summary on the first observation and every
        :data:`SUMMARY_INTERVAL` observations thereafter, then checks CPU,
        RAM, storage and swap for pressure with hysteresis.
        """
        self._observations += 1
        if (self._observations - 1) % SUMMARY_INTERVAL == 0:
            sample = data or {}
            cpu = _clamp_percent(sample.get("cpu_percent"))
            parts = ["CPU n/a" if cpu is None else f"CPU {cpu:.1f}%"]
            for name, key in [("RAM", "ram"), ("Storage", "disk"), ("Swap", "swap")]:
                pct = _ratio_percent(sample.get(key + "_used"), sample.get(key + "_total"))
                if pct is not None:
                    parts.append(f"{name} {pct:.1f}%")
            parts.extend(["↓ " + _format_rate(sample.get("rx_rate")),
                          "↑ " + _format_rate(sample.get("tx_rate"))])
            self.add("Info", "Sample", self._summary(sample), "  ·  ".join(parts))

        data = data or {}

        cpu = _clamp_percent(data.get("cpu_percent"))
        self._check("CPU", cpu, CPU_WARN, CPU_CLEAR)

        ram_used = data.get("ram_used")
        if ram_used is None and "ram_total" in data:
            try:
                ram_used = float(data["ram_total"]) - float(
                    data.get("ram_available", 0)
                )
            except (TypeError, ValueError):
                ram_used = None
        self._check(
            "RAM",
            _ratio_percent(ram_used, data.get("ram_total")),
            RAM_WARN,
            RAM_CLEAR,
        )

        disk_used = data.get("disk_used")
        if disk_used is None and "disk_total" in data:
            try:
                disk_used = float(data["disk_total"]) - float(
                    data.get("disk_available", 0)
                )
            except (TypeError, ValueError):
                disk_used = None
        self._check(
            "Storage",
            _ratio_percent(disk_used, data.get("disk_total")),
            STORAGE_WARN,
            STORAGE_CLEAR,
        )

        self._check(
            "Swap",
            _ratio_percent(data.get("swap_used"), data.get("swap_total")),
            SWAP_WARN,
            SWAP_CLEAR,
        )

    def _summary(self, data):
        cpu = _clamp_percent(data.get("cpu_percent"))
        cpu_text = "n/a" if cpu is None else f"{cpu:.1f}%"
        parts = [
            f"CPU {cpu_text}",
            "RAM " + _size_pair(data.get("ram_used"), data.get("ram_total")),
            "Storage "
            + _size_pair(data.get("disk_used"), data.get("disk_total")),
            "Swap " + _size_pair(data.get("swap_used"), data.get("swap_total")),
            "RX " + _format_rate(data.get("rx_rate")),
            "TX " + _format_rate(data.get("tx_rate")),
        ]
        return " | ".join(parts)

    def _check(self, name, percent, warn_at, clear_at):
        if percent is None:
            return
        active = self._pressure[name]
        if not active and percent >= warn_at:
            self._pressure[name] = True
            self.add(
                "Warning",
                name,
                f"{name} usage high: {percent:.1f}% "
                f"(threshold {warn_at:.0f}%)",
            )
        elif active and percent <= clear_at:
            self._pressure[name] = False
            self.add(
                "Info",
                name,
                f"{name} usage recovered: {percent:.1f}% "
                f"(below {clear_at:.0f}%)",
            )


def export_csv(path, entries):
    """Write log entries to ``path`` as safe, RFC-style CSV.

    Cells that could be interpreted as spreadsheet formulas are prefixed
    with a single quote, and the CSV writer handles quoting of commas,
    quotes and newlines.  Returns the number of entries written.
    """
    fields = ("time", "level", "source", "message", "timestamp")
    count = 0
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(fields)
        for entry in entries:
            writer.writerow(
                [_csv_safe(getattr(entry, field, "")) for field in fields]
            )
            count += 1
    return count
