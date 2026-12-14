"""Tests for activity.Sampler using synthetic /proc snapshots."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import activity  # noqa: E402


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def write_stat(path, user, nice, system, idle, iowait=0, irq=0, softirq=0, steal=0):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            "cpu  %d %d %d %d %d %d %d %d\n"
            "cpu0 1 1 1 1 1 1 1 1\n"
            "intr 0\n"
            % (user, nice, system, idle, iowait, irq, softirq, steal)
        )


def write_net(path, interfaces):
    """interfaces maps name -> (rx_bytes, tx_bytes)."""
    lines = [
        "Inter-|   Receive                                                |  Transmit\n",
        " face |bytes    packets errs drop fifo frame compressed multicast|"
        "bytes    packets errs drop fifo colls carrier compressed\n",
    ]
    for name, (rx_bytes, tx_bytes) in interfaces.items():
        lines.append(
            " %s: %d 10 0 0 0 0 0 0 %d 10 0 0 0 0 0 0\n"
            % (name, rx_bytes, tx_bytes)
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("".join(lines))


class SamplerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.stat_path = os.path.join(self._tmpdir.name, "stat")
        self.net_path = os.path.join(self._tmpdir.name, "net_dev")
        self.clock = FakeClock()

    def sampler(self):
        return activity.Sampler(
            proc_stat=self.stat_path,
            proc_net_dev=self.net_path,
            clock=self.clock,
        )

    def prime(self, sampler, cpu=(100, 0, 100, 800), interfaces=None):
        write_stat(self.stat_path, *cpu)
        write_net(
            self.net_path,
            {"lo": (999, 999), "eth0": (1000, 2000)}
            if interfaces is None
            else interfaces,
        )
        return sampler.sample()


class FirstSampleTests(SamplerTestCase):
    def test_rates_are_none_and_counters_are_ints(self):
        write_stat(self.stat_path, 100, 0, 100, 800)
        write_net(self.net_path, {"lo": (999, 999), "eth0": (1000, 2000)})

        result = self.sampler().sample()

        self.assertIsNone(result["cpu_percent"])
        self.assertIsNone(result["rx_rate"])
        self.assertIsNone(result["tx_rate"])
        self.assertEqual(result["rx_bytes"], 1000)
        self.assertEqual(result["tx_bytes"], 2000)
        self.assertIsInstance(result["rx_bytes"], int)
        self.assertIsInstance(result["tx_bytes"], int)

    def test_returns_exactly_the_expected_keys(self):
        write_stat(self.stat_path, 100, 0, 100, 800)
        write_net(self.net_path, {"eth0": (1, 2)})
        result = self.sampler().sample()
        self.assertEqual(
            set(result),
            {"cpu_percent", "rx_rate", "tx_rate", "rx_bytes", "tx_bytes"},
        )

    def test_loopback_is_excluded(self):
        write_stat(self.stat_path, 100, 0, 100, 800)
        write_net(
            self.net_path,
            {"lo": (5000, 6000), "eth0": (10, 20), "wlan0": (30, 40)},
        )
        result = self.sampler().sample()
        self.assertEqual(result["rx_bytes"], 40)
        self.assertEqual(result["tx_bytes"], 60)


class RateTests(SamplerTestCase):
    def test_second_sample_reports_cpu_percent_and_byte_rates(self):
        sampler = self.sampler()
        self.prime(sampler)

        # 400 new jiffies of which 200 are busy (no iowait): 50% CPU.
        write_stat(self.stat_path, 200, 0, 200, 1000)
        write_net(self.net_path, {"eth0": (3000, 4000)})
        self.clock.advance(2.0)

        result = sampler.sample()

        self.assertAlmostEqual(result["cpu_percent"], 50.0)
        self.assertAlmostEqual(result["rx_rate"], 1000.0)
        self.assertAlmostEqual(result["tx_rate"], 1000.0)
        self.assertIsInstance(result["cpu_percent"], float)
        self.assertIsInstance(result["rx_rate"], float)
        self.assertIsInstance(result["tx_rate"], float)
        self.assertEqual(result["rx_bytes"], 3000)
        self.assertEqual(result["tx_bytes"], 4000)

    def test_iowait_counts_as_idle(self):
        sampler = self.sampler()
        self.prime(sampler, cpu=(100, 0, 100, 800, 0))

        # 100 busy, 100 idle, 400 iowait: 20% CPU.
        write_stat(self.stat_path, 150, 0, 150, 800, 400)
        write_net(self.net_path, {"eth0": (1000, 2000)})
        self.clock.advance(1.0)

        self.assertAlmostEqual(sampler.sample()["cpu_percent"], 20.0)

    def test_rates_pool_all_non_loopback_interfaces(self):
        sampler = self.sampler()
        self.prime(
            sampler,
            interfaces={"lo": (100, 100), "eth0": (1000, 2000), "wlan0": (50, 60)},
        )

        write_net(
            self.net_path,
            {"lo": (999, 999), "eth0": (2000, 4000), "wlan0": (150, 160)},
        )
        self.clock.advance(1.0)

        result = sampler.sample()
        self.assertAlmostEqual(result["rx_rate"], 1100.0)
        self.assertAlmostEqual(result["tx_rate"], 2100.0)
        self.assertEqual(result["rx_bytes"], 2150)
        self.assertEqual(result["tx_bytes"], 4160)


class CounterResetTests(SamplerTestCase):
    def test_network_counters_falling_yield_zero_rate_and_new_baseline(self):
        sampler = self.sampler()
        self.prime(sampler)

        write_net(self.net_path, {"eth0": (500, 1000)})
        self.clock.advance(1.0)
        reset = sampler.sample()
        self.assertEqual(reset["rx_rate"], 0.0)
        self.assertEqual(reset["tx_rate"], 0.0)
        self.assertEqual(reset["rx_bytes"], 500)
        self.assertEqual(reset["tx_bytes"], 1000)

        write_net(self.net_path, {"eth0": (800, 1300)})
        self.clock.advance(1.0)
        recovered = sampler.sample()
        self.assertAlmostEqual(recovered["rx_rate"], 300.0)
        self.assertAlmostEqual(recovered["tx_rate"], 300.0)

    def test_cpu_counters_falling_yield_zero_percent_and_new_baseline(self):
        sampler = self.sampler()
        self.prime(sampler)

        # Total and busy both move backwards.
        write_stat(self.stat_path, 50, 0, 50, 400)
        write_net(self.net_path, {"eth0": (1000, 2000)})
        self.clock.advance(1.0)
        self.assertEqual(sampler.sample()["cpu_percent"], 0.0)

        # Baseline was refreshed, so the next interval is measured normally.
        write_stat(self.stat_path, 150, 0, 150, 600)
        self.clock.advance(1.0)
        self.assertAlmostEqual(sampler.sample()["cpu_percent"], 50.0)

    def test_zero_elapsed_interval_yields_zero_rates(self):
        sampler = self.sampler()
        self.prime(sampler)

        write_stat(self.stat_path, 200, 0, 200, 1000)
        write_net(self.net_path, {"eth0": (3000, 4000)})
        # Clock does not advance between calls.
        result = sampler.sample()

        self.assertEqual(result["cpu_percent"], 0.0)
        self.assertEqual(result["rx_rate"], 0.0)
        self.assertEqual(result["tx_rate"], 0.0)


class ParsingTests(SamplerTestCase):
    def test_ignores_malformed_and_truncated_net_lines(self):
        write_stat(self.stat_path, 100, 0, 100, 800)
        with open(self.net_path, "w", encoding="utf-8") as handle:
            handle.write(
                "Inter-|   Receive |  Transmit\n"
                " face |bytes ... |bytes ...\n"
                "eth0: 1000 1 0 0 0 0 0 0 2000 1 0 0 0 0 0 0\n"
                "broken: 5 6\n"
                "\n"
                "eth1: 10 1 0 0 0 0 0 0 20 1 0 0 0 0 0 0\n"
            )
        result = self.sampler().sample()
        self.assertEqual(result["rx_bytes"], 1010)
        self.assertEqual(result["tx_bytes"], 2020)

    def test_missing_aggregate_cpu_line_raises(self):
        with open(self.stat_path, "w", encoding="utf-8") as handle:
            handle.write("cpu0 1 2 3 4\nintr 0\n")
        write_net(self.net_path, {"eth0": (1, 2)})
        with self.assertRaises(RuntimeError):
            self.sampler().sample()


@unittest.skipUnless(
    os.path.exists("/proc/stat") and os.path.exists("/proc/net/dev"),
    "requires Linux /proc",
)
class RealProcTests(unittest.TestCase):
    def test_smoke(self):
        sampler = activity.Sampler()
        first = sampler.sample()
        second = sampler.sample()

        for key in ("cpu_percent", "rx_rate", "tx_rate"):
            self.assertIsNone(first[key])
            self.assertIsInstance(second[key], float)
            self.assertGreaterEqual(second[key], 0.0)
        self.assertLessEqual(second["cpu_percent"], 100.0)
        self.assertIsInstance(second["rx_bytes"], int)
        self.assertIsInstance(second["tx_bytes"], int)
        self.assertGreaterEqual(second["rx_bytes"], 0)
        self.assertGreaterEqual(second["tx_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
