"""Tests for the Meterleaf metrics backend."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metrics  # noqa: E402


EXPECTED_KEYS = {
    "ram_total",
    "ram_available",
    "ram_used",
    "swap_total",
    "swap_used",
    "disk_total",
    "disk_available",
    "disk_used",
    "uptime_seconds",
}


class SnapshotTestCase(unittest.TestCase):
    def setUp(self):
        self._tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tempdir.cleanup)

    def write_proc(self, name, contents):
        path = os.path.join(self._tempdir.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(contents)
        return path

    def fake_statvfs(self, f_blocks=1000, f_bfree=400, f_bavail=300, block=4096):
        return SimpleNamespace(
            f_bsize=block,
            f_frsize=block,
            f_blocks=f_blocks,
            f_bfree=f_bfree,
            f_bavail=f_bavail,
        )

    def snapshot_with(self, meminfo, uptime="1234.75 4321.00", statvfs=None,
                      path="/mnt/test"):
        meminfo_path = self.write_proc("meminfo", meminfo)
        uptime_path = self.write_proc("uptime", uptime)
        statvfs = statvfs or self.fake_statvfs()
        with mock.patch.object(metrics, "MEMINFO_PATH", meminfo_path), \
                mock.patch.object(metrics, "UPTIME_PATH", uptime_path), \
                mock.patch.object(metrics.os, "statvfs", return_value=statvfs) as mocked:
            result = metrics.snapshot(path)
        return result, mocked

    def test_snapshot_on_real_system(self):
        result = metrics.snapshot("/")

        self.assertEqual(set(result), EXPECTED_KEYS)
        for key, value in result.items():
            self.assertIs(type(value), int, msg=key)
            self.assertGreaterEqual(value, 0, msg=key)

        self.assertEqual(result["ram_used"], result["ram_total"] - result["ram_available"])
        self.assertLessEqual(result["ram_used"], result["ram_total"])
        self.assertLessEqual(result["swap_used"], result["swap_total"])
        self.assertLessEqual(
            result["disk_used"] + result["disk_available"], result["disk_total"]
        )
        self.assertGreater(result["disk_total"], 0)

    def test_values_are_converted_from_kib_and_seconds(self):
        meminfo = (
            "MemTotal:       1000 kB\n"
            "MemAvailable:    400 kB\n"
            "SwapTotal:       200 kB\n"
            "SwapFree:        150 kB\n"
        )
        result, mocked = self.snapshot_with(meminfo)

        self.assertEqual(result["ram_total"], 1000 * 1024)
        self.assertEqual(result["ram_available"], 400 * 1024)
        self.assertEqual(result["ram_used"], 600 * 1024)
        self.assertEqual(result["swap_total"], 200 * 1024)
        self.assertEqual(result["swap_used"], 50 * 1024)
        self.assertEqual(result["uptime_seconds"], 1234)
        mocked.assert_called_once_with("/mnt/test")

    def test_missing_mem_available_falls_back_to_reclaimable_estimate(self):
        meminfo = (
            "MemTotal:       1000000 kB\n"
            "MemFree:         100000 kB\n"
            "Buffers:          20000 kB\n"
            "Cached:          300000 kB\n"
            "SReclaimable:     40000 kB\n"
            "Shmem:            10000 kB\n"
            "SwapTotal:            0 kB\n"
            "SwapFree:             0 kB\n"
        )
        result, _ = self.snapshot_with(meminfo)

        expected_available = (100000 + 20000 + 300000 + 40000 - 10000) * 1024
        self.assertEqual(result["ram_available"], expected_available)
        self.assertEqual(result["ram_used"], (1000000 - 450000) * 1024)

    def test_missing_optional_meminfo_fields_are_treated_as_zero(self):
        meminfo = "MemTotal: 1000 kB\n"
        result, _ = self.snapshot_with(meminfo)

        self.assertEqual(result["ram_total"], 1000 * 1024)
        self.assertEqual(result["ram_available"], 0)
        self.assertEqual(result["ram_used"], 1000 * 1024)
        self.assertEqual(result["swap_total"], 0)
        self.assertEqual(result["swap_used"], 0)

    def test_available_never_exceeds_total(self):
        meminfo = (
            "MemTotal: 1000 kB\n"
            "MemAvailable: 2000 kB\n"
            "SwapTotal: 100 kB\n"
            "SwapFree: 200 kB\n"
        )
        result, _ = self.snapshot_with(meminfo)

        self.assertEqual(result["ram_available"], result["ram_total"])
        self.assertEqual(result["ram_used"], 0)
        self.assertEqual(result["swap_used"], 0)

    def test_reserved_disk_blocks_are_neither_used_nor_available(self):
        # total 1000, root-free 400 (600 used), user-available 300:
        # 100 blocks are reserved and must fall outside both used and available.
        result, _ = self.snapshot_with("MemTotal: 1 kB\n")

        self.assertEqual(result["disk_total"], 1000 * 4096)
        self.assertEqual(result["disk_used"], 600 * 4096)
        self.assertEqual(result["disk_available"], 300 * 4096)
        self.assertLess(
            result["disk_used"] + result["disk_available"], result["disk_total"]
        )

    def test_disk_available_is_clamped_for_inconsistent_statvfs(self):
        statvfs = self.fake_statvfs(f_blocks=1000, f_bfree=800, f_bavail=900)
        result, _ = self.snapshot_with("MemTotal: 1 kB\n", statvfs=statvfs)

        self.assertEqual(result["disk_used"], 200 * 4096)
        self.assertEqual(result["disk_available"], 800 * 4096)
        self.assertEqual(
            result["disk_used"] + result["disk_available"], result["disk_total"]
        )

    def test_falls_back_to_block_size_when_frsize_is_zero(self):
        statvfs = self.fake_statvfs(block=1024)
        statvfs.f_frsize = 0
        result, _ = self.snapshot_with("MemTotal: 1 kB\n", statvfs=statvfs)

        self.assertEqual(result["disk_total"], 1000 * 1024)

    def test_malformed_meminfo_lines_are_ignored(self):
        meminfo = (
            "This is not meminfo\n"
            "\n"
            "MemTotal: not-a-number kB\n"
            "MemAvailable: 250 kB\n"
            "SwapTotal: 10 kB\n"
            "SwapFree: 2 kB\n"
        )
        result, _ = self.snapshot_with(meminfo)

        self.assertEqual(result["ram_total"], 0)
        self.assertEqual(result["ram_available"], 0)
        self.assertEqual(result["swap_used"], 8 * 1024)

    def test_missing_uptime_file_yields_zero(self):
        meminfo_path = self.write_proc("meminfo", "MemTotal: 1 kB\n")
        missing_uptime = os.path.join(self._tempdir.name, "missing-uptime")
        with mock.patch.object(metrics, "MEMINFO_PATH", meminfo_path), \
                mock.patch.object(metrics, "UPTIME_PATH", missing_uptime), \
                mock.patch.object(metrics.os, "statvfs", return_value=self.fake_statvfs()):
            result = metrics.snapshot("/")

        self.assertEqual(result["uptime_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
