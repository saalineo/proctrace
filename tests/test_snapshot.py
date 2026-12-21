import asyncio
import io
import os
import signal
import sys
import time

import pytest
import proctrace

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="requires POSIX signals"
)


def test_install_signal_handler_does_not_raise():
    proctrace.install_signal_handler("SIGUSR1")


def test_signal_triggers_thread_dump(capsys):
    buf = io.StringIO()
    proctrace.install_signal_handler("SIGUSR1", output=buf, include_asyncio=False)
    os.kill(os.getpid(), signal.SIGUSR1)
    time.sleep(0.25)
    output = buf.getvalue()
    assert "proctrace thread dump @" in output
    assert "proctrace-signal-watcher" in output


@pytest.mark.asyncio
async def test_signal_triggers_asyncio_dump():
    buf = io.StringIO()
    loop = asyncio.get_running_loop()
    proctrace.install_signal_handler("SIGUSR2", output=buf, include_asyncio=True, loop=loop)

    async def _dummy_task():
        await asyncio.sleep(0.5)

    task = asyncio.create_task(_dummy_task(), name="day5_dummy_task")
    await asyncio.sleep(0.05)

    os.kill(os.getpid(), signal.SIGUSR2)
    await asyncio.sleep(0.25)

    output = buf.getvalue()
    assert "proctrace thread dump @" in output
    assert "day5_dummy_task" in output

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_rapid_signals_do_not_crash():
    buf = io.StringIO()
    proctrace.install_signal_handler("SIGALRM", output=buf, include_asyncio=False)
    for _ in range(5):
        os.kill(os.getpid(), signal.SIGALRM)
    time.sleep(0.3)
    output = buf.getvalue()
    assert "proctrace thread dump @" in output


def test_uninstall_restores_previous_signal_handler():
    proctrace.uninstall_signal_handler("SIGUSR1")
    prev_handler = signal.getsignal(signal.SIGUSR1)
    called: list[int] = []

    def custom_handler(signum: int, _frame: object) -> None:
        called.append(signum)

    signal.signal(signal.SIGUSR1, custom_handler)
    try:
        buf = io.StringIO()
        with proctrace.install_signal_handler("SIGUSR1", output=buf, include_asyncio=False):
            pass
        assert signal.getsignal(signal.SIGUSR1) is custom_handler
        os.kill(os.getpid(), signal.SIGUSR1)
        assert called == [signal.SIGUSR1]
    finally:
        signal.signal(signal.SIGUSR1, prev_handler)


def test_install_uninstall_does_not_leak_fds():
    from proctrace._proctrace_core import list_open_fds

    proctrace.uninstall_signal_handler("SIGUSR1")
    baseline = len(list_open_fds())
    for _ in range(30):
        handle = proctrace.install_signal_handler(
            "SIGUSR1", output=io.StringIO(), include_asyncio=False
        )
        handle.uninstall()
    after = len(list_open_fds())
    assert after <= baseline


def test_install_signal_handler_closes_owned_stream_on_failure(tmp_path, monkeypatch):
    import proctrace._proctrace_core as core

    log_file = tmp_path / "signal_fail.log"
    opened_streams: list[io.TextIOWrapper] = []
    real_open = open

    def tracking_open(*args, **kwargs):
        stream = real_open(*args, **kwargs)
        opened_streams.append(stream)
        return stream

    def fail_register(_sig: int):
        raise OSError("simulated sigaction failure")

    monkeypatch.setattr("builtins.open", tracking_open)
    monkeypatch.setattr(core, "register_signal_pipe", fail_register)

    with pytest.raises(OSError, match="simulated sigaction failure"):
        proctrace.install_signal_handler("SIGUSR1", output=log_file)

    assert len(opened_streams) == 1
    assert opened_streams[0].closed
