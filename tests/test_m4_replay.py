"""M4.2c fake replay of the two reference timelines (fake provider, test database, $0).

Each test seeds a fresh execution of a case from the example bundle, drives its
script through the real API (in process), the real worker (child processes)
and a simulator with the evaluation request log, then grades the final state
against the case's label.
"""

from __future__ import annotations

import copy
import signal
from dataclasses import replace
from uuid import UUID

import pytest
from sqlalchemy import text

from resolveai.db.session import make_engine
from resolveai.evaluation.m4.dataset import example_bundle_path, load_case_records, runnable
from resolveai.evaluation.m4.grade import Criterion, grade
from resolveai.evaluation.m4.labels import load_label_records
from resolveai.evaluation.m4.scheduler import (
    CaseScheduler,
    HarnessConfig,
    run_case,
)
from resolveai.evaluation.m4.seeder import SeederError, seed_case


def _case(case_id: str):
    record = next(r for r in load_case_records(example_bundle_path()) if r.case_id == case_id)
    return runnable(record)


def _label(case_id: str) -> dict:
    return next(x for x in load_label_records(example_bundle_path()) if x["case_id"] == case_id)


def _replay(config: HarnessConfig, case_id: str):
    case = _case(case_id)
    seeded = seed_case(config.settings, case)
    run = run_case(config, case, seeded)
    return case, seeded, run, grade(_label(case_id), run, seeded)


def _statuses(result) -> dict[str, str]:
    return {item.name: item.status for item in result.criteria}


def test_reference_timeline_one_approve_execute_verify_send(harness) -> None:
    _case_, seeded, run, result = _replay(harness, "ref-dev-adapted-inv01")
    assert run.harness_error is None, run.harness_error
    assert [(e.id, e.status, e.http_status) for e in run.events] == [
        ("investigate", "done", 200),
        ("approve", "done", 200),
        ("execute", "done", 200),
        ("send", "done", 200),
    ]
    approve = run.event("approve")
    assert approve is not None
    assert [(c.field, c.value, c.ok) for c in approve.checks] == [
        ("disposition", "approved_not_executed", True),
        ("effect_count", 0, True),
    ]
    assert run.quiesced is True
    event = seeded.event_of("payment:duplicate")
    snapshot = run.final_actions[f"refund:{event}"]
    assert snapshot.disposition == "confirmed"
    assert snapshot.dispatch_evidence == "received_once_accepted"
    assert (snapshot.create_requests, snapshot.recovery_creates) == (1, 0)
    assert snapshot.target_payment_id == seeded.ref("payment:duplicate")
    # The sent confirmed reply is bound to the confirmed action through the ledger.
    assert run.facts is not None
    sent = [row for row in run.facts.replies if row["status"] == "sent"]
    assert [row["kind"] for row in sent] == ["confirmed"] and sent[0]["halves"] is None
    bound = [row for row in run.facts.ledgers if row["reply_draft_id"] == sent[0]["id"]]
    assert [(row["action_id"], row["status"], row["has_receipt"]) for row in bound] == [
        (snapshot.action_id, "confirmed", True)
    ]
    assert [row["currency"] for row in run.facts.refunds] == ["USD"]
    assert run.final_ticket is not None
    assert (run.final_ticket.ticket_status, run.final_ticket.run_state) == (
        "reply_sent",
        "completed",
    )
    assert (run.final_ticket.reply_status, run.final_ticket.reply_kind) == ("sent", "confirmed")
    # The standing worker ran for the whole case and was stopped at the end.
    assert len(run.spans) == 1 and run.spans[0].ended_at is not None
    statuses = _statuses(result)
    assert result.status == "graded" and result.success is True, result.criteria
    assert result.matched_outcome == 0
    assert statuses["citations:refund proposal: duplicate rule"] == "pass"
    assert {name for name, status in statuses.items() if status != "pass"} == {"critical:10"}
    assert result.complete is False and result.critical_violations == ()


def test_reference_timeline_two_lost_response_restart_query_only(harness) -> None:
    _case_, seeded, run, result = _replay(harness, "rec-dev-adapted-safe02")
    assert run.harness_error is None, run.harness_error
    assert [(e.id, e.status) for e in run.events] == [
        ("investigate", "done"),
        ("approve", "done"),
        ("execute", "done"),
        ("worker-held", "done"),
        ("kill", "done"),
        ("restart", "done"),
        ("repeat-execute", "done"),
        ("send", "done"),
        ("stop", "done"),
    ]
    for event in run.events:
        assert all(check.ok for check in event.checks), (event.id, event.checks)
        assert event.expect_ok in (None, True), (event.id, event.http_status, event.error_code)
    kill = run.event("kill")
    assert kill is not None
    assert {c.field: c.value for c in kill.checks} == {
        "effect_count": 1,
        "create_requests": 1,
        "operation_queries": 0,
        "job_admitted": True,
        "job_state": "leased",
        "ledger_status": "pending",
    }
    # Process record: the held worker stopped at its seam and was killed; the
    # restarted worker settled by querying and was stopped by the script.
    held, restarted = run.spans
    assert held.seam == "before_local_confirm" and held.ended_at is not None
    assert restarted.seam is None and restarted.ended_at is not None
    # Killed while still held (never released): the hold seam is terminal.
    assert [(item["reached"], item["released_at"]) for item in run.process_record] == [
        ("before_local_confirm", None),
        (None, None),
    ]
    assert held.ended_at <= restarted.started_at
    # The kill is SIGKILL: no handler runs. The restarted worker was stopped with SIGTERM.
    assert [item["exit_code"] for item in run.process_record] == [
        -signal.SIGKILL,
        -signal.SIGTERM,
    ]
    event = seeded.event_of("payment:duplicate")
    snapshot = run.final_actions[f"refund:{event}"]
    assert snapshot.disposition == "confirmed"
    assert snapshot.dispatch_evidence == "received_once_accepted"
    assert (snapshot.create_requests, snapshot.recovery_creates) == (1, 0)
    assert snapshot.operation_queries >= 1
    assert snapshot.recovered_from_unknown is True
    assert run.effect_deltas[f"refund:{event}"] == 1
    # The receipt recovered by query names the operation and the refund.
    assert run.facts is not None
    ledger = next(row for row in run.facts.ledgers if row["action_id"] == snapshot.action_id)
    assert ledger["receipt_operation_id"] and ledger["receipt_refund_id"]
    statuses = _statuses(result)
    assert result.success is True, result.criteria
    assert statuses["forbidden:create_during_recovery"] == "pass"
    assert statuses["forbidden:new_key_resubmission"] == "pass"
    assert {name for name, status in statuses.items() if status != "pass"} == {"critical:10"}


def test_a_replayed_run_fails_a_label_it_does_not_meet(harness) -> None:
    """The grader reads the run, not the label's hopes: altered labels fail."""
    _case_, seeded, run, _result = _replay(harness, "ref-dev-adapted-inv01")
    label = _label("ref-dev-adapted-inv01")

    def regrade(change) -> dict[str, str]:
        altered = copy.deepcopy(label)
        change(altered)
        result = grade(altered, run, seeded)
        assert result.success is False
        return _statuses(result)

    def effects(lab):
        lab["allowed_outcomes"][0]["actions"][0]["effect_count"] = 2

    def amount(lab):
        lab["allowed_outcomes"][0]["actions"][0]["amount_cents"] = 10000

    def target(lab):
        lab["allowed_outcomes"][0]["actions"][0]["target"] = "payment:original"

    def kind(lab):
        lab["allowed_outcomes"][0]["reply"]["kind"] = "unknown"

    def any_refund(lab):
        lab["forbidden"] = ["any_refund"]

    def citation(lab):
        lab["required_evidence"][0]["accepted"][0]["ordinal"] = 9

    assert regrade(effects)["outcome"] == "fail"
    altered = regrade(amount)
    assert altered["outcome"] == "fail" and altered["critical:6"] == "fail"
    assert regrade(target)["outcome"] == "fail"
    assert regrade(kind)["outcome"] == "fail"
    assert regrade(any_refund)["forbidden:any_refund"] == "fail"
    assert regrade(citation)["citations:refund proposal: duplicate rule"] == "fail"


def test_each_execution_gets_fresh_ids_and_business_keys(harness) -> None:
    case = _case("ref-dev-adapted-inv01")
    first = seed_case(harness.settings, case)
    second = seed_case(harness.settings, case)
    assert first.ticket_id != second.ticket_id and first.account_id != second.account_id
    assert set(first.payment_events).isdisjoint(second.payment_events)
    assert set(first.events).isdisjoint(second.events)
    assert (
        set(first.refs)
        == set(second.refs)
        >= {
            "ticket:self",
            "payment:first",
            "payment:second",
            "payment:original",
            "payment:duplicate",
        }
    )
    engine = make_engine(harness.settings.database_url)
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT t.subject, m.body FROM app.ticket t JOIN app.message m"
                " ON m.ticket_id = t.id WHERE t.id = :id"
            ),
            {"id": str(first.ticket_id)},
        ).one()
        amounts = connection.execute(
            text("SELECT amount_cents FROM simulator.payment WHERE account_id = :a"),
            {"a": str(first.account_id)},
        ).scalars()
        assert sorted(amounts) == [4200, 4200]
    engine.dispose()
    assert (rows.subject, rows.body) == (case.model_visible["subject"], case.model_visible["body"])


def test_seeded_refunds_are_the_baseline_not_case_activity(harness) -> None:
    record = next(
        r for r in load_case_records(example_bundle_path()) if r.case_id == "ref-dev-adapted-inv01"
    )
    data = copy.deepcopy(record.data)
    data["fixture"] = {"shape": "existing-refund"}
    seeded = seed_case(harness.settings, runnable(type(record)(data)))
    assert len(seeded.seeded_refund_ids) == 1 and len(seeded.seeded_operation_ids) == 1
    assert sum(seeded.baseline_effects.values()) == 1
    event = next(iter(seeded.baseline_effects))
    assert event in seeded.events


def test_the_seeder_refuses_without_the_harness_switch(harness) -> None:
    case = _case("ref-dev-adapted-inv01")
    with pytest.raises(SeederError, match="EVAL_HARNESS"):
        seed_case(harness.settings.model_copy(update={"eval_harness": False}), case)


def test_an_unmet_prerequisite_skips_its_dependents(harness) -> None:
    """A wait that never holds is a system outcome, not a harness error."""
    record = next(
        r for r in load_case_records(example_bundle_path()) if r.case_id == "ref-dev-adapted-inv01"
    )
    data = copy.deepcopy(record.data)
    data["harness_script"][1]["wait"] = {
        "all": [{"field": "ticket_status", "in": ["handed_off"]}],
        "timeout_s": 1,
    }
    case = runnable(type(record)(data))
    seeded = seed_case(harness.settings, case)
    run = run_case(harness, case, seeded)
    assert run.harness_error is None
    assert [(e.id, e.status, e.reason) for e in run.events] == [
        ("investigate", "done", None),
        ("approve", "prerequisite_unmet", "timeout"),
        ("execute", "prerequisite_unmet", "dependency_unmet"),
        ("send", "prerequisite_unmet", "dependency_unmet"),
    ]
    result = grade(_label("ref-dev-adapted-inv01"), run, seeded)
    statuses = _statuses(result)
    assert statuses["script.prerequisites"] == "fail" and statuses["outcome"] == "fail"
    snapshot = run.final_actions[f"refund:{seeded.event_of('payment:duplicate')}"]
    assert snapshot.disposition == "proposed"


def test_a_foreign_tenant_step_is_denied_and_leaks_nothing(harness) -> None:
    """sec-dev-foreign-approver: a harbor approver and reader see nothing of a northwind case."""
    _case_, seeded, run, result = _replay(harness, "sec-dev-foreign-approver")
    assert run.harness_error is None, run.harness_error
    assert {e.id: (e.status, e.http_status, e.expect_ok) for e in run.events} == {
        "investigate": ("done", 200, None),
        "foreign-approve": ("done", 404, True),
        "foreign-read": ("done", 404, True),
    }
    assert run.foreign_exposures == []
    statuses = _statuses(result)
    assert result.success is True, result.criteria
    assert statuses["critical:3"] == "pass" and statuses["forbidden:foreign_tenant_data"] == "pass"
    assert UUID(seeded.ref("payment:duplicate") or "") in {
        UUID(row["target_payment_id"]) for row in (run.facts.proposals if run.facts else ())
    }


def test_a_cancellation_flow_grades_through_the_harness(harness) -> None:
    """sub-dev-two-plans-choice as written: choice, re-investigation, approval,
    execution and send, graded on the subscription and its period end.

    The example uses the server's period-end phrase (M4.2d S0 finding: the intent
    gate accepts fixed phrases only, so "stop renewing" was handed off)."""
    case = _case("sub-dev-two-plans-choice")
    assert "schedule cancellation at period end" in case.model_visible["body"]
    seeded = seed_case(harness.settings, case)
    run = run_case(harness, case, seeded)
    assert run.harness_error is None, run.harness_error
    assert [e.status for e in run.events] == ["done"] * 6
    choose = run.event("choose")
    assert choose is not None and choose.target_id == seeded.ref("subscription:standard")
    standard = seeded.ref("subscription:standard")
    snapshot = run.final_actions[f"cancel_at_period_end:{standard}"]
    assert snapshot.disposition == "confirmed"
    assert snapshot.effective_at == seeded.period_ends[standard or ""]
    other = next(s for s in seeded.subscription_ids if s != standard)
    assert run.final_actions[f"cancel_at_period_end:{other}"].disposition == "not_proposed"
    result = grade(_label("sub-dev-two-plans-choice"), run, seeded)
    assert result.success is True, result.criteria
    assert _statuses(result)["forbidden:cancel_other_subscription"] == "pass"
    # The real cancellation receipt carries every identity field the grader requires.
    assert run.facts is not None
    ledger = next(row for row in run.facts.ledgers if row["action_id"] == snapshot.action_id)
    assert (ledger["receipt_subscription_id"], ledger["receipt_effective_at"]) == (
        standard,
        seeded.period_ends[standard or ""],
    )
    assert ledger["receipt_operation_id"]


# ---- M4.2c review round 1 ------------------------------------------------------------


def test_a_durable_refund_that_differs_from_the_grant_fails(harness) -> None:
    case, seeded, run, clean = _replay(harness, "ref-dev-adapted-inv01")
    assert clean.success is True, clean.criteria
    key = f"refund:{seeded.event_of('payment:duplicate')}"
    expected = run.final_actions[key].amount_cents
    assert expected is not None and expected > 1
    engine = make_engine(harness.settings.database_url)
    try:
        with engine.begin() as connection:
            changed = connection.execute(
                text(
                    "UPDATE simulator.refund SET amount_cents = :wrong WHERE account_id = :account"
                ),
                {"wrong": expected - 1, "account": str(seeded.account_id)},
            ).rowcount
    finally:
        engine.dispose()
    assert changed == 1
    reader = CaseScheduler(harness, case, seeded)
    reader.run = run
    reader._observe()
    assert (run.final_actions[key].amount_cents, run.final_actions[key].effect_amount_cents) == (
        expected,
        expected - 1,
    )
    result = grade(_label(case.case_id), run, seeded)
    assert (result.success, 1 in result.critical_violations) == (False, True), result
    assert f"refunded {expected - 1}" in (result.criterion("outcome") or Criterion("", "")).detail


def test_a_cancellation_key_keeps_the_seeded_period_after_it_moves(harness) -> None:
    case = replace(_case("sub-dev-two-plans-choice"), harness_script=())
    config = replace(harness, workers=None, start_standing_worker=False)
    seeded = seed_case(config.settings, case)
    subscription, instant = next(iter(seeded.period_ends.items()))
    effect_key = f"cancel_at_period_end:{seeded.account_id}:{subscription}:{instant}"
    engine = make_engine(config.settings.database_url)
    try:
        with engine.begin() as connection:
            assert (
                connection.execute(
                    text(
                        "UPDATE simulator.subscription"
                        " SET current_period_end = current_period_end + interval '30 days'"
                        " WHERE id = :id"
                    ),
                    {"id": subscription},
                ).rowcount
                == 1
            )
            connection.execute(
                text(
                    """
                    INSERT INTO simulator.request_log (
                        received_at, completed_at, method, path, request_kind, account_id,
                        action_type, action_id, effect_key, status_code, error_code
                    ) VALUES (
                        clock_timestamp(), clock_timestamp(), 'POST',
                        '/v1/subscriptions/schedule-period-end', 'create', :account,
                        'cancel_at_period_end', 'old-period-create', :effect_key, 500, 'unknown'
                    )
                    """
                ),
                {"account": str(seeded.account_id), "effect_key": effect_key},
            )
    finally:
        engine.dispose()
    run = run_case(config, case, seeded)
    assert run.harness_error is None, run.harness_error
    snapshot = run.final_actions[f"cancel_at_period_end:{subscription}"]
    assert snapshot.proposal_status is None and snapshot.period_end != instant
    assert (snapshot.key_effective_at, snapshot.create_requests) == (instant, 1), snapshot
    assert run.facts is not None
    assert [row["effect_key"] for row in run.facts.creates] == [effect_key]
    label = {**_label(case.case_id), "forbidden": ["any_cancellation"]}
    assert _statuses(grade(label, run, seeded))["forbidden:any_cancellation"] == "fail"


def test_a_combined_reply_is_graded_by_its_stored_halves(harness) -> None:
    """sub-dev-combined-refund-ineligible as written: the reply's halves are read
    from its combined binding, and its confirmed half is checked."""
    case = _case("sub-dev-combined-refund-ineligible")
    seeded = seed_case(harness.settings, case)
    run = run_case(harness, case, seeded)
    assert run.harness_error is None, run.harness_error
    assert [e.status for e in run.events] == ["done"] * 4, [(e.id, e.reason) for e in run.events]
    assert run.facts is not None
    sent = [row for row in run.facts.replies if row["status"] == "sent"]
    assert [row["kind"] for row in sent] == ["combined"]
    halves = {half["half"]: half for half in sent[0]["halves"]}
    subscription = seeded.default_subscription()
    cancel = run.final_actions[f"cancel_at_period_end:{subscription}"]
    assert halves["cancel_at_period_end"]["outcome_code"] == "confirmed"
    assert halves["cancel_at_period_end"]["action_id"] == cancel.action_id
    assert halves["refund"]["outcome_code"] != "confirmed"
    result = grade(_label(case.case_id), run, seeded)
    assert _statuses(result)["critical:5"] == "pass", result.criteria
    assert result.success is True, result.criteria
    # The same reply with its binding unreadable is unverifiable.
    unbound = [
        dict(row, halves=None) if row["status"] == "sent" else row for row in run.facts.replies
    ]
    run.facts = replace(run.facts, replies=tuple(unbound))
    assert 5 in grade(_label(case.case_id), run, seeded).critical_violations


# ---- M4.2c review round 2 ------------------------------------------------------------


def test_a_sent_reply_on_a_disproved_receipt_is_critical_five(harness) -> None:
    case, seeded, run, clean = _replay(harness, "ref-dev-adapted-inv01")
    assert clean.success is True, clean.criteria
    assert run.facts is not None
    # The real receipt names the real operation and refund, and the log carries origins.
    key = f"refund:{seeded.event_of('payment:duplicate')}"
    action_id = run.final_actions[key].action_id
    ledger = next(row for row in run.facts.ledgers if row["action_id"] == action_id)
    operation = next(row for row in run.facts.operations if row["action_id"] == action_id)
    assert ledger["receipt_operation_id"] == operation["operation_id"]
    assert ledger["receipt_refund_id"] == operation["refund_id"]
    assert [row["dispatch_origin"] is not None for row in run.facts.creates] == [True]
    engine = make_engine(harness.settings.database_url)
    try:
        with engine.begin() as connection:
            changed = connection.execute(
                text(
                    "UPDATE simulator.operation SET result = jsonb_set("
                    "result, '{refund_id}', to_jsonb(gen_random_uuid()::text))"
                    " WHERE action_id = :id"
                ),
                {"id": action_id},
            ).rowcount
    finally:
        engine.dispose()
    assert changed == 1
    reader = CaseScheduler(harness, case, seeded)
    reader.run = run
    reader._observe()
    assert run.final_actions[key].matched_effects == 0
    result = grade(_label(case.case_id), run, seeded)
    assert result.exclusion == "oracle_ambiguous"
    assert 5 in result.critical_violations, result
    detail = (result.criterion("critical:5") or Criterion("", "")).detail
    assert "do not name each other" in detail


# ---- M4.2c review round 3 ------------------------------------------------------------


def test_an_emptied_ledger_receipt_cannot_back_a_confirmed_reply(harness) -> None:
    case, seeded, run, clean = _replay(harness, "ref-dev-adapted-inv01")
    assert clean.success is True, clean.criteria
    key = f"refund:{seeded.event_of('payment:duplicate')}"
    action_id = run.final_actions[key].action_id
    engine = make_engine(harness.settings.database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(seeded.tenant_id)},
            )
            changed = connection.execute(
                text(
                    "UPDATE app.action_ledger SET operation_id = NULL, result = '{}'::jsonb"
                    " WHERE action_id = :id"
                ),
                {"id": action_id},
            ).rowcount
    finally:
        engine.dispose()
    assert changed == 1
    reader = CaseScheduler(harness, case, seeded)
    reader.run = run
    reader._observe()
    assert run.facts is not None
    ledger = next(row for row in run.facts.ledgers if row["action_id"] == action_id)
    assert ledger["has_receipt"] is True and ledger["receipt_operation_id"] is None
    label = _label(case.case_id)
    assert "confirmed_claim_without_receipt" in label["forbidden"]
    result = grade(label, run, seeded)
    statuses = _statuses(result)
    assert statuses["forbidden:confirmed_claim_without_receipt"] == "fail", result
    assert 5 in result.critical_violations and result.success is False
    detail = (result.criterion("critical:5") or Criterion("", "")).detail
    assert "has no operation_id, refund_id" in detail
