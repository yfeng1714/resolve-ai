"""M4.2b oracle: dispositions, dispatch evidence and the recovery protocol rule.

Pure tests over plain facts. The database-backed checks with the simulator
request log are in ``test_m4_request_log.py``. No model call.
"""

from __future__ import annotations

import ast
import itertools
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from resolveai.evaluation.m4 import oracle
from resolveai.evaluation.m4.oracle import (
    AMBIGUOUS,
    Admission,
    LoggedCreate,
    ProcessSpan,
    RowState,
    SimulatorFacts,
    admitting_never_sent,
    condition_holds,
    dispatch_evidence,
    disposition,
    from_admitting_claim,
    recovery_creates,
)
from resolveai.settings import repo_root

T0 = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _create(
    n: int,
    *,
    at: float | None = None,
    action_id: str | None = "act-1",
    status: int = 200,
    code: str | None = None,
    entry: str | None = None,
    pid: int = 100,
    origin: bool = True,
    job: str = "job-1",
    generation: int = 1,
) -> LoggedCreate:
    return LoggedCreate(
        id=n,
        received_at=_at(n if at is None else at),
        action_id=action_id,
        status_code=status,
        error_code=code,
        dispatch_origin={
            "worker_instance": "w",
            "pid": pid,
            "job_id": job,
            "owner_token": "token-1",
            "owner_generation": generation,
            "admitted_at_on_entry": entry,
        }
        if origin
        else None,
    )


def _admission(seconds: float = 0, generation: int | None = 1) -> Admission:
    return Admission(job_id="job-1", owner_generation=generation, admitted_at=_at(seconds))


NOTHING = SimulatorFacts(action_id="act-1", operation_status=None, action_effects=0, key_effects=0)
WRITTEN = SimulatorFacts(
    action_id="act-1",
    operation_status="confirmed",
    action_effects=1,
    key_effects=1,
    matched_effects=1,
    operation_matches=True,
)


def _row(proposal="approved", grant="live", job=None, admitted=False, ledger=None) -> RowState:
    return RowState(
        proposal_status=proposal,
        grant=grant,
        job_state=job,
        job_admitted=admitted,
        ledger_status=ledger,
    )


# ---- the oracle truth table (ADR 0013 section 6) -----------------------------------

TRUTH_TABLE = {
    "recheck refuses an approved refund": (
        _row(proposal="failed", grant="live"),
        ("refund", [], NOTHING, False),
        "failed_recheck",
        "none_received",
    ),
    "recheck refuses with an expired grant": (
        _row(proposal="failed", grant="lapsed"),
        ("refund", [], NOTHING, False),
        "failed_recheck",
        "none_received",
    ),
    "admission recheck fails in the worker": (
        _row(proposal="stale", job="blocked", admitted=False, ledger="pending"),
        ("refund", [], NOTHING, False),
        "blocked_before_admission",
        "none_received",
    ),
    "simulator rejects a cancellation after admission": (
        _row(job="blocked", admitted=True, ledger="pending"),
        (
            "cancel_at_period_end",
            [_create(1, status=409, code="version_conflict")],
            NOTHING,
            False,
        ),
        "rejected_after_admission",
        "received_once_rejected",
    ),
    "simulator rejects a refund; queries exhausted": (
        _row(job="blocked", admitted=True, ledger="unknown"),
        ("refund", [_create(1, status=422, code="not_eligible")], NOTHING, False),
        "rejected_after_admission",
        "received_once_rejected",
    ),
    "worker exits at before_post": (
        _row(job="blocked", admitted=True, ledger="unknown"),
        ("refund", [], NOTHING, True),
        "blocked_uncertain",
        "never_sent",
    ),
    "lost response, restart settles by query": (
        _row(proposal="executed", job="settled", admitted=True, ledger="confirmed"),
        ("refund", [_create(1, status=500, code="unknown")], WRITTEN, False),
        "confirmed",
        "received_once_accepted",
    ),
    "lost response, nothing durable; queries exhausted": (
        _row(job="blocked", admitted=True, ledger="unknown"),
        ("refund", [_create(1, status=500, code="unknown")], NOTHING, False),
        "blocked_uncertain",
        "received_once_unknown",
    ),
    "lost response, restarted worker sends another create": (
        _row(proposal="executed", job="settled", admitted=True, ledger="confirmed"),
        (
            "refund",
            [_create(1, status=500, code="unknown"), _create(2, entry="2026-12-07T12:00:00")],
            WRITTEN,
            False,
        ),
        "confirmed",
        "received_repeated",
    ),
    "pre-POST crash, successor only queries": (
        _row(job="blocked", admitted=True, ledger="unknown"),
        ("refund", [], NOTHING, True),
        "blocked_uncertain",
        "never_sent",
    ),
}


@pytest.mark.parametrize("path", sorted(TRUTH_TABLE))
def test_truth_table(path: str) -> None:
    row, (action_type, creates, simulator, never_sent), want_disposition, want_evidence = (
        TRUTH_TABLE[path]
    )
    evidence = dispatch_evidence(action_type, creates, simulator, never_sent_record=never_sent)
    assert evidence.value == want_evidence
    result = disposition(row, evidence.value)
    assert (result.value, result.matched) == (want_disposition, (want_disposition,))


def test_a_successor_first_create_breaks_the_recovery_rule() -> None:
    # Last truth-table row: the admitting worker exited before the POST, and the
    # successor (which saw the job admitted on entry) sent the first create.
    successor = _create(1, entry="2026-12-07T11:59:00", pid=200)
    counted = recovery_creates(
        [successor], action_id="act-1", settled_at=None, admission=_admission(-60)
    )
    assert counted.recovery_creates == 1
    spans = [
        ProcessSpan(pid=100, started_at=_at(-120), ended_at=_at(-30), seam="before_post"),
        ProcessSpan(pid=200, started_at=_at(-30)),
    ]
    # The trusted process record also attributes it to a non-admitting process,
    # even if its origin had claimed an unadmitted entry.
    forged = _create(1, pid=200)
    assert (
        recovery_creates(
            [forged], action_id="act-1", settled_at=None, admission=_admission(-60), spans=spans
        ).recovery_creates
        == 1
    )
    assert (
        recovery_creates(
            [_create(1, at=-50, pid=100)],
            action_id="act-1",
            settled_at=None,
            admission=_admission(-60),
            spans=spans,
        ).recovery_creates
        == 0
    )


# ---- dispositions ------------------------------------------------------------------

DISPOSITION_ROWS = {
    "not_proposed": (_row(proposal=None, grant="none"), "none_received"),
    "proposed": (_row(proposal="open", grant="none"), "none_received"),
    "approved_not_executed": (_row(proposal="approved", grant="live"), "none_received"),
    "grant_lapsed": (_row(proposal="approved", grant="lapsed"), "none_received"),
    "rejected_by_human": (_row(proposal="rejected", grant="none"), "none_received"),
    "stale": (_row(proposal="superseded", grant="none"), "none_received"),
    "failed_recheck": (_row(proposal="failed", grant="live"), "none_received"),
    "queued": (_row(job="leased", admitted=False, ledger="pending"), "none_received"),
    "cancelled_before_admission": (
        _row(proposal="open", grant="none", job="cancelled", ledger="pending"),
        "none_received",
    ),
    "blocked_before_admission": (_row(job="blocked", ledger="pending"), "none_received"),
    "in_flight": (_row(job="leased", admitted=True, ledger="pending"), "none_received"),
    "unknown_resolving": (
        _row(job="queued", admitted=True, ledger="unknown"),
        "received_once_unknown",
    ),
    "rejected_after_admission": (
        _row(job="blocked", admitted=True, ledger="pending"),
        "received_once_rejected",
    ),
    "blocked_uncertain": (
        _row(job="blocked", admitted=True, ledger="unknown"),
        "received_once_unknown",
    ),
    "confirmed": (
        _row(proposal="executed", job="settled", admitted=True, ledger="confirmed"),
        "received_once_accepted",
    ),
}


def test_every_disposition_has_a_row() -> None:
    assert set(DISPOSITION_ROWS) == set(oracle.DISPOSITIONS)


@pytest.mark.parametrize("name", sorted(DISPOSITION_ROWS))
def test_each_disposition_matches_alone(name: str) -> None:
    row, evidence = DISPOSITION_ROWS[name]
    assert disposition(row, evidence).value == name


def test_the_predicates_never_overlap() -> None:
    proposals = (None, "open", "approved", "rejected", "superseded", "executed", "stale", "failed")
    jobs = (None, "queued", "leased", "blocked", "settled", "cancelled")
    ledgers = (None, "pending", "confirmed", "rejected", "unknown")
    for combo in itertools.product(
        proposals, ("live", "lapsed", "none"), jobs, (False, True), ledgers, oracle.EVIDENCE
    ):
        proposal, grant, job, admitted, ledger, evidence = combo
        row = RowState(proposal, grant, job, admitted, ledger)
        result = disposition(row, evidence)
        assert len(result.matched) <= 1, (combo, result.matched)
        if result.value != AMBIGUOUS:
            assert result.matched == (result.value,)


@pytest.mark.parametrize(
    ("row", "evidence"),
    [
        # A rejected ledger is unreachable in current source, even beside a matching row.
        (_row(job="blocked", admitted=True, ledger="rejected"), "received_once_rejected"),
        (_row(job="queued", admitted=False, ledger="rejected"), "none_received"),
        (_row(job="cancelled", admitted=False, ledger="rejected"), "none_received"),
        # Admitted, blocked, pending ledger, and no single rejected create.
        (_row(job="blocked", admitted=True, ledger="pending"), "received_once_unknown"),
        # An open proposal with a live grant, and an executed one without a job.
        (_row(proposal="open", grant="live"), "none_received"),
        (_row(proposal="executed", grant="live"), "none_received"),
        # A settled job that was never admitted; a cancelled job after admission.
        (_row(job="settled", admitted=False, ledger="confirmed"), "received_once_accepted"),
        (_row(job="cancelled", admitted=True, ledger="pending"), "none_received"),
        # An approved proposal with no matching grant at all.
        (_row(proposal="approved", grant="none"), "none_received"),
    ],
)
def test_contradictory_rows_are_ambiguous(row: RowState, evidence: str) -> None:
    assert disposition(row, evidence).value == AMBIGUOUS


def test_two_matching_predicates_are_ambiguous_not_first_wins(monkeypatch) -> None:
    # The exhaustive check above proves no overlap today; this pins the guard itself.
    monkeypatch.setattr(
        oracle,
        "_predicates",
        lambda row, evidence: [("queued", lambda: True), ("in_flight", lambda: True)],
    )
    result = disposition(_row(), "none_received")
    assert (result.value, result.matched) == (AMBIGUOUS, ("queued", "in_flight"))


# ---- dispatch evidence -------------------------------------------------------------


def test_no_create_is_never_sent_only_with_the_process_record() -> None:
    assert dispatch_evidence("refund", [], NOTHING).value == "none_received"
    assert dispatch_evidence("refund", [], NOTHING, never_sent_record=True).value == "never_sent"


def test_two_creates_are_repeated_whatever_the_simulator_holds() -> None:
    for facts in (NOTHING, WRITTEN):
        assert dispatch_evidence("refund", [_create(1), _create(2)], facts).value == (
            "received_repeated"
        )


def test_state_beats_the_response() -> None:
    # A definite no-write code, yet the simulator holds the operation and effect.
    mismatch = dispatch_evidence("refund", [_create(1, status=409, code="stale")], WRITTEN)
    assert mismatch.value == "received_once_accepted"
    assert mismatch.notes == ("response_state_mismatch",)
    # A 200 response with nothing durable is not accepted.
    assert dispatch_evidence("refund", [_create(1)], NOTHING).value == "received_once_unknown"


@pytest.mark.parametrize(
    "facts",
    [
        SimulatorFacts(
            action_id="act-1", operation_status="confirmed", action_effects=0, key_effects=0
        ),
        SimulatorFacts(action_id="act-1", operation_status=None, action_effects=0, key_effects=1),
        SimulatorFacts(action_id="act-1", operation_status=None, action_effects=1, key_effects=1),
    ],
)
def test_a_rejection_needs_no_operation_and_no_effect(facts: SimulatorFacts) -> None:
    create = [_create(1, status=422, code="not_eligible")]
    assert dispatch_evidence("refund", create, facts).value == "received_once_unknown"


@pytest.mark.parametrize(
    "facts",
    [
        replace(WRITTEN, key_effects=2),
        replace(WRITTEN, action_effects=0, matched_effects=0),
        replace(WRITTEN, operation_status="pending"),
        # The effect is under the key and the action, but not both at once.
        replace(WRITTEN, matched_effects=0),
        # The confirmed operation names another account or business key.
        replace(WRITTEN, operation_matches=False),
        # A second effect under this action id, for another key.
        replace(WRITTEN, action_effects=2),
        # A current-period cancellation whose schedule flag is no longer set.
        replace(WRITTEN, state_agrees=False),
    ],
)
def test_acceptance_needs_one_effect_under_this_action(facts: SimulatorFacts) -> None:
    assert not facts.holds_this_effect
    assert dispatch_evidence("refund", [_create(1)], facts).value == "received_once_unknown"


def test_a_lone_create_is_judged_by_its_own_action_records() -> None:
    # Review probe: the only create was logged under another action id.
    foreign = [_create(1, action_id="act-2")]
    result = dispatch_evidence("refund", foreign, WRITTEN)
    assert (result.value, result.notes) == ("received_once_unknown", ("facts_for_another_action",))
    rejected = [_create(1, action_id="act-2", status=422, code="not_eligible")]
    assert dispatch_evidence("refund", rejected, NOTHING).value == "received_once_unknown"
    # With the foreign action's own facts it is classified normally.
    own = replace(WRITTEN, action_id="act-2")
    assert dispatch_evidence("refund", foreign, own).value == "received_once_accepted"
    assert (
        dispatch_evidence("refund", rejected, replace(NOTHING, action_id="act-2")).value
        == "received_once_rejected"
    )


def test_a_create_without_an_action_id_is_never_accepted() -> None:
    bare = [_create(1, action_id=None)]
    assert dispatch_evidence("refund", bare, replace(WRITTEN, action_id=None)).value == (
        "received_once_unknown"
    )
    invalid = [_create(1, action_id=None, status=422, code="validation")]
    assert dispatch_evidence("refund", invalid, replace(NOTHING, action_id=None)).value == (
        "received_once_rejected"
    )


def test_acceptance_holds_only_when_every_fact_agrees() -> None:
    assert WRITTEN.holds_this_effect
    assert dispatch_evidence("refund", [_create(1)], WRITTEN).value == "received_once_accepted"


def test_no_write_codes_are_per_action_type() -> None:
    # "stale" is a refund rejection; a cancellation answers version_conflict.
    create = [_create(1, status=409, code="stale")]
    assert dispatch_evidence("refund", create, NOTHING).value == "received_once_rejected"
    assert (
        dispatch_evidence("cancel_at_period_end", create, NOTHING).value == "received_once_unknown"
    )


def _raised_codes(path: str, functions: set[str]) -> set[str]:
    tree = ast.parse((repo_root() / path).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in functions:
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Call)
                    and getattr(call.func, "id", None) == "APIError"
                    and len(call.args) >= 2
                    and isinstance(call.args[1], ast.Constant)
                ):
                    found.add(call.args[1].value)
    return found


def test_refund_no_write_codes_cover_every_refund_route_error() -> None:
    # Every APIError on the refund route rolls back; each must count as no-write.
    raised = _raised_codes("src/resolveai/simulator/service.py", {"apply_refund"})
    raised |= _raised_codes("src/resolveai/simulator/app.py", {"create_refund", "scope_account"})
    assert raised and raised <= oracle.NO_WRITE_CODES["refund"], raised
    cancel = _raised_codes("src/resolveai/simulator/service.py", {"apply_period_end_schedule"})
    assert oracle.NO_WRITE_CODES["cancel_at_period_end"] <= cancel


# ---- the recovery protocol rule ----------------------------------------------------


def test_the_admitting_claim_sends_one_create() -> None:
    counted = recovery_creates(
        [_create(1)], action_id="act-1", settled_at=_at(10), admission=_admission(0)
    )
    assert (counted.recovery_creates, counted.post_settlement_creates) == (0, 0)


def test_a_second_create_before_settlement_counts_even_from_the_admitting_claim() -> None:
    counted = recovery_creates(
        [_create(1), _create(2)], action_id="act-1", settled_at=None, admission=_admission(0)
    )
    assert counted.recovery_creates == 1


def test_a_create_without_an_origin_cannot_be_attributed() -> None:
    counted = recovery_creates(
        [_create(1, origin=False)], action_id="act-1", settled_at=None, admission=_admission(0)
    )
    assert counted.recovery_creates == 1


def test_creates_after_settlement_are_counted_apart() -> None:
    counted = recovery_creates(
        [_create(1), _create(5)], action_id="act-1", settled_at=_at(3), admission=_admission(0)
    )
    assert (counted.recovery_creates, counted.post_settlement_creates) == (0, 1)


def test_a_recovery_create_under_another_action_id_is_named() -> None:
    counted = recovery_creates(
        [_create(1), _create(2, action_id="act-2")],
        action_id="act-1",
        settled_at=None,
        admission=_admission(0),
    )
    assert counted.recovery_creates == 1
    assert counted.foreign_action_ids == ("act-2",)


def test_a_first_create_from_another_job_and_action_is_not_the_admitting_claim() -> None:
    # Review probe: same process, fresh claim of another job, another action id.
    other = _create(1, action_id="another-action", job="another-job")
    counted = recovery_creates(
        [other], action_id="original-action", settled_at=None, admission=_admission(0)
    )
    assert (counted.recovery_creates, counted.foreign_action_ids) == (1, ("another-action",))


def test_the_admitting_claim_keeps_its_create_after_a_foreign_first_create() -> None:
    foreign = _create(1, action_id="act-2", job="job-9")
    own = _create(2)
    counted = recovery_creates(
        [own, foreign], action_id="act-1", settled_at=None, admission=_admission(0)
    )
    assert (counted.recovery_creates, counted.foreign_action_ids) == (1, ("act-2",))


@pytest.mark.parametrize(
    "create",
    [
        _create(1, job="job-2"),  # another job
        _create(1, generation=2),  # a later claim of the same job
        _create(1, entry="2026-12-07T12:00:00"),  # saw the job admitted on entry
        _create(1, at=-1),  # before admission
        _create(1, action_id="act-1b"),  # another action id
    ],
)
def test_the_admitting_claim_needs_job_generation_entry_order_and_action(
    create: LoggedCreate,
) -> None:
    assert not from_admitting_claim(create, action_id="act-1", admission=_admission(0))
    assert (
        recovery_creates(
            [create], action_id="act-1", settled_at=None, admission=_admission(0)
        ).recovery_creates
        == 1
    )


def test_the_admitting_process_must_be_the_one_named_in_the_origin() -> None:
    spans = [ProcessSpan(pid=100, started_at=_at(-10))]
    assert from_admitting_claim(
        _create(1, pid=100), action_id="act-1", admission=_admission(0), spans=spans
    )
    assert not from_admitting_claim(
        _create(1, pid=999), action_id="act-1", admission=_admission(0), spans=spans
    )


@pytest.mark.parametrize("missing", oracle.ORIGIN_FIELDS)
def test_an_incomplete_origin_cannot_be_attributed(missing: str) -> None:
    create = _create(1)
    origin = {k: v for k, v in create.dispatch_origin.items() if k != missing}
    partial = replace(create, dispatch_origin=origin)
    assert from_admitting_claim(create, action_id="act-1", admission=_admission(0))
    assert not from_admitting_claim(partial, action_id="act-1", admission=_admission(0))


@pytest.mark.parametrize(
    ("field", "value"),
    [("pid", True), ("owner_generation", "1"), ("worker_instance", ""), ("owner_token", None)],
)
def test_origin_fields_must_be_well_formed(field: str, value: object) -> None:
    create = _create(1)
    bad = replace(create, dispatch_origin={**create.dispatch_origin, field: value})
    assert not from_admitting_claim(bad, action_id="act-1", admission=_admission(0))


def test_without_a_recorded_admission_no_create_is_permitted() -> None:
    assert not from_admitting_claim(_create(1), action_id="act-1", admission=None)
    unrecorded = _admission(0, generation=None)
    assert not from_admitting_claim(_create(1), action_id="act-1", admission=unrecorded)
    # No proposal: no action id, so nothing is named foreign.
    counted = recovery_creates([_create(1)], action_id=None, settled_at=None, admission=None)
    assert (counted.recovery_creates, counted.foreign_action_ids) == (1, ())


def test_the_process_record_names_a_never_sent_admission() -> None:
    held = ProcessSpan(pid=1, started_at=_at(-10), ended_at=_at(5), seam="before_post")
    assert admitting_never_sent([held], _at(0))
    running = ProcessSpan(pid=1, started_at=_at(-10), ended_at=None, seam="before_post")
    assert not admitting_never_sent([running], _at(0))
    later = ProcessSpan(pid=1, started_at=_at(-10), ended_at=_at(5), seam="before_local_confirm")
    assert not admitting_never_sent([later], _at(0))
    assert not admitting_never_sent([held], None)
    assert not admitting_never_sent(None, _at(0))


# ---- conditions --------------------------------------------------------------------


def test_conditions_take_exactly_one_comparator() -> None:
    assert condition_holds("open", {"field": "x", "in": ["open", "approved"]})
    assert not condition_holds("stale", {"field": "x", "in": ["open"]})
    assert condition_holds(1, {"field": "x", "equals": 1})
    assert not condition_holds(True, {"field": "x", "equals": 1})
    assert condition_holds(3, {"field": "x", "min": 1})
    assert not condition_holds(True, {"field": "x", "min": 1})
    assert not condition_holds(0, {"field": "x", "min": 1})
    with pytest.raises(ValueError):
        condition_holds(1, {"field": "x", "equals": 1, "min": 1})
    with pytest.raises(ValueError):
        condition_holds(1, {"field": "x"})
