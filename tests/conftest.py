from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from resolveai.api.app import create_api_app
from resolveai.evaluation.m4 import stage
from resolveai.evaluation.m4.dataset import CaseRecord, example_bundle_path, load_case_records
from resolveai.evaluation.m4.labels import load_label_records
from resolveai.evaluation.m4.oracle import oracle_engine
from resolveai.evaluation.m4.scheduler import HarnessConfig, database_clock
from resolveai.evaluation.m4.seeder import tenant_parties
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.evaluation.m4.workers import WorkerControl, worker_environment
from resolveai.seed.demo import load_manifest, seed_demo
from resolveai.simulator.app import create_simulator_app
from resolveai.testing import cluster_lock, worker_port
from resolveai.tools.client import SimulatorClient

# Each pytest-xdist worker gets its own ports and database (resolveai.testing).
SIMULATOR_PORT = worker_port(8011)


def pytest_configure(config) -> None:
    config.addinivalue_line(
        "markers",
        "cluster_exclusive: changes server-wide state (database roles); runs while no "
        "other test runs, in this or any parallel pytest process",
    )


@pytest.fixture(autouse=True)
def _cluster_lock(request) -> Iterator[None]:
    """Every test runs against the shared database roles; a marked test changes them."""
    exclusive = request.node.get_closest_marker("cluster_exclusive") is not None
    with cluster_lock(exclusive=exclusive):
        yield


@pytest.fixture(scope="session")
def settings():
    from resolveai.testing import hold_test_database, prepare_pytest_settings

    with hold_test_database():
        prepared = prepare_pytest_settings()
        yield prepared.model_copy(
            update={"simulator_base_url": f"http://127.0.0.1:{SIMULATOR_PORT}"}
        )


@pytest.fixture(scope="session")
def migrated(settings):
    yield settings


@pytest.fixture(scope="session")
def simulator_app(settings, migrated):
    del migrated
    app = create_simulator_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=SIMULATOR_PORT, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            response = httpx.get(f"http://127.0.0.1:{SIMULATOR_PORT}/health", timeout=0.3)
        except httpx.HTTPError:
            time.sleep(0.1)
            continue
        if response.status_code == 200:
            break
    else:
        raise RuntimeError("simulator test server did not become healthy")
    yield app
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="session")
def api_app(settings, simulator_app):
    del simulator_app
    return create_api_app(settings)


@pytest.fixture
def seeded(settings, migrated):
    del migrated
    seed_demo(settings)
    yield


@pytest.fixture
def client(api_app, seeded) -> Iterator[TestClient]:
    del seeded
    with TestClient(api_app) as test_client:
        yield test_client


@pytest.fixture
def manifest() -> dict:
    return load_manifest()


@pytest.fixture
def restore_runtime(api_app, settings):
    provider = api_app.state.provider_factory
    tools = api_app.state.tool_client_factory
    snapshot = settings.model_dump()
    yield
    api_app.state.provider_factory = provider
    api_app.state.tool_client_factory = tools
    for name, value in snapshot.items():
        setattr(settings, name, value)


# ---- M4 harness: a logging simulator, the in-process API and worker control ----------
# Used by the replay and S0 modules.

REPLAY_PORT = worker_port(8015)


@pytest.fixture(scope="module")
def replay_simulator(settings, migrated):
    del migrated
    logged = settings.model_copy(
        update={
            "simulator_request_log": True,
            "eval_harness": True,
            "simulator_allow_faults": True,
            "simulator_base_url": f"http://127.0.0.1:{REPLAY_PORT}",
        }
    )
    server = uvicorn.Server(
        uvicorn.Config(
            create_simulator_app(logged), host="127.0.0.1", port=REPLAY_PORT, log_level="warning"
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if httpx.get(f"{logged.simulator_base_url}/health", timeout=0.3).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    else:
        raise RuntimeError("replay simulator did not become healthy")
    yield logged
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def harness(replay_simulator, settings, client, api_app, restore_runtime, tmp_path: Path):
    """The demo baseline, an API wired to the logging simulator, and worker control."""
    del client, restore_runtime
    logged = replay_simulator
    settings.simulator_allow_faults = True
    api_app.state.tool_client_factory = lambda _settings: SimulatorClient(logged)
    oracle = oracle_engine(logged)
    workers = WorkerControl(
        worker_environment(logged), workdir=tmp_path / "workers", clock=database_clock(oracle)
    )
    config = HarnessConfig(
        settings=logged,
        client_factory=lambda: TestClient(api_app),
        parties=tenant_parties(),
        oracle=oracle,
        workers=workers,
    )
    try:
        yield config
    finally:
        workers.close()
        oracle.dispose()


# ---- M4 S2 and S3: a stage environment on the live path, answered by a stand-in ------
# Used by the S2 and S3 modules. No network: the live adapter's sender is the stand-in.


def _no_network(*_args, **_kwargs):
    raise AssertionError("no network in a stand-in stage")


@pytest.fixture(scope="module")
def m4_example() -> tuple[dict[str, CaseRecord], dict[str, dict]]:
    records = {r.case_id: r for r in load_case_records(example_bundle_path())}
    labels = {label["case_id"]: label for label in load_label_records(example_bundle_path())}
    return records, labels


@pytest.fixture
def stage_env(replay_simulator, settings, seeded, restore_runtime, tmp_path: Path, monkeypatch):
    """Build a stage environment on the logging simulator with a chosen stand-in."""
    del seeded, restore_runtime
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    logged = replay_simulator
    built: list = []

    def make(stand_in: ResponsesStandIn, *, standing: bool = False, cap: str = "2"):
        base = settings.model_copy(update={"simulator_base_url": logged.simulator_base_url})
        app, app_settings = stage.build_app(
            base,
            cap_usd=Decimal(cap),
            ledger_path=tmp_path / "stage" / "ledger.json",
            api_key=STAND_IN_KEY,
            transport=stand_in,
            reserve_cache_ttl="30m",
        )
        fake_app = stage.build_fake_app(base)
        for target in (app, fake_app):
            target.state.tool_client_factory = lambda _settings: SimulatorClient(logged)
        oracle = oracle_engine(logged)
        workers = WorkerControl(
            worker_environment(logged), workdir=tmp_path / "workers", clock=database_clock(oracle)
        )
        built.append((workers, oracle))
        harness = HarnessConfig(
            settings=logged,
            client_factory=lambda: TestClient(app),
            parties=tenant_parties(),
            oracle=oracle,
            workers=None if standing else workers,
            live_allowed=True,
            start_standing_worker=not standing,
        )
        return stage.StageEnv(
            harness,
            app,
            app.state.provider_factory,
            app_settings,
            standing=workers if standing else None,
            fake_app=fake_app,
        )

    yield make
    for workers, oracle in built:
        workers.close()
        oracle.dispose()
