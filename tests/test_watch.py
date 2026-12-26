from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
import time

import pytest
from conftest import allocate_dirty_mb

import proctrace
from proctrace.core import ResourceDelta
from proctrace.testing import Limits


class TestMemoryTracking:
    def test_positive_rss_delta_on_allocation(self):
        with proctrace.watch(memory=True, fds=False, threads=False) as probe:
            _ = allocate_dirty_mb(25)  # 25 MB allocation, kept alive by `_`
        assert probe.result is not None
        # RSS delta should be substantially positive, allowing for OS paging variations (e.g. macOS VM compression)
        assert probe.result.rss_delta_bytes > 10 * 1024 * 1024, (
            f"Expected >10MB RSS delta, got {probe.result.rss_delta_mb:.1f}MB"
        )

    def test_peak_rss_exceeds_or_equals_final_delta(self):
        with proctrace.watch(
            memory=True, fds=False, threads=False, sample_interval=0.02
        ) as probe:
            buf = allocate_dirty_mb(30)  # allocate
            time.sleep(0.15)  # let sampler see it reliably with 20ms interval
            del buf  # free
        assert probe.result.peak_rss_bytes >= abs(probe.result.rss_delta_bytes)

    def test_small_allocation_has_small_delta(self):
        with proctrace.watch(memory=True, fds=False, threads=False) as probe:
            _ = [1, 2, 3]

        # A tiny allocation must not produce a significant RSS increase.
        # RSS may decrease because of allocator and OS reclamation behavior.
        assert probe.result.rss_delta_bytes < 5 * 1024 * 1024, (
            f"Unexpected RSS increase: {probe.result.rss_delta_mb:.1f}MB"
        )

    def test_elapsed_is_positive(self):
        with proctrace.watch() as probe:
            time.sleep(0.06)
        assert probe.result.elapsed_ns > 0
        assert probe.result.elapsed_ms >= 25


class TestFdTracking:
    def test_fd_leak_detection(self, tmp_path):
        files = [open(tmp_path / f"f{i}", "w") for i in range(5)]

        with proctrace.watch(memory=False, fds=True, threads=False) as probe:
            leaked = [open(tmp_path / f"leak{i}", "w") for i in range(3)]

        assert probe.result.fd_delta >= 3
        assert len(probe.result.leaked_fds) >= 3

        # Cleanup
        for f in files + leaked:
            f.close()

    def test_closed_fds_not_reported_as_leaked(self, tmp_path):
        with proctrace.watch(memory=False, fds=True, threads=False) as probe:
            f = open(tmp_path / "clean.txt", "w")
            f.close()

        assert probe.result.fd_delta == 0
        assert len(probe.result.leaked_fds) == 0

    def test_duplicate_fd_leak_detection(self, tmp_path):
        target = tmp_path / "dup.txt"
        base_file = open(target, "w")

        with proctrace.watch(memory=False, fds=True, threads=False) as probe:
            dup_leaked = [open(target, "r") for _ in range(3)]

        assert probe.result.fd_delta >= 3
        assert len(probe.result.leaked_fds) >= 3
        assert probe.result.leaked_fds.count(str(target)) == 3

        for f in [base_file] + dup_leaked:
            f.close()

    def test_pipe_leak_detection(self):
        with proctrace.watch(memory=False, fds=True, threads=False) as probe:
            r_fd, w_fd = os.pipe()

        try:
            assert probe.result.fd_delta >= 2
            assert any(p.startswith("pipe:[") for p in probe.result.leaked_fds)
        finally:
            os.close(r_fd)
            os.close(w_fd)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Windows list_open_fds excludes socket handles",
    )
    def test_socket_and_dup_leak_detection(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        dup_fd = None
        try:
            with proctrace.watch(memory=False, fds=True, threads=False) as probe:
                leaked_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                dup_fd = os.dup(sock.fileno())

            try:
                assert probe.result.fd_delta >= 2
                socket_leaks = [
                    p for p in probe.result.leaked_fds if p.startswith("socket:[")
                ]
                assert len(socket_leaks) >= 2

                limits = Limits.from_options(
                    max_fd_delta=0,
                    allow_leaked=[r"^socket:\[.*\]$"],
                )
                assert limits.check(probe.result) == []
            finally:
                leaked_sock.close()
        finally:
            if dup_fd is not None:
                os.close(dup_fd)
            sock.close()


class TestThreadTracking:
    def test_thread_delta_detected(self):
        with proctrace.watch(memory=False, fds=False, threads=True) as probe:
            threads = []
            for i in range(3):
                t = threading.Thread(
                    target=lambda: time.sleep(5), name=f"W{i}", daemon=True
                )
                t.start()
                threads.append(t)
            time.sleep(0.05)

        # thread_delta is a net count and can be lowered by unrelated threads
        # exiting mid-block, so assert on the threads this test created.
        names = probe.result.new_thread_names
        assert {"W0", "W1", "W2"} <= set(names)
        assert probe.result.thread_delta >= 1
        assert any(n.startswith("W") for n in names)

    def test_no_false_positive_on_existing_threads(self):
        with proctrace.watch(memory=False, fds=False, threads=True) as probe:
            time.sleep(0.05)

        # Unrelated daemon threads from earlier tests can exit mid-block (negative net delta).
        assert probe.result.thread_delta <= 0
        assert probe.result.new_thread_names == []


class TestResultType:
    def test_result_is_resource_delta(self):
        with proctrace.watch() as probe:
            pass
        assert isinstance(probe.result, ResourceDelta)

    def test_report_returns_string(self):
        with proctrace.watch() as probe:
            pass
        report = probe.result.report()
        assert isinstance(report, str)
        assert "rss" in report.lower() or "memory" in report.lower()

    def test_json_round_trip(self):
        import json

        with proctrace.watch() as probe:
            pass
        j = probe.result.to_json()
        d = json.loads(j)
        restored = ResourceDelta.from_dict(d)
        assert restored.rss_delta_bytes == probe.result.rss_delta_bytes
        assert restored.elapsed_ns == probe.result.elapsed_ns
        assert restored.sample_interval_ms == probe.result.sample_interval_ms

    def test_sample_interval_tracking_and_comparability(self):
        with proctrace.watch(sample_interval=0.05) as p50:
            pass
        with proctrace.watch(sample_interval=0.1) as p100:
            pass
        with proctrace.watch(sample_interval=0.05) as p50_second:
            pass

        assert p50.result.sample_interval_ms == 50
        assert p50.result.sample_interval_s == 0.05
        assert p100.result.sample_interval_ms == 100
        assert p100.result.sample_interval_s == 0.1

        assert p50.result.is_comparable_with(p50_second.result)
        assert not p50.result.is_comparable_with(p100.result)

    def test_env_var_sample_interval_override(self, monkeypatch):
        monkeypatch.setenv("PROCTRACE_SAMPLE_INTERVAL", "0.025")
        with proctrace.watch() as probe:
            pass
        assert probe.result.sample_interval_ms == 25
        assert probe.result.sample_interval_s == 0.025

    def test_enter_failure_cleans_up_sampler(self, monkeypatch):
        from proctrace.alloc import AllocationTracker

        stopped = {"count": 0}
        orig_stop = proctrace.telemetry.watcher.BackgroundSampler.stop

        def tracking_stop(self):
            stopped["count"] += 1
            return orig_stop(self)

        def fail_alloc_start(self):
            raise RuntimeError("simulated tracker failure")

        monkeypatch.setattr(proctrace.telemetry.watcher.BackgroundSampler, "stop", tracking_stop)
        monkeypatch.setattr(AllocationTracker, "start", fail_alloc_start)

        watcher = proctrace.watch(attribution="tracemalloc")
        with pytest.raises(RuntimeError, match="simulated tracker failure"):
            watcher.__enter__()

        assert stopped["count"] == 1
        assert watcher._sampler is None
        assert watcher._alloc_tracker is None

    def test_exit_snapshot_failure_cleans_up_sampler_and_tracemalloc(self, monkeypatch):
        import tracemalloc

        was_tracing = tracemalloc.is_tracing()
        if was_tracing:
            tracemalloc.stop()

        watcher = proctrace.watch(attribution="tracemalloc")
        watcher.__enter__()
        assert tracemalloc.is_tracing()
        assert watcher._sampler is not None

        def fail_snapshot():
            raise OSError("simulated snapshot failure")

        monkeypatch.setattr(proctrace.telemetry.watcher, "snapshot_resources", fail_snapshot)

        with pytest.raises(OSError, match="simulated snapshot failure"):
            watcher.__exit__(None, None, None)

        assert not tracemalloc.is_tracing()
        assert watcher._sampler is None
        assert watcher._alloc_tracker is None

        if was_tracing:
            tracemalloc.start()

    @pytest.mark.asyncio
    async def test_async_context_manager_offloads_to_thread(self, monkeypatch):
        import threading

        loop_thread_id = threading.get_ident()
        enter_threads: list[int] = []
        exit_threads: list[int] = []

        orig_enter = proctrace.ResourceWatcher.__enter__
        orig_exit = proctrace.ResourceWatcher.__exit__

        def tracked_enter(self):
            enter_threads.append(threading.get_ident())
            return orig_enter(self)

        def tracked_exit(self, exc_type, exc_val, exc_tb):
            exit_threads.append(threading.get_ident())
            return orig_exit(self, exc_type, exc_val, exc_tb)

        monkeypatch.setattr(proctrace.ResourceWatcher, "__enter__", tracked_enter)
        monkeypatch.setattr(proctrace.ResourceWatcher, "__exit__", tracked_exit)

        async with proctrace.watch(memory=True, fds=False, threads=False) as watcher:
            await asyncio.sleep(0.01)

        assert enter_threads and enter_threads[0] != loop_thread_id
        assert exit_threads and exit_threads[0] != loop_thread_id
        assert watcher.result is not None
        assert isinstance(watcher.result, ResourceDelta)

    @pytest.mark.asyncio
    async def test_async_context_manager_propagates_exception(self):
        watcher = proctrace.watch(memory=True, fds=False, threads=False)
        with pytest.raises(RuntimeError, match="boom"):
            async with watcher:
                raise RuntimeError("boom")

        assert watcher.result is not None
