"""System metrics collection for the Meterleaf GTK utility.

The public entry point is :func:`snapshot`, which returns a flat dictionary of
integer byte counts plus the system uptime.  Linux ``/proc`` is used for
memory, swap and uptime data, and ``statvfs(3)`` for filesystem usage.
"""

from __future__ import annotations

import os

__all__ = ["snapshot"]

MEMINFO_PATH = "/proc/meminfo"
UPTIME_PATH = "/proc/uptime"

_KIB = 1024


def _read_text(path):
    """Read a small procfs file as text."""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _parse_meminfo(text):
    """Parse ``/proc/meminfo`` into a ``{name: value_in_kib}`` mapping."""
    values = {}
    for line in text.splitlines():
        key, separator, rest = line.partition(":")
        if not separator:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            values[key.strip()] = int(parts[0])
        except ValueError:
            # Ignore malformed/unknown lines rather than failing the snapshot.
            continue
    return values


def _read_meminfo():
    """Return ``(ram_total, ram_available, swap_total, swap_free)`` in bytes."""
    fields = _parse_meminfo(_read_text(MEMINFO_PATH))

    def kib(name):
        return max(0, fields.get(name, 0)) * _KIB

    ram_total = kib("MemTotal")
    if "MemAvailable" in fields:
        ram_available = kib("MemAvailable")
    else:
        # Kernels before 3.14 lack MemAvailable.  Approximate it the way the
        # kernel documents: free memory plus reclaimable page cache/slab.
        ram_available = (
            kib("MemFree")
            + kib("Buffers")
            + kib("Cached")
            + kib("SReclaimable")
            - kib("Shmem")
        )
    ram_available = max(0, min(ram_available, ram_total))

    swap_total = kib("SwapTotal")
    swap_free = min(kib("SwapFree"), swap_total)
    return ram_total, ram_available, swap_total, swap_free


def _disk_usage(path):
    """Return ``(total, available, used)`` bytes for the filesystem at path.

    ``f_bfree`` counts blocks reserved for root while ``f_bavail`` excludes
    them.  Used space is therefore derived from ``f_bfree`` so that reserved
    blocks are reported as neither used nor available.
    """
    stat = os.statvfs(path)
    block_size = stat.f_frsize or stat.f_bsize or 1
    total = max(0, stat.f_blocks) * block_size
    free = max(0, stat.f_bfree) * block_size
    available = max(0, stat.f_bavail) * block_size

    # Reserved space means available normally cannot exceed free, but guard
    # against inconsistent filesystems so used + available <= total holds.
    used = max(0, total - free)
    available = min(available, max(0, total - used))
    return total, available, used


def _uptime_seconds():
    """Return whole seconds since boot from ``/proc/uptime``."""
    try:
        return max(0, int(float(_read_text(UPTIME_PATH).split()[0])))
    except (OSError, ValueError, IndexError):
        return 0


def snapshot(path="/"):
    """Collect a flat snapshot of memory, swap, disk and uptime metrics.

    :param path: Mount point whose filesystem usage should be measured.
    :returns: A dict of integer values: ``ram_total``, ``ram_available``,
        ``ram_used``, ``swap_total``, ``swap_used``, ``disk_total``,
        ``disk_available``, ``disk_used`` and ``uptime_seconds``.
    """
    ram_total, ram_available, swap_total, swap_free = _read_meminfo()
    disk_total, disk_available, disk_used = _disk_usage(path)

    values = {
        "ram_total": ram_total,
        "ram_available": ram_available,
        "ram_used": max(0, ram_total - ram_available),
        "swap_total": swap_total,
        "swap_used": max(0, swap_total - swap_free),
        "disk_total": disk_total,
        "disk_available": disk_available,
        "disk_used": disk_used,
        "uptime_seconds": _uptime_seconds(),
    }
    return {key: int(value) for key, value in values.items()}
