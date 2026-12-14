"""Tests for processes.ProcessSampler using synthetic /proc trees."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import processes  # noqa: E402


EXPECTED_KEYS = {"pid", "name", "rss", "cpu", "state"}


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def stat_text(
    pid,
    comm="proc",
    state="S",
    utime=0,
    stime=0,
    starttime=100,
    rss_pages=0,
):
    """Build a realistic /proc/<pid>/stat line."""
    after_state = [
        1, 1, 0, 0, 0, 0,  # ppid, pgrp, session, tty_nr, tpgid, flags
        0, 0, 0, 0,        # minflt, cminflt, majflt, cmajflt
        utime, stime,      # utime, stime
        0, 0,              # cutime, cstime
        20, 0, 1, 0,       # priority, nice, num_threads, itrealvalue
        starttime,         # starttime
        4096, rss_pages,   # vsize, rss
    ]
    after_state.extend([0] * 28)
    return "%d (%s) %s %s\n" % (
        pid,
        comm,
        state,
        " ".join(str(value) for value in after_state),
    )


class ProcessSamplerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = self._tmpdir.name
        self.clock = FakeClock(100.0)

    def add_process(
        self,
        pid,
        comm="proc",
        stat_comm=None,
        state="S",
        utime=0,
        stime=0,
        starttime=100,
        rss_pages=4,
        stat_rss_pages=None,
        comm_bytes=None,
        write_comm=True,
        write_statm=True,
        write_stat=True,
    ):
        pid_dir = os.path.join(self.root, str(pid))
        os.makedirs(pid_dir, exist_ok=True)
        if write_stat:
            with open(os.path.join(pid_dir, "stat"), "w", encoding="utf-8") as handle:
                handle.write(
                    stat_text(
                        pid,
                        comm=comm if stat_comm is None else stat_comm,
                        state=state,
                        utime=utime,
                        stime=stime,
                        starttime=starttime,
                        rss_pages=rss_pages if stat_rss_pages is None else stat_rss_pages,
                    )
                )
        if write_statm:
            with open(os.path.join(pid_dir, "statm"), "w", encoding="utf-8") as handle:
                handle.write("100 %d 10 0 0 0 0\n" % rss_pages)
        if write_comm:
            path = os.path.join(pid_dir, "comm")
            if comm_bytes is None:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(comm + "\n")
            else:
                with open(path, "wb") as handle:
                    handle.write(comm_bytes)
        return pid_dir

    def sampler(self, **kwargs):
        kwargs.setdefault("proc_root", self.root)
        kwargs.setdefault("clock", self.clock)
        kwargs.setdefault("page_size", 4096)
        kwargs.setdefault("clock_ticks", 100)
        return processes.ProcessSampler(**kwargs)

    @staticmethod
    def by_pid(sample):
        return {item["pid"]: item for item in sample}


class FirstSampleTests(ProcessSamplerTestCase):
    def test_returns_expected_shape_types_and_values(self):
        self.add_process(
            321,
            comm="worker (pool)",
            utime=30,
            stime=20,
            rss_pages=12,
            state="S",
        )
        self.add_process(42, comm="init", state="R", rss_pages=3)

        result = self.sampler().sample()

        self.assertEqual([item["pid"] for item in result], [42, 321])
        for item in result:
            self.assertEqual(set(item), EXPECTED_KEYS)
            self.assertIs(type(item["pid"]), int)
            self.assertIs(type(item["name"]), str)
            self.assertIs(type(item["rss"]), int)
            self.assertIs(type(item["state"]), str)
            self.assertIsNone(item["cpu"])

        by_pid = self.by_pid(result)
        self.assertEqual(by_pid[42]["name"], "init")
        self.assertEqual(by_pid[42]["state"], "Running")
        self.assertEqual(by_pid[42]["rss"], 3 * 4096)
        self.assertEqual(by_pid[321]["name"], "worker (pool)")
        self.assertEqual(by_pid[321]["state"], "Sleeping")
        self.assertEqual(by_pid[321]["rss"], 12 * 4096)

    def test_ignores_non_pid_entries_and_non_ascii_digits(self):
        self.add_process(10, comm="real")
        os.makedirs(os.path.join(self.root, "self"))
        with open(os.path.join(self.root, "uptime"), "w", encoding="utf-8") as handle:
            handle.write("123.0 456.0\n")
        os.makedirs(os.path.join(self.root, "\u0661\u0662"))  # Arabic-Indic digits
        os.makedirs(os.path.join(self.root, "0"))

        result = self.sampler().sample()

        self.assertEqual([item["pid"] for item in result], [10])

    def test_state_letters_map_to_readable_english(self):
        states = [
            (1, "R", "Running"),
            (2, "S", "Sleeping"),
            (3, "D", "Disk sleep"),
            (4, "Z", "Zombie"),
            (5, "T", "Stopped"),
            (6, "t", "Tracing stop"),
            (7, "X", "Dead"),
            (8, "x", "Dead"),
            (9, "I", "Idle"),
            (10, "P", "Parked"),
            (11, "W", "Waking"),
            (12, "K", "Wakekill"),
            (13, "?", "Unknown"),
        ]
        for pid, letter, _ in states:
            self.add_process(pid, comm="proc%d" % pid, state=letter)

        result = self.by_pid(self.sampler().sample())

        for pid, letter, expected in states:
            self.assertEqual(result[pid]["state"], expected, msg=letter)

    def test_never_reads_cmdline_arguments_for_names(self):
        pid_dir = self.add_process(77, comm="python3")
        with open(os.path.join(pid_dir, "cmdline"), "wb") as handle:
            handle.write(b"python3\x00script.py\x00--secret-argument\x00")

        item = self.sampler().sample()[0]

        self.assertEqual(item["name"], "python3")
        self.assertNotIn("secret", item["name"])
        self.assertNotIn("script.py", item["name"])

    def test_constructor_resolves_module_defaults_at_call_time(self):
        self.add_process(5, comm="tiny")
        with mock.patch.object(processes, "PAGE_SIZE", 8192), \
                mock.patch.object(processes, "PROC_ROOT", self.root):
            result = processes.ProcessSampler(
                clock=self.clock, clock_ticks=100
            ).sample()

        self.assertEqual(result[0]["rss"], 4 * 8192)

    def test_invalid_sizes_are_rejected(self):
        with self.assertRaises(ValueError):
            self.sampler(page_size=0)
        with self.assertRaises(ValueError):
            self.sampler(clock_ticks=-1)

    def test_missing_proc_root_raises_os_error(self):
        missing = os.path.join(self.root, "does-not-exist")
        with self.assertRaises(OSError):
            self.sampler(proc_root=missing).sample()


class CpuTests(ProcessSamplerTestCase):
    def test_second_sample_reports_delta_percent_of_one_core(self):
        self.add_process(100, comm="busy", utime=100, stime=50, starttime=7)
        sampler = self.sampler()
        first = sampler.sample()
        self.assertIsNone(first[0]["cpu"])

        # 50 ticks at 100 ticks/second over 1 second = 50% of one core.
        self.add_process(100, comm="busy", utime=130, stime=70, starttime=7)
        self.clock.advance(1.0)
        second = sampler.sample()

        self.assertIs(type(second[0]["cpu"]), float)
        self.assertAlmostEqual(second[0]["cpu"], 50.0)

    def test_cpu_can_exceed_one_hundred_percent_of_one_core(self):
        self.add_process(100, utime=0, stime=0)
        sampler = self.sampler()
        sampler.sample()

        # 150 ticks over half a second = 3 cores' worth = 300%.
        self.add_process(100, utime=75, stime=75)
        self.clock.advance(0.5)

        self.assertAlmostEqual(sampler.sample()[0]["cpu"], 300.0)

    def test_new_process_in_later_sample_has_none_until_following_sample(self):
        self.add_process(1, comm="old", utime=0, stime=0)
        sampler = self.sampler()
        sampler.sample()

        self.add_process(2, comm="new", utime=10, stime=0)
        self.add_process(1, comm="old", utime=20, stime=0)
        self.clock.advance(1.0)
        second = self.by_pid(sampler.sample())

        self.assertAlmostEqual(second[1]["cpu"], 20.0)
        self.assertIsNone(second[2]["cpu"])

        self.add_process(2, comm="new", utime=35, stime=5)
        self.add_process(1, comm="old", utime=40, stime=0)
        self.clock.advance(1.0)
        third = self.by_pid(sampler.sample())

        self.assertAlmostEqual(third[2]["cpu"], 30.0)
        self.assertAlmostEqual(third[1]["cpu"], 20.0)

    def test_zero_or_negative_elapsed_time_yields_zero_for_existing(self):
        self.add_process(1, utime=0, stime=0)
        sampler = self.sampler()
        sampler.sample()

        self.add_process(1, utime=10, stime=0)
        zero = sampler.sample()
        self.assertEqual(zero[0]["cpu"], 0.0)

        # A clock that moves backwards is clamped to zero rather than
        # producing a negative percentage.
        self.add_process(1, utime=20, stime=0)
        self.clock.advance(-1.0)
        backwards = sampler.sample()
        self.assertEqual(backwards[0]["cpu"], 0.0)

        # The newest counters became the baseline.
        self.add_process(1, utime=30, stime=0)
        self.clock.advance(1.0)
        recovered = sampler.sample()
        self.assertAlmostEqual(recovered[0]["cpu"], 10.0)

    def test_decreasing_ticks_yield_zero_and_refresh_baseline(self):
        self.add_process(1, utime=100, stime=50)
        sampler = self.sampler()
        sampler.sample()

        self.add_process(1, utime=20, stime=10)
        self.clock.advance(1.0)
        reset = sampler.sample()
        self.assertEqual(reset[0]["cpu"], 0.0)

        self.add_process(1, utime=70, stime=10)
        self.clock.advance(1.0)
        recovered = sampler.sample()
        self.assertAlmostEqual(recovered[0]["cpu"], 50.0)

    def test_process_missing_for_a_sample_starts_fresh_when_it_returns(self):
        self.add_process(1, utime=10, stime=0)
        sampler = self.sampler()
        sampler.sample()

        # Process 1 is absent for this sample.
        shutil.rmtree(os.path.join(self.root, "1"))
        self.clock.advance(1.0)
        self.assertEqual(sampler.sample(), [])

        self.add_process(1, utime=50, stime=0)
        self.clock.advance(1.0)
        returned = sampler.sample()
        self.assertIsNone(returned[0]["cpu"])

        self.add_process(1, utime=60, stime=0)
        self.clock.advance(1.0)
        self.assertAlmostEqual(sampler.sample()[0]["cpu"], 10.0)


class PidReuseTests(ProcessSamplerTestCase):
    def test_changed_starttime_is_treated_as_new_process(self):
        self.add_process(50, comm="old", utime=10, stime=0, starttime=100)
        sampler = self.sampler()
        sampler.sample()

        # Same PID, much higher counters, but a different start time.
        self.add_process(50, comm="new", utime=900, stime=0, starttime=200)
        self.clock.advance(1.0)
        reused = sampler.sample()

        self.assertIsNone(reused[0]["cpu"])
        self.assertEqual(reused[0]["name"], "new")

        # The replacement process now has its own baseline.
        self.add_process(50, comm="new", utime=925, stime=0, starttime=200)
        self.clock.advance(1.0)
        self.assertAlmostEqual(sampler.sample()[0]["cpu"], 25.0)

    def test_changed_starttime_with_lower_counters_and_zero_time(self):
        self.add_process(50, utime=900, stime=0, starttime=100)
        sampler = self.sampler()
        sampler.sample()

        self.add_process(50, utime=5, stime=0, starttime=300)
        self.clock.advance(1.0)
        self.assertIsNone(sampler.sample()[0]["cpu"])

        # Even if starttime later appears as before, the prior baseline was
        # replaced, so it is still a first reading and never a huge spike.
        self.add_process(50, utime=10, stime=0, starttime=300)
        self.clock.advance(1.0)
        self.assertAlmostEqual(sampler.sample()[0]["cpu"], 5.0)


class OddNameTests(ProcessSamplerTestCase):
    def test_comm_with_spaces_parentheses_and_trailing_paren(self):
        name = "my (odd) app )"
        self.add_process(1, comm=name)

        self.assertEqual(self.sampler().sample()[0]["name"], name)

    def test_comm_preserves_embedded_newlines_and_spaces(self):
        name = " two\nlines "
        self.add_process(1, comm=name)

        self.assertEqual(self.sampler().sample()[0]["name"], name)

    def test_comm_without_trailing_newline(self):
        self.add_process(1, comm_bytes=b"nosuffix")

        self.assertEqual(self.sampler().sample()[0]["name"], "nosuffix")

    def test_comm_removes_only_one_terminating_newline(self):
        self.add_process(1, comm_bytes=b"two newlines\n\n")

        self.assertEqual(self.sampler().sample()[0]["name"], "two newlines\n")

    def test_comm_unicode_and_invalid_utf8_bytes(self):
        self.add_process(1, comm_bytes="caf\u00e9 \u2603\n".encode("utf-8"))
        self.add_process(2, comm_bytes=b"bad\xffname\n")

        result = self.by_pid(self.sampler().sample())

        self.assertEqual(result[1]["name"], "caf\u00e9 \u2603")
        self.assertEqual(result[2]["name"], "bad\ufffdname")

    def test_stat_comm_fallback_handles_parentheses_and_newlines(self):
        # Missing comm file: parser must use the final ')' as delimiter.
        comm = "odd ) (name\nnext"
        self.add_process(
            1,
            stat_comm=comm,
            write_comm=False,
        )

        self.assertEqual(self.sampler().sample()[0]["name"], comm)


class FailureHandlingTests(ProcessSamplerTestCase):
    def test_process_that_vanishes_between_listing_and_read_is_skipped(self):
        self.add_process(1, comm="kept")
        self.add_process(2, comm="vanishing")
        sampler = self.sampler()
        real_read = processes._read_text
        vanished_stat = os.path.join(self.root, "2", "stat")

        def flaky_read(path):
            if path == vanished_stat:
                raise FileNotFoundError(path)
            return real_read(path)

        with mock.patch.object(processes, "_read_text", side_effect=flaky_read):
            result = sampler.sample()

        self.assertEqual([item["pid"] for item in result], [1])
        self.assertEqual(result[0]["name"], "kept")

    def test_permission_denied_reading_stat_skips_only_that_process(self):
        self.add_process(1, comm="kept")
        self.add_process(2, comm="hidden")
        sampler = self.sampler()
        real_read = processes._read_text
        hidden_stat = os.path.join(self.root, "2", "stat")

        def denied_read(path):
            if path == hidden_stat:
                raise PermissionError(path)
            return real_read(path)

        with mock.patch.object(processes, "_read_text", side_effect=denied_read):
            result = sampler.sample()

        self.assertEqual([item["pid"] for item in result], [1])

    def test_missing_stat_is_skipped(self):
        self.add_process(1, comm="kept")
        self.add_process(2, comm="nostat", write_stat=False)

        result = self.sampler().sample()

        self.assertEqual([item["pid"] for item in result], [1])

    def test_malformed_or_truncated_stat_is_skipped(self):
        self.add_process(1, comm="kept")
        for pid, text in [
            (2, ""),
            (3, "garbage without parentheses\n"),
            (4, "4 (short) S 1 2 3\n"),
            (5, "5 (bad) S " + "x" * 10 + "\n"),
            (6, "6 (neg) S 1 1 0 0 0 0 0 0 0 0 -1 0 0 0 20 0 1 0 10 0 0\n"),
            (7, "notapid (x) S 1 1 0 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 10 0 0\n"),
        ]:
            pid_dir = os.path.join(self.root, str(pid))
            os.makedirs(pid_dir, exist_ok=True)
            with open(os.path.join(pid_dir, "stat"), "w", encoding="utf-8") as handle:
                handle.write(text)
            with open(os.path.join(pid_dir, "comm"), "w", encoding="utf-8") as handle:
                handle.write("bad\n")
            with open(os.path.join(pid_dir, "statm"), "w", encoding="utf-8") as handle:
                handle.write("1 1 0 0 0 0 0\n")

        result = self.sampler().sample()

        self.assertEqual([item["pid"] for item in result], [1])

    def test_missing_comm_falls_back_to_stat_comm(self):
        self.add_process(1, comm="from-stat", write_comm=False)

        self.assertEqual(self.sampler().sample()[0]["name"], "from-stat")

    def test_unreadable_comm_falls_back_to_stat_comm(self):
        self.add_process(1, comm="from-stat")
        sampler = self.sampler()
        real_read_comm = processes._read_comm

        def failing_comm(path):
            if path.endswith(os.path.join("1", "comm")):
                raise PermissionError(path)
            return real_read_comm(path)

        with mock.patch.object(processes, "_read_comm", side_effect=failing_comm):
            result = sampler.sample()

        self.assertEqual(result[0]["name"], "from-stat")

    def test_missing_or_malformed_statm_falls_back_to_stat_rss(self):
        self.add_process(
            1,
            comm="no-statm",
            rss_pages=11,
            stat_rss_pages=7,
            write_statm=False,
        )
        pid_dir = self.add_process(
            2,
            comm="bad-statm",
            rss_pages=22,
            stat_rss_pages=9,
        )
        with open(os.path.join(pid_dir, "statm"), "w", encoding="utf-8") as handle:
            handle.write("100 not-a-number 0\n")
        pid_dir = self.add_process(
            3,
            comm="short-statm",
            rss_pages=33,
            stat_rss_pages=5,
        )
        with open(os.path.join(pid_dir, "statm"), "w", encoding="utf-8") as handle:
            handle.write("100\n")

        result = self.by_pid(self.sampler().sample())

        self.assertEqual(result[1]["rss"], 7 * 4096)
        self.assertEqual(result[2]["rss"], 9 * 4096)
        self.assertEqual(result[3]["rss"], 5 * 4096)

    def test_negative_statm_resident_is_clamped_to_zero(self):
        self.add_process(1, comm="odd-statm")
        pid_dir = os.path.join(self.root, "1")
        with open(os.path.join(pid_dir, "statm"), "w", encoding="utf-8") as handle:
            handle.write("100 -5 0 0 0 0 0\n")

        self.assertEqual(self.sampler().sample()[0]["rss"], 0)

    def test_good_process_is_still_sampled_after_a_bad_one(self):
        self.add_process(1, comm="bad", write_stat=False)
        self.add_process(2, comm="good", utime=1, stime=2, rss_pages=8)
        bad_dir = self.add_process(3, comm="also-bad")
        with open(os.path.join(bad_dir, "stat"), "w", encoding="utf-8") as handle:
            handle.write("3 (broken) S 1 2\n")

        result = self.sampler().sample()

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["pid"], 2)
        self.assertEqual(result[0]["name"], "good")
        self.assertEqual(result[0]["rss"], 8 * 4096)
        self.assertIsNone(result[0]["cpu"])


@unittest.skipUnless(os.path.isdir("/proc"), "requires Linux /proc")
class RealProcTests(unittest.TestCase):
    def test_smoke_without_printing_process_names(self):
        sampler = processes.ProcessSampler()
        first = sampler.sample()
        second = sampler.sample()

        self.assertTrue(first)
        self.assertEqual(
            [item["pid"] for item in first],
            sorted(item["pid"] for item in first),
        )
        for item in first:
            self.assertEqual(set(item), EXPECTED_KEYS)
            self.assertIs(type(item["pid"]), int)
            self.assertIs(type(item["name"]), str)
            self.assertIs(type(item["rss"]), int)
            self.assertGreaterEqual(item["rss"], 0)
            self.assertIs(type(item["state"]), str)
            self.assertTrue(item["state"])
            self.assertIsNone(item["cpu"])

        self_pid = os.getpid()
        by_pid = {item["pid"]: item for item in second}
        self.assertIn(self_pid, by_pid)
        current = by_pid[self_pid]
        self.assertIs(type(current["cpu"]), float)
        self.assertGreaterEqual(current["cpu"], 0.0)
        self.assertGreater(current["rss"], 0)
        self.assertIs(type(current["name"]), str)
        self.assertTrue(current["name"])
        # Hidden output discipline: never print process names in tests.
        self.assertNotIn("\x00", current["name"])


if __name__ == "__main__":
    unittest.main()
