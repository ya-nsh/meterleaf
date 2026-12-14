"""Tests for the Meterleaf event log."""

from __future__ import annotations

import csv
from dataclasses import is_dataclass
from datetime import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import eventlog  # noqa: E402


GIB = 1024 ** 3


def sample_metrics(
    *,
    cpu=12.5,
    ram_used=4 * GIB,
    ram_total=8 * GIB,
    disk_used=100 * GIB,
    disk_total=200 * GIB,
    swap_used=0,
    swap_total=2 * GIB,
    rx_rate=1024.0,
    tx_rate=2048.0,
):
    return {
        "cpu_percent": cpu,
        "rx_rate": rx_rate,
        "tx_rate": tx_rate,
        "rx_bytes": 10000,
        "tx_bytes": 20000,
        "ram_total": ram_total,
        "ram_available": ram_total - ram_used,
        "ram_used": ram_used,
        "swap_total": swap_total,
        "swap_used": swap_used,
        "disk_total": disk_total,
        "disk_available": disk_total - disk_used,
        "disk_used": disk_used,
        "uptime_seconds": 500,
    }


class FakeClock:
    def __init__(self, moment=None):
        self.moment = moment or datetime(2026, 12, 14, 9, 5, 7)

    def __call__(self):
        return self.moment


class AddTests(unittest.TestCase):
    def test_add_creates_dataclass_entry_with_expected_fields(self):
        log = eventlog.EventLog(clock=FakeClock())

        entry = log.add("Warning", "CPU", "usage high")

        self.assertTrue(is_dataclass(entry))
        self.assertIs(log.entries[0], entry)
        self.assertEqual(entry.time, "09:05:07")
        self.assertEqual(entry.level, "Warning")
        self.assertEqual(entry.source, "CPU")
        self.assertEqual(entry.message, "usage high")
        self.assertEqual(entry.timestamp, "2026-12-14T09:05:07")
        self.assertEqual(datetime.fromisoformat(entry.timestamp), datetime(2026, 12, 14, 9, 5, 7))

    def test_entries_are_newest_first(self):
        log = eventlog.EventLog(clock=FakeClock())
        log.add("Info", "App", "first")
        log.add("Error", "App", "second")

        self.assertEqual([entry.message for entry in log.entries], ["second", "first"])

    def test_level_is_normalized_and_invalid_level_rejected(self):
        log = eventlog.EventLog(clock=FakeClock())
        entry = log.add("info", "App", "hello")
        self.assertEqual(entry.level, "Info")

        with self.assertRaises(ValueError):
            log.add("Debug", "App", "nope")
        self.assertEqual(len(log.entries), 1)

    def test_maxlen_is_1000(self):
        log = eventlog.EventLog(clock=FakeClock())
        for index in range(1050):
            log.add("Info", "App", f"message {index}")

        self.assertEqual(log.entries.maxlen, 1000)
        self.assertEqual(len(log.entries), 1000)
        self.assertEqual(log.entries[0].message, "message 1049")
        self.assertEqual(log.entries[-1].message, "message 50")


class ObserveSummaryTests(unittest.TestCase):
    def test_summary_on_first_and_every_tenth_observation(self):
        log = eventlog.EventLog(clock=FakeClock())
        data = sample_metrics()

        for _ in range(31):
            log.observe(data)

        summaries = [e for e in log.entries if e.source == "Sample"]
        self.assertEqual(len(summaries), 4)
        self.assertTrue(all(e.level == "Info" for e in summaries))
        self.assertTrue(all("CPU 12.5%" in e.message for e in summaries))

    def test_summary_is_compact_and_contains_all_resources(self):
        log = eventlog.EventLog(clock=FakeClock())
        log.observe(sample_metrics())

        summary = log.entries[0]
        self.assertEqual(summary.source, "Sample")
        self.assertIn("CPU 12.5%", summary.message)
        self.assertIn("RAM 4.0 GiB/8.0 GiB (50.0%)", summary.message)
        self.assertIn("Storage 100.0 GiB/200.0 GiB (50.0%)", summary.message)
        self.assertIn("Swap 0 B/2.0 GiB (0.0%)", summary.message)
        self.assertIn("RX 1.0 KiB/s", summary.message)
        self.assertIn("TX 2.0 KiB/s", summary.message)
        self.assertNotIn("\n", summary.message)

    def test_summary_handles_missing_values_and_first_sample_none(self):
        log = eventlog.EventLog(clock=FakeClock())
        log.observe({"cpu_percent": None, "rx_rate": None, "tx_rate": None})

        message = log.entries[0].message
        self.assertIn("CPU n/a", message)
        self.assertIn("RX n/a", message)
        self.assertIn("TX n/a", message)
        self.assertIn("RAM n/a", message)


class PressureTests(unittest.TestCase):
    def warnings(self, log, source=None):
        return [
            e for e in log.entries
            if e.level == "Warning" and (source is None or e.source == source)
        ]

    def recoveries(self, log, source=None):
        return [
            e for e in log.entries
            if e.level == "Info" and e.source != "Sample"
            and (source is None or e.source == source)
        ]

    def test_cpu_warning_once_and_recovery_with_hysteresis(self):
        log = eventlog.EventLog(clock=FakeClock())

        # 90% warns.
        log.observe(sample_metrics(cpu=90.0))
        self.assertEqual(len(self.warnings(log, "CPU")), 1)

        # Still high: no duplicate warning.
        log.observe(sample_metrics(cpu=95.0))
        log.observe(sample_metrics(cpu=90.0))
        self.assertEqual(len(self.warnings(log, "CPU")), 1)

        # Inside the hysteresis band (75..85): stays active, no recovery.
        log.observe(sample_metrics(cpu=80.0))
        self.assertEqual(len(self.recoveries(log, "CPU")), 0)

        # At/below clear threshold: recovers once.
        log.observe(sample_metrics(cpu=70.0))
        self.assertEqual(len(self.recoveries(log, "CPU")), 1)
        log.observe(sample_metrics(cpu=50.0))
        self.assertEqual(len(self.recoveries(log, "CPU")), 1)

        # Can warn again after a new crossing.
        log.observe(sample_metrics(cpu=86.0))
        self.assertEqual(len(self.warnings(log, "CPU")), 2)

    def test_all_resources_warn_and_recover_independently(self):
        log = eventlog.EventLog(clock=FakeClock())
        high = sample_metrics(
            cpu=99.0,
            ram_used=7.5 * GIB,
            ram_total=8 * GIB,
            disk_used=95 * GIB,
            disk_total=100 * GIB,
            swap_used=1.9 * GIB,
            swap_total=2 * GIB,
        )
        log.observe(high)
        self.assertEqual(
            {e.source for e in self.warnings(log)},
            {"CPU", "RAM", "Storage", "Swap"},
        )
        self.assertEqual(len(self.warnings(log)), 4)

        # Still high: no repeated messages.
        log.observe(high)
        log.observe(high)
        self.assertEqual(len(self.warnings(log)), 4)

        low = sample_metrics(
            cpu=10.0,
            ram_used=2 * GIB,
            ram_total=8 * GIB,
            disk_used=50 * GIB,
            disk_total=100 * GIB,
            swap_used=0,
            swap_total=2 * GIB,
        )
        log.observe(low)
        self.assertEqual(len(self.recoveries(log)), 4)
        self.assertEqual(
            {e.source for e in self.recoveries(log)},
            {"CPU", "RAM", "Storage", "Swap"},
        )

    def test_zero_total_swap_and_missing_metrics_do_not_warn(self):
        log = eventlog.EventLog(clock=FakeClock())
        log.observe(sample_metrics(cpu=None, swap_used=0, swap_total=0))
        self.assertEqual(self.warnings(log), [])

        log.observe({})
        self.assertEqual(self.warnings(log), [])


class ExportCsvTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.path = os.path.join(self._tmpdir.name, "events.csv")

    def test_export_round_trips_header_and_rows(self):
        log = eventlog.EventLog(clock=FakeClock())
        log.add("Info", "App", "plain")
        log.add("Error", "App", 'comma, "quote"\nnewline')

        count = eventlog.export_csv(self.path, log.entries)
        self.assertEqual(count, 2)

        with open(self.path, "r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))

        self.assertEqual(
            rows[0], ["time", "level", "source", "message", "timestamp"]
        )
        self.assertEqual(len(rows), 3)
        # Newest first: the multiline entry comes first.
        self.assertEqual(rows[1][3], 'comma, "quote"\nnewline')
        self.assertEqual(rows[1][1], "Error")
        self.assertEqual(rows[2][1], "Info")

    def test_formula_injection_is_neutralised(self):
        log = eventlog.EventLog(clock=FakeClock())
        dangerous = ["=1+1", "+cmd", "-2+3", "@SUM(A1)", " =HYPERLINK()"]
        for value in dangerous:
            log.add("Warning", "App", value)

        eventlog.export_csv(self.path, log.entries)

        with open(self.path, "r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))

        for row, original in zip(rows[1:], reversed(dangerous)):
            self.assertEqual(row[3], "'" + original)

    def test_export_empty_log_has_header(self):
        eventlog.export_csv(self.path, [])
        with open(self.path, "r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(
            rows, [["time", "level", "source", "message", "timestamp"]]
        )


if __name__ == "__main__":
    unittest.main()
