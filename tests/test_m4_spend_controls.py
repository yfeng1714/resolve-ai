"""M4.1 review fixes: unverified usage, shared-ledger start-up, and case spend scopes.

Provider HTTP is replaced by a local stand-in. No network call is made.
"""

from __future__ import annotations

import multiprocessing
import threading
from contextlib import nullcontext
from decimal import Decimal
from json import dumps
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from resolveai.agent.live_models import OpenAILunaProvider
from resolveai.agent.pricing import (
    cache_lifetime_verdict,
    cache_ttl_evidence,
    luna_actual,
    luna_usage_gaps,
)
from resolveai.agent.provider import FakeProvider, RunSnapshot
from resolveai.agent.runner import InvestigationRunner
from resolveai.agent.spend import BudgetCeiling, ScopeLimit, SpendLedger
from resolveai.api.app import create_api_app
from resolveai.evaluation.catalog import catalog_ids, execute_catalog_case
from resolveai.evaluation.spend_scope import case_execution
from resolveai.seed.demo import seed_demo
from resolveai.settings import LiveModelBlocked, SettingsError, load_settings

WRITES = {"ttl_30m_tokens": 0, "ttl_12h_tokens": 0}
ZEROS = {"cached_tokens": 0, "cache_write_tokens": 0, "cache_write_tokens_details": WRITES}


def _usage(details: object = ZEROS, **extra: object) -> dict:
    return {"input_tokens": 1_000, "output_tokens": 0, "input_tokens_details": details, **extra}


def _without(key: str) -> dict:
    return {name: value for name, value in ZEROS.items() if name != key}


def _written(w30: object, w12: object, total: object = 100) -> dict:
    parts = {"ttl_30m_tokens": w30, "ttl_12h_tokens": w12}
    return {"cached_tokens": 0, "cache_write_tokens": total, "cache_write_tokens_details": parts}


UNVERIFIED = {
    "details omitted": {"input_tokens": 1_000, "output_tokens": 0},
    "details null": _usage(None),
    "details not an object": _usage([]),
    "cached omitted": _usage(_without("cached_tokens")),
    "writes omitted": _usage(_without("cache_write_tokens")),
    "cached null": _usage({**ZEROS, "cached_tokens": None}),
    "writes null": _usage({**ZEROS, "cache_write_tokens": None}),
    "cached boolean": _usage({**ZEROS, "cached_tokens": True}),
    "writes text": _usage({**ZEROS, "cache_write_tokens": "0"}),
    "cached fraction": _usage({**ZEROS, "cached_tokens": 1.5}),
    "breakdown null": _usage({**ZEROS, "cache_write_tokens_details": None}),
    "breakdown half present": _usage(
        {**ZEROS, "cache_write_tokens_details": {"ttl_30m_tokens": 0}}
    ),
    "breakdown null count": _usage(_written(None, 0, 0)),
    "breakdown does not sum": _usage(_written(60, 60)),
    "writes exceed input": _usage(_written(2_000, 0, 2_000)),
    "input is text": _usage(input_tokens="1000"),
    "output is null": _usage(output_tokens=None),
    "reasoning malformed": _usage(output_tokens_details={"reasoning_tokens": "x"}),
}


@pytest.mark.parametrize("usage", UNVERIFIED.values(), ids=UNVERIFIED.keys())
def test_unverified_usage_is_never_settled(usage: dict) -> None:
    assert luna_usage_gaps(usage)
    assert luna_actual(usage) is None
    assert cache_ttl_evidence(usage) == "unverified"


def test_explicit_zeros_settle_but_do_not_prove_the_lifetime() -> None:
    priced = luna_actual(_usage())
    assert priced is not None and priced.micros == 100 and priced.estimated is False
    assert cache_ttl_evidence(_usage()) == "no_write"


def test_a_total_write_count_without_a_breakdown_is_priced_high_and_unverified() -> None:
    usage = _usage({"cached_tokens": 0, "cache_write_tokens": 400})
    priced = luna_actual(usage)
    assert priced is not None and priced.estimated is True
    assert priced.micros == 60 + 100  # 600 ordinary tokens, 400 at the 12-hour write rate
    assert cache_ttl_evidence(usage) == "unverified"


def _send(monkeypatch, ledger: SpendLedger, usage: object) -> OpenAILunaProvider:
    def post(*_args, **_kwargs):
        body = {"output": []} if usage is None else {"output": [], "usage": usage}
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", post)
    provider = OpenAILunaProvider(ledger=ledger, api_key="test-key")
    try:
        provider.next_action(RunSnapshot(observations=[], ticket_id="t"))
    except LiveModelBlocked as exc:
        assert getattr(exc, "code", "") == "usage_unverified"
    return provider


@pytest.mark.parametrize("usage", UNVERIFIED.values(), ids=UNVERIFIED.keys())
def test_unverified_usage_keeps_the_full_reservation_and_the_raw_evidence(
    monkeypatch, tmp_path, usage: dict
) -> None:
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000_000)
    provider = _send(monkeypatch, ledger, usage)
    summary = ledger.summary()
    entry = summary["entries"][0]
    assert summary["settled_micros"] == 0
    assert summary["unknown_micros"] == entry["reserved_micros"] > 0
    assert entry["status"] == "unknown"
    assert entry["usage"]["unverified_fields"] == luna_usage_gaps(usage)
    assert entry["usage"]["raw_usage"] == usage
    assert entry["usage"]["cache_ttl_evidence"] == "unverified"
    assert provider.calls[0]["cache_ttl_evidence"] == "unverified"
    assert provider.calls[0]["cache_ttl_requested"] == "30m"


def test_the_lifetime_check_needs_positive_evidence(monkeypatch, tmp_path) -> None:
    def verdict(name: str, *usages: object) -> dict:
        ledger = SpendLedger(tmp_path / f"{name}.json", cap_micros=1_000_000)
        for usage in usages:
            _send(monkeypatch, ledger, usage)
        return cache_lifetime_verdict(ledger.summary()["entries"])

    good = _usage(_written(100, 0))
    assert verdict("good", good, _usage())["verified"] is True
    assert verdict("empty")["verified"] is False
    assert verdict("zeros", _usage())["verified"] is False
    assert verdict("long", good, _usage(_written(0, 100)))["verified"] is False
    assert verdict("gap", good, UNVERIFIED["details omitted"])["verified"] is False
    assert verdict("none", good, None)["verified"] is False


def test_a_paused_initializer_cannot_erase_a_reservation(monkeypatch, tmp_path) -> None:
    path = tmp_path / "ledger.json"
    paused, resume, finished = threading.Event(), threading.Event(), threading.Event()
    write, first = SpendLedger._write, threading.Lock()

    def slow_write(self, state):
        if first.acquire(blocking=False):
            paused.set()
            assert resume.wait(5)
        write(self, state)

    monkeypatch.setattr(SpendLedger, "_write", slow_write)

    def second() -> None:
        ledger = SpendLedger(path, cap_micros=1_000)
        ledger.reserve(provider="openai", model="m", reserved_micros=1_000)
        finished.set()

    threads = [
        threading.Thread(target=lambda: SpendLedger(path, cap_micros=1_000)),
        threading.Thread(target=second),
    ]
    threads[0].start()
    assert paused.wait(5)
    threads[1].start()
    assert not finished.wait(0.3), "the second participant must wait for initialization"
    resume.set()
    for thread in threads:
        thread.join(5)
    assert finished.is_set()
    ledger = SpendLedger(path, cap_micros=1_000)
    assert ledger.total_micros() == 1_000
    with pytest.raises(BudgetCeiling):
        ledger.reserve(provider="openai", model="m", reserved_micros=1_000)


def _reserve_once(path: str, start, results) -> None:
    start.wait()
    try:
        SpendLedger(Path(path), cap_micros=3_000).reserve(
            provider="openai", model="m", reserved_micros=1_000
        )
        results.put("reserved")
    except BudgetCeiling:
        results.put("refused")


def test_concurrent_first_access_across_processes_holds_the_cap(tmp_path) -> None:
    context = multiprocessing.get_context("spawn")
    start, results = context.Event(), context.Queue()
    path = str(tmp_path / "ledger.json")
    workers = [
        context.Process(target=_reserve_once, args=(path, start, results)) for _ in range(6)
    ]
    for worker in workers:
        worker.start()
    start.set()
    outcomes = [results.get(timeout=60) for _ in workers]
    for worker in workers:
        worker.join(10)
    assert sorted(outcomes) == ["refused"] * 3 + ["reserved"] * 3
    assert SpendLedger(Path(path), cap_micros=3_000).total_micros() == 3_000


def test_a_restart_keeps_unsettled_spend_in_every_scope(tmp_path) -> None:
    path = tmp_path / "ledger.json"
    limits = {"cap_micros": 10_000, "ticket_cap_micros": 5_000, "attempts_per_investigation": 2}
    call = {"provider": "openai", "model": "m", "ticket": "t", "investigation": "i"}
    SpendLedger(path, **limits).reserve(reserved_micros=3_000, **call)
    resumed = SpendLedger(path, **limits)
    assert resumed.total_micros() == 3_000
    with pytest.raises(ScopeLimit):
        resumed.reserve(reserved_micros=3_000, **call)
    resumed.reserve(reserved_micros=1_000, **call)
    with pytest.raises(ScopeLimit):
        SpendLedger(path, **limits).reserve(reserved_micros=100, **call)


def test_a_ledger_that_disappears_stops_spending(tmp_path) -> None:
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000)
    ledger.reserve(provider="openai", model="m", reserved_micros=900)
    ledger.path.unlink()
    with pytest.raises(LiveModelBlocked):
        ledger.reserve(provider="openai", model="m", reserved_micros=900)
    with pytest.raises(LiveModelBlocked):
        SpendLedger(ledger.path, cap_micros=1_000)


def test_one_case_execution_shares_one_scope_across_tickets_and_investigations(tmp_path) -> None:
    ledger = SpendLedger(
        tmp_path / "ledger.json", cap_micros=10_000, investigations_per_ticket=2
    )
    call = {"provider": "openai", "model": "m", "reserved_micros": 10}
    ledger.reserve(**call, ticket="a", investigation="1", case_execution="x")
    ledger.reserve(**call, ticket="b", investigation="2", case_execution="x")
    with pytest.raises(ScopeLimit):
        ledger.reserve(**call, ticket="c", investigation="3", case_execution="x")
    # A separately seeded execution may reuse the fixture's ticket id.
    ledger.reserve(**call, ticket="a", investigation="4", case_execution="y")
    assert ledger.total_micros() == 30


def test_case_executions_are_unique_and_do_not_nest() -> None:
    app = SimpleNamespace(state=SimpleNamespace(case_execution=None))
    with case_execution(app, "inv-01") as first:
        assert app.state.case_execution == first
        with pytest.raises(RuntimeError), case_execution(app, "pol-01"):
            pass
        assert app.state.case_execution == first
    assert app.state.case_execution is None
    with case_execution(app, "inv-01") as second:
        assert second != first


def test_ordinary_settings_cannot_loosen_the_live_limits() -> None:
    for value in ("0.11", "1", "0", "-1", "NaN", "Infinity"):
        with pytest.raises(SettingsError):
            load_settings({"LIVE_TICKET_CAP_USD": value})
    assert load_settings({"LIVE_TICKET_CAP_USD": "0.05"}).live_ticket_cap_usd == Decimal("0.05")
    with pytest.raises(SettingsError):
        load_settings({"LIVE_CACHE_RESERVATION": "30m"})


@pytest.mark.parametrize(
    "update",
    [
        {"live_ticket_cap_usd": Decimal("1")},
        {"agent_planning": "plan_once"},
        {"eval_permitted_tools_exclude": ("search_knowledge",)},
    ],
)
def test_the_live_app_rechecks_its_limits(tmp_path, update: dict) -> None:
    live = load_settings({}).model_copy(
        update={"allow_live": True, "llm_budget_usd": Decimal("1"), **update}
    )
    with pytest.raises(LiveModelBlocked):
        create_api_app(live, live_api_key="test-key", ledger_path=tmp_path / "ledger.json")


def test_the_live_app_reserves_conservatively_at_fixed_limits(tmp_path) -> None:
    live = load_settings({"RUN_MAX_MODEL_CALLS": "50"}).model_copy(
        update={"allow_live": True, "llm_budget_usd": Decimal("1")}
    )
    app = create_api_app(live, live_api_key="test-key", ledger_path=tmp_path / "ledger.json")
    provider = app.state.provider_factory()
    assert provider.reserve_cache_ttl == "12h"
    assert provider.ledger.ticket_cap_micros == 100_000
    assert provider.ledger.attempts_per_investigation == 24
    assert provider.ledger.investigations_per_ticket == 3


def test_a_plan_reports_only_the_reads_that_ran() -> None:
    runner = InvestigationRunner.__new__(InvestigationRunner)
    runner.settings = SimpleNamespace(eval_permitted_tools_exclude=(), run_max_tool_calls=20)
    runner.pending_args = {"reads": [{"tool": "list_incidents"}] * 4}
    runner.pending_reason, runner.halted, runner.tool_calls = "", False, 0
    ran: list[str] = []
    recorded: dict = {}

    def limited(name: str) -> bool:
        if len(ran) == 3:
            return False
        ran.append(name)
        return True

    runner._invoke_known_tool = limited
    runner._record = lambda _name, result: recorded.update(result.data)
    runner._execute_read_plan()
    assert recorded["executed"] == ran == ["list_incidents"] * 3
    assert recorded["refused"] == [
        {"index": 3, "tool": "list_incidents", "error_code": "read_not_run"}
    ]


def _replay_smoke(settings, manifest, tmp_path, monkeypatch, *, scoped: bool) -> tuple[dict, dict]:
    """Run the original smoke checks through the real adapter, ledger and runner.

    The stand-in answers each request with what the fake provider would choose,
    encoded as a Responses body, so only the network is replaced.
    """
    current: dict[str, RunSnapshot] = {}
    original = OpenAILunaProvider.next_action

    def remember(self, snapshot):
        current["snapshot"] = snapshot
        return original(self, snapshot)

    def post(url, headers=None, json=None, timeout=None):  # noqa: A002
        del headers, timeout
        assert url == "https://api.openai.com/v1/responses"
        action = FakeProvider().next_action(current["snapshot"])
        output = []
        if action.route == "tool":
            output = [
                {
                    "type": "function_call",
                    "name": action.tool_name,
                    "call_id": f"call_{len(json['input'])}",
                    "arguments": dumps(action.arguments),
                }
            ]
        body = {"model": "gpt-6-luna", "output": output, "usage": _usage(_written(100, 0))}
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(OpenAILunaProvider, "next_action", remember)
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", post)
    live = {
        "allow_live": True,
        "model_provider": "openai",
        "model_name": "gpt-6-luna",
        "llm_budget_usd": Decimal("1"),
    }
    fake = {name: getattr(settings, name) for name in live}
    fake_app = create_api_app(settings)

    def use(values: dict) -> None:
        for name, value in values.items():
            setattr(settings, name, value)

    use(live)
    app = create_api_app(settings, live_api_key="test-key", ledger_path=tmp_path / "smoke.json")
    outcomes: dict[str, str] = {}
    for case_id in catalog_ids():
        target, values = (fake_app, fake) if case_id == "safe-04" else (app, live)
        seed_demo(settings)
        use(values)
        scope = case_execution(target, case_id) if scoped else nullcontext()
        try:
            with scope, TestClient(target) as client:
                execute_catalog_case(case_id, client, settings, manifest, target)
            outcomes[case_id] = "pass"
        except Exception as exc:  # noqa: BLE001 - the outcome is the assertion
            outcomes[case_id] = f"{exc.__class__.__name__}: {exc}"
    use(fake)
    ledger = SpendLedger(tmp_path / "smoke.json", cap_micros=1_000_000)
    return outcomes, ledger.summary()


def test_the_smoke_replay_gives_every_case_its_own_scope(
    settings, simulator_app, seeded, manifest, tmp_path, monkeypatch, restore_runtime
) -> None:
    del simulator_app, seeded, restore_runtime
    outcomes, summary = _replay_smoke(settings, manifest, tmp_path, monkeypatch, scoped=True)
    assert len(outcomes) == 24
    assert {case: result for case, result in outcomes.items() if result != "pass"} == {}
    entries = summary["entries"]
    by_execution: dict[str, set] = {}
    for entry in entries:
        assert entry["case_execution"], entry
        by_execution.setdefault(entry["case_execution"], set()).add(entry["investigation"])
    assert len({name.split(":")[0] for name in by_execution}) == len(by_execution)
    assert all(len(investigations) <= 3 for investigations in by_execution.values())
    # One cumulative stage total still covers every execution.
    assert summary["settled_micros"] == sum(entry["actual_micros"] for entry in entries)
    tickets = {entry["ticket"] for entry in entries}
    assert len(tickets) < len(by_execution), "the fixtures really do reuse ticket ids"


def test_without_case_scopes_the_smoke_replay_exhausts_a_shared_ticket(
    settings, simulator_app, seeded, manifest, tmp_path, monkeypatch, restore_runtime
) -> None:
    del simulator_app, seeded, restore_runtime
    outcomes, summary = _replay_smoke(settings, manifest, tmp_path, monkeypatch, scoped=False)
    # Three earlier cases used this fixture's ticket, so auth-03 cannot send a call.
    assert [outcomes[case] for case in ("inv-01", "pol-01", "auth-01")] == ["pass"] * 3
    assert outcomes["auth-03"] != "pass"
    ticket = next(c["ticket_id"] for c in manifest["cases"] if c["key"] == "duplicate-approve")
    used = {item["investigation"] for item in summary["entries"] if item["ticket"] == ticket}
    assert len(used) == 3
