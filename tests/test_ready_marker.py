"""The browser readiness marker has to disappear when setup is interrupted."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading

from resolveai.settings import repo_root
from resolveai.testing import READY_PATH

# Runs the real command and says when it waits: by then its signal handlers are in place.
# The limit only ends a process that hangs, so it can be far above any slow start.
WAITER = """
import runpy, signal, sys
pause = signal.pause
def announced():
    print("waiting", flush=True)
    pause()
signal.pause = announced
sys.argv = ["resolveai.testing", "wait-ready"]
runpy.run_module("resolveai.testing", run_name="__main__")
"""
HANG_LIMIT_S = 120


def test_sigterm_removes_the_ready_marker() -> None:
    root = repo_root()
    ready = root / READY_PATH
    ready.unlink(missing_ok=True)
    process = subprocess.Popen(
        [sys.executable, "-c", WAITER],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        stdout=subprocess.PIPE,
        text=True,
    )
    limit = threading.Timer(HANG_LIMIT_S, process.kill)
    limit.start()
    try:
        assert process.stdout is not None
        assert process.stdout.readline() == "waiting\n", "the waiter ended before it was ready"
        assert ready.is_file()
        process.send_signal(signal.SIGTERM)
        # 128 + SIGTERM is the handler's own exit: neither the default action nor the limit.
        assert process.wait() == 128 + signal.SIGTERM
        assert not ready.exists()
    finally:
        limit.cancel()
        process.kill()
        process.wait()
        process.stdout.close()
        ready.unlink(missing_ok=True)
