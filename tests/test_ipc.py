import os
import queue
import socket

import pytest

import proctrace
from proctrace.ipc import _registry


def test_ipc_queue_tracing():
    _registry.clear()
    q = queue.Queue(maxsize=100)
    tq = proctrace.trace_ipc(q, name="test_queue")

    # Put and get 10 items
    for i in range(10):
        tq.put(f"item-{i}")
        assert tq.get() == f"item-{i}"

    stats = tq.stats
    assert stats.total_messages() == 10
    assert stats.avg_latency_us() >= 0.0
    assert stats.peak_depth() >= 1

    report = proctrace.ipc_report()
    assert "test_queue" in report
    assert "10 msgs" in report


def test_ipc_pipe_tracing():
    _registry.clear()
    r_fd, w_fd = os.pipe()
    try:
        tp = proctrace.trace_pipe(r_fd, w_fd, name="test_pipe")
        msg = b"hello world"
        tp.write(msg)
        res = tp.read(len(msg))
        assert res == msg

        stats = tp.stats
        assert stats.total_messages() == 1
        assert stats.avg_latency_us() >= 0.0

        report = proctrace.ipc_report()
        assert "test_pipe" in report
        assert "1 msgs" in report
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_ring_buffer_capacity():
    _registry.clear()
    q = queue.Queue()
    tq = proctrace.trace_ipc(q, name="cap_queue", ring_capacity=5)

    for i in range(10):
        tq.put(i)
        tq.get()

    assert tq.stats.total_messages() == 10
    # Average and p99 operate on the capped ring buffer of 5 items
    assert tq.stats.avg_latency_us() >= 0.0


def test_ipc_socket_tracing():
    _registry.clear()
    s1, s2 = socket.socketpair()
    try:
        with (
            proctrace.trace_socket(s1, name="socket_conn1") as ts1,
            proctrace.trace_socket(s2, name="socket_conn2") as ts2,
        ):
            data = b"hello socket world"
            ts1.sendall(data)
            recvd = s2.recv(1024)
            assert recvd == data

            stats = ts1.stats
            assert stats.bytes_sent() == len(data)
            assert stats.avg_send_latency_us() >= 0.0

            s1.sendall(b"response")
            recvd2 = ts2.recv(1024)
            assert recvd2 == b"response"

            stats2 = ts2.stats
            assert stats2.bytes_recv() == len(b"response")
            assert stats2.peak_recv_buffer_pct() >= 0

        # Exiting the context manager must close the underlying sockets
        assert s1.fileno() == -1
        assert s2.fileno() == -1

        report = proctrace.ipc_report()
        assert "socket_conn1" in report
        assert "socket_conn2" in report
        assert f"sent {len(data)}B" in report

        # Test context manager exception non-suppression and socket closure
        s3, s4 = socket.socketpair()
        try:
            with (
                pytest.raises(ValueError),
                proctrace.trace_socket(s3, name="err_socket"),
            ):
                raise ValueError("test error")
            assert s3.fileno() == -1
        finally:
            s3.close()
            s4.close()
    finally:
        s1.close()
        s2.close()


def test_fionread_opcode():
    from proctrace.ipc import _FIONREAD
    import sys
    if sys.platform in ("darwin", "win32"):
        assert _FIONREAD == 0x4004667F
    else:
        assert _FIONREAD == 0x541B


def test_registry_weakref_cleanup():
    import gc
    _registry.clear()

    q = queue.Queue()
    tq = proctrace.trace_ipc(q, name="temporary_queue")
    assert len(_registry) == 1
    assert "temporary_queue" in proctrace.ipc_report()

    # Drop references to tq and force garbage collection
    del tq
    del q
    gc.collect()

    assert len(_registry) == 0
    assert proctrace.ipc_report() == "(no IPC channels traced)"


def test_bounded_tracking_memory_safety():
    _registry.clear()
    q = queue.Queue()
    # Test TracedQueue with small bounded capacity
    tq = proctrace.trace_ipc(q, name="bounded_queue", ring_capacity=5)
    for i in range(100):
        tq.put(i)
    assert len(tq._put_times) == 5

    r_fd, w_fd = os.pipe()
    try:
        tp = proctrace.trace_pipe(r_fd, w_fd, name="bounded_pipe", ring_capacity=5)
        for _ in range(100):
            tp.write(b"x")
        assert len(tp._write_times) == 5
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_traced_queue_concurrent_producer_consumer_no_drift():
    import threading

    _registry.clear()
    q = queue.Queue(maxsize=4)
    tq = proctrace.trace_ipc(q, name="concurrent_queue", ring_capacity=8)
    count = 200
    received: list[int] = []

    def producer():
        for i in range(count):
            tq.put(i)

    def consumer():
        for _ in range(count):
            received.append(tq.get())

    t_cons = threading.Thread(target=consumer)
    t_prod = threading.Thread(target=producer)
    t_cons.start()
    t_prod.start()
    t_prod.join(timeout=5)
    t_cons.join(timeout=5)

    assert received == list(range(count))
    assert len(tq._put_times) == 0
    assert tq._untracked == 0
    assert tq.stats.total_messages() <= count


def test_traced_queue_overflow_skips_instead_of_dropping_oldest():
    _registry.clear()
    q = queue.Queue()
    tq = proctrace.trace_ipc(q, name="overflow_queue", ring_capacity=3)

    for i in range(10):
        tq.put(i)
    assert len(tq._put_times) == 3
    assert tq._untracked == 7

    # Drain first 2 items (tracked), then put 1 more while untracked tail exists
    assert tq.get() == 0
    assert tq.get() == 1
    assert len(tq._put_times) == 1
    tq.put(10)
    assert len(tq._put_times) == 1
    assert tq._untracked == 8

    # Drain remaining items
    for expected in range(2, 11):
        assert tq.get() == expected
    assert len(tq._put_times) == 0
    assert tq._untracked == 0

    # Tracking resumes cleanly once drained
    tq.put(99)
    assert len(tq._put_times) == 1
    assert tq.get() == 99
    assert len(tq._put_times) == 0


def test_traced_queue_failed_put_does_not_leak_timestamp():
    _registry.clear()
    q = queue.Queue(maxsize=1)
    tq = proctrace.trace_ipc(q, name="full_queue")
    tq.put("first")
    with pytest.raises(queue.Full):
        tq.put_nowait("second")
    assert len(tq._put_times) == 1
    assert tq.get() == "first"
    assert len(tq._put_times) == 0


def test_traced_pipe_partial_reads_and_coalesced_writes():
    _registry.clear()
    r_fd, w_fd = os.pipe()
    try:
        tp = proctrace.trace_pipe(r_fd, w_fd, name="stream_pipe")

        # Partial reads: 1 write, 2 reads
        tp.write(b"hello world")
        assert tp.read(5) == b"hello"
        assert len(tp._write_times) == 1
        assert tp.read(6) == b" world"
        assert len(tp._write_times) == 0

        # Coalesced writes: 2 writes, 1 read
        tp.write(b"abc")
        tp.write(b"def")
        assert len(tp._write_times) == 2
        assert tp.read(6) == b"abcdef"
        assert len(tp._write_times) == 0

        # EOF should not consume timestamps or record latency
        msgs_before = tp.stats.total_messages()
        os.close(w_fd)
        w_fd = -1
        assert tp.read(16) == b""
        assert tp.stats.total_messages() == msgs_before
    finally:
        os.close(r_fd)
        if w_fd >= 0:
            os.close(w_fd)


def test_traced_pipe_overflow_and_recovery():
    _registry.clear()
    r_fd, w_fd = os.pipe()
    try:
        tp = proctrace.trace_pipe(r_fd, w_fd, name="overflow_pipe", ring_capacity=3)
        for _ in range(10):
            tp.write(b"x")
        assert len(tp._write_times) == 3

        assert tp.read(10) == b"xxxxxxxxxx"
        assert len(tp._write_times) == 0

        # Resumes tracking once drained
        tp.write(b"ok")
        assert len(tp._write_times) == 1
        assert tp.read(2) == b"ok"
        assert len(tp._write_times) == 0
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_zero_ring_capacity_does_not_store_samples():
    from proctrace._proctrace_core import IpcStats, SocketStats

    ipc_stats = IpcStats("zero_ipc", 0)
    for us in (10, 20, 30):
        ipc_stats.record_latency_us(us)
    assert ipc_stats.total_messages() == 3
    assert ipc_stats.avg_latency_us() == 0.0
    assert ipc_stats.p99_latency_us() == 0.0

    sock_stats = SocketStats("zero_sock", 0)
    for i in range(5):
        sock_stats.record_send(16, 100 + i)
    assert sock_stats.bytes_sent() == 80
    assert sock_stats.avg_send_latency_us() == 0.0


