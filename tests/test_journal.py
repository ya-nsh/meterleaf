"""Tests for journal.Journal using synthetic journalctl JSON fixtures."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from collections import deque
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import journal  # noqa: E402

TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")
BASE_MICROS = 1_700_000_000_000_000


def fixture_line(micros, priority, message, **fields):
    record = {
        "__REALTIME_TIMESTAMP": str(micros),
        "PRIORITY": priority,
        "MESSAGE": message,
    }
    record.update(fields)
    return json.dumps(record)


def expected_time(micros):
    return datetime.fromtimestamp(micros // 1_000_000).strftime("%H:%M:%S")


class FakeStream:
    """Line stream whose next line can either be queued up front or followed."""

    def __init__(self, lines=(), block=False):
        self._chunks = deque(lines)
        self._block = block
        self._closed = False
        self._condition = threading.Condition()
        self.exhausted = threading.Event()

    @property
    def closed(self):
        return self._closed

    def push(self, line):
        with self._condition:
            if self._closed:
                raise RuntimeError("stream is closed")
            self._chunks.append(line)
            self._condition.notify()

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def __iter__(self):
        return self

    def __next__(self):
        with self._condition:
            while not self._chunks and not self._closed and self._block:
                self._condition.wait()
            if self._closed or not self._chunks:
                self.exhausted.set()
                raise StopIteration
            return self._chunks.popleft()


class FakePopen:
    def __init__(self, lines=(), block=False, returncode=0, stderr_text="",
                 ignore_terminate=False):
        self.stdout = FakeStream(lines, block=block)
        self.stderr = io.StringIO(stderr_text)
        self.stdin = None
        self._returncode = None if block else returncode
        self._ignore_terminate = ignore_terminate
        self.terminate_calls = 0
        self.kill_calls = 0

    def poll(self):
        return self._returncode

    def terminate(self):
        self.terminate_calls += 1
        if self._returncode is None and not self._ignore_terminate:
            self._returncode = -15
            self.stdout.close()

    def kill(self):
        self.kill_calls += 1
        if self._returncode is None:
            self._returncode = -9
            self.stdout.close()

    def wait(self, timeout=None):
        if self._returncode is None:
            raise subprocess.TimeoutExpired("journalctl", timeout or 0)
        return self._returncode


class FakePopenFactory:
    def __init__(self, lines=(), *, block=False, returncode=0, stderr_text="",
                 ignore_terminate=False, error=None):
        self._lines = list(lines)
        self._block = block
        self._returncode = returncode
        self._stderr_text = stderr_text
        self._ignore_terminate = ignore_terminate
        self._error = error
        self.calls = []
        self.process = None
        self.called = threading.Event()

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), dict(kwargs)))
        if self._error is not None:
            self.called.set()
            raise self._error
        self.process = FakePopen(
            self._lines,
            block=self._block,
            returncode=self._returncode,
            stderr_text=self._stderr_text,
            ignore_terminate=self._ignore_terminate,
        )
        self.called.set()
        return self.process


class JournalTestCase(unittest.TestCase):
    def make_journal(self, factory, **kwargs):
        instance = journal.Journal(popen=factory, **kwargs)
        self.addCleanup(instance.stop)
        return instance

    def wait_for_entries(self, instance, count, timeout=2.0):
        entries = []
        deadline = time.monotonic() + timeout
        while len(entries) < count and time.monotonic() < deadline:
            entries.extend(instance.drain())
            if len(entries) < count:
                time.sleep(0.002)
        return entries


class CommandAndLifecycleTests(JournalTestCase):
    def test_command_follows_current_boot_warning_json_without_shell_or_sudo(self):
        factory = FakePopenFactory(block=True)
        instance = self.make_journal(factory)

        instance.start()
        self.assertTrue(factory.called.wait(2.0))

        command, kwargs = factory.calls[0]
        self.assertIsInstance(command, list)
        self.assertEqual(command[0], "journalctl")
        self.assertIn("--boot", command)
        self.assertEqual(command[command.index("--priority") + 1], "warning")
        self.assertEqual(command[command.index("--lines") + 1], "80")
        self.assertEqual(command[command.index("--output") + 1], "json")
        self.assertIn("--no-pager", command)
        self.assertIn("--follow", command)
        self.assertNotIn("sudo", command)
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)

    def test_start_is_idempotent(self):
        factory = FakePopenFactory(block=True)
        instance = self.make_journal(factory)

        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        instance.start()

        self.assertEqual(len(factory.calls), 1)

    def test_stop_terminates_process_closes_pipes_and_is_idempotent(self):
        factory = FakePopenFactory(block=True)
        instance = self.make_journal(factory)
        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        proc = factory.process

        proc.stdout.push(
            fixture_line(BASE_MICROS, "4", "fixture warning",
                         SYSLOG_IDENTIFIER="demo")
        )
        self.assertEqual(len(self.wait_for_entries(instance, 1)), 1)

        instance.stop()
        self.assertGreaterEqual(proc.terminate_calls, 1)
        self.assertEqual(proc.kill_calls, 0)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)

        instance.stop()
        self.assertEqual(proc.terminate_calls, 1)
        self.assertEqual(proc.kill_calls, 0)

    def test_stop_kills_process_that_ignores_terminate(self):
        factory = FakePopenFactory(block=True, ignore_terminate=True)
        instance = self.make_journal(factory)
        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        proc = factory.process

        instance.stop()

        self.assertGreaterEqual(proc.terminate_calls, 1)
        self.assertEqual(proc.kill_calls, 1)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        self.assertEqual(instance.drain(), [])

    def test_stop_without_start_is_safe(self):
        factory = FakePopenFactory()
        instance = self.make_journal(factory)
        instance.stop()
        instance.stop()
        self.assertEqual(factory.calls, [])


class FollowAndDrainTests(JournalTestCase):
    def test_latest_eighty_entries_are_returned_oldest_first(self):
        lines = [
            fixture_line(
                BASE_MICROS + index * 1_000_000,
                "4" if index % 2 else "3",
                "fixture-%03d" % index,
                SYSLOG_IDENTIFIER="demo",
            )
            for index in range(80)
        ]
        factory = FakePopenFactory(lines)
        instance = self.make_journal(factory)

        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        self.assertTrue(factory.process.stdout.exhausted.wait(2.0))
        entries = instance.drain()

        self.assertEqual(len(entries), 80)
        self.assertEqual(
            [entry[3] for entry in entries],
            ["fixture-%03d" % index for index in range(80)],
        )
        self.assertEqual(entries[0][0], expected_time(BASE_MICROS))
        self.assertEqual(entries[-1][0], expected_time(BASE_MICROS + 79_000_000))
        self.assertTrue(all(entry[1] in ("Warning", "Error") for entry in entries))
        self.assertEqual(instance.drain(), [])

    def test_new_matching_entries_arrive_after_initial_batch(self):
        factory = FakePopenFactory(block=True)
        instance = self.make_journal(factory)
        instance.start()
        self.assertTrue(factory.called.wait(2.0))

        first = fixture_line(BASE_MICROS, "4", "fixture warning",
                             SYSLOG_IDENTIFIER="demo")
        factory.process.stdout.push(first)
        entries = self.wait_for_entries(instance, 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][2:], ("demo", "fixture warning"))
        self.assertEqual(entries[0][1], "Warning")

        second = fixture_line(BASE_MICROS + 2_000_000, "3", "fixture error",
                              SYSLOG_IDENTIFIER="demo")
        factory.process.stdout.push(second)
        entries = self.wait_for_entries(instance, 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][2:], ("demo", "fixture error"))
        self.assertEqual(entries[0][1], "Error")
        self.assertEqual(entries[0][0], expected_time(BASE_MICROS + 2_000_000))

    def test_bounded_queue_keeps_newest_entries_without_blocking(self):
        lines = [
            fixture_line(
                BASE_MICROS + index * 1_000_000,
                "4",
                "fixture-%d" % index,
                SYSLOG_IDENTIFIER="demo",
            )
            for index in range(5)
        ]
        factory = FakePopenFactory(lines)
        instance = self.make_journal(factory, max_queue=3)

        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        self.assertTrue(factory.process.stdout.exhausted.wait(2.0))
        entries = instance.drain()

        self.assertEqual(len(entries), 3)
        self.assertEqual(
            [entry[3] for entry in entries],
            ["fixture-2", "fixture-3", "fixture-4"],
        )


class ParsingTests(JournalTestCase):
    def test_maps_levels_sources_timestamps_and_byte_messages(self):
        binary_message = json.dumps(
            {
                "__REALTIME_TIMESTAMP": str(BASE_MICROS),
                "PRIORITY": "4",
                "MESSAGE": [102, 105, 120, 116, 117, 114, 101],
                "SYSLOG_IDENTIFIER": "demo",
            }
        )
        lines = [
            binary_message,
            fixture_line(BASE_MICROS + 1_000_000, "3", "fixture error",
                         _SYSTEMD_UNIT="demo.service"),
            fixture_line(BASE_MICROS + 2_000_000, "0", "fixture critical",
                         _COMM="kernel"),
            fixture_line(BASE_MICROS + 3_000_000, "6", "fixture info",
                         _EXE="/usr/bin/demo-tool"),
            fixture_line(BASE_MICROS + 4_000_000, "4", "fixture fallback"),
        ]
        factory = FakePopenFactory(lines)
        instance = self.make_journal(factory)

        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        self.assertTrue(factory.process.stdout.exhausted.wait(2.0))
        entries = instance.drain()

        self.assertEqual(len(entries), 5)
        self.assertEqual(
            entries[0],
            (expected_time(BASE_MICROS), "Warning", "demo", "fixture"),
        )
        self.assertEqual(entries[1][1:], ("Error", "demo.service", "fixture error"))
        self.assertEqual(entries[2][1:], ("Error", "kernel", "fixture critical"))
        self.assertEqual(
            entries[3][1:], ("Info", "demo-tool", "fixture info")
        )
        self.assertEqual(entries[4][1:], ("Warning", "system", "fixture fallback"))
        for entry in entries:
            self.assertRegex(entry[0], TIME_RE)
            self.assertIsInstance(entry, tuple)
            self.assertEqual(len(entry), 4)

    def test_malformed_lines_are_ignored_and_bad_fields_fall_back(self):
        lines = [
            "",
            "not json at all",
            "[]",
            json.dumps(
                {
                    "__REALTIME_TIMESTAMP": "not-a-timestamp",
                    "PRIORITY": "not-a-priority",
                    "MESSAGE": "fixture fallback",
                }
            ),
        ]
        factory = FakePopenFactory(lines)
        instance = self.make_journal(factory)

        instance.start()
        self.assertTrue(factory.called.wait(2.0))
        self.assertTrue(factory.process.stdout.exhausted.wait(2.0))
        entries = instance.drain()

        self.assertEqual(len(entries), 1)
        timestamp, level, source, message = entries[0]
        self.assertRegex(timestamp, TIME_RE)
        self.assertEqual((level, source, message),
                         ("Info", "system", "fixture fallback"))


class ErrorReportingTests(JournalTestCase):
    def assert_error_tuple(self, entry):
        timestamp, level, source, message = entry
        self.assertRegex(timestamp, TIME_RE)
        self.assertEqual(level, "Error")
        self.assertEqual(source, "Journal")
        return message

    def test_unavailable_when_journalctl_is_missing(self):
        factory = FakePopenFactory(error=FileNotFoundError(2, "No such file"))
        instance = self.make_journal(factory)

        instance.start()
        entries = self.wait_for_entries(instance, 1)

        self.assertEqual(len(entries), 1)
        message = self.assert_error_tuple(entries[0])
        self.assertIn("unavailable", message.lower())
        self.assertIn("not found", message.lower())

    def test_permission_denied_when_spawn_raises_permission_error(self):
        factory = FakePopenFactory(error=PermissionError(13, "Permission denied"))
        instance = self.make_journal(factory)

        instance.start()
        entries = self.wait_for_entries(instance, 1)

        self.assertEqual(len(entries), 1)
        message = self.assert_error_tuple(entries[0])
        self.assertIn("permission denied", message.lower())

    def test_permission_denied_from_journalctl_stderr(self):
        factory = FakePopenFactory(
            [], returncode=1, stderr_text="Failed to open journal: Permission denied"
        )
        instance = self.make_journal(factory)

        instance.start()
        entries = self.wait_for_entries(instance, 1)

        self.assertEqual(len(entries), 1)
        message = self.assert_error_tuple(entries[0])
        self.assertIn("permission denied", message.lower())

    def test_unavailable_when_journalctl_exits_with_error(self):
        factory = FakePopenFactory(
            [], returncode=1, stderr_text="No journal files were found."
        )
        instance = self.make_journal(factory)

        instance.start()
        entries = self.wait_for_entries(instance, 1)

        self.assertEqual(len(entries), 1)
        message = self.assert_error_tuple(entries[0])
        self.assertIn("unavailable", message.lower())
        self.assertIn("exit status 1", message)

    def test_unavailable_for_other_os_errors(self):
        factory = FakePopenFactory(error=OSError(5, "Input/output error"))
        instance = self.make_journal(factory)

        instance.start()
        entries = self.wait_for_entries(instance, 1)

        self.assertEqual(len(entries), 1)
        message = self.assert_error_tuple(entries[0])
        self.assertIn("unavailable", message.lower())


if __name__ == "__main__":
    unittest.main()
