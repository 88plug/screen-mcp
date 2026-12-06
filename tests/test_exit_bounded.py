"""The server must always exit: a wedged teardown or a dead parent can never leave it hanging.

Regression: an orphaned server (parent Claude Code gone, stdin at EOF) sat for 37 days with 120
threads parked in futexes and ignored SIGTERM, because every exit path ran capture.shutdown()
(GStreamer set_state(NULL) on a pipewiresrc whose PipeWire daemon had died) with no deadline.
"""

import threading
import time

import server


def _block_forever():
    threading.Event().wait()


def test_bounded_teardown_returns_when_capture_shutdown_hangs(monkeypatch):
    monkeypatch.setattr(server.capture, "shutdown", _block_forever)
    t0 = time.monotonic()
    server._bounded_teardown(timeout=0.3)
    assert time.monotonic() - t0 < 1.5


def test_bounded_teardown_returns_when_uinput_shutdown_hangs(monkeypatch):
    released = []
    monkeypatch.setattr(server.capture, "shutdown", lambda: released.append("capture"))
    monkeypatch.setattr(server.inp.ui, "shutdown", _block_forever)
    t0 = time.monotonic()
    server._bounded_teardown(timeout=0.3)
    assert time.monotonic() - t0 < 1.5
    assert released == ["capture"]  # a wedged uinput teardown does not stop pipeline release


def test_bounded_teardown_releases_uinput_when_capture_hangs(monkeypatch):
    released = []
    monkeypatch.setattr(server.capture, "shutdown", _block_forever)
    monkeypatch.setattr(server.inp.ui, "shutdown", lambda: released.append("uinput"))
    server._bounded_teardown(timeout=0.3)
    assert released == ["uinput"]  # fd must not leak across screen_reload's execv


def test_bounded_teardown_runs_both_and_survives_errors(monkeypatch):
    calls = []

    def boom():
        calls.append("capture")
        raise RuntimeError("x")

    monkeypatch.setattr(server.capture, "shutdown", boom)
    monkeypatch.setattr(server.inp.ui, "shutdown", lambda: calls.append("uinput"))
    server._bounded_teardown(timeout=1.0)
    assert sorted(calls) == ["capture", "uinput"]


def test_exit_now_exits_even_when_teardown_hangs(monkeypatch):
    monkeypatch.setattr(server, "_EXITING", False)
    monkeypatch.setattr(server.capture, "shutdown", _block_forever)
    exited = []
    monkeypatch.setattr(server.os, "_exit", lambda code: exited.append(code))
    t0 = time.monotonic()
    server._exit_now(0, timeout=0.3)
    assert exited == [0]
    assert time.monotonic() - t0 < 1.5


def test_parent_watch_fires_when_reparented():
    ppids = iter([100, 100, 1])
    fired = threading.Event()
    th = threading.Thread(
        target=server._watch_parent,
        args=(100, fired.set),
        kwargs={"interval": 0.01, "getppid": lambda: next(ppids, 1)},
        daemon=True,
    )
    th.start()
    assert fired.wait(2.0)


def test_parent_watch_quiet_while_parent_alive():
    fired = threading.Event()
    stop = time.monotonic() + 0.2
    th = threading.Thread(
        target=server._watch_parent,
        args=(100, fired.set),
        kwargs={"interval": 0.01, "getppid": lambda: 100 if time.monotonic() < stop else 100},
        daemon=True,
    )
    th.start()
    assert not fired.wait(0.3)


def _hung_pipe(data=b""):
    import os

    r, w = os.pipe()
    if data:
        os.write(w, data)
    os.close(w)
    return r


def test_watch_fires_on_stdin_hangup():
    fired = threading.Event()
    r = _hung_pipe()
    threading.Thread(
        target=server._watch_parent,
        args=(100, fired.set),
        kwargs={"interval": 0.01, "getppid": lambda: 100, "stdin_fd": r},
        daemon=True,
    ).start()
    assert fired.wait(2.0)


def test_watch_lets_main_loop_drain_pending_lines_first():
    fired = threading.Event()
    r = _hung_pipe(b'{"jsonrpc":"2.0"}\n')
    threading.Thread(
        target=server._watch_parent,
        args=(100, fired.set),
        kwargs={"interval": 0.01, "getppid": lambda: 100, "stdin_fd": r, "hup_grace": 0.5},
        daemon=True,
    ).start()
    assert not fired.wait(0.3)  # unread data: give the main loop its grace period
    assert fired.wait(2.0)  # main loop never drained it (wedged): exit anyway


def test_watch_quiet_on_open_idle_stdin():
    import os

    r, w = os.pipe()
    fired = threading.Event()
    threading.Thread(
        target=server._watch_parent,
        args=(100, fired.set),
        kwargs={"interval": 0.01, "getppid": lambda: 100, "stdin_fd": r},
        daemon=True,
    ).start()
    assert not fired.wait(0.3)
    os.close(w)
    assert fired.wait(2.0)


def test_signal_pump_fires_on_wakeup_byte():
    import os

    r, w = os.pipe()
    fired = threading.Event()
    threading.Thread(target=server._signal_pump, args=(r, fired.set), daemon=True).start()
    assert not fired.wait(0.2)
    os.write(w, b"\x0f")
    assert fired.wait(2.0)


def test_exit_now_second_caller_exits_immediately(monkeypatch):
    monkeypatch.setattr(server, "_EXITING", True)
    monkeypatch.setattr(server.capture, "shutdown", _block_forever)
    exited = []
    monkeypatch.setattr(server.os, "_exit", lambda code: exited.append(code))
    t0 = time.monotonic()
    server._exit_now(3, timeout=5.0)
    assert exited == [3] and time.monotonic() - t0 < 0.5
