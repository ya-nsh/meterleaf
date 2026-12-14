"""Read-only Linux process sampling from ``/proc``.

The public entry point is :class:`ProcessSampler`.  Its :meth:`sample` method
returns one dictionary per visible process with the process ID, command name,
resident memory, state and CPU usage.

Only small procfs files are read (``stat``, ``statm`` and ``comm``); process
command lines and environments are never opened.  CPU usage is expressed as a
percentage of one core, so a multi-threaded process can exceed 100%.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Dict, List, Optional, Tuple

__all__ = ["ProcessSampler"]

PROC_ROOT = "/proc"


def _sysconf(name: str, fallback: int) -> int:
    try:
        value = int(os.sysconf(name))
    except (AttributeError, OSError, ValueError):
        return fallback
    return value if value > 0 else fallback


PAGE_SIZE = _sysconf("SC_PAGE_SIZE", 4096)
CLOCK_TICKS = _sysconf("SC_CLK_TCK", 100)

# Linux task states from proc(5).  Older kernels used a few additional
# letters (W, K, P); map those too rather than exposing raw letters.
_STATE_NAMES = {
    "R": "Running",
    "S": "Sleeping",
    "D": "Disk sleep",
    "Z": "Zombie",
    "T": "Stopped",
    "t": "Tracing stop",
    "X": "Dead",
    "x": "Dead",
    "K": "Wakekill",
    "W": "Waking",
    "P": "Parked",
    "I": "Idle",
}

# Field offsets after the "(comm)" part of /proc/<pid>/stat.  Field 3 is at
# index 0, so utime (field 14) is at index 11 and starttime (field 22) at 19.
_STATE_INDEX = 0
_UTIME_INDEX = 11
_STIME_INDEX = 12
_STARTTIME_INDEX = 19
_RSS_INDEX = 21


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _read_comm(path: str) -> str:
    with open(path, "rb") as handle:
        data = handle.read()
    # procfs terminates comm with a single newline.  Remove only that
    # terminator: spaces, parentheses and embedded newlines are part of the
    # name and must be preserved.
    if data.endswith(b"\n"):
        data = data[:-1]
    return data.decode("utf-8", "replace")


def _parse_stat(text: str) -> Dict[str, object]:
    """Parse the fields needed from ``/proc/<pid>/stat``.

    The command name is enclosed in parentheses and may itself contain spaces,
    parentheses or newlines.  The final ``)`` is always the delimiter because
    the remaining fields are numeric or single-letter values.
    """
    open_paren = text.find("(")
    close_paren = text.rfind(")")
    if open_paren < 0 or close_paren <= open_paren:
        raise ValueError("malformed stat data")

    pid_text = text[:open_paren].strip()
    try:
        int(pid_text)
    except ValueError as exc:
        raise ValueError("malformed pid in stat data") from exc

    fields = text[close_paren + 1 :].split()
    if len(fields) <= _STARTTIME_INDEX:
        raise ValueError("truncated stat data")

    try:
        state = fields[_STATE_INDEX]
        utime = int(fields[_UTIME_INDEX])
        stime = int(fields[_STIME_INDEX])
        starttime = int(fields[_STARTTIME_INDEX])
        rss_pages = int(fields[_RSS_INDEX]) if len(fields) > _RSS_INDEX else 0
    except ValueError as exc:
        raise ValueError("malformed numeric field in stat data") from exc

    if not state or utime < 0 or stime < 0 or starttime < 0:
        raise ValueError("invalid stat field")

    return {
        "comm": text[open_paren + 1 : close_paren],
        "state": state[0],
        "ticks": utime + stime,
        "starttime": starttime,
        "rss_pages": max(0, rss_pages),
    }


def _parse_statm_rss(text: str, page_size: int) -> int:
    fields = text.split()
    if len(fields) < 2:
        raise ValueError("malformed statm data")
    try:
        resident_pages = int(fields[1])
    except ValueError as exc:
        raise ValueError("malformed resident field in statm data") from exc
    return max(0, resident_pages) * page_size


def _state_name(letter: str) -> str:
    return _STATE_NAMES.get(letter, "Unknown")


class ProcessSampler:
    """Sample visible Linux processes from a procfs root.

    :param proc_root: procfs mount point; defaults to :data:`PROC_ROOT`.
    :param clock: monotonic callable used to measure elapsed time.
    :param page_size: bytes per memory page; defaults to :data:`PAGE_SIZE`.
    :param clock_ticks: kernel clock ticks per second; defaults to
        :data:`CLOCK_TICKS`.

    The first reading for a process has ``cpu`` set to ``None`` because there
    is no previous counter value to compare against.  Later readings report
    CPU time used since the preceding sample as a percentage of one core.
    Processes are tracked by PID plus kernel start time so that a recycled PID
    is treated as a new process rather than inheriting the old baseline.

    Vanished, unreadable or malformed process entries are skipped for that
    sample; one troublesome process never prevents the others from being
    reported.
    """

    def __init__(
        self,
        proc_root: Optional[object] = None,
        clock=time.monotonic,
        page_size: Optional[int] = None,
        clock_ticks: Optional[int] = None,
    ) -> None:
        self._proc_root = os.fspath(PROC_ROOT if proc_root is None else proc_root)
        self._clock = clock
        self._page_size = int(PAGE_SIZE if page_size is None else page_size)
        self._clock_ticks = int(CLOCK_TICKS if clock_ticks is None else clock_ticks)
        if self._page_size <= 0:
            raise ValueError("page_size must be positive")
        if self._clock_ticks <= 0:
            raise ValueError("clock_ticks must be positive")

        self._lock = threading.Lock()
        self._have_sample = False
        self._last_time = 0.0
        # pid -> (starttime, cumulative_cpu_ticks)
        self._previous: Dict[int, Tuple[int, int]] = {}

    def sample(self) -> List[Dict[str, object]]:
        """Return a PID-sorted snapshot of processes currently visible."""
        with self._lock:
            now = self._clock()
            elapsed = now - self._last_time if self._have_sample else 0.0

            results: List[Dict[str, object]] = []
            current: Dict[int, Tuple[int, int]] = {}
            root = self._proc_root
            page_size = self._page_size
            clock_ticks = self._clock_ticks
            previous = self._previous

            with os.scandir(root) as entries:
                for entry in entries:
                    entry_name = entry.name
                    # Only canonical decimal PID directories are processes.
                    if not entry_name.isascii() or not entry_name.isdigit():
                        continue
                    pid = int(entry_name)
                    if pid <= 0:
                        continue

                    pid_dir = os.path.join(root, entry_name)
                    try:
                        stat = _parse_stat(
                            _read_text(os.path.join(pid_dir, "stat"))
                        )
                    except (OSError, ValueError):
                        # The process may have exited mid-scan, or the entry
                        # may be inaccessible or malformed.  Skip just it.
                        continue

                    try:
                        name = _read_comm(os.path.join(pid_dir, "comm"))
                    except OSError:
                        # /proc/<pid>/stat carries the same comm value, so a
                        # transient comm read failure is not fatal.
                        name = str(stat["comm"])

                    try:
                        rss = _parse_statm_rss(
                            _read_text(os.path.join(pid_dir, "statm")),
                            page_size,
                        )
                    except (OSError, ValueError):
                        # Fall back to the resident-pages field in stat.
                        rss = int(stat["rss_pages"]) * page_size

                    starttime = int(stat["starttime"])
                    ticks = int(stat["ticks"])
                    old = previous.get(pid)
                    if (
                        not self._have_sample
                        or old is None
                        or old[0] != starttime
                    ):
                        cpu: Optional[float] = None
                    elif elapsed <= 0.0:
                        cpu = 0.0
                    else:
                        delta = ticks - old[1]
                        if delta > 0:
                            cpu = (
                                float(delta)
                                * 100.0
                                / (float(clock_ticks) * float(elapsed))
                            )
                        else:
                            cpu = 0.0

                    current[pid] = (starttime, ticks)
                    results.append(
                        {
                            "pid": pid,
                            "name": name,
                            "rss": int(rss),
                            "cpu": cpu,
                            "state": _state_name(str(stat["state"])),
                        }
                    )

            results.sort(key=lambda item: int(item["pid"]))
            self._previous = current
            self._last_time = now
            self._have_sample = True
            return results
