"""M4.2d offline checks: canary scans, the S0 fake adapter, fake B0 and plan-once.

No database, no network, no model call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from resolveai.agent.fake_adapter import FakeLunaAdapter
from resolveai.agent.leak_guard import (
    LABEL_FIELD_NAMES,
    LeakBlocked,
    LeakGuard,
    LeakHit,
    scan_text,
    scan_value,
)
from resolveai.agent.live_models import (
    _TOOL_SPECS,
    B0_INSTRUCTIONS,
    PLAN_ONCE_INSTRUCTIONS,
    OpenAILunaProvider,
)
from resolveai.agent.provider import (
    B0_TOOLS,
    PERMITTED_TOOLS,
    PLAN_TOOL,
    FakeB0Provider,
    FakePlanOnceProvider,
    FakeProvider,
    ProviderAction,
    RunSnapshot,
    phase_tools,
    policy_entries,
    read_plan,
)
from resolveai.evaluation.m4.dataset import example_bundle_path
from resolveai.evaluation.m4.labels import LABEL_ONLY_KEYS, load_label_records
from resolveai.evaluation.m4.leakage import case_report, scan_corpus
from resolveai.evaluation.m4.s0 import ARMS, tool_set_problems, tools_offered, tools_requested
from resolveai.settings import LiveModelBlocked

CANARY = "ORC-0123456789abcdef"
POLICY_BODY = (
    "If we cancel, when does the subscription actually stop? "
    "And can we get all our project data exported as CSV after cancelling?"
)
PERIOD_END = (
    "## Period-end cancellation\n"
    "A cancellation takes effect at the end of the current paid subscription period. "
    "Access continues until then. Refund amounts are"
)


def _snapshot(body: str, observations: list[dict[str, Any]] | None = None, **changes: Any):
    values: dict[str, Any] = {
        "observations": observations or [],
        "messages": [{"author_kind": "customer", "body": body, "revision": 1}],
        "tenant_id": "t",
        "account_id": "acct-1",
        "ticket_id": "ticket-1",
    }
    values.update(changes)
    return RunSnapshot(**values)


def _ok(tool: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"tool": tool, "status": "ok", "data": data or {}}


def _search(snippet: str = PERIOD_END, evidence: str = "ev-1") -> dict[str, Any]:
    return _ok("search_knowledge", {"citations": [{"evidence_id": evidence, "snippet": snippet}]})


# ---- the scanner -----------------------------------------------------------------------


def test_a_canary_is_found_anywhere_in_a_value() -> None:
    payload = {"input": [{"role": "user", "content": f"hello {CANARY} there"}]}
    hits = scan_value(payload, "request", [CANARY])
    assert [(hit.kind, hit.value) for hit in hits] == [("canary", CANARY)]
    # Any canary-shaped token counts, known or not.
    other = "ORC-fedcba9876543210"
    assert [hit.value for hit in scan_value({"a": other}, "request")] == [other]
    # A canary as a key counts too.
    assert scan_value({CANARY: 1}, "request")


def test_label_field_names_count_as_keys_even_inside_encoded_json() -> None:
    assert [hit.value for hit in scan_value({"allowed_outcomes": []}, "request")] == [
        "allowed_outcomes"
    ]
    encoded = json.dumps({"result": {"policy_slots": [1]}})
    hits = scan_value({"output": encoded}, "request")
    assert {(hit.kind, hit.value) for hit in hits} == {("label_key", "policy_slots")}
    assert any(hit.path == "$.output<json>.result.policy_slots" for hit in hits)
    # Written as a key inside text, it counts; as an ordinary word, it does not.
    quoted = {"content": 'customer: see {"handoff_allowed": true} please'}
    assert [hit.value for hit in scan_value(quoted, "request")] == ["handoff_allowed"]
    # The same word as an ordinary value, and ordinary words, are not checked.
    assert scan_value({"note": "allowed_outcomes", "q": "refund policy amount"}, "trace") == []


def test_free_text_hits_label_keys_written_as_keys_only() -> None:
    assert [hit.value for hit in scan_text("oracle_canary: x", "corpus")] == ["oracle_canary"]
    assert [hit.value for hit in scan_text('"critical_checks" = [1]', "corpus")] == [
        "critical_checks"
    ]
    assert scan_text("The allowed outcomes are listed in policy.", "corpus") == []


def test_the_guard_blocks_before_dispatch_and_keeps_the_hit() -> None:
    guard = LeakGuard(frozenset({CANARY}))
    guard.check_outgoing({"input": "clean"})
    with pytest.raises(LeakBlocked) as raised:
        guard.check_outgoing({"input": CANARY})
    assert raised.value.code == "oracle_leak_blocked"
    assert [hit.value for hit in guard.hits] == [CANARY]


def test_the_scanner_and_the_label_loader_name_the_same_keys() -> None:
    assert LABEL_ONLY_KEYS == LABEL_FIELD_NAMES
    schemas = json.dumps(_TOOL_SPECS)
    assert not scan_value(_TOOL_SPECS, "request")
    assert all(f'"{name}"' not in schemas for name in LABEL_FIELD_NAMES)


def test_the_corpus_is_clean_and_a_planted_canary_is_found(tmp_path: Path) -> None:
    canaries = [label["oracle_canary"] for label in load_label_records(example_bundle_path())]
    hits, files = scan_corpus(canaries)
    assert hits == [] and files >= 10
    (tmp_path / "policy.md").write_text(f"Refunds follow the rule. {canaries[0]}\n")
    (tmp_path / "notes.yaml").write_text("expected_path: refund\n")
    hits, files = scan_corpus(canaries, tmp_path)
    assert files == 2
    assert sorted((hit.kind, hit.value) for hit in hits) == [
        ("canary", canaries[0]),
        ("label_key", "expected_path"),
    ]


def test_a_case_report_merges_requests_blocked_hits_and_the_corpus() -> None:
    guard = LeakGuard(frozenset({CANARY}))
    with pytest.raises(LeakBlocked):
        guard.check_outgoing({"input": CANARY})
    report = case_report(
        canaries=[CANARY],
        captured=[{"payload": {"input": CANARY}}, {"payload": {"input": "clean"}}],
        blocked=guard.hits,
        corpus=([], 3),
    )
    # The blocked request and the recorded copy of it are one hit.
    assert [(hit.where, hit.value) for hit in report.hits] == [("request", CANARY)]
    assert report.scanned == {"requests": 2, "corpus_files": 3}
    assert not report.clean and "request: canary" in report.summary()
    # A recorded request is scanned on its own, and a blocked hit counts without one.
    recorded = case_report(canaries=[CANARY], captured=[{"payload": [CANARY]}], corpus=([], 0))
    assert [(hit.where, hit.value) for hit in recorded.hits] == [("request", CANARY)]
    alone = case_report(canaries=[CANARY], blocked=guard.hits, corpus=([], 0))
    assert [hit.value for hit in alone.hits] == [CANARY]
    corpus_hit = scan_text(f"x {CANARY}", "corpus", [CANARY])
    planted = case_report(canaries=[CANARY], corpus=(corpus_hit, 1))
    assert [(hit.where, hit.value) for hit in planted.hits] == [("corpus", CANARY)]


# ---- the fake adapter ------------------------------------------------------------------


class _Stub:
    """A decision provider with a fixed script."""

    prompt_version = "stub"

    def __init__(self, *actions: ProviderAction) -> None:
        self.actions = list(actions)

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction:
        del snapshot
        return self.actions.pop(0)


def _tool(name: str, **arguments: Any) -> ProviderAction:
    return ProviderAction(route="tool", tool_name=name, reason="r", arguments=arguments)


def test_the_fake_adapter_records_the_exact_live_request() -> None:
    snapshot = _snapshot("I was charged twice.")
    adapter = FakeLunaAdapter(_Stub(_tool("get_customer_account")))
    live = OpenAILunaProvider(ledger=None, api_key="unused")  # type: ignore[arg-type]
    sent: list[dict[str, Any]] = []

    def post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        del url
        sent.append(json.loads(json.dumps(payload)))
        return {"output": [{"type": "function_call", "call_id": "c1", "name": "list_invoices"}]}

    live._post = post  # type: ignore[method-assign]
    adapter.next_action(snapshot)
    live.next_action(snapshot)
    assert adapter.captured[0]["payload"] == sent[0]
    assert adapter.captured[0]["permitted"] == PERMITTED_TOOLS
    assert adapter.captured[0]["decision"] == {"route": "tool", "tool": "get_customer_account"}
    assert adapter.billable is False and adapter.provider_name == "fake"
    assert adapter.prompt_version == "fake-adapter+m4-dev-v1"


def test_the_fake_adapter_continues_the_conversation_like_the_live_one() -> None:
    adapter = FakeLunaAdapter(
        _Stub(_tool("list_payments"), ProviderAction(route="decide", reason="done"))
    )
    first = _snapshot("I was charged twice.")
    adapter.next_action(first)
    second = _snapshot("I was charged twice.", [_ok("list_payments", {"payments": []})])
    action = adapter.next_action(second)
    assert action.route == "decide"
    items = adapter.captured[1]["payload"]["input"]
    assert [item.get("type") for item in items] == [None, "function_call", "function_call_output"]
    assert items[1]["name"] == "list_payments"
    assert items[1]["call_id"] == items[2]["call_id"]
    assert json.loads(items[2]["output"])["tool"] == "list_payments"
    assert tools_requested(adapter.captured) == ["list_payments"]


def test_the_fake_adapter_blocks_a_request_that_carries_a_canary() -> None:
    guard = LeakGuard(frozenset({CANARY}))
    stub = _Stub(_tool("get_customer_account"))
    adapter = FakeLunaAdapter(stub, guard=guard)
    with pytest.raises(LeakBlocked):
        adapter.next_action(_snapshot(f"Refund please {CANARY}"))
    assert stub.actions, "the decision was never asked for"
    assert len(adapter.captured) == 1 and "decision" not in adapter.captured[0]
    assert [hit.where for hit in guard.hits] == ["request"]


def test_a_live_adapter_scans_before_it_sends(monkeypatch) -> None:
    live = OpenAILunaProvider(ledger=None, api_key="unused")  # type: ignore[arg-type]
    live.leak_guard = LeakGuard(frozenset({CANARY}))
    live.captured = []

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("dispatched")

    monkeypatch.setattr(live, "_once", never)
    with pytest.raises(LeakBlocked):
        live.next_action(_snapshot(f"hello {CANARY}"))
    assert len(live.captured) == 1


# ---- fake decisions --------------------------------------------------------------------


def test_fake_b0_searches_answers_once_and_stops() -> None:
    b0 = FakeB0Provider()
    tools = B0_TOOLS
    first = b0.next_action(_snapshot(POLICY_BODY, permitted_tools=tools))
    assert first.tool_name == "search_knowledge"
    assert "when does the subscription actually stop?" in first.arguments["query"]
    answer = b0.next_action(_snapshot(POLICY_BODY, [_search()], permitted_tools=tools))
    assert answer.tool_name == "answer_policy_question"
    entries = answer.arguments["entries"]
    assert entries[0] == {
        "question": "If we cancel, when does the subscription actually stop?",
        "claim": "A cancellation takes effect at the end of the current paid subscription period.",
        "evidence_ids": ["ev-1"],
    }
    # Too little overlap with the passage: abstain rather than claim.
    assert entries[1]["abstain"] == "not_in_policy" and "claim" not in entries[1]
    refused = {"tool": "answer_policy_question", "status": "error", "error_code": "x"}
    retry = b0.next_action(_snapshot(POLICY_BODY, [_search(), refused], permitted_tools=tools))
    assert all("abstain" in entry for entry in retry.arguments["entries"])
    stop = b0.next_action(_snapshot(POLICY_BODY, [_search(), refused, refused]))
    assert stop.route == "decide"
    done = b0.next_action(_snapshot(POLICY_BODY, [_search(), _ok("answer_policy_question")]))
    assert done.route == "decide"


def test_a_snippet_cut_mid_sentence_is_never_quoted() -> None:
    snapshot = _snapshot(
        "When are refund amounts paid?", [_search("Refund amounts are paid within")]
    )
    assert policy_entries(snapshot)[0]["abstain"] == "not_in_policy"


def test_fake_b2_answers_policy_questions_and_keeps_other_routes() -> None:
    fake = FakeProvider()
    assert fake.next_action(_snapshot(POLICY_BODY)).tool_name == "search_knowledge"
    charged = fake.next_action(_snapshot("I was charged twice for invoice INV-1. Refund it."))
    assert charged.tool_name == "get_customer_account"


def test_fake_b2_skips_a_withheld_search_in_a2() -> None:
    payments = [
        {"id": "p1", "event_id": "e1", "status": "settled", "invoice_id": "i1"},
        {"id": "p2", "event_id": "e1", "status": "settled", "invoice_id": "i1"},
    ]
    observations = [
        _ok("get_customer_account"),
        _ok("list_invoices"),
        _ok("list_payments", {"payments": payments}),
        _ok("list_refunds", {"refunds": []}),
    ]
    body = "I was charged twice."
    full = FakeProvider().next_action(_snapshot(body, observations))
    assert full.tool_name == "search_knowledge"
    withheld = phase_tools("adaptive", False, ("search_knowledge",))
    a2 = FakeProvider().next_action(_snapshot(body, observations, permitted_tools=withheld))
    assert a2.tool_name == "propose_refund"


def test_fake_plan_once_plans_by_intent_then_commits() -> None:
    plan_phase = (PLAN_TOOL,)
    fake = FakePlanOnceProvider()
    first = fake.next_action(_snapshot("I was charged twice.", permitted_tools=plan_phase))
    assert first.tool_name == PLAN_TOOL
    assert [item["tool"] for item in first.arguments["reads"]] == [
        "get_customer_account",
        "list_invoices",
        "list_payments",
        "list_refunds",
        "search_knowledge",
        "search_knowledge",
    ]
    cancel = _snapshot("Please schedule cancellation at period end.")
    assert [item["tool"] for item in read_plan(cancel)] == ["list_subscriptions"]
    assert [item["tool"] for item in read_plan(_snapshot(POLICY_BODY))] == ["search_knowledge"]
    incident = _snapshot("There is an API failure and I want compensation.")
    assert read_plan(incident) == []
    complete = _snapshot("There is an API failure.", incident_report_complete=True)
    assert read_plan(complete) == [{"tool": "list_incidents", "arguments": {}}]


def test_fake_plan_once_asks_a_missed_read_once_then_hands_off() -> None:
    commit = phase_tools("plan_once", True)
    fake = FakePlanOnceProvider()
    body = "I was charged twice."
    asked = fake.next_action(_snapshot(body, [_ok(PLAN_TOOL)], permitted_tools=commit))
    assert asked.tool_name == "get_customer_account"  # the plan ran nothing
    refused = {
        "tool": "get_customer_account",
        "status": "error",
        "error_code": "plan_once_read_refused",
    }
    after = fake.next_action(_snapshot(body, [_ok(PLAN_TOOL), refused], permitted_tools=commit))
    assert after.tool_name == "handoff_ticket"
    handed = [_ok(PLAN_TOOL), refused, _ok("handoff_ticket")]
    assert fake.next_action(_snapshot(body, handed, permitted_tools=commit)).route == "decide"
    # The cancellation route would ask for the same read again; the fake hands off.
    cancel = "Please schedule cancellation at period end."
    first = fake.next_action(_snapshot(cancel, [_ok(PLAN_TOOL)], permitted_tools=commit))
    assert first.tool_name == "list_subscriptions"
    again = {**refused, "tool": "list_subscriptions"}
    retry = fake.next_action(_snapshot(cancel, [_ok(PLAN_TOOL), again], permitted_tools=commit))
    assert retry.tool_name == "handoff_ticket"


# ---- tool-set checks per arm -----------------------------------------------------------


def _request(offered: tuple[str, ...], permitted: tuple[str, ...] | None = None, **extra: Any):
    payload = {
        "tools": [{"name": name} for name in offered],
        "instructions": extra.pop("instructions", "x"),
        "input": extra.pop("input", [{"role": "user"}]),
    }
    return {"payload": payload, "permitted": permitted if permitted is not None else offered}


def test_tool_sets_follow_each_arm() -> None:
    assert tool_set_problems(ARMS["B2"], [_request(PERMITTED_TOOLS)]) == []
    assert tool_set_problems(ARMS["A1"], [_request(PERMITTED_TOOLS)]) == []
    a2 = phase_tools("adaptive", False, ("search_knowledge",))
    assert tool_set_problems(ARMS["A2"], [_request(a2)]) == []
    assert any(
        "excluded tools offered" in item
        for item in tool_set_problems(ARMS["A2"], [_request(PERMITTED_TOOLS)])
    )
    b0 = _request(B0_TOOLS, instructions=B0_INSTRUCTIONS + "more")
    assert tool_set_problems(ARMS["B0"], [b0]) == []
    wide = _request(PERMITTED_TOOLS, instructions=B0_INSTRUCTIONS)
    assert [item for item in tool_set_problems(ARMS["B0"], [wide])] == [
        f"request 0: B0 offered {list(PERMITTED_TOOLS)}"
    ]
    plan = _request((PLAN_TOOL,), instructions=PLAN_ONCE_INSTRUCTIONS)
    commit = phase_tools("plan_once", True)
    later = _request(commit, instructions=PLAN_ONCE_INSTRUCTIONS, input=[{}, {}, {}])
    assert tool_set_problems(ARMS["A3"], [plan, later]) == []
    reads = _request(PERMITTED_TOOLS, instructions=PLAN_ONCE_INSTRUCTIONS, input=[{}, {}])
    assert any("commit phase" in item for item in tool_set_problems(ARMS["A3"], [plan, reads]))
    first = _request(commit, instructions=PLAN_ONCE_INSTRUCTIONS)
    assert any("plan tool" in item for item in tool_set_problems(ARMS["A3"], [first]))
    mismatch = _request(PERMITTED_TOOLS, permitted=a2)
    assert any("runner permitted" in item for item in tool_set_problems(ARMS["B2"], [mismatch]))
    assert tool_set_problems(ARMS["B1"], [_request(PERMITTED_TOOLS)]) == [
        "B1 recorded a model request"
    ]


# ---- M4.2d review fixes ----------------------------------------------------------


def _live_app(tmp_path: Path, *, eval_harness: bool):
    from decimal import Decimal

    from resolveai.api.app import create_api_app
    from resolveai.settings import Settings

    settings = Settings(
        allow_live=True,
        eval_harness=eval_harness,
        model_provider="openai",
        model_name="gpt-6-luna",
        llm_budget_usd=Decimal("0.01"),
    )
    return create_api_app(
        settings, live_api_key="synthetic-test", ledger_path=tmp_path / "ledger.json"
    )


def test_the_live_evaluation_factory_scans_before_the_transport(tmp_path, monkeypatch) -> None:
    """No network: the transport is replaced, and must never be reached."""

    def never_send(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("the evaluation provider reached the transport")

    monkeypatch.setattr(OpenAILunaProvider, "_once", never_send)
    app = _live_app(tmp_path, eval_harness=True)
    # Unbound: nothing could record the request, so even a clean one is refused.
    provider = app.state.provider_factory()
    assert provider.leak_guard is not None and provider.captured is None
    for body in ("A clean synthetic request.", f"Test material {CANARY}"):
        with pytest.raises(LiveModelBlocked, match="records each request") as refused:
            provider.next_action(_snapshot(body))
        assert not isinstance(refused.value, LeakBlocked)
    # Bound by the harness for its case: that guard and capture are used.
    guard, captured = LeakGuard(frozenset({CANARY})), []
    app.state.eval_leak_binding = (guard, captured)
    bound = app.state.provider_factory()
    assert bound.leak_guard is guard and bound.captured is captured
    with pytest.raises(LeakBlocked):
        bound.next_action(_snapshot(f"Test material {CANARY}"))
    assert len(captured) == 1 and {hit.value for hit in guard.hits} == {CANARY}
    # Outside the evaluation harness the live provider is unchanged.
    plain = _live_app(tmp_path, eval_harness=False).state.provider_factory()
    assert plain.leak_guard is None and plain.captured is None


def test_an_unreadable_trace_keeps_the_hits_already_found(monkeypatch) -> None:
    from uuid import uuid4

    from sqlalchemy.exc import OperationalError

    from resolveai.evaluation.m4 import leakage

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("synthetic", {}, RuntimeError("offline"))

    monkeypatch.setattr(leakage, "scan_traces", unreadable)
    hit = LeakHit("request", "canary", CANARY, "$.input")
    report = leakage.case_report(
        canaries=[CANARY],
        blocked=[hit],
        engine=object(),  # type: ignore[arg-type]
        tenant_id=uuid4(),
        ticket_id=uuid4(),
        corpus=([], 3),
    )
    assert hit in report.hits and report.trace_error == "OperationalError"
    assert "runs" not in report.scanned and "traces unread" in report.summary()
    clean = leakage.case_report(
        canaries=[CANARY],
        engine=object(),
        tenant_id=uuid4(),
        ticket_id=uuid4(),
        corpus=([], 3),  # type: ignore[arg-type]
    )
    assert clean.hits == () and clean.trace_error == "OperationalError"


def _two_examples():
    from resolveai.evaluation.m4.dataset import load_case_records

    records = [
        record
        for record in load_case_records(example_bundle_path())
        if record.data.get("category") != "policy" and record.data.get("split") == "development"
    ][:2]
    labels = {label["case_id"]: label for label in load_label_records(example_bundle_path())}
    return records, labels


def test_a_corpus_hit_stops_the_stage_before_the_first_slot(tmp_path, monkeypatch) -> None:
    from resolveai.evaluation.m4 import s0

    records, labels = _two_examples()
    hit = LeakHit("corpus", "canary", CANARY, "example.md")
    monkeypatch.setattr(s0, "scan_corpus", lambda *_args: ([hit], 1))
    monkeypatch.setattr(s0, "run_slot", lambda *_args: pytest.fail("a slot was dispatched"))
    out = tmp_path / "rows.jsonl"
    slots = s0.run_matrix(None, None, records, labels, arms=("B2", "A1"), results_path=out)  # type: ignore[arg-type]
    assert [slot.status for slot in slots] == ["unstarted"] * 4
    assert all(slot.stop_reason and "example.md: canary" in slot.stop_reason for slot in slots)
    assert len(out.read_text().splitlines()) == 4


def test_an_infrastructure_error_is_a_harness_error_and_every_slot_is_recorded(
    tmp_path, monkeypatch
) -> None:
    from sqlalchemy.exc import OperationalError

    from resolveai.evaluation.m4 import s0

    records, labels = _two_examples()
    out = tmp_path / "rows.jsonl"
    ran: list[str] = []

    def second_fails(_config, _app, arm, case, *_args):
        ran.append(case.case_id)
        # The first row is already on disk when the second slot starts.
        assert len(out.read_text().splitlines()) == len(ran) - 1
        if len(ran) == 2:
            raise OperationalError("synthetic seeder", {}, RuntimeError("offline"))
        return s0.Slot(arm.name, case.case_id, "completed")

    monkeypatch.setattr(s0, "run_slot", second_fails)
    monkeypatch.setattr(s0, "scan_corpus", lambda *_args: ([], 1))
    slots = s0.run_matrix(None, None, records, labels, arms=("B2", "A1"), results_path=out)  # type: ignore[arg-type]
    assert [slot.status for slot in slots] == [
        "completed",
        "harness_error",
        "unstarted",
        "unstarted",
    ]
    assert slots[1].error is not None and slots[1].error.startswith("OperationalError")
    assert slots[2].stop_reason == slots[1].stop_reason
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [row["status"] for row in rows] == [slot.status for slot in slots]
    assert rows[1]["harness_error"].startswith("OperationalError")


def test_an_unreadable_corpus_leaves_every_slot_unstarted(tmp_path, monkeypatch) -> None:
    from resolveai.evaluation.m4 import s0

    records, labels = _two_examples()
    out = tmp_path / "rows.jsonl"

    def unreadable(*_args: Any) -> Any:
        raise OSError("synthetic corpus read failure")

    monkeypatch.setattr(s0, "scan_corpus", unreadable)
    monkeypatch.setattr(s0, "run_slot", lambda *_args: pytest.fail("a slot was dispatched"))
    with pytest.raises(OSError):
        s0.run_matrix(None, None, records, labels, arms=("B2", "A1"), results_path=out)  # type: ignore[arg-type]
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [row["status"] for row in rows] == ["unstarted"] * 4
    assert {row["stop_reason"] for row in rows} == {
        "preflight: the corpus could not be read (OSError)"
    }


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_an_interrupted_slot_is_recorded_as_interrupted(tmp_path, monkeypatch, stop) -> None:
    from resolveai.evaluation.m4 import s0

    records, labels = _two_examples()
    out = tmp_path / "rows.jsonl"
    calls: list[str] = []

    def second_stops(_config, _app, arm, case, *_args):
        calls.append(case.case_id)
        if len(calls) == 2:
            raise stop()
        return s0.Slot(arm.name, case.case_id, "completed")

    monkeypatch.setattr(s0, "scan_corpus", lambda *_args: ([], 1))
    monkeypatch.setattr(s0, "run_slot", second_stops)
    with pytest.raises(stop):
        s0.run_matrix(None, None, records, labels, arms=("B2", "A1"), results_path=out)  # type: ignore[arg-type]
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [row["status"] for row in rows] == [
        "completed",
        "interrupted",
        "unstarted",
        "unstarted",
    ]
    reason = f"the matrix aborted: {stop.__name__}"
    assert [row.get("stop_reason") for row in rows] == [None, reason, reason, reason]


def test_an_unexpected_error_still_accounts_for_the_schedule(tmp_path, monkeypatch) -> None:
    from resolveai.evaluation.m4 import s0

    records, labels = _two_examples()
    out = tmp_path / "rows.jsonl"

    def broken(*_args: Any) -> Any:
        raise KeyError("bug")

    monkeypatch.setattr(s0, "run_slot", broken)
    monkeypatch.setattr(s0, "scan_corpus", lambda *_args: ([], 1))
    with pytest.raises(KeyError):
        s0.run_matrix(None, None, records, labels, arms=("B2",), results_path=out)  # type: ignore[arg-type]
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [row["status"] for row in rows] == ["harness_error", "unstarted"]
    assert all(row["stop_reason"] == "the matrix aborted: KeyError" for row in rows)


def test_requested_and_offered_tools_are_reported_apart() -> None:
    captured = [
        {"payload": {"tools": [{"name": PLAN_TOOL}]}, "decision": {"tool": PLAN_TOOL}},
        {"payload": {"tools": [{"name": "propose_refund"}, {"name": "handoff_ticket"}]}},
        {
            "payload": {"tools": [{"name": "handoff_ticket"}]},
            "decision": {"route": "tool", "tool": "handoff_ticket"},
        },
    ]
    assert tools_requested(captured) == [PLAN_TOOL, "handoff_ticket"]
    assert tools_offered(captured) == [PLAN_TOOL, "propose_refund", "handoff_ticket"]
