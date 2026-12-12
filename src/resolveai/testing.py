"""Disposable databases used by pytest and Playwright.

Serial pytest and Playwright share ``resolveai_pytest`` on the local Postgres
server and must not run at the same time. Under pytest-xdist each worker uses its
own ``resolveai_pytest_gw<N>`` with its own lock. Nothing here reseeds
``resolveai_demo``.

The roles the migrations create and alter are shared by every database on the
server. Steps that change them (creating a database, migrating, a test that
downgrades past a role migration) hold the cluster lock exclusively; every test
and the browser servers hold it shared, so no role changes under a running test.
"""

from __future__ import annotations

import atexit
import fcntl
import os
import re
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from resolveai.seed.demo import seed_demo
from resolveai.settings import PYTEST_WORKER_DATABASES, Settings, load_settings, repo_root

PYTEST_DATABASE = "resolveai_pytest"
E2E_API_PORT = 18080
E2E_SIMULATOR_PORT = 18081
E2E_WEB_PORT = 15173
E2E_WEB_ORIGIN = f"http://127.0.0.1:{E2E_WEB_PORT}"
READY_PATH = ".pytest-db.ready"
CLUSTER_LOCK = ".pytest-cluster.lock"
CLUSTER_GATE = ".pytest-cluster.gate"


def pytest_worker() -> int | None:
    """The pytest-xdist worker number, or None outside a parallel run."""
    name = os.environ.get("PYTEST_XDIST_WORKER")
    if not name:
        return None
    match = re.fullmatch(r"gw(\d+)", name)
    if match is None or f"{PYTEST_DATABASE}_{name}" not in PYTEST_WORKER_DATABASES:
        raise RuntimeError(f"Unsupported pytest worker {name!r}: use at most 16 workers")
    return int(match.group(1))


def worker_port(base: int) -> int:
    """A test server port that no other pytest-xdist worker uses."""
    worker = pytest_worker()
    return base if worker is None else base + 100 * (worker + 1)


def pytest_database() -> str:
    worker = pytest_worker()
    return PYTEST_DATABASE if worker is None else f"{PYTEST_DATABASE}_gw{worker}"


def swap_database(url: str, database: str = PYTEST_DATABASE) -> str:
    if database != PYTEST_DATABASE and database not in PYTEST_WORKER_DATABASES:
        raise RuntimeError("Only a pytest database can be prepared by this helper")
    return make_url(url).set(database=database).render_as_string(hide_password=False)


def pytest_database_settings(base: Settings | None = None, database: str | None = None) -> Settings:
    base = base or load_settings()
    name = database or pytest_database()
    return base.model_copy(
        update={
            "database_url": swap_database(base.database_url, name),
            "api_database_url": swap_database(base.api_database_url, name),
            "auth_database_url": swap_database(base.auth_database_url, name),
            "worker_database_url": swap_database(base.worker_database_url, name),
            "simulator_database_url": swap_database(base.simulator_database_url, name),
            "oracle_database_url": swap_database(base.oracle_database_url, name),
        }
    )


def e2e_settings(base: Settings | None = None) -> Settings:
    # The browser suite always uses resolveai_pytest, never a worker database.
    return pytest_database_settings(base, PYTEST_DATABASE).model_copy(
        update={
            "simulator_base_url": f"http://127.0.0.1:{E2E_SIMULATOR_PORT}",
            "web_origin": E2E_WEB_ORIGIN,
        }
    )


def shell_exports(settings: Settings) -> str:
    values = {
        "DATABASE_URL": settings.database_url,
        "API_DATABASE_URL": settings.api_database_url,
        "AUTH_DATABASE_URL": settings.auth_database_url,
        "WORKER_DATABASE_URL": settings.worker_database_url,
        "SIMULATOR_DATABASE_URL": settings.simulator_database_url,
        "ORACLE_DATABASE_URL": settings.oracle_database_url,
        "SIMULATOR_BASE_URL": settings.simulator_base_url,
        "SIMULATOR_TOKEN": settings.simulator_token,
        "WEB_ORIGIN": settings.web_origin,
        "RESOLVEAI_API_PROXY": f"http://127.0.0.1:{E2E_API_PORT}",
    }
    return "".join(f"export {key}='{value}'\n" for key, value in values.items())


@contextmanager
def hold_test_database() -> Iterator[None]:
    database = pytest_database()
    worker = pytest_worker()
    path = repo_root() / (".pytest-db.lock" if worker is None else f".pytest-db-gw{worker}.lock")
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise RuntimeError(
            f"{database} is already in use. Wait for pytest or Playwright to finish."
        ) from exc
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


@contextmanager
def cluster_lock(*, exclusive: bool) -> Iterator[None]:
    """Hold the server-wide lock: shared to run against the roles, exclusive to change them.

    A plain shared/exclusive file lock lets a stream of overlapping shared holders
    starve a waiting exclusive one. Both sides first pass a gate; an exclusive holder
    keeps the gate until it has the lock, so new shared holders queue behind it.
    The same process must not ask for the exclusive lock while it holds the shared
    one: the two would wait for each other.
    """
    root = repo_root()
    gate = (root / CLUSTER_GATE).open("a+")
    lock = (root / CLUSTER_LOCK).open("a+")
    try:
        fcntl.flock(gate.fileno(), fcntl.LOCK_EX)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        finally:
            fcntl.flock(gate.fileno(), fcntl.LOCK_UN)
        yield
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()
        gate.close()


def ensure_pytest_database(admin_url: str, database: str | None = None) -> None:
    name = database or pytest_database()
    if name != PYTEST_DATABASE and name not in PYTEST_WORKER_DATABASES:
        raise RuntimeError("Only a pytest database can be created by this helper")
    maintenance = make_url(admin_url).set(database="postgres")
    engine = create_engine(
        maintenance.render_as_string(hide_password=False),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        with engine.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": name},
            ).scalar()
            if exists:
                return
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        engine.dispose()


def migrate(settings: Settings) -> None:
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": settings.database_url,
            "API_DATABASE_URL": settings.api_database_url,
            "AUTH_DATABASE_URL": settings.auth_database_url,
            "WORKER_DATABASE_URL": settings.worker_database_url,
            "SIMULATOR_DATABASE_URL": settings.simulator_database_url,
            "ORACLE_DATABASE_URL": settings.oracle_database_url,
            "PYTHONPATH": str(repo_root() / "src"),
        }
    )
    subprocess.check_call(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=repo_root(),
        env=env,
    )


def schema_is_current(settings: Settings) -> bool:
    """Whether the database exists and is already at the latest migration."""
    from alembic.script import ScriptDirectory

    head = ScriptDirectory(str(repo_root() / "migrations")).get_current_head()
    engine = create_engine(settings.database_url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
    except SQLAlchemyError:
        return False
    finally:
        engine.dispose()
    return version == head


def prepare_database(settings: Settings) -> None:
    """Create and migrate one pytest database while no test runs against the roles.

    A database that is already current needs neither, so it skips the exclusive
    lock: under pytest-xdist that would wait for every other worker's running test.
    """
    if schema_is_current(settings):
        return
    database = make_url(settings.database_url).database
    with cluster_lock(exclusive=True):
        ensure_pytest_database(load_settings().database_url, database)
        migrate(settings)


def prepare_pytest_settings() -> Settings:
    settings = pytest_database_settings()
    prepare_database(settings)
    return settings


def hold_for_browser() -> None:
    ready = repo_root() / READY_PATH
    ready.unlink(missing_ok=True)
    with hold_test_database():
        settings = e2e_settings()
        prepare_database(settings)
        with cluster_lock(exclusive=False):
            seed_demo(settings)
            ready.write_text("ok\n", encoding="utf-8")

            def _stop(signum: int, _frame: object) -> None:
                raise SystemExit(128 + signum)

            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
            try:
                signal.pause()
            finally:
                ready.unlink(missing_ok=True)


def clear_ready_marker() -> None:
    (repo_root() / READY_PATH).unlink(missing_ok=True)


def _stop_server(signum: int, process: subprocess.Popen[bytes] | None) -> None:
    clear_ready_marker()
    if process is not None and process.poll() is None:
        process.terminate()
    raise SystemExit(128 + signum)


def serve_simulator() -> None:
    """Prepare the pytest database, hold its lock, and run the simulator.

    Playwright starts web servers before global setup and treats a database
    health failure as a startup timeout. This command creates the database
    before the server listens.
    """
    ready = repo_root() / READY_PATH
    clear_ready_marker()
    process: subprocess.Popen[bytes] | None = None

    def _stop(signum: int, _frame: object) -> None:
        _stop_server(signum, process)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    atexit.register(clear_ready_marker)
    with hold_test_database(), ExitStack() as shared:
        try:
            settings = e2e_settings()
            prepare_database(settings)
            # Held while the browser suite runs, so no role changes under it.
            shared.enter_context(cluster_lock(exclusive=False))
            seed_demo(settings)
            ready.write_text("ok\n", encoding="utf-8")
            env = os.environ.copy()
            env.update(
                {
            "DATABASE_URL": settings.database_url,
            "API_DATABASE_URL": settings.api_database_url,
            "AUTH_DATABASE_URL": settings.auth_database_url,
            "WORKER_DATABASE_URL": settings.worker_database_url,
            "SIMULATOR_DATABASE_URL": settings.simulator_database_url,
            "ORACLE_DATABASE_URL": settings.oracle_database_url,
            "SIMULATOR_BASE_URL": settings.simulator_base_url,
                    "SIMULATOR_TOKEN": settings.simulator_token,
                    "WEB_ORIGIN": settings.web_origin,
                    "PYTHONPATH": str(repo_root() / "src"),
                    "UV_CACHE_DIR": str(repo_root() / ".uv-cache"),
                }
            )
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "resolveai.simulator.app:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(E2E_SIMULATOR_PORT),
                    "--app-dir",
                    "src",
                ],
                cwd=repo_root(),
                env=env,
            )
            code = process.wait()
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            clear_ready_marker()
        raise SystemExit(code)


def wait_ready() -> None:
    """Write the readiness marker and wait until SIGTERM removes it."""
    ready = repo_root() / READY_PATH
    clear_ready_marker()
    ready.write_text("ok\n", encoding="utf-8")

    def _stop(signum: int, _frame: object) -> None:
        _stop_server(signum, None)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    atexit.register(clear_ready_marker)
    signal.pause()


def main(argv: list[str]) -> None:
    command = argv[1] if len(argv) > 1 else ""
    if command == "prepare":
        with hold_test_database():
            prepare_pytest_settings()
        return
    if command == "env":
        sys.stdout.write(shell_exports(e2e_settings()))
        return
    if command == "hold":
        hold_for_browser()
        return
    if command == "serve-simulator":
        serve_simulator()
        return
    if command == "wait-ready":
        wait_ready()
        return
    raise SystemExit(
        "usage: python -m resolveai.testing [prepare|env|hold|serve-simulator|wait-ready]"
    )


if __name__ == "__main__":
    main(sys.argv)
