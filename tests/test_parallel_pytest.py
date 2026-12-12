"""Parallel pytest: per-worker databases and ports, and the server-wide lock (offline)."""

from __future__ import annotations

import threading
import time

import pytest

from resolveai import testing
from resolveai.settings import (
    PYTEST_DATABASES,
    PYTEST_WORKER_DATABASES,
    Settings,
    SettingsError,
    load_settings,
)


def test_worker_names_map_to_their_own_database_and_ports(monkeypatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert testing.pytest_worker() is None
    assert testing.pytest_database() == "resolveai_pytest"
    assert testing.worker_port(8011) == 8011
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert testing.pytest_database() == "resolveai_pytest_gw0"
    assert testing.worker_port(8011) == 8111
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw15")
    assert testing.pytest_database() == "resolveai_pytest_gw15"
    assert testing.worker_port(8015) == 9615
    for bad in ("gw16", "worker1", "gw-1"):
        monkeypatch.setenv("PYTEST_XDIST_WORKER", bad)
        with pytest.raises(RuntimeError, match="at most 16 workers"):
            testing.pytest_database()


def test_ports_of_different_workers_never_collide(monkeypatch) -> None:
    used: set[int] = set()
    for worker in [None, *range(16)]:
        if worker is None:
            monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
        else:
            monkeypatch.setenv("PYTEST_XDIST_WORKER", f"gw{worker}")
        ports = {testing.worker_port(base) for base in (8011, 8013, 8015)}
        assert not ports & used
        used |= ports
    assert max(used) < testing.E2E_API_PORT


def test_a_worker_gets_its_own_database_in_every_url(monkeypatch) -> None:
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    settings = testing.pytest_database_settings(Settings())
    urls = [
        settings.database_url,
        settings.api_database_url,
        settings.auth_database_url,
        settings.worker_database_url,
        settings.simulator_database_url,
        settings.oracle_database_url,
    ]
    assert all(url.endswith("/resolveai_pytest_gw2") for url in urls)
    # The browser suite never uses a worker database.
    assert testing.e2e_settings(Settings()).database_url.endswith("/resolveai_pytest")


def test_only_pytest_databases_can_be_prepared(monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="Only a pytest database"):
        testing.swap_database("postgresql://u:p@127.0.0.1:55432/x", "resolveai_demo")
    with pytest.raises(RuntimeError, match="Only a pytest database"):
        testing.ensure_pytest_database("postgresql://u:p@127.0.0.1:1/x", "resolveai_demo")
    assert "resolveai_demo" not in PYTEST_DATABASES
    assert PYTEST_DATABASES == {"resolveai_pytest"} | PYTEST_WORKER_DATABASES
    assert len(PYTEST_WORKER_DATABASES) == 16


def test_settings_accept_worker_databases_and_refuse_others() -> None:
    base = "postgresql+psycopg://resolveai_demo:x@127.0.0.1:55432/"
    accepted = load_settings({"DATABASE_URL": base + "resolveai_pytest_gw3"})
    assert accepted.database_url.endswith("/resolveai_pytest_gw3")
    for name in ("resolveai_pytest_gw16", "resolveai_pytest_gwx", "postgres"):
        with pytest.raises(SettingsError, match="local ResolveAI database"):
            load_settings({"DATABASE_URL": base + name})


@pytest.fixture
def lock_root(tmp_path, monkeypatch):
    # The suite itself holds the real lock shared; these tests use their own files.
    monkeypatch.setattr(testing, "repo_root", lambda: tmp_path)
    return tmp_path


def _hold(exclusive: bool, entered: threading.Event, release: threading.Event, log, name):
    with testing.cluster_lock(exclusive=exclusive):
        log.append(f"{name} in")
        entered.set()
        release.wait(10)
        log.append(f"{name} out")


def _thread(exclusive: bool, log: list[str], name: str):
    entered, release = threading.Event(), threading.Event()
    thread = threading.Thread(target=_hold, args=(exclusive, entered, release, log, name))
    thread.start()
    return thread, entered, release


def test_shared_holders_run_together(lock_root) -> None:
    log: list[str] = []
    a, a_in, a_go = _thread(False, log, "a")
    b, b_in, b_go = _thread(False, log, "b")
    assert a_in.wait(5) and b_in.wait(5)
    a_go.set()
    b_go.set()
    a.join(5)
    b.join(5)


def test_an_exclusive_holder_waits_for_shared_ones_and_new_shared_ones_queue_behind_it(
    lock_root,
) -> None:
    log: list[str] = []
    reader, reader_in, reader_go = _thread(False, log, "reader")
    assert reader_in.wait(5)
    writer, writer_in, writer_go = _thread(True, log, "writer")
    time.sleep(0.3)
    assert not writer_in.is_set()  # a test is still running
    late, late_in, late_go = _thread(False, log, "late")
    time.sleep(0.3)
    assert not late_in.is_set()  # queued behind the waiting writer, not starving it
    reader_go.set()
    assert writer_in.wait(5)
    time.sleep(0.2)
    assert not late_in.is_set()  # still excluded while the writer holds the lock
    writer_go.set()
    assert late_in.wait(5)
    late_go.set()
    for thread in (reader, writer, late):
        thread.join(5)
    assert log == ["reader in", "reader out", "writer in", "writer out", "late in", "late out"]


def test_a_current_database_is_neither_locked_nor_migrated(settings, monkeypatch) -> None:
    assert testing.schema_is_current(settings)

    def refuse(*_args, **_kwargs):
        raise AssertionError("a current database took the exclusive lock or migrated")

    monkeypatch.setattr(testing, "cluster_lock", refuse)
    monkeypatch.setattr(testing, "migrate", refuse)
    testing.prepare_database(settings)


def test_a_stale_database_is_created_and_migrated_under_the_exclusive_lock(monkeypatch) -> None:
    from contextlib import contextmanager

    events: list[str] = []

    @contextmanager
    def lock(*, exclusive: bool):
        events.append(f"lock exclusive={exclusive}")
        yield
        events.append("unlock")

    monkeypatch.setattr(testing, "schema_is_current", lambda _settings: False)
    monkeypatch.setattr(testing, "cluster_lock", lock)
    monkeypatch.setattr(testing, "ensure_pytest_database", lambda _url, name: events.append(name))
    monkeypatch.setattr(testing, "migrate", lambda _settings: events.append("migrate"))
    testing.prepare_database(testing.pytest_database_settings(Settings(), "resolveai_pytest_gw1"))
    assert events == ["lock exclusive=True", "resolveai_pytest_gw1", "migrate", "unlock"]
