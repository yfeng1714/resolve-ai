"""Worker process control and the trusted process record (ADR 0013 section 5).

The harness starts the real worker (``python -m resolveai.worker``) as a child
process, optionally holding it at a recovery seam (``RESOLVEAI_RECOVERY_HOLD``,
released through a file) or exiting it there (``RESOLVEAI_RECOVERY_EXIT_AFTER``).
At most one worker is alive at a time, so each request the simulator receives
can be attributed to the process alive when it arrived.

Each process gets a ``ProcessSpan``: its pid, when it started, the seam it ended
at, and when it ended. The terminal seam is the hold seam only when the process
ended while still held there (reached and never released), or the exit seam on a
clean exit; a released hold is recorded separately and is not a terminal seam.
Times come from the injected clock; the harness passes the database clock,
which also stamps request receipt and admission, and records the start before
the process exists and the end after it is gone, so a span never claims less
than the process's real lifetime.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from resolveai.evaluation.m4.oracle import ProcessSpan
from resolveai.settings import Settings, _parse_env_file, repo_root

SEAMS = frozenset({"after_admission", "before_post", "before_local_confirm"})


class WorkerControlError(RuntimeError):
    pass


# Only what an interpreter needs from the parent environment; everything else is explicit.
PASSED_THROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SYSTEMROOT")
# Every database setting the loader reads. The child gets its own role for each, so
# neither the parent environment nor the repository's environment file can supply a
# privileged URL (the oracle role is the evaluator's; the initializer owns the schema).
DATABASE_SETTINGS = (
    "DATABASE_URL",
    "API_DATABASE_URL",
    "AUTH_DATABASE_URL",
    "WORKER_DATABASE_URL",
    "SIMULATOR_DATABASE_URL",
    "ORACLE_DATABASE_URL",
)


def worker_environment(settings: Settings) -> dict[str, str]:
    """Environment for a harness worker: its own database role, fake model, zero budget,
    request log on.

    The worker uses only the worker role and the simulator over HTTP. The settings
    loader merges the repository's environment file under the process environment,
    so every name that file sets is given here explicitly: database settings point
    at the worker role and the rest are blank (blank reads as the built-in default).
    """
    env = {name: os.environ[name] for name in PASSED_THROUGH if name in os.environ}
    for name in _parse_env_file(repo_root() / ".env"):
        env[name] = ""
    env.update({name: settings.worker_database_url for name in DATABASE_SETTINGS})
    env.update(
        {
            "PYTHONPATH": str(repo_root() / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "RESOLVEAI_ENV": "demo",
            "SIMULATOR_BASE_URL": settings.simulator_base_url,
            "SIMULATOR_TOKEN": settings.simulator_token,
            # The worker forwards a test fault only when its own settings allow it.
            "SIMULATOR_ALLOW_FAULTS": "1" if settings.simulator_allow_faults else "0",
            "MODEL_PROVIDER": "fake",
            "MODEL_NAME": "",
            "MODEL_API_KEY": "",
            "EMBEDDING_PROVIDER": "fake",
            "LLM_BUDGET_USD": "0",
            "EVAL_HARNESS": "1",
            "SIMULATOR_REQUEST_LOG": "1",
        }
    )
    return env


@dataclass
class _Process:
    popen: subprocess.Popen[bytes]
    started_at: datetime
    ready: Path
    release: Path
    hold: str | None
    exit_after: str | None
    reached: str | None = None  # the hold seam the worker reported reaching
    released_at: datetime | None = None
    seam: str | None = None  # terminal: the seam it ended at, if it ended at one
    ended_at: datetime | None = None
    exit_code: int | None = None


class WorkerControl:
    def __init__(
        self,
        env: dict[str, str],
        *,
        workdir: Path,
        clock: Callable[[], datetime],
        stop_timeout: float = 10.0,
    ) -> None:
        self._env = env
        self._workdir = workdir
        self._clock = clock
        self._stop_timeout = stop_timeout
        self._processes: list[_Process] = []
        workdir.mkdir(parents=True, exist_ok=True)

    # -- state -------------------------------------------------------------------------

    def _alive(self) -> _Process | None:
        self.poll()
        alive = [item for item in self._processes if item.ended_at is None]
        return alive[-1] if alive else None

    def poll(self) -> None:
        """Record processes that exited on their own (an exit seam or a crash)."""
        for item in self._processes:
            if item.ended_at is not None:
                continue
            self._read_ready(item)
            code = item.popen.poll()
            if code is not None:
                self._ended(item, code)

    def _read_ready(self, item: _Process) -> None:
        if item.hold is not None and item.reached is None and item.ready.exists():
            item.reached = item.ready.read_text(encoding="utf-8").strip() or item.hold

    def _ended(self, item: _Process, code: int | None) -> None:
        """Record the end and the terminal seam: the hold seam only if the process was
        still held there (reached and never released), or the exit seam on a clean exit."""
        self._read_ready(item)
        item.exit_code = code
        item.ended_at = self._clock()
        if item.reached is not None and item.released_at is None:
            item.seam = item.reached
        elif item.exit_after is not None and code == 0:
            item.seam = item.exit_after

    def held_seam(self) -> str | None:
        """The seam the live worker is holding at, if it is holding."""
        item = self._alive()
        if item is None or item.released_at is not None:
            return None
        self._read_ready(item)
        return item.reached

    def spans(self) -> list[ProcessSpan]:
        self.poll()
        return [
            ProcessSpan(
                pid=item.popen.pid,
                started_at=item.started_at,
                ended_at=item.ended_at,
                seam=item.seam,
            )
            for item in self._processes
        ]

    def records(self) -> list[dict[str, object]]:
        """The process record, for the run report."""
        self.poll()
        return [
            {
                "pid": item.popen.pid,
                "started_at": item.started_at.isoformat(),
                "ended_at": None if item.ended_at is None else item.ended_at.isoformat(),
                "hold": item.hold,
                "exit_after": item.exit_after,
                "reached": item.reached,
                "released_at": None if item.released_at is None else item.released_at.isoformat(),
                "seam": item.seam,
                "exit_code": item.exit_code,
            }
            for item in self._processes
        ]

    # -- control -----------------------------------------------------------------------

    def start(self, *, hold: str | None = None, exit_after: str | None = None) -> int:
        if hold is not None and hold not in SEAMS:
            raise WorkerControlError(f"unknown seam {hold!r}")
        if exit_after is not None and exit_after not in SEAMS:
            raise WorkerControlError(f"unknown seam {exit_after!r}")
        if self._alive() is not None:
            raise WorkerControlError("a worker is already running; one at a time")
        index = len(self._processes) + 1
        ready = self._workdir / f"worker-{index}.ready"
        release = self._workdir / f"worker-{index}.release"
        env = dict(self._env)
        env["RESOLVEAI_RECOVERY_READY"] = str(ready)
        env["RESOLVEAI_RECOVERY_RELEASE"] = str(release)
        if hold is not None:
            env["RESOLVEAI_RECOVERY_HOLD"] = hold
        if exit_after is not None:
            env["RESOLVEAI_RECOVERY_EXIT_AFTER"] = exit_after
        started_at = self._clock()
        try:
            popen = subprocess.Popen(
                [sys.executable, "-m", "resolveai.worker"],
                env=env,
                cwd=str(repo_root()),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise WorkerControlError(f"worker did not start: {exc}") from exc
        self._processes.append(_Process(popen, started_at, ready, release, hold, exit_after))
        return popen.pid

    def release(self) -> None:
        item = self._alive()
        if item is None or item.hold is None:
            raise WorkerControlError("no held worker to release")
        if item.released_at is not None:
            raise WorkerControlError("the held worker was already released")
        self._read_ready(item)
        item.release.write_text("release", encoding="utf-8")
        item.released_at = self._clock()

    def _end(self, item: _Process, sig: int) -> None:
        if item.popen.poll() is None:
            os.kill(item.popen.pid, sig)
            try:
                item.popen.wait(timeout=self._stop_timeout)
            except subprocess.TimeoutExpired:
                os.kill(item.popen.pid, signal.SIGKILL)
                item.popen.wait(timeout=self._stop_timeout)
        self._ended(item, item.popen.returncode)

    def stop(self) -> None:
        """Stop the live worker (SIGTERM, then SIGKILL after the timeout)."""
        item = self._alive()
        if item is None:
            raise WorkerControlError("no worker is running")
        self._end(item, signal.SIGTERM)

    def kill(self) -> None:
        item = self._alive()
        if item is None:
            raise WorkerControlError("no worker is running")
        self._end(item, signal.SIGKILL)

    def wait_until_ready(self, timeout: float) -> bool:
        """Wait until the live held worker reaches its seam (for callers outside a script)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.held_seam() is not None:
                return True
            time.sleep(0.05)
        return False

    def close(self) -> None:
        """Kill any process still alive; the record keeps it."""
        for item in self._processes:
            if item.ended_at is None:
                self._end(item, signal.SIGKILL)
