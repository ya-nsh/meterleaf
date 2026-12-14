"""Follow the local current-boot system journal for warnings and errors.

The journal is read with ``journalctl --output=json`` in a background thread.
No shell and no privilege escalation are used.  Entries and status messages
are published as ``(HH:MM:SS, level, source, message)`` tuples through a
bounded first-in, first-out queue consumed with :meth:`Journal.drain`.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from datetime import datetime
from typing import Any, List, Optional, Tuple

__all__ = ["Journal", "JOURNALCTL", "INITIAL_LINES", "MAX_QUEUE_SIZE"]

JOURNALCTL = "journalctl"
INITIAL_LINES = 80
MAX_QUEUE_SIZE = 200
STATUS_SOURCE = "Journal"

UNAVAILABLE_MESSAGE = "System journal unavailable"
PERMISSION_MESSAGE = "Permission denied: system journal unavailable"

JournalEntry = Tuple[str, str, str, str]

_TERMINATE_TIMEOUT = 1.0
_KILL_TIMEOUT = 1.0
_EXIT_TIMEOUT = 1.0
_JOIN_TIMEOUT = 2.0

_PERMISSION_HINTS = (
    "permission denied",
    "operation not permitted",
    "insufficient permission",
    "not seeing messages from other users",
)


class Journal:
    """Background reader for the current boot's warning-and-higher journal.

    ``start`` launches one reader thread running ``journalctl`` with
    ``--boot --priority warning --lines 80 --follow --output json``.  The
    initial 80 matching entries are delivered oldest first, followed by new
    matching entries as journalctl emits them.  ``stop`` terminates the
    subprocess, closes its pipes and joins the reader thread.

    ``journalctl``, ``lines``, ``max_queue`` and ``popen`` may be overridden,
    primarily for tests.  A queue overload discards the oldest queued entries
    so the newest entries are retained without ever blocking the reader.
    """

    def __init__(
        self,
        *,
        journalctl: Optional[str] = None,
        lines: Optional[int] = None,
        max_queue: Optional[int] = None,
        popen: Any = None,
    ) -> None:
        self._journalctl = JOURNALCTL if journalctl is None else journalctl
        self._lines = INITIAL_LINES if lines is None else max(0, int(lines))
        self._max_queue = (
            MAX_QUEUE_SIZE if max_queue is None else max(1, int(max_queue))
        )
        self._popen = popen
        self._queue: "queue.Queue[JournalEntry]" = queue.Queue(maxsize=self._max_queue)
        self._queue_lock = threading.Lock()
        self._control_lock = threading.Lock()
        self._proc_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._process: Any = None

    def start(self) -> None:
        """Start following the journal; calling it twice is harmless."""
        with self._control_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._run,
                name="journal-reader",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        """Stop following, terminating journalctl and joining the reader."""
        with self._control_lock:
            self._stop_event.set()
            with self._proc_lock:
                proc = self._process
                if proc is not None:
                    self._terminate_locked(proc)
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(_JOIN_TIMEOUT)
            if thread is None or not thread.is_alive():
                self._thread = None

    def drain(self) -> List[JournalEntry]:
        """Return queued entries oldest first, leaving the queue empty."""
        entries: List[JournalEntry] = []
        with self._queue_lock:
            while True:
                try:
                    entries.append(self._queue.get_nowait())
                except queue.Empty:
                    break
        return entries

    def _command(self) -> List[str]:
        return [
            self._journalctl,
            "--boot",
            "--priority",
            "warning",
            "--lines",
            str(self._lines),
            "--output",
            "json",
            "--no-pager",
            "--follow",
        ]

    def _run(self) -> None:
        proc = None
        try:
            if self._stop_event.is_set():
                return
            popen_fn = self._popen or subprocess.Popen
            proc = popen_fn(
                self._command(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
                start_new_session=True,
            )
            with self._proc_lock:
                if self._stop_event.is_set():
                    self._terminate_locked(proc)
                    return
                self._process = proc

            stream = getattr(proc, "stdout", None)
            if stream is None:
                if not self._stop_event.is_set():
                    self._publish(
                        _status_entry(
                            "Error", UNAVAILABLE_MESSAGE + ": journalctl has no output"
                        )
                    )
                return

            for line in stream:
                if self._stop_event.is_set():
                    return
                entry = _parse_line(line)
                if entry is not None:
                    self._publish(entry)

            if self._stop_event.is_set():
                return
            exit_code = _wait_for_exit(proc)
            if self._stop_event.is_set():
                return
            if exit_code != 0:
                self._publish(_failure_entry(exit_code, _read_stderr(proc)))
        except FileNotFoundError:
            if not self._stop_event.is_set():
                self._publish(
                    _status_entry(
                        "Error",
                        UNAVAILABLE_MESSAGE + ": journalctl was not found",
                    )
                )
        except PermissionError:
            if not self._stop_event.is_set():
                self._publish(_status_entry("Error", PERMISSION_MESSAGE))
        except OSError:
            if not self._stop_event.is_set():
                self._publish(_status_entry("Error", UNAVAILABLE_MESSAGE))
        except Exception:
            # A background reader must never take down the caller's UI.
            if not self._stop_event.is_set():
                self._publish(_status_entry("Error", UNAVAILABLE_MESSAGE))
        finally:
            if proc is not None:
                with self._proc_lock:
                    self._terminate_locked(proc)
                    if self._process is proc:
                        self._process = None
                _close_stream(getattr(proc, "stdout", None))
                _close_stream(getattr(proc, "stderr", None))
                _close_stream(getattr(proc, "stdin", None))

    def _publish(self, entry: JournalEntry) -> None:
        with self._queue_lock:
            while True:
                try:
                    self._queue.put_nowait(entry)
                    return
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        pass

    def _terminate_locked(self, proc: Any) -> None:
        """Terminate, then kill if needed, a subprocess (lock held)."""
        try:
            if proc.poll() is not None:
                return
            proc.terminate()
        except OSError:
            return
        try:
            proc.wait(timeout=_TERMINATE_TIMEOUT)
            return
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            return
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=_KILL_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            pass


def _wait_for_exit(proc: Any) -> Optional[int]:
    try:
        code = proc.poll()
        if code is not None:
            return code
        return proc.wait(timeout=_EXIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    except OSError:
        return None


def _read_stderr(proc: Any) -> str:
    stream = getattr(proc, "stderr", None)
    reader = getattr(stream, "read", None)
    if not callable(reader):
        return ""
    try:
        data = reader()
    except (OSError, ValueError):
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return data if isinstance(data, str) else ""


def _failure_entry(exit_code: Optional[int], stderr_text: str) -> JournalEntry:
    lowered = stderr_text.lower()
    if any(hint in lowered for hint in _PERMISSION_HINTS):
        message = PERMISSION_MESSAGE
    elif exit_code is None:
        message = UNAVAILABLE_MESSAGE + ": journalctl stopped responding"
    else:
        message = "%s (journalctl exit status %s)" % (UNAVAILABLE_MESSAGE, exit_code)
    return _status_entry("Error", message)


def _status_entry(level: str, message: str) -> JournalEntry:
    return (_now_time(), level, STATUS_SOURCE, message)


def _now_time() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _parse_line(line: Any) -> Optional[JournalEntry]:
    if isinstance(line, (bytes, bytearray)):
        line = bytes(line).decode("utf-8", "replace")
    if not isinstance(line, str):
        return None
    text = line.strip()
    if not text:
        return None
    try:
        record = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    return _entry_from_record(record)


def _entry_from_record(record: dict) -> JournalEntry:
    timestamp = record.get("__REALTIME_TIMESTAMP")
    if timestamp is None:
        timestamp = record.get("_SOURCE_REALTIME_TIMESTAMP")
    return (
        _format_time(timestamp),
        _level_for(record.get("PRIORITY")),
        _source_for(record),
        _coerce_text(record.get("MESSAGE")),
    )


def _format_time(raw_timestamp: Any) -> str:
    if isinstance(raw_timestamp, bool) or raw_timestamp is None:
        return _now_time()
    try:
        if isinstance(raw_timestamp, (int, float)):
            micros = int(raw_timestamp)
        elif isinstance(raw_timestamp, str):
            micros = int(raw_timestamp.strip())
        else:
            micros = int(_coerce_text(raw_timestamp).strip())
        if micros < 0:
            return _now_time()
        seconds = micros // 1_000_000
        return datetime.fromtimestamp(seconds).strftime("%H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return _now_time()


def _level_for(raw_priority: Any) -> str:
    try:
        if isinstance(raw_priority, bool):
            raise ValueError
        priority = int(_coerce_text(raw_priority).strip())
    except (TypeError, ValueError):
        return "Info"
    if priority <= 3:
        return "Error"
    if priority == 4:
        return "Warning"
    return "Info"


def _source_for(record: dict) -> str:
    for key in ("SYSLOG_IDENTIFIER", "_SYSTEMD_UNIT", "_COMM", "_EXE"):
        value = _coerce_text(record.get(key)).strip()
        if not value:
            continue
        if key == "_EXE":
            value = os.path.basename(value) or value
        return value
    return "system"


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, list):
        try:
            return bytes(value).decode("utf-8", "replace")
        except (TypeError, ValueError):
            return "".join(_coerce_text(part) for part in value)
    return str(value)


def _close_stream(stream: Any) -> None:
    close = getattr(stream, "close", None)
    if not callable(close):
        return
    try:
        close()
    except (OSError, ValueError):
        pass
