from __future__ import annotations

import os
import socket as _socket
import struct
import sys
import threading
import time
import weakref
from collections import deque
from typing import TYPE_CHECKING, Any, Final

try:
    import fcntl
    import termios

    _fionread: int = getattr(
        termios, "FIONREAD", 0x4004667F if sys.platform == "darwin" else 0x541B
    )
except ImportError:
    fcntl = None  # type: ignore[assignment]
    _fionread = 0x4004667F if sys.platform in ("darwin", "win32") else 0x541B

_FIONREAD: Final[int] = _fionread

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes as _wintypes

    _ws2_32 = ctypes.windll.ws2_32  # type: ignore[attr-defined]
    _ws2_32.ioctlsocket.argtypes = [
        ctypes.c_size_t,
        ctypes.c_long,
        ctypes.POINTER(_wintypes.ULONG),
    ]
    _ws2_32.ioctlsocket.restype = ctypes.c_int

if TYPE_CHECKING:
    import ctypes
    from ctypes import wintypes as _wintypes
    from typing import Self

from proctrace._proctrace_core import IpcStats

_registry: weakref.WeakSet[Any] = weakref.WeakSet()


def _register(stats: Any) -> Any:
    _registry.add(stats)
    return stats


class TracedQueue:
    """Wrapper around queue.Queue tracking message latency and depth."""

    __slots__ = (
        "_q",
        "_stats",
        "_put_times",
        "_max_tracked",
        "_untracked",
        "_pending_puts",
        "_lock",
        "_cond",
    )

    def __init__(
        self, queue: Any, stats: IpcStats, max_tracked: int = 1024
    ) -> None:
        self._q = queue
        self._stats = stats
        self._max_tracked = max_tracked
        self._put_times: deque[int] = deque(maxlen=max_tracked)
        self._untracked = 0
        self._pending_puts = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def put(
        self, item: Any, block: bool = True, timeout: float | None = None
    ) -> None:
        t_put_ns = time.perf_counter_ns()
        with self._lock:
            self._pending_puts += 1
        succeeded = False
        try:
            self._q.put(item, block=block, timeout=timeout)
            succeeded = True
        finally:
            with self._lock:
                self._pending_puts -= 1
                if succeeded:
                    if (
                        self._untracked == 0
                        and len(self._put_times) < self._max_tracked
                    ):
                        self._put_times.append(t_put_ns)
                    else:
                        self._untracked += 1
                self._cond.notify_all()

        try:
            self._stats.record_depth(self._q.qsize())
        except (NotImplementedError, AttributeError):
            pass

    def put_nowait(self, item: Any) -> None:
        self.put(item, block=False)

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        item = self._q.get(block=block, timeout=timeout)
        t_get_ns = time.perf_counter_ns()

        t_put_ns: int | None = None
        with self._lock:
            if (
                not self._put_times
                and self._untracked == 0
                and self._pending_puts > 0
            ):
                deadline = time.monotonic() + 0.05
                while (
                    not self._put_times
                    and self._untracked == 0
                    and self._pending_puts > 0
                ):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)

            if self._put_times:
                t_put_ns = self._put_times.popleft()
            elif self._untracked > 0:
                self._untracked -= 1

        if t_put_ns is not None:
            latency_us = max(0, (t_get_ns - t_put_ns) // 1000)
            self._stats.record_latency_us(latency_us)

        return item

    def get_nowait(self) -> Any:
        return self.get(block=False)

    @property
    def stats(self) -> IpcStats:
        return self._stats

    def __getattr__(self, name: str) -> Any:
        return getattr(self._q, name)


class TracedPipe:
    """Wrapper around read/write file descriptors for OS pipe latency tracking.

    Tracks write timestamps by cumulative byte-stream offset so partial reads
    and coalesced writes stay synchronized with ``os.write``/``os.read`` calls.
    """

    __slots__ = (
        "read_fd",
        "write_fd",
        "_stats",
        "_write_times",
        "_max_tracked",
        "_bytes_written",
        "_bytes_read",
        "_untracked_until",
        "_pending_writes",
        "_lock",
        "_cond",
    )

    def __init__(
        self,
        read_fd: int,
        write_fd: int,
        stats: IpcStats,
        max_tracked: int = 1024,
    ) -> None:
        self.read_fd = read_fd
        self.write_fd = write_fd
        self._stats = stats
        self._max_tracked = max_tracked
        self._write_times: deque[tuple[int, int]] = deque(maxlen=max_tracked)
        self._bytes_written = 0
        self._bytes_read = 0
        self._untracked_until = 0
        self._pending_writes = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def write(self, data: bytes) -> int:
        t_write_ns = time.perf_counter_ns()
        with self._lock:
            self._pending_writes += 1
        n = 0
        try:
            n = os.write(self.write_fd, data)
        finally:
            with self._lock:
                self._pending_writes -= 1
                if n > 0:
                    self._bytes_written += n
                    if (
                        self._untracked_until <= self._bytes_read
                        and len(self._write_times) < self._max_tracked
                    ):
                        self._write_times.append((self._bytes_written, t_write_ns))
                    else:
                        self._untracked_until = self._bytes_written
                self._cond.notify_all()
        return n

    def read(self, n: int) -> bytes:
        data = os.read(self.read_fd, n)
        t_read_ns = time.perf_counter_ns()
        m = len(data)
        if m == 0:
            return data

        t_write_ns: int | None = None
        with self._lock:
            read_end = self._bytes_read + m
            if self._bytes_written < read_end and self._pending_writes > 0:
                deadline = time.monotonic() + 0.05
                while self._bytes_written < read_end and self._pending_writes > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)

            self._bytes_read = read_end
            if self._write_times:
                t_write_ns = self._write_times[0][1]
                while self._write_times and self._write_times[0][0] <= read_end:
                    self._write_times.popleft()

        if t_write_ns is not None:
            latency_us = max(0, (t_read_ns - t_write_ns) // 1000)
            self._stats.record_latency_us(latency_us)
        return data

    def fileno_read(self) -> int:
        return self.read_fd

    def fileno_write(self) -> int:
        return self.write_fd

    @property
    def stats(self) -> IpcStats:
        return self._stats


class TracedSocket:
    """Wrapper around socket.socket measuring send latency and buffer backlog."""

    __slots__ = ("_sock", "_stats")

    def __init__(self, sock: _socket.socket, stats: Any) -> None:
        self._sock = sock
        self._stats = stats

    def sendall(self, data: bytes, flags: int = 0) -> None:
        t0 = time.perf_counter_ns()
        self._sock.sendall(data, flags)
        latency_us = (time.perf_counter_ns() - t0) // 1000
        self._stats.record_send(len(data), latency_us)

    def send(self, data: bytes, flags: int = 0) -> int:
        t0 = time.perf_counter_ns()
        n = self._sock.send(data, flags)
        latency_us = (time.perf_counter_ns() - t0) // 1000
        self._stats.record_send(n, latency_us)
        return n

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        pct = 0
        try:
            if sys.platform == "win32":
                waiting_win = _wintypes.ULONG(0)
                rc = _ws2_32.ioctlsocket(
                    self._sock.fileno(), _FIONREAD, ctypes.byref(waiting_win)
                )
                if rc == 0 and bufsize > 0:
                    pct = min(100, int(waiting_win.value * 100 / bufsize))
            elif fcntl is not None:
                buf = struct.pack("I", 0)
                result = fcntl.ioctl(self._sock.fileno(), _FIONREAD, buf)
                waiting = struct.unpack("I", result)[0]
                pct = min(100, int(waiting * 100 / bufsize)) if bufsize > 0 else 0
        except OSError:
            pct = 0

        data = self._sock.recv(bufsize, flags)
        self._stats.record_recv(len(data), pct)
        return data

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_) -> bool:
        self._sock.close()
        return False

    @property
    def stats(self) -> Any:
        return self._stats

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def trace_ipc(
    queue: Any,
    name: str = "",
    ring_capacity: int = 1024,
) -> TracedQueue:
    """Instrument a Queue instance with latency and depth tracking."""
    channel_name = name or repr(queue)[:40]
    stats = IpcStats(channel_name, ring_capacity)
    _register(stats)
    return TracedQueue(queue, stats, max_tracked=ring_capacity)


def trace_pipe(
    read_fd: int,
    write_fd: int,
    name: str = "",
    ring_capacity: int = 1024,
) -> TracedPipe:
    """Instrument an OS pipe with write-to-read latency tracking."""
    channel_name = name or f"pipe({read_fd},{write_fd})"
    stats = IpcStats(channel_name, ring_capacity)
    _register(stats)
    return TracedPipe(read_fd, write_fd, stats, max_tracked=ring_capacity)


def trace_socket(
    sock: _socket.socket,
    name: str = "",
    ring_capacity: int = 1024,
) -> TracedSocket:
    """Instrument a network or Unix domain socket with I/O metrics."""
    from proctrace._proctrace_core import SocketStats

    channel_name = name or f"socket({sock.fileno()})"
    stats = SocketStats(channel_name, ring_capacity)
    _register(stats)
    return TracedSocket(sock, stats)


__all__ = [
    "TracedPipe",
    "TracedQueue",
    "TracedSocket",
    "_registry",
    "trace_ipc",
    "trace_pipe",
    "trace_socket",
]
