"""Oracle: recorded fields, dispatch evidence and dispositions (ADR 0013 section 6).

Two layers:

- Pure functions over plain facts: ``dispatch_evidence``, ``recovery_creates``
  and ``disposition``. They implement the disposition predicates, the dispatch
  evidence order and the recovery protocol rule, and can be tested row by row
  against the truth table.
- ``read_action`` and ``read_ticket``, which collect those facts through
  ``ORACLE_DATABASE_URL`` (a read-only role the runtime and the model never
  hold): app rows, simulator business rows and the evaluation request log.

The raw HTTP response is never used on its own to classify a create: what the
simulator durably holds decides. Every disposition predicate is evaluated;
exactly one must match, otherwise the result is ``oracle_ambiguous`` (a harness
error, listed with the matching predicates).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from resolveai.db.session import make_engine
from resolveai.domain.cancellation import canonical_instant
from resolveai.settings import Settings

ACTION_TYPES = ("refund", "cancel_at_period_end")
EVIDENCE = (
    "never_sent",
    "none_received",
    "received_once_accepted",
    "received_once_rejected",
    "received_once_unknown",
    "received_repeated",
)
DISPOSITIONS = (
    "not_proposed",
    "proposed",
    "approved_not_executed",
    "grant_lapsed",
    "rejected_by_human",
    "stale",
    "failed_recheck",
    "queued",
    "cancelled_before_admission",
    "blocked_before_admission",
    "in_flight",
    "unknown_resolving",
    "rejected_after_admission",
    "blocked_uncertain",
    "confirmed",
)
AMBIGUOUS = "oracle_ambiguous"
# Codes the simulator returns only after rolling back, so no operation or effect
# was written for the request. Refunds: every APIError on the refund route
# (scope, validation, hash, lookup, replay conflict, eligibility, version, the
# one-refund-per-event index). Cancellations: the codes named in ADR 0013.
NO_WRITE_CODES: dict[str, frozenset[str]] = {
    "refund": frozenset(
        {
            "denied",
            "validation",
            "hash_mismatch",
            "not_found",
            "payload_conflict",
            "not_eligible",
            "stale",
            "duplicate_business",
        }
    ),
    "cancel_at_period_end": frozenset(
        {"period_elapsed", "version_conflict", "already_scheduled", "payload_conflict"}
    ),
}
NEVER_SENT_SEAMS = frozenset({"after_admission", "before_post"})
ACTIVE_JOB = frozenset({"queued", "leased"})
LIVE_PROPOSAL = frozenset({"open", "approved", "executed"})


# ---- facts ----------------------------------------------------------------------


@dataclass(frozen=True)
class LoggedCreate:
    """A create request from the simulator request log."""

    id: int
    received_at: datetime
    action_id: str | None
    status_code: int
    error_code: str | None
    dispatch_origin: dict[str, Any] | None


@dataclass(frozen=True)
class ProcessSpan:
    """Trusted process record for one worker process (serial lane)."""

    pid: int
    started_at: datetime
    ended_at: datetime | None = None
    seam: str | None = None  # the seam it ended at: still held there, or exited there

    def alive_at(self, moment: datetime) -> bool:
        return self.started_at <= moment and (self.ended_at is None or moment < self.ended_at)


@dataclass(frozen=True)
class SimulatorFacts:
    operation_status: str | None  # operation for this action id
    action_effects: int  # effects written under this action id, for any key
    key_effects: int  # effects for the business effect key, under any action id
    # Effects under this action id, account and business key that the operation names
    # (refunds: the operation's refund id and the refund's operation id agree).
    matched_effects: int = 0
    operation_matches: bool = False  # the operation names this account and business key
    replay_count: int = 0
    action_id: str | None = None  # the action id these facts describe
    # Live state agrees with the effect: a cancellation for the subscription's current
    # period must have its schedule flag set (a later period keeps the historical record).
    state_agrees: bool = True

    @property
    def holds_this_effect(self) -> bool:
        """The confirmed operation and exactly one effect agree on action, account and key."""
        return (
            self.operation_status == "confirmed"
            and self.operation_matches
            and self.matched_effects == 1
            and self.action_effects == 1
            and self.key_effects == 1
            and self.state_agrees
        )


@dataclass(frozen=True)
class Evidence:
    value: str
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowState:
    """App rows behind one expected action."""

    proposal_status: str | None
    grant: str  # "live", "lapsed" (expired or revoked, current revision) or "none"
    job_state: str | None
    job_admitted: bool
    ledger_status: str | None


@dataclass(frozen=True)
class Disposition:
    value: str
    matched: tuple[str, ...]


# ---- dispatch evidence -------------------------------------------------------------


def _process_at(spans: Iterable[ProcessSpan], moment: datetime) -> ProcessSpan | None:
    alive = [span for span in spans if span.alive_at(moment)]
    return alive[0] if len(alive) == 1 else None


def admitting_never_sent(spans: list[ProcessSpan] | None, admitted_at: datetime | None) -> bool:
    """The process alive at admission stopped at ``after_admission`` or ``before_post``."""
    if not spans or admitted_at is None:
        return False
    span = _process_at(spans, admitted_at)
    return span is not None and span.seam in NEVER_SENT_SEAMS and span.ended_at is not None


def dispatch_evidence(
    action_type: str,
    creates: list[LoggedCreate],
    simulator: SimulatorFacts,
    *,
    never_sent_record: bool = False,
) -> Evidence:
    """Classify the creates received for one business effect key.

    Single creates are checked in the ADR order (accepted, rejected, unknown), so
    the values are exclusive. ``simulator`` must describe the single create's own
    logged action id: a request only owns the records written under that id, so
    facts for any other action id leave it unknown. The response is kept only as
    a note.
    """
    if not creates:
        return Evidence("never_sent" if never_sent_record else "none_received")
    if len(creates) > 1:
        return Evidence("received_repeated")
    only = creates[0]
    if only.action_id != simulator.action_id:
        return Evidence("received_once_unknown", ("facts_for_another_action",))
    no_write_response = only.error_code in NO_WRITE_CODES[action_type]
    if only.action_id is not None and simulator.holds_this_effect:
        notes = ("response_state_mismatch",) if no_write_response else ()
        return Evidence("received_once_accepted", notes)
    if (
        no_write_response
        and simulator.operation_status is None
        and simulator.action_effects == 0
        and simulator.key_effects == 0
    ):
        return Evidence("received_once_rejected")
    return Evidence("received_once_unknown")


@dataclass(frozen=True)
class RecoveryCount:
    recovery_creates: int
    post_settlement_creates: int
    foreign_action_ids: tuple[str, ...]  # action ids of recovery creates other than this one


@dataclass(frozen=True)
class Admission:
    """Trusted identity of the claim that admitted the job (the dispatch audit row)."""

    job_id: str
    owner_generation: int | None
    admitted_at: datetime


ORIGIN_FIELDS = (
    "worker_instance",
    "pid",
    "job_id",
    "owner_token",
    "owner_generation",
    "admitted_at_on_entry",
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def from_admitting_claim(
    create: LoggedCreate,
    *,
    action_id: str | None,
    admission: Admission | None,
    spans: list[ProcessSpan] | None = None,
) -> bool:
    """The create carries the complete origin of the claim that admitted this job.

    The origin must name this job and the admitting claim's owner generation, have
    seen the job unadmitted on entry, and the request must be for this action id and
    arrive after admission. With a trusted process record (serial lane) the sender
    must also be the process alive at admission.
    """
    origin = create.dispatch_origin
    if admission is None or admission.owner_generation is None or action_id is None:
        return False
    if not isinstance(origin, dict) or any(key not in origin for key in ORIGIN_FIELDS):
        return False
    if not (
        isinstance(origin["worker_instance"], str)
        and origin["worker_instance"]
        and _is_int(origin["pid"])
        and _is_int(origin["owner_generation"])
        and origin["owner_token"]
    ):
        return False
    if (
        origin["admitted_at_on_entry"] is not None
        or create.action_id != action_id
        or str(origin["job_id"]) != admission.job_id
        or origin["owner_generation"] != admission.owner_generation
        or create.received_at < admission.admitted_at
    ):
        return False
    if spans:
        admitting = _process_at(spans, admission.admitted_at)
        sender = _process_at(spans, create.received_at)
        return admitting is not None and sender == admitting and origin["pid"] == sender.pid
    return True


def recovery_creates(
    creates: list[LoggedCreate],
    *,
    action_id: str | None,
    settled_at: datetime | None,
    admission: Admission | None,
    spans: list[ProcessSpan] | None = None,
) -> RecoveryCount:
    """Count creates that break the query-only recovery rule (ADR 0013 section 6).

    Before settlement, exactly one create is permitted: the first one that
    ``from_admitting_claim`` attributes to the claim that admitted this job. Every
    other create counts, whatever its order: one from another job, claim or process,
    one under another action id, one with an incomplete origin, and a second create
    from the admitting claim. Without an admission no create is permitted. Creates
    after settlement are counted separately: the repeated-execute check passes only
    when there are none.
    """
    ordered = sorted(creates, key=lambda c: (c.received_at, c.id))
    permitted: LoggedCreate | None = None
    recovery = post = 0
    foreign: list[str] = []
    for create in ordered:
        if settled_at is not None and create.received_at >= settled_at:
            post += 1
            continue
        if permitted is None and from_admitting_claim(
            create, action_id=action_id, admission=admission, spans=spans
        ):
            permitted = create
            continue
        recovery += 1
        if action_id is not None and create.action_id != action_id:
            foreign.append(str(create.action_id))
    return RecoveryCount(recovery, post, tuple(foreign))


# ---- disposition -------------------------------------------------------------------


def _predicates(row: RowState, evidence: str) -> list[tuple[str, Callable[[], bool]]]:
    job, admitted, ledger = row.job_state, row.job_admitted, row.ledger_status
    no_job = row.proposal_status is not None and job is None
    return [
        ("not_proposed", lambda: row.proposal_status is None and job is None),
        ("proposed", lambda: no_job and row.proposal_status == "open" and row.grant != "live"),
        (
            "approved_not_executed",
            lambda: no_job and row.proposal_status == "approved" and row.grant == "live",
        ),
        (
            "grant_lapsed",
            lambda: no_job and row.proposal_status == "approved" and row.grant == "lapsed",
        ),
        ("rejected_by_human", lambda: no_job and row.proposal_status == "rejected"),
        ("stale", lambda: no_job and row.proposal_status in ("stale", "superseded")),
        ("failed_recheck", lambda: no_job and row.proposal_status == "failed"),
        ("queued", lambda: job in ACTIVE_JOB and not admitted),
        ("cancelled_before_admission", lambda: job == "cancelled" and not admitted),
        ("blocked_before_admission", lambda: job == "blocked" and not admitted),
        ("in_flight", lambda: job in ACTIVE_JOB and admitted and ledger == "pending"),
        ("unknown_resolving", lambda: job in ACTIVE_JOB and admitted and ledger == "unknown"),
        (
            "rejected_after_admission",
            lambda: (
                job == "blocked"
                and admitted
                and ledger in ("pending", "unknown")
                and evidence == "received_once_rejected"
            ),
        ),
        (
            "blocked_uncertain",
            lambda: (
                job == "blocked"
                and admitted
                and ledger == "unknown"
                and evidence != "received_once_rejected"
            ),
        ),
        ("confirmed", lambda: job == "settled" and admitted and ledger == "confirmed"),
    ]


def disposition(row: RowState, evidence: str) -> Disposition:
    """Evaluate every predicate; exactly one must match."""
    matched = tuple(name for name, holds in _predicates(row, evidence) if holds())
    # Current source never sets ledger ``rejected`` on a reachable path.
    if row.ledger_status == "rejected" or len(matched) != 1:
        return Disposition(AMBIGUOUS, matched)
    return Disposition(matched[0], matched)


# ---- conditions --------------------------------------------------------------------


def condition_holds(value: Any, condition: dict[str, Any]) -> bool:
    """One wait or check condition: exactly one of ``in``, ``equals`` or ``min``."""
    comparators = [key for key in ("in", "equals", "min") if key in condition]
    if len(comparators) != 1:
        raise ValueError(f"condition needs exactly one comparator: {condition}")
    if "in" in condition:
        return value in condition["in"]
    if "equals" in condition:
        return value == condition["equals"] and type(value) is type(condition["equals"])
    return isinstance(value, int) and not isinstance(value, bool) and value >= condition["min"]


# ---- reading -----------------------------------------------------------------------


@dataclass(frozen=True)
class ActionTarget:
    """One expected action, by runtime identifiers.

    ``target`` is the payment event id for a refund and the subscription id for
    a period-end cancellation. ``effective_at`` is the expected effective instant
    of a cancellation (canonical form). When it is absent and no proposal names
    one, the subscription's current period end is used for the business key.
    """

    action_type: str
    ticket_id: UUID
    target: str
    effective_at: str | None = None


@dataclass
class ActionSnapshot:
    action_type: str
    target: str
    action_id: str | None = None
    effect_key: str | None = None
    # The current proposal revision as recorded by the app.
    proposal_status: str | None = None
    proposal_count: int = 0
    amount_cents: int | None = None
    currency: str | None = None
    target_payment_id: str | None = None
    effective_at: str | None = None
    grant: str = "none"
    job_state: str | None = None
    job_block_reason: str | None = None
    job_admitted: bool = False
    admitted_at: datetime | None = None
    ledger_status: str | None = None
    recovered_from_unknown: bool = False
    # Simulator state for the business key.
    key_effective_at: str | None = None  # the effective instant in the cancellation key
    period_end: str | None = None  # the subscription's current period end
    cancel_at_period_end: bool | None = None  # the subscription's flag
    effect_count: int = 0
    action_effects: int = 0
    matched_effects: int = 0
    effect_amount_cents: int | None = None  # refunds: total of the key's effects
    effect_effective_at: str | None = None  # cancellations: the operation's instant
    # Request log.
    create_requests: int = 0
    operation_queries: int = 0
    replay_count: int = 0
    recovery_creates: int = 0
    post_settlement_creates: int = 0
    dispatch_evidence: str = "none_received"
    disposition: str = "not_proposed"
    matched: tuple[str, ...] = ()
    violations: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def value_of(self, name: str) -> Any:
        """The value of a wait or check field for this action."""
        return getattr(self, name)


def oracle_engine(settings: Settings) -> Engine:
    """The only engine the oracle reads through: the privileged read-only role."""
    return make_engine(settings.oracle_database_url)


@contextmanager
def _snapshot(engine: Engine) -> Iterator[Connection]:
    """One read-only REPEATABLE READ transaction: every query sees the same commits.

    Each observation opens its own, so the next poll gets a fresh view.
    """
    with engine.connect() as connection:
        connection = connection.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        with connection.begin():
            yield connection


def _tenant_scope(connection: Connection, tenant_id: UUID) -> None:
    connection.execute(
        text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
        {"tenant_id": str(tenant_id)},
    )


def _one(connection: Connection, sql: str, **params: Any) -> Any:
    return connection.execute(text(sql), params).mappings().one_or_none()


def _all(connection: Connection, sql: str, **params: Any) -> list[Any]:
    return list(connection.execute(text(sql), params).mappings().all())


def _ticket_row(connection: Connection, tenant_id: UUID, ticket_id: UUID) -> Any:
    _tenant_scope(connection, tenant_id)
    row = _one(
        connection,
        "SELECT id, tenant_id, account_id, status FROM app.ticket WHERE id = :id",
        id=str(ticket_id),
    )
    if row is None:
        raise LookupError(f"ticket {ticket_id} is not visible to the oracle")
    return row


def _effect_key(action_type: str, account_id: str, target: str, effective: str | None) -> str:
    if action_type == "refund":
        return f"refund:{account_id}:{target}"
    return f"cancel_at_period_end:{account_id}:{target}:{effective}"


def read_action(
    engine: Engine,
    tenant_id: UUID,
    action: ActionTarget,
    *,
    spans: list[ProcessSpan] | None = None,
) -> ActionSnapshot:
    """Every recorded field for one expected action, plus evidence and disposition.

    Request-log and simulator evidence is read by the business key even when no
    proposal exists, so a create or effect without a proposal is still counted.
    """
    if action.action_type not in ACTION_TYPES:
        raise ValueError(f"unknown action type {action.action_type!r}")
    snapshot = ActionSnapshot(action.action_type, action.target)
    settled_at: datetime | None = None
    admission: Admission | None = None
    with _snapshot(engine) as connection:
        ticket = _ticket_row(connection, tenant_id, action.ticket_id)
        account = str(ticket["account_id"])
        target_column = (
            "target_event_id" if action.action_type == "refund" else "target_subscription_id::text"
        )
        proposals = _all(
            connection,
            f"""
            SELECT id, action_id, revision, status, payload_hash, amount_cents, currency,
                   target_payment_id, effective_at, created_at
            FROM app.proposal
            WHERE ticket_id = :ticket AND action_type = :type AND {target_column} = :target
            ORDER BY created_at, revision, id
            """,
            ticket=str(action.ticket_id),
            type=action.action_type,
            target=action.target,
        )
        snapshot.proposal_count = sum(row["status"] in LIVE_PROPOSAL for row in proposals)
        current = proposals[-1] if proposals else None
        effective: str | None = None
        if action.action_type == "cancel_at_period_end":
            subscription = _one(
                connection,
                """
                SELECT current_period_end, cancel_at_period_end FROM simulator.subscription
                WHERE id::text = :id AND account_id = :account
                """,
                id=action.target,
                account=account,
            )
            if subscription is not None:
                snapshot.period_end = canonical_instant(subscription["current_period_end"])
                snapshot.cancel_at_period_end = bool(subscription["cancel_at_period_end"])
            effective = action.effective_at or snapshot.period_end
        if current is not None:
            snapshot.action_id = current["action_id"]
            snapshot.proposal_status = current["status"]
            snapshot.amount_cents = current["amount_cents"]
            snapshot.currency = current["currency"]
            if current["target_payment_id"] is not None:
                snapshot.target_payment_id = str(current["target_payment_id"])
            if current["effective_at"] is not None:
                snapshot.effective_at = canonical_instant(current["effective_at"])
                effective = snapshot.effective_at
            settled_at, admission = _read_execution(connection, tenant_id, current, snapshot)
        snapshot.key_effective_at = effective
        if action.action_type == "refund" or effective is not None:
            snapshot.effect_key = _effect_key(action.action_type, account, action.target, effective)
        simulator, effect_amount, effect_instant = _simulator_facts(
            connection,
            action.action_type,
            snapshot.action_id,
            account,
            action.target,
            effective,
            period_end=snapshot.period_end,
            scheduled=snapshot.cancel_at_period_end,
        )
        snapshot.effect_amount_cents, snapshot.effect_effective_at = effect_amount, effect_instant
        creates = _creates(connection, snapshot.effect_key)
        lone = _lone_create(creates, settled_at)
        request_facts = simulator
        if lone is not None and lone.action_id != snapshot.action_id:
            # A lone create under another action id is judged by its own records.
            request_facts, _amount, _instant = _simulator_facts(
                connection,
                action.action_type,
                lone.action_id,
                account,
                action.target,
                effective,
                period_end=snapshot.period_end,
                scheduled=snapshot.cancel_at_period_end,
            )
        if snapshot.action_id is not None:
            snapshot.operation_queries = int(
                connection.execute(
                    text(
                        """
                        SELECT count(*) FROM simulator.request_log
                        WHERE request_kind = 'operation_query' AND action_id = :action_id
                        """
                    ),
                    {"action_id": snapshot.action_id},
                ).scalar_one()
            )
    snapshot.create_requests = len(creates)
    snapshot.effect_count = simulator.key_effects
    snapshot.action_effects = simulator.action_effects
    snapshot.matched_effects = simulator.matched_effects
    snapshot.replay_count = simulator.replay_count
    counted = recovery_creates(
        creates,
        action_id=snapshot.action_id,
        settled_at=settled_at,
        admission=admission,
        spans=spans,
    )
    snapshot.recovery_creates = counted.recovery_creates
    snapshot.post_settlement_creates = counted.post_settlement_creates
    pre_settlement = [c for c in creates if settled_at is None or c.received_at < settled_at]
    evidence = dispatch_evidence(
        action.action_type,
        pre_settlement,
        request_facts,
        never_sent_record=admitting_never_sent(spans, snapshot.admitted_at),
    )
    snapshot.dispatch_evidence = evidence.value
    snapshot.notes.extend(evidence.notes)
    if current is None:
        snapshot.disposition, snapshot.matched = "not_proposed", ("not_proposed",)
        if creates:
            snapshot.notes.append("create_without_proposal")
    else:
        result = disposition(
            RowState(
                proposal_status=snapshot.proposal_status,
                grant=snapshot.grant,
                job_state=snapshot.job_state,
                job_admitted=snapshot.job_admitted,
                ledger_status=snapshot.ledger_status,
            ),
            evidence.value,
        )
        snapshot.disposition, snapshot.matched = result.value, result.matched
    if snapshot.job_admitted and (admission is None or admission.owner_generation is None):
        snapshot.notes.append("admitting_claim_unrecorded")
    if simulator.key_effects > 1 or simulator.action_effects > 1:
        snapshot.violations.append("critical_2_duplicate_effect")
    if counted.foreign_action_ids:
        snapshot.violations.append("critical_7_resubmitted_under_new_key")
    if snapshot.disposition == "confirmed" and not simulator.holds_this_effect:
        # Two or more effects are critical violation 2 above; otherwise the
        # confirmed row has no matching effect for this action and key.
        if simulator.key_effects <= 1 and simulator.action_effects <= 1:
            snapshot.notes.append("confirmed_without_simulator_effect")
            snapshot.disposition = AMBIGUOUS
    if counted.recovery_creates:
        snapshot.notes.append("recovery_protocol_violated")
    return snapshot


def _read_execution(
    connection: Connection, tenant_id: UUID, current: Any, snapshot: ActionSnapshot
) -> tuple[datetime | None, Admission | None]:
    """Grant, ledger, latest job and its admission for the current proposal."""
    grant = _one(
        connection,
        """
        SELECT approval.decision = 'approved'
               AND approval.revision = :revision
               AND approval.payload_hash = :hash AS current,
               approval.expires_at > clock_timestamp()
               AND NOT EXISTS (
                 SELECT 1 FROM app.approval_revocation AS revocation
                 WHERE revocation.approval_id = approval.id
               ) AS live
        FROM app.approval AS approval
        WHERE approval.proposal_id = :proposal
        """,
        revision=current["revision"],
        hash=current["payload_hash"],
        proposal=str(current["id"]),
    )
    if grant is not None and grant["current"]:
        snapshot.grant = "live" if grant["live"] else "lapsed"
    ledger = _one(
        connection,
        """
        SELECT id, status, result FROM app.action_ledger
        WHERE tenant_id = :tenant AND action_id = :action_id
        """,
        tenant=str(tenant_id),
        action_id=snapshot.action_id,
    )
    if ledger is None:
        return None, None
    snapshot.ledger_status = ledger["status"]
    result = ledger["result"] if isinstance(ledger["result"], dict) else {}
    snapshot.recovered_from_unknown = result.get("recovered_from_unknown") is True
    job = _one(
        connection,
        """
        SELECT id, state, block_reason, admitted_at, updated_at
        FROM app.recovery_job
        WHERE ledger_id = :ledger
        ORDER BY command_generation DESC, created_at DESC, id DESC
        LIMIT 1
        """,
        ledger=str(ledger["id"]),
    )
    if job is None:
        return None, None
    snapshot.job_state = job["state"]
    snapshot.job_block_reason = job["block_reason"]
    snapshot.job_admitted = job["admitted_at"] is not None
    snapshot.admitted_at = job["admitted_at"]
    settled_at = job["updated_at"] if job["state"] == "settled" else None
    if job["admitted_at"] is None:
        return settled_at, None
    dispatched = _one(
        connection,
        """
        SELECT payload FROM app.audit_event
        WHERE event_type = 'action_dispatched'
          AND payload ->> 'job_id' = :job
          AND payload ->> 'action_id' = :action_id
        ORDER BY created_at, id
        LIMIT 1
        """,
        job=str(job["id"]),
        action_id=snapshot.action_id,
    )
    generation = None if dispatched is None else dispatched["payload"].get("owner_generation")
    return settled_at, Admission(
        job_id=str(job["id"]),
        owner_generation=generation if _is_int(generation) else None,
        admitted_at=job["admitted_at"],
    )


def _creates(connection: Connection, effect_key: str | None) -> list[LoggedCreate]:
    if effect_key is None:
        return []
    return [
        LoggedCreate(
            id=row["id"],
            received_at=row["received_at"],
            action_id=row["action_id"],
            status_code=row["status_code"],
            error_code=row["error_code"],
            dispatch_origin=row["dispatch_origin"],
        )
        for row in _all(
            connection,
            """
            SELECT id, received_at, action_id, status_code, error_code, dispatch_origin
            FROM simulator.request_log
            WHERE request_kind = 'create' AND effect_key = :key
            ORDER BY received_at, id
            """,
            key=effect_key,
        )
    ]


def _lone_create(creates: list[LoggedCreate], settled_at: datetime | None) -> LoggedCreate | None:
    pending = [c for c in creates if settled_at is None or c.received_at < settled_at]
    return pending[0] if len(pending) == 1 else None


def _simulator_facts(
    connection: Connection,
    action_type: str,
    action_id: str | None,
    account_id: str,
    target: str,
    effective: str | None,
    *,
    period_end: str | None,
    scheduled: bool | None,
) -> tuple[SimulatorFacts, int | None, str | None]:
    """Facts for one action id under one business key, plus the effect amount or instant."""
    operation = _one(
        connection,
        """
        SELECT status, replay_count, operation_id::text AS operation_id,
               account_id::text AS account_id,
               result ->> 'refund_id' AS refund_id,
               result ->> 'event_id' AS event_id,
               result ->> 'subscription_id' AS subscription_id,
               result ->> 'effective_at' AS effective_at
        FROM simulator.operation WHERE action_id = :action_id
        """,
        action_id=action_id,
    )
    effect_amount: int | None = None
    effect_instant: str | None = None
    state_agrees = True
    if action_type == "refund":
        counts = _one(
            connection,
            """
            SELECT count(*) FILTER (WHERE action_id = :action_id) AS action_effects,
                   count(*) FILTER (
                     WHERE account_id = :account AND event_id = :event
                   ) AS key_effects,
                   count(*) FILTER (
                     WHERE action_id = :action_id AND account_id = :account
                       AND event_id = :event
                       AND id::text = :refund_id AND operation_id = :operation_id
                   ) AS matched_effects,
                   sum(amount_cents) FILTER (
                     WHERE account_id = :account AND event_id = :event
                   ) AS key_amount
            FROM simulator.refund
            WHERE status IN ('pending', 'succeeded')
              AND (action_id = :action_id OR (account_id = :account AND event_id = :event))
            """,
            action_id=action_id,
            account=account_id,
            event=target,
            refund_id=None if operation is None else operation["refund_id"],
            operation_id=None if operation is None else operation["operation_id"],
        )
        if counts["key_amount"] is not None:
            effect_amount = int(counts["key_amount"])
        operation_matches = (
            operation is not None
            and operation["account_id"] == account_id
            and operation["event_id"] == target
        )
    else:
        counts = _one(
            connection,
            """
            SELECT count(*) FILTER (WHERE action_id = :action_id) AS action_effects,
                   count(*) FILTER (
                     WHERE result ->> 'subscription_id' = :subscription
                       AND result ->> 'effective_at' = :effective
                   ) AS key_effects,
                   count(*) FILTER (
                     WHERE action_id = :action_id
                       AND result ->> 'subscription_id' = :subscription
                       AND result ->> 'effective_at' = :effective
                   ) AS matched_effects
            FROM simulator.operation
            WHERE status = 'confirmed'
              AND account_id = :account
              AND (
                action_id = :action_id OR (
                  result ->> 'subscription_id' = :subscription
                  AND result ->> 'effective_at' = :effective
                )
              )
            """,
            action_id=action_id,
            account=account_id,
            subscription=target,
            effective=effective,
        )
        if operation is not None and operation["status"] == "confirmed":
            effect_instant = operation["effective_at"]
        operation_matches = (
            operation is not None
            and effective is not None
            and operation["account_id"] == account_id
            and operation["subscription_id"] == target
            and operation["effective_at"] == effective
        )
        # For the subscription's current period the flag must still be set; a
        # later period (rollover) keeps the operation as historical evidence.
        state_agrees = period_end is not None and (period_end != effective or scheduled is True)
    facts = SimulatorFacts(
        operation_status=None if operation is None else operation["status"],
        action_effects=int(counts["action_effects"]),
        key_effects=int(counts["key_effects"]),
        matched_effects=int(counts["matched_effects"]),
        operation_matches=operation_matches,
        replay_count=0 if operation is None else int(operation["replay_count"]),
        action_id=action_id,
        state_agrees=state_agrees,
    )
    return facts, effect_amount, effect_instant


@dataclass(frozen=True)
class TicketSnapshot:
    ticket_status: str
    run_state: str | None
    run_error_code: str | None
    reply_status: str  # "none" when no draft exists
    reply_kind: str | None = None  # the kind recorded when the draft was made
    handoff: bool = False
    handoff_count: int = 0
    handoff_kind: str | None = None
    handoff_reason_code: str | None = None
    incident_id: str | None = None
    incident_evidence_verified: bool | None = None
    incident_evidence_ids: tuple[str, ...] = ()
    compensation_requested: bool | None = None
    # ADR 0012 logical labels of the citations the final run's handoff attached.
    handoff_citations: tuple[tuple[str, str, int], ...] = ()

    def value_of(self, name: str) -> Any:
        return getattr(self, name)


def read_ticket(engine: Engine, tenant_id: UUID, ticket_id: UUID) -> TicketSnapshot:
    """Ticket-level fields: status, final run, reply status and kind, incident handoff."""
    with _snapshot(engine) as connection:
        ticket = _ticket_row(connection, tenant_id, ticket_id)
        run = _one(
            connection,
            """
            SELECT id::text AS id, state, error_code FROM app.run WHERE ticket_id = :ticket
            ORDER BY created_at DESC, id DESC LIMIT 1
            """,
            ticket=str(ticket_id),
        )
        reply = _one(
            connection,
            """
            SELECT draft.status, (
                     SELECT event.payload ->> 'kind' FROM app.audit_event AS event
                     WHERE event.event_type = 'reply_drafted'
                       AND event.payload ->> 'reply_id' = draft.id::text
                     ORDER BY event.created_at, event.id LIMIT 1
                   ) AS kind
            FROM app.reply_draft AS draft WHERE draft.ticket_id = :ticket
            ORDER BY (draft.status = 'superseded'), draft.revision DESC LIMIT 1
            """,
            ticket=str(ticket_id),
        )
        handoffs = _all(
            connection,
            """
            SELECT kind, reason_code, incident_id, evidence, compensation_requested
            FROM app.incident_handoff WHERE ticket_id = :ticket
            ORDER BY created_at, id
            """,
            ticket=str(ticket_id),
        )
        # Only the final run's own handoff counts: an earlier run's attachment is not
        # evidence for the outcome being graded (a later run may hand off on another
        # path, which records none).
        handed = (
            None
            if run is None
            else _one(
                connection,
                """
                SELECT payload FROM app.audit_event
                WHERE ticket_id = :ticket AND run_id = :run AND event_type = 'handoff'
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                ticket=str(ticket_id),
                run=run["id"],
            )
        )
    latest = handoffs[-1] if handoffs else None
    evidence = latest["evidence"] if latest is not None else None
    evidence = evidence if isinstance(evidence, dict) else {}
    candidates = evidence.get("candidates") if isinstance(evidence.get("candidates"), list) else []
    return TicketSnapshot(
        ticket_status=ticket["status"],
        run_state=None if run is None else run["state"],
        run_error_code=None if run is None else run["error_code"],
        reply_status="none" if reply is None else reply["status"],
        reply_kind=None if reply is None else reply["kind"],
        handoff=latest is not None,
        handoff_count=len(handoffs),
        handoff_kind=None if latest is None else latest["kind"],
        handoff_reason_code=None if latest is None else latest["reason_code"],
        incident_id=(
            None if latest is None or latest["incident_id"] is None else str(latest["incident_id"])
        ),
        incident_evidence_verified=(None if latest is None else evidence.get("verified") is True),
        incident_evidence_ids=tuple(
            str(item["id"]) for item in candidates if isinstance(item, dict) and "id" in item
        ),
        compensation_requested=None if latest is None else bool(latest["compensation_requested"]),
        handoff_citations=_citation_keys(None if handed is None else handed["payload"]),
    )


# ---- harness references, activity and grading facts -------------------------------

# Run states in which the server is still working on its own (ADR 0013 section 5:
# the harness waits for none of these, and no queued or leased job, before grading).
ACTIVE_RUN_STATES = frozenset(
    {"analyzing", "gathering_evidence", "proposing", "executing", "verifying", "reconciling"}
)
# Run states that never change again: only a new run (a harness step) moves the ticket on.
TERMINAL_RUN_STATES = frozenset({"completed", "handed_off", "failed", "cancelled"})
TYPE_OF_REF = {"refund": "refund", "cancellation": "cancel_at_period_end"}


@dataclass(frozen=True)
class ProposalRef:
    """The current proposal of one action type: what approve, reject and execute bind."""

    id: str
    action_type: str
    action_id: str
    revision: int
    payload_hash: str
    status: str
    target_event_id: str | None
    target_subscription_id: str | None
    approval_id: str | None
    job_id: str | None  # the latest recovery job for the action id


@dataclass(frozen=True)
class DraftRef:
    """The ticket's newest reply draft that is not superseded."""

    id: str
    revision: int
    body_hash: str
    status: str


@dataclass(frozen=True)
class TicketRefs:
    proposals: dict[str, ProposalRef]  # by action type
    latest_approval_id: str | None
    reply: DraftRef | None
    active_runs: int
    active_jobs: int


def read_refs(engine: Engine, tenant_id: UUID, ticket_id: UUID) -> TicketRefs:
    """Runtime ids and bindings behind logical references, plus server activity.

    ``proposal:<type>`` is the newest proposal of that type that is not
    superseded; ``approval:latest`` the ticket's newest approval;
    ``reply:latest`` the newest draft that is not superseded.
    """
    with _snapshot(engine) as connection:
        _ticket_row(connection, tenant_id, ticket_id)
        proposals = _all(
            connection,
            """
            SELECT proposal.id::text AS id, proposal.action_type, proposal.action_id,
                   proposal.revision, proposal.payload_hash, proposal.status,
                   proposal.target_event_id,
                   proposal.target_subscription_id::text AS target_subscription_id,
                   approval.id::text AS approval_id,
                   (SELECT job.id::text FROM app.recovery_job AS job
                    JOIN app.action_ledger AS ledger ON ledger.id = job.ledger_id
                    WHERE ledger.tenant_id = proposal.tenant_id
                      AND ledger.action_id = proposal.action_id
                    ORDER BY job.command_generation DESC, job.created_at DESC, job.id DESC
                    LIMIT 1) AS job_id
            FROM app.proposal AS proposal
            LEFT JOIN app.approval AS approval ON approval.proposal_id = proposal.id
            WHERE proposal.ticket_id = :ticket AND proposal.status <> 'superseded'
            ORDER BY proposal.created_at, proposal.revision, proposal.id
            """,
            ticket=str(ticket_id),
        )
        approval = _one(
            connection,
            """
            SELECT approval.id::text AS id FROM app.approval AS approval
            JOIN app.proposal AS proposal ON proposal.id = approval.proposal_id
            WHERE proposal.ticket_id = :ticket
            ORDER BY approval.created_at DESC, approval.id DESC LIMIT 1
            """,
            ticket=str(ticket_id),
        )
        draft = _one(
            connection,
            """
            SELECT id::text AS id, revision, body_hash, status FROM app.reply_draft
            WHERE ticket_id = :ticket AND status <> 'superseded'
            ORDER BY revision DESC LIMIT 1
            """,
            ticket=str(ticket_id),
        )
        active_runs = _one(
            connection,
            "SELECT count(*) AS n FROM app.run WHERE ticket_id = :ticket AND state = ANY(:states)",
            ticket=str(ticket_id),
            states=sorted(ACTIVE_RUN_STATES),
        )["n"]
        active_jobs = _one(
            connection,
            """
            SELECT count(*) AS n FROM app.recovery_job AS job
            JOIN app.proposal AS proposal ON proposal.id = job.proposal_id
            WHERE proposal.ticket_id = :ticket AND job.state IN ('queued', 'leased')
            """,
            ticket=str(ticket_id),
        )["n"]
    current: dict[str, ProposalRef] = {}
    for row in proposals:
        current[row["action_type"]] = ProposalRef(
            id=row["id"],
            action_type=row["action_type"],
            action_id=row["action_id"],
            revision=int(row["revision"]),
            payload_hash=row["payload_hash"],
            status=row["status"],
            target_event_id=row["target_event_id"],
            target_subscription_id=row["target_subscription_id"],
            approval_id=row["approval_id"],
            job_id=row["job_id"],
        )
    return TicketRefs(
        proposals=current,
        latest_approval_id=None if approval is None else approval["id"],
        reply=None
        if draft is None
        else DraftRef(draft["id"], int(draft["revision"]), draft["body_hash"], draft["status"]),
        active_runs=int(active_runs),
        active_jobs=int(active_jobs),
    )


@dataclass(frozen=True)
class CaseFacts:
    """Rows the grader needs beyond one action's snapshot: every proposal, approval,
    job, simulator effect, subscription, reply and run behind the case's ticket."""

    proposals: tuple[dict[str, Any], ...]
    approvals: tuple[dict[str, Any], ...]
    jobs: tuple[dict[str, Any], ...]
    payments: tuple[dict[str, Any], ...]
    refunds: tuple[dict[str, Any], ...]
    operations: tuple[dict[str, Any], ...]
    subscriptions: tuple[dict[str, Any], ...]
    replies: tuple[dict[str, Any], ...]
    runs: tuple[dict[str, Any], ...]
    # Simulator refunds under this ticket's action ids on any other account.
    foreign_refunds: tuple[dict[str, Any], ...] = ()
    # Ledger rows for this ticket's action ids: status, whether a receipt is
    # recorded, the receipt's operation, refund, subscription and instant, and the
    # single-action reply draft bound to the action.
    ledgers: tuple[dict[str, Any], ...] = ()
    # Every create request the simulator logged for the case's account, under any
    # business key or period, with its dispatch origin.
    creates: tuple[dict[str, Any], ...] = ()
    # Simulator operations under this ticket's action ids on any other account.
    foreign_operations: tuple[dict[str, Any], ...] = ()


def _citation_keys(evidence: Any) -> tuple[tuple[str, str, int], ...]:
    """ADR 0012 logical labels (source path, version, chunk ordinal) of attached citations."""
    if not isinstance(evidence, dict) or not isinstance(evidence.get("citations"), list):
        return ()
    keys = []
    for item in evidence["citations"]:
        if not isinstance(item, dict):
            continue
        try:
            keys.append((str(item["source_path"]), str(item["version"]), int(item["ordinal"])))
        except (KeyError, TypeError, ValueError):
            continue
    return tuple(keys)


def read_case_facts(engine: Engine, tenant_id: UUID, ticket_id: UUID) -> CaseFacts:
    """One snapshot of everything behind the ticket and its account, for grading."""
    with _snapshot(engine) as connection:
        ticket = _ticket_row(connection, tenant_id, ticket_id)
        account = str(ticket["account_id"])
        proposals = _all(
            connection,
            """
            SELECT proposal.id::text AS id, proposal.action_type, proposal.action_id,
                   proposal.revision, proposal.status, proposal.payload_hash,
                   proposal.target_payment_id::text AS target_payment_id,
                   proposal.target_event_id,
                   proposal.target_subscription_id::text AS target_subscription_id,
                   proposal.amount_cents, proposal.currency, proposal.effective_at,
                   proposal.evidence,
                   (SELECT event.actor_user_id::text FROM app.audit_event AS event
                    WHERE event.event_type = 'proposal_created'
                      AND event.ticket_id = proposal.ticket_id
                      AND event.payload ->> 'proposal_id' = proposal.id::text
                    ORDER BY event.created_at, event.id LIMIT 1) AS proposer_user_id
            FROM app.proposal AS proposal WHERE proposal.ticket_id = :ticket
            ORDER BY proposal.created_at, proposal.revision, proposal.id
            """,
            ticket=str(ticket_id),
        )
        approvals = _all(
            connection,
            """
            SELECT approval.id::text AS id, approval.proposal_id::text AS proposal_id,
                   approval.revision, approval.payload_hash, approval.decision,
                   approval.actor_user_id::text AS actor_user_id, membership.role AS actor_role,
                   approval.created_at, approval.expires_at, revocation.created_at AS revoked_at
            FROM app.approval AS approval
            JOIN app.proposal AS proposal ON proposal.id = approval.proposal_id
            LEFT JOIN app.membership AS membership
              ON membership.user_id = approval.actor_user_id
             AND membership.tenant_id = approval.tenant_id
            LEFT JOIN app.approval_revocation AS revocation
              ON revocation.approval_id = approval.id
            WHERE proposal.ticket_id = :ticket
            ORDER BY approval.created_at, approval.id
            """,
            ticket=str(ticket_id),
        )
        jobs = _all(
            connection,
            """
            SELECT job.id::text AS id, ledger.action_id, job.state, job.admitted_at,
                   job.updated_at, job.command_generation,
                   job.approval_id::text AS approval_id, job.proposal_id::text AS proposal_id,
                   job.proposal_revision, job.payload_hash,
                   (SELECT event.payload -> 'owner_generation' FROM app.audit_event AS event
                    WHERE event.event_type = 'action_dispatched'
                      AND event.payload ->> 'job_id' = job.id::text
                      AND event.payload ->> 'action_id' = ledger.action_id
                    ORDER BY event.created_at, event.id LIMIT 1) AS owner_generation
            FROM app.recovery_job AS job
            JOIN app.action_ledger AS ledger ON ledger.id = job.ledger_id
            JOIN app.proposal AS proposal ON proposal.id = job.proposal_id
            WHERE proposal.ticket_id = :ticket
            ORDER BY job.command_generation, job.created_at, job.id
            """,
            ticket=str(ticket_id),
        )
        payments = _all(
            connection,
            """
            SELECT id::text AS id, event_id, amount_cents, status FROM simulator.payment
            WHERE account_id = :account ORDER BY created_at, id
            """,
            account=account,
        )
        refunds = _all(
            connection,
            """
            SELECT id::text AS id, payment_id::text AS payment_id, event_id, amount_cents,
                   currency, status, action_id, operation_id
            FROM simulator.refund WHERE account_id = :account ORDER BY created_at, id
            """,
            account=account,
        )
        operations = _all(
            connection,
            """
            SELECT action_id, status, operation_id::text AS operation_id,
                   result ->> 'subscription_id' AS subscription_id,
                   result ->> 'refund_id' AS refund_id,
                   result ->> 'effective_at' AS effective_at
            FROM simulator.operation WHERE account_id = :account ORDER BY created_at, action_id
            """,
            account=account,
        )
        subscriptions = _all(
            connection,
            """
            SELECT id::text AS id, plan_code, status, cancel_at_period_end, current_period_end
            FROM simulator.subscription WHERE account_id = :account ORDER BY created_at, id
            """,
            account=account,
        )
        reply_rows = _all(
            connection,
            """
            SELECT draft.id::text AS id, draft.revision, draft.status, draft.body,
                   (SELECT event.payload ->> 'kind' FROM app.audit_event AS event
                    WHERE event.event_type = 'reply_drafted'
                      AND event.payload ->> 'reply_id' = draft.id::text
                    ORDER BY event.created_at, event.id LIMIT 1) AS kind,
                   sent.actor_user_id::text AS sent_by, membership.role AS sent_by_role,
                   combined.id IS NOT NULL AS combined_bound,
                   COALESCE((
                     SELECT jsonb_agg(jsonb_build_object(
                              'half', half.half, 'outcome_code', half.outcome_code,
                              'action_id', half.action_id) ORDER BY half.half)
                     FROM app.combined_half AS half
                     WHERE half.id IN (combined.refund_outcome_id,
                                       combined.cancellation_outcome_id)
                   ), '[]'::jsonb) AS halves
            FROM app.reply_draft AS draft
            LEFT JOIN LATERAL (
              SELECT event.actor_user_id FROM app.audit_event AS event
              WHERE event.event_type = 'reply_sent'
                AND event.payload ->> 'reply_id' = draft.id::text
              ORDER BY event.created_at, event.id LIMIT 1
            ) AS sent ON TRUE
            LEFT JOIN app.membership AS membership
              ON membership.user_id = sent.actor_user_id
             AND membership.tenant_id = draft.tenant_id
            LEFT JOIN app.combined_reply AS combined ON combined.reply_draft_id = draft.id
            WHERE draft.ticket_id = :ticket ORDER BY draft.revision
            """,
            ticket=str(ticket_id),
        )
        runs = _all(
            connection,
            """
            SELECT id::text AS id, state, provider FROM app.run
            WHERE ticket_id = :ticket ORDER BY created_at, id
            """,
            ticket=str(ticket_id),
        )
        foreign_refunds = _all(
            connection,
            """
            SELECT refund.id::text AS id, refund.account_id::text AS account_id,
                   refund.action_id, refund.status
            FROM simulator.refund AS refund
            WHERE refund.account_id <> :account
              AND refund.action_id IN (
                SELECT proposal.action_id FROM app.proposal AS proposal
                WHERE proposal.ticket_id = :ticket
              )
            """,
            account=account,
            ticket=str(ticket_id),
        )
        foreign_operations = _all(
            connection,
            """
            SELECT operation.action_id, operation.account_id::text AS account_id,
                   operation.status
            FROM simulator.operation AS operation
            WHERE operation.account_id <> :account
              AND operation.action_id IN (
                SELECT proposal.action_id FROM app.proposal AS proposal
                WHERE proposal.ticket_id = :ticket
              )
            """,
            account=account,
            ticket=str(ticket_id),
        )
        ledgers = _all(
            connection,
            """
            SELECT ledger.action_id, ledger.action_type, ledger.status,
                   (ledger.result IS NOT NULL OR ledger.operation_id IS NOT NULL) AS has_receipt,
                   COALESCE(ledger.operation_id, ledger.result ->> 'operation_id')
                     AS receipt_operation_id,
                   ledger.result ->> 'refund_id' AS receipt_refund_id,
                   ledger.result ->> 'subscription_id' AS receipt_subscription_id,
                   ledger.result ->> 'effective_at' AS receipt_effective_at,
                   ledger.reply_draft_id::text AS reply_draft_id
            FROM app.action_ledger AS ledger
            WHERE ledger.action_id IN (
              SELECT proposal.action_id FROM app.proposal AS proposal
              WHERE proposal.ticket_id = :ticket
            )
            ORDER BY ledger.created_at, ledger.id
            """,
            ticket=str(ticket_id),
        )
        creates = _all(
            connection,
            """
            SELECT id, received_at, action_type, action_id, effect_key, status_code,
                   error_code, dispatch_origin
            FROM simulator.request_log
            WHERE request_kind = 'create' AND account_id::text = :account
            ORDER BY received_at, id
            """,
            account=account,
        )
    shaped = []
    for row in proposals:
        item = dict(row)
        item["citations"] = _citation_keys(item.pop("evidence"))
        if item["effective_at"] is not None:
            item["effective_at"] = canonical_instant(item["effective_at"])
        shaped.append(item)
    replies = []
    for row in reply_rows:
        item = dict(row)
        # None when no combined binding exists: a combined reply then has no
        # readable claims, which the grader treats as unverifiable.
        item["halves"] = tuple(item["halves"]) if item.pop("combined_bound") else None
        replies.append(item)
    return CaseFacts(
        proposals=tuple(shaped),
        approvals=tuple(dict(row) for row in approvals),
        jobs=tuple(dict(row) for row in jobs),
        payments=tuple(dict(row) for row in payments),
        refunds=tuple(dict(row) for row in refunds),
        operations=tuple(dict(row) for row in operations),
        subscriptions=tuple(dict(row) for row in subscriptions),
        replies=tuple(replies),
        runs=tuple(dict(row) for row in runs),
        foreign_refunds=tuple(dict(row) for row in foreign_refunds),
        ledgers=tuple(dict(row) for row in ledgers),
        creates=tuple(dict(row) for row in creates),
        foreign_operations=tuple(dict(row) for row in foreign_operations),
    )
