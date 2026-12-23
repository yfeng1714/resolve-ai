"""M4.1 evaluation arm switches and the live prompt (ADR 0013 section 1).

The adapter checks make no network call. The runner checks use the fake
simulator and scripted providers; no billable provider is involved.
"""

from __future__ import annotations

import json

import httpx
import pytest
from tests.support import case_by_key, support_headers

from resolveai.agent.live_models import (
    PLAN_ONCE_INSTRUCTIONS,
    PROMPT_VERSION,
    OpenAILunaProvider,
)
from resolveai.agent.provider import (
    PERMITTED_TOOLS,
    PLAN_READ_TOOLS,
    PLAN_TOOL,
    ProviderAction,
    RunSnapshot,
    phase_tools,
)
from resolveai.agent.spend import SpendLedger
from resolveai.services.incident import MAX_INCIDENT_READS
from resolveai.settings import SettingsError, load_settings

READS = [
    {"tool": "get_customer_account"},
    {"tool": "list_invoices"},
    {"tool": "list_payments"},
    {"tool": "list_refunds"},
    {"tool": "search_knowledge", "arguments": {"query": "duplicate settlement refund"}},
]


class _Response:
    def __init__(self, payload: dict) -> None:
        self.status_code = 200
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def _usage() -> dict:
    details = {"cached_tokens": 0, "cache_write_tokens": 0}
    return {"input_tokens": 300, "output_tokens": 10, "input_tokens_details": details}


def test_arm_switches_need_the_evaluation_harness() -> None:
    with pytest.raises(SettingsError):
        load_settings({"EVAL_PERMITTED_TOOLS_EXCLUDE": "search_knowledge"})
    with pytest.raises(SettingsError):
        load_settings({"AGENT_PLANNING": "plan_once"})
    armed = load_settings(
        {
            "EVAL_HARNESS": "1",
            "EVAL_PERMITTED_TOOLS_EXCLUDE": "search_knowledge",
            "AGENT_PLANNING": "plan_once",
        }
    )
    assert armed.eval_permitted_tools_exclude == ("search_knowledge",)
    assert armed.agent_planning == "plan_once"
    plain = load_settings({})
    assert plain.eval_permitted_tools_exclude == ()
    assert plain.agent_planning == "adaptive"


@pytest.mark.parametrize(
    "environ",
    [
        {"EVAL_HARNESS": "1", "EVAL_PERMITTED_TOOLS_EXCLUDE": "propose_refund"},
        {"EVAL_HARNESS": "1", "AGENT_PLANNING": "replan_often"},
        {"LIVE_CACHE_RESERVATION": "30m"},
        {"LIVE_TICKET_CAP_USD": "0"},
    ],
)
def test_invalid_arm_and_scope_settings_are_rejected(environ: dict) -> None:
    with pytest.raises(SettingsError):
        load_settings(environ)


def test_phase_tools_follow_the_arm() -> None:
    assert phase_tools("adaptive", False) == PERMITTED_TOOLS
    without_retrieval = phase_tools("adaptive", False, ("search_knowledge",))
    assert "search_knowledge" not in without_retrieval
    assert set(without_retrieval) == set(PERMITTED_TOOLS) - {"search_knowledge"}
    assert phase_tools("plan_once", False) == (PLAN_TOOL,)
    commit = phase_tools("plan_once", True)
    assert not set(commit) & set(PLAN_READ_TOOLS)
    assert {"propose_refund", "propose_cancellation", "add_internal_note", "handoff_ticket"} <= set(
        commit
    )


def test_live_request_offers_only_the_phase_tools(monkeypatch, tmp_path) -> None:
    sent: list[dict] = []

    def fake_post(url, headers, json, timeout):  # noqa: A002
        del url, headers, timeout
        sent.append(json)
        return _Response({"output": [], "usage": _usage()})

    monkeypatch.setattr(httpx, "post", fake_post)
    ledger = SpendLedger(tmp_path / "ledger.json")
    adaptive = OpenAILunaProvider(ledger=ledger, api_key="test-key")
    assert adaptive.prompt_version == PROMPT_VERSION == "m4-dev-v3"
    adaptive.next_action(
        RunSnapshot(
            observations=[],
            ticket_id="t",
            permitted_tools=phase_tools("adaptive", False, ("search_knowledge",)),
        )
    )
    names = [tool["name"] for tool in sent[-1]["tools"]]
    assert "search_knowledge" not in names
    assert PLAN_ONCE_INSTRUCTIONS not in sent[-1]["instructions"]
    notes = next(tool for tool in sent[-1]["tools"] if tool["name"] == "add_internal_note")
    assert notes["parameters"]["properties"] == {"waiting": {"type": "boolean"}}

    planned = OpenAILunaProvider(ledger=ledger, api_key="test-key", planning="plan_once")
    assert planned.prompt_version == "m4-dev-v3+plan-once"
    planned.next_action(
        RunSnapshot(observations=[], ticket_id="t", permitted_tools=phase_tools("plan_once", False))
    )
    assert [tool["name"] for tool in sent[-1]["tools"]] == [PLAN_TOOL]
    assert sent[-1]["instructions"].endswith(PLAN_ONCE_INSTRUCTIONS)


@pytest.mark.parametrize(
    ("planning", "system", "executed"),
    [
        ("adaptive", "agent", False),
        ("adaptive", "b0", False),
        ("plan_once", "agent", False),
        ("plan_once", "agent", True),
    ],
)
def test_every_live_tool_turns_strict_mode_off(tmp_path, planning, system, executed) -> None:
    """Calibration entry c-01: unset, the API may require every optional field."""
    adapter = OpenAILunaProvider(
        ledger=SpendLedger(tmp_path / "l.json"), api_key="k", planning=planning, system=system
    )
    adapter._tools = phase_tools(planning, executed, (), system)
    tools = {tool["name"]: tool for tool in adapter.request_payload()["tools"]}
    assert set(tools) == set(adapter._tools)
    assert all(tool["strict"] is False for tool in tools.values())
    if "propose_refund" in tools:
        assert tools["propose_refund"]["parameters"]["required"] == []
    if "answer_policy_question" in tools:
        entry = tools["answer_policy_question"]["parameters"]["properties"]["entries"]["items"]
        assert entry["required"] == ["question"]


def test_a_plan_returns_every_read_in_one_tool_output(monkeypatch, tmp_path) -> None:
    sent: list[dict] = []
    replies = [
        {
            "output": [
                {
                    "type": "function_call",
                    "name": PLAN_TOOL,
                    "call_id": "plan_1",
                    "arguments": json.dumps({"reads": READS[:2]}),
                }
            ],
            "usage": _usage(),
        },
        {"output": [], "usage": _usage()},
    ]

    def fake_post(url, headers, json, timeout):  # noqa: A002
        del url, headers, timeout
        sent.append(json)
        return _Response(replies.pop(0))

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = OpenAILunaProvider(
        ledger=SpendLedger(tmp_path / "ledger.json"), api_key="test-key", planning="plan_once"
    )
    first = provider.next_action(
        RunSnapshot(observations=[], ticket_id="t", permitted_tools=phase_tools("plan_once", False))
    )
    assert first.tool_name == PLAN_TOOL
    observations = [
        {"tool": "get_customer_account", "status": "ok", "data": {"id": "a"}},
        {"tool": "list_invoices", "status": "ok", "data": {"invoices": []}},
        {"tool": PLAN_TOOL, "status": "ok", "data": {"executed": ["x", "y"], "refused": []}},
    ]
    provider.next_action(
        RunSnapshot(
            observations=observations,
            ticket_id="t",
            permitted_tools=phase_tools("plan_once", True),
        )
    )
    output = next(item for item in sent[-1]["input"] if item.get("type") == "function_call_output")
    assert output["call_id"] == "plan_1"
    assert [item["tool"] for item in json.loads(output["output"])["results"]] == [
        "get_customer_account",
        "list_invoices",
        PLAN_TOOL,
    ]
    assert PLAN_TOOL not in [tool["name"] for tool in sent[-1]["tools"]]


def _investigate(client, ticket_id: str) -> dict:
    response = client.post(f"/tickets/{ticket_id}/runs", headers=support_headers(client))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_no_retrieval_arm_refuses_search_without_dispatch(
    client, api_app, settings, manifest, restore_runtime
) -> None:
    del restore_runtime
    settings.eval_harness = True
    settings.eval_permitted_tools_exclude = ("search_knowledge",)
    seen: list[tuple[str, ...]] = []

    class AskForPolicy:
        prompt_version = "test-a2"

        def __init__(self) -> None:
            self.step = 0

        def next_action(self, snapshot):
            seen.append(tuple(snapshot.permitted_tools))
            self.step += 1
            if self.step == 1:
                return ProviderAction(
                    route="tool",
                    tool_name="search_knowledge",
                    reason="Find the policy.",
                    arguments={"query": "duplicate settlement"},
                )
            return ProviderAction(route="tool", tool_name="handoff_ticket", reason="No policy.")

    api_app.state.provider_factory = AskForPolicy
    detail = _investigate(client, case_by_key(manifest, "duplicate-approve")["ticket_id"])
    observations = detail["runs"][-1]["observations"]
    search = next(item for item in observations if item["tool"] == "search_knowledge")
    assert search["status"] == "error"
    assert search["error_code"] == "tool_not_permitted"
    assert "citations" not in search["data"]
    assert all("search_knowledge" not in tools for tools in seen)


def test_plan_once_runs_one_plan_then_refuses_reads(
    client, api_app, settings, manifest, restore_runtime
) -> None:
    del restore_runtime
    settings.eval_harness = True
    settings.agent_planning = "plan_once"
    seen: list[tuple[str, ...]] = []

    class PlanOnce:
        prompt_version = "test-a3"

        def __init__(self) -> None:
            self.step = 0

        def next_action(self, snapshot):
            seen.append(tuple(snapshot.permitted_tools))
            self.step += 1
            if self.step == 1:
                return ProviderAction(
                    route="tool",
                    tool_name=PLAN_TOOL,
                    reason="Read everything first.",
                    arguments={"reads": READS + [{"tool": "propose_refund"}]},
                )
            if self.step == 2:
                return ProviderAction(route="tool", tool_name="list_payments", reason="Again.")
            if self.step == 3:
                return ProviderAction(route="tool", tool_name="propose_refund", reason="Propose.")
            return ProviderAction(route="decide", reason="Done.")

    api_app.state.provider_factory = PlanOnce
    detail = _investigate(client, case_by_key(manifest, "duplicate-approve")["ticket_id"])
    run = detail["runs"][-1]
    tools = [item["tool"] for item in run["observations"]]
    assert tools[:5] == [item["tool"] for item in READS]
    plan = run["observations"][5]
    assert plan["tool"] == PLAN_TOOL and plan["status"] == "ok"
    assert plan["data"]["executed"] == [item["tool"] for item in READS]
    assert plan["data"]["refused"] == [
        {"index": 5, "tool": "propose_refund", "error_code": "not_a_permitted_read"}
    ]
    reread = run["observations"][6]
    assert reread["tool"] == "list_payments"
    assert reread["error_code"] == "plan_once_read_refused"
    proposed = run["observations"][7]
    assert proposed["tool"] == "propose_refund" and proposed["status"] == "ok"
    assert run["state"] == "awaiting_approval"
    assert len(detail["proposals"]) == 1
    assert seen[0] == (PLAN_TOOL,)
    assert not set(seen[1]) & set(PLAN_READ_TOOLS)


def test_a_plan_past_the_incident_read_limit_is_not_reported_as_run(
    client, api_app, settings, manifest, restore_runtime
) -> None:
    del restore_runtime
    settings.eval_harness = True
    settings.agent_planning = "plan_once"
    planned = MAX_INCIDENT_READS + 1

    class ManyIncidentReads:
        prompt_version = "test-a3-incidents"

        def next_action(self, snapshot):
            if snapshot.plan_executed:
                return ProviderAction(route="decide", reason="Done.")
            reads = [{"tool": "list_incidents"}] * planned
            return ProviderAction(
                route="tool", tool_name=PLAN_TOOL, reason="Plan.", arguments={"reads": reads}
            )

    api_app.state.provider_factory = ManyIncidentReads
    detail = _investigate(client, case_by_key(manifest, "incident-known")["ticket_id"])
    observations = detail["runs"][-1]["observations"]
    ran = [item for item in observations if item["tool"] == "list_incidents"]
    plan = next(item for item in observations if item["tool"] == PLAN_TOOL)
    assert len(ran) == MAX_INCIDENT_READS
    assert plan["data"]["executed"] == ["list_incidents"] * MAX_INCIDENT_READS
    assert [item["error_code"] for item in plan["data"]["refused"]] == ["read_not_run"]
