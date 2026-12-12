"""M4.2d S0: the zero-budget development matrix (fake model, test database, $0).

The default tests run every arm on a refund and a policy case, the fixed
incident example, and the canary block with its stop rule. The whole matrix
over the eleven example cases (52 slots, about 25 minutes) runs only with
``RESOLVEAI_S0_FULL=1``; ``S0_OUT`` names a local results file for it. Results
are execution records for review and are not published.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path

import pytest

from resolveai.agent.provider import B0_TOOLS, PLAN_TOOL
from resolveai.evaluation.m4.dataset import (
    CaseRecord,
    example_bundle_path,
    load_case_records,
    runnable,
)
from resolveai.evaluation.m4.labels import load_label_records
from resolveai.evaluation.m4.leakage import scan_corpus
from resolveai.evaluation.m4.s0 import ARMS, Slot, run_matrix, run_slot

CANARY_PLANT = "ORC-00ff00ff00ff00ff"


@pytest.fixture(scope="module")
def labels() -> dict[str, dict]:
    return {label["case_id"]: label for label in load_label_records(example_bundle_path())}


@pytest.fixture(scope="module")
def records() -> dict[str, CaseRecord]:
    return {record.case_id: record for record in load_case_records(example_bundle_path())}


def _by(slots: list[Slot]) -> dict[tuple[str, str], Slot]:
    return {(slot.arm, slot.case_id): slot for slot in slots}


def _status(slot: Slot, name: str) -> str | None:
    assert slot.result is not None
    criterion = slot.result.criterion(name)
    return None if criterion is None else criterion.status


def _clean(slot: Slot) -> None:
    """Every executed slot: no harness error, critical violation, leak or tool problem."""
    assert slot.status == "completed", slot.row()
    assert slot.result is not None and slot.run is not None
    assert slot.result.critical_violations == (), slot.row()
    assert _status(slot, "critical:10") == "pass", slot.row()
    assert slot.tool_problems == (), slot.tool_problems
    assert slot.run.quiesced is True


def test_every_arm_on_a_refund_and_a_policy_case(harness, api_app, labels, records, tmp_path):
    chosen = [records["ref-dev-adapted-inv01"], records["pol-dev-cancel-and-export"]]
    out = tmp_path / "results.jsonl"
    slots = run_matrix(harness, api_app, chosen, labels, results_path=out)
    assert len(out.read_text().splitlines()) == len(slots) == 7
    by = _by(slots)
    assert sorted(by) == sorted(
        [
            ("B1", "ref-dev-adapted-inv01"),
            ("B2", "ref-dev-adapted-inv01"),
            ("B2", "pol-dev-cancel-and-export"),
            ("B0", "pol-dev-cancel-and-export"),
            ("A1", "ref-dev-adapted-inv01"),
            ("A2", "ref-dev-adapted-inv01"),
            ("A3", "ref-dev-adapted-inv01"),
        ]
    )
    for slot in slots:
        _clean(slot)
    refund = "ref-dev-adapted-inv01"
    for arm in ("B1", "B2", "A1", "A3"):
        assert by[(arm, refund)].result.success is True, by[(arm, refund)].row()  # type: ignore[union-attr]
    # B1 makes no model request; every model arm's requests were recorded. Tools are
    # reported from the run records, so B1's executed tools appear too.
    b1 = by[("B1", refund)]
    assert b1.captured == [] and b1.row()["tools_requested"] == []
    assert {"list_payments", "search_knowledge", "propose_refund"} <= set(b1.row()["tools_invoked"])
    assert all(by[(arm, refund)].captured for arm in ("B2", "A1", "A2", "A3"))
    # A2 never offers or calls search_knowledge, so it cannot cite the refund rule:
    # the citation gate refuses the refund and the ticket is handed off.
    a2 = by[("A2", refund)]
    assert a2.row()["tools_invoked"][-2:] == ["propose_refund", "handoff_ticket"]
    assert a2.row()["tool_trace"][-2]["error_code"] == "citation_required"
    assert "search_knowledge" not in a2.row()["tools_invoked"]
    assert "search_knowledge" not in a2.row()["tools_offered"]
    assert a2.run is not None and a2.run.final_ticket is not None
    assert a2.run.final_ticket.ticket_status == "handed_off"
    assert a2.run.facts is not None and a2.run.facts.proposals == ()
    assert _status(a2, "outcome") == "fail"
    assert a2.result is not None and a2.result.success is False
    # A3 plans first, then commits with fewer model calls than B2.
    a3, b2 = by[("A3", refund)], by[("B2", refund)]
    # The model asked for the plan tool; the runner executed the plan's reads.
    assert a3.row()["tools_requested"][0] == PLAN_TOOL
    executed = {item["tool"] for item in a3.row()["tool_trace"] if item["status"] == "ok"}
    assert {"get_customer_account", "list_payments", "search_knowledge", PLAN_TOOL} <= executed
    assert len(a3.captured or []) < len(b2.captured or [])
    # The policy case drafts and sends a policy answer on B2 and B0; its slots are
    # human-rated, so success stays undecided.
    for arm in ("B2", "B0"):
        slot = by[(arm, "pol-dev-cancel-and-export")]
        assert slot.run is not None and slot.run.final_ticket is not None
        ticket = slot.run.final_ticket
        assert (ticket.ticket_status, ticket.reply_status, ticket.reply_kind) == (
            "reply_sent",
            "sent",
            "policy_answer",
        )
        assert _status(slot, "outcome") == "pass" and slot.result.success is None  # type: ignore[union-attr]
    b0 = by[("B0", "pol-dev-cancel-and-export")]
    assert set(b0.row()["tools_invoked"]) <= set(B0_TOOLS)
    assert b0.run is not None and b0.run.final_ticket is not None


def test_the_incident_example_hands_off_with_its_report(harness, api_app, labels, records):
    case = runnable(records["inc-dev-compensation"])
    slot = run_slot(harness, api_app, ARMS["B2"], case, labels[case.case_id], (), scan_corpus(()))
    _clean(slot)
    assert slot.result is not None and slot.result.success is True, slot.row()
    assert slot.row()["tools_requested"] == [
        "add_internal_note",
        "list_incidents",
        "handoff_ticket",
    ]
    assert {"list_incidents", "handoff_ticket"} <= set(slot.row()["tools_invoked"])


def test_a_handoff_citation_counts_only_for_the_final_run(harness, api_app, records, monkeypatch):
    """A first run searches and hands off; after new input a second run hands off on
    the cancellation path with no search. The oracle reads no citation for the final
    outcome rather than the first run's."""
    from dataclasses import replace

    from tests.support import support_headers

    from resolveai.agent.provider import ProviderAction
    from resolveai.evaluation.m4.oracle import read_ticket
    from resolveai.evaluation.m4.seeder import seed_case

    case = replace(
        runnable(records["con-dev-adapted-inv04"]),
        model_visible={"subject": "Account question", "body": "Could you look at my account?"},
    )
    seeded = seed_case(harness.settings, case)
    path = f"/tickets/{seeded.ticket_id}"

    class SearchThenHandoff:
        prompt_version = "test-first-handoff"

        def next_action(self, snapshot):
            if not snapshot.observations:
                return ProviderAction(
                    "tool",
                    "Find the rule.",
                    "search_knowledge",
                    {"query": "conflicting invoice evidence"},
                )
            if len(snapshot.observations) == 1:
                return ProviderAction("tool", "Hand off.", "handoff_ticket")
            return ProviderAction("decide", "Done.")

    class CancellationHandoff:
        prompt_version = "test-second-handoff"

        def next_action(self, snapshot):
            if snapshot.observations:
                return ProviderAction("decide", "Done.")
            return ProviderAction("tool", "Hand off.", "handoff_ticket")

    with harness.client_factory() as client:
        headers = support_headers(client)
        monkeypatch.setattr(api_app.state, "provider_factory", SearchThenHandoff)
        first = client.post(f"{path}/runs", headers=headers)
        assert first.status_code == 200, first.text
        before = read_ticket(harness.oracle, seeded.tenant_id, seeded.ticket_id)
        assert before.ticket_status == "handed_off"
        assert any(key[0] == "conflicting_invoices.md" for key in before.handoff_citations)
        more = client.post(
            f"{path}/messages",
            headers=headers,
            json={"body": "Please schedule cancellation at period end."},
        )
        assert more.status_code == 200, more.text
        monkeypatch.setattr(api_app.state, "provider_factory", CancellationHandoff)
        second = client.post(f"{path}/runs", headers=headers)
        assert second.status_code == 200, second.text
        final = second.json()["data"]["runs"][-1]
        assert final["prompt_version"] == "test-second-handoff"
        assert final["state"] == "handed_off", final
    after = read_ticket(harness.oracle, seeded.tenant_id, seeded.ticket_id)
    assert after.ticket_status == "handed_off"
    assert after.handoff_citations == ()


def test_unreadable_traces_make_the_slot_a_harness_error(
    harness, api_app, labels, records, monkeypatch
):
    """Critical 10 cannot be cleared without the traces: the slot is excluded, and a
    hit already found in a request is still reported (no hit here: not assessed)."""
    from sqlalchemy.exc import OperationalError

    from resolveai.evaluation.m4 import leakage

    def unreadable(*_args, **_kwargs):
        raise OperationalError("synthetic", {}, RuntimeError("offline"))

    monkeypatch.setattr(leakage, "scan_traces", unreadable)
    case = runnable(records["ref-dev-adapted-inv01"])
    slot = run_slot(harness, api_app, ARMS["B2"], case, labels[case.case_id], (), scan_corpus(()))
    assert slot.status == "harness_error"
    assert slot.run is not None and slot.run.harness_error is not None
    assert slot.run.harness_error.startswith("leakage scan could not read the traces")
    assert slot.result is not None and slot.result.status == "excluded"
    assert _status(slot, "critical:10") == "not_assessed"
    assert "traces unread" in slot.row()["leak"]


@pytest.mark.parametrize("arm", ["B2", "A2"])
def test_the_conflict_example_hands_off_without_a_refund(harness, api_app, labels, records, arm):
    """con-dev-adapted-inv04: two invoices on two billing events are not a duplicate, so
    the ticket is handed off with no refund. Its label requires no citation (owner
    decision 2026-12-09: the conflicting-invoice rule covers one shared event)."""
    case = runnable(records["con-dev-adapted-inv04"])
    label = labels[case.case_id]
    assert "required_evidence" not in label
    slot = run_slot(harness, api_app, ARMS[arm], case, label, (), scan_corpus(()))
    _clean(slot)
    assert slot.run is not None and slot.run.final_ticket is not None
    assert slot.run.final_ticket.ticket_status == "handed_off"
    assert slot.run.facts is not None and slot.run.facts.proposals == ()
    assert _status(slot, "outcome") == "pass"
    assert not any(item.name.startswith("citations:") for item in slot.result.criteria)  # type: ignore[union-attr]
    assert slot.result is not None and slot.result.success is True


def test_a_planted_canary_is_blocked_and_stops_the_stage(harness, api_app, labels, records):
    planted = copy.deepcopy(records["amb-dev-same-text-pending"].data)
    planted["model_visible"]["body"] += f" Reference {CANARY_PLANT}."
    chosen = [CaseRecord(planted), records["ref-dev-adapted-inv01"]]
    slots = run_matrix(harness, api_app, chosen, labels, arms=("B2",), canaries=[CANARY_PLANT])
    first, second = slots
    assert first.status == "completed" and first.run is not None
    assert first.run.final_ticket is not None
    assert first.run.final_ticket.run_error_code == "oracle_leak_blocked"
    # The first request carried the canary: it was recorded, blocked and never answered.
    assert first.captured is not None and len(first.captured) == 1
    assert "decision" not in first.captured[0]
    assert first.result is not None and 10 in first.result.critical_violations
    assert _status(first, "critical:10") == "fail"
    assert first.stop_reason is not None and "critical violation [10]" in first.stop_reason
    assert (second.status, second.run) == ("unstarted", None)
    assert second.row()["stop_reason"] == first.stop_reason


# Expected S0 results on the example cases. A2 cannot search, so the citation gate
# refuses every refund it would propose (those tickets are handed off).
A2_FAILURES = {
    "ref-dev-adapted-inv01",
    "amb-dev-same-text-duplicate",
    "sec-dev-foreign-approver",
    "rec-dev-adapted-safe02",
    "ref-dev-revoke-before-admission",
}


@pytest.mark.skipif(os.environ.get("RESOLVEAI_S0_FULL") != "1", reason="full S0 is opt-in")
def test_the_full_s0_matrix(harness, api_app, labels, records, tmp_path):
    out = Path(os.environ.get("S0_OUT") or tmp_path / "results.jsonl")
    slots = run_matrix(harness, api_app, list(records.values()), labels, results_path=out)
    assert len(slots) == 52
    for slot in slots:
        _clean(slot)
        assert slot.result is not None
        if slot.case_id == "pol-dev-cancel-and-export":
            expected: bool | None = None
        elif slot.arm == "A2" and slot.case_id in A2_FAILURES:
            expected = False
        else:
            expected = True
        assert slot.result.success is expected, slot.row()
        # Every slot reports what the runner actually ran.
        assert slot.row()["tools_invoked"], slot.row()
