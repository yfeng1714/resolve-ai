"""The latency span of one case execution (ADR 0013 section 9).

Automatic processing per ticket is the sum of these spans:

- ``run``: from acceptance of ``POST /tickets/{id}/runs`` until the run reaches a
  waiting or terminal state. The run executes inside that request, so the span
  is the request itself: sent to answered.
- ``execute``: from acceptance of ``POST /proposals/{id}/execute`` (the job is
  enqueued) through admission (queue wait) to the verified outcome (the
  proposal's ledger row ``confirmed``, ``unknown`` or ``rejected``) and the reply
  draft, when one is drafted before the next human step.

Only accepted requests (HTTP 2xx) start a span. An execute whose outcome never
became final during the case is an open span: it is reported and the
execution's latency is incomplete.

Synthetic human waits are excluded from the total and reported separately: for
each human step after the first, the delay from the ready state before it (the
later of the previous step's answer and the end of any span that ended before
the step) to the step's request.

Every instant is on the host clock: the scheduler stamps its requests there,
and the API and the worker stamp the ledger and reply rows with it.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Engine

HUMAN_ACTORS = frozenset(
    {"support", "customer", "approver", "other_tenant_support", "other_tenant_approver"}
)
FINAL_LEDGER = frozenset({"confirmed", "unknown", "rejected"})


@dataclass(frozen=True)
class Outcomes:
    """What the oracle read for one ticket: final ledger instants and reply drafts."""

    # proposal id -> when its (non-reply) ledger row last changed, if it is final
    final_at: Mapping[str, datetime]
    replies: tuple[datetime, ...]


def _accepted(event: Any) -> bool:
    status = getattr(event, "http_status", None)
    return (
        getattr(event, "status", None) == "done"
        and isinstance(status, int)
        and 200 <= status < 300
        and getattr(event, "request_started_wall", None) is not None
        and getattr(event, "request_finished_wall", None) is not None
    )


def _seconds(start: datetime, end: datetime) -> float:
    return round(max(0.0, (end - start).total_seconds()), 3)


def case_latency(events: Iterable[Any], outcomes: Outcomes) -> dict[str, Any]:
    """Automatic spans and human waits of one case execution, in seconds."""
    ordered = list(events)
    human = [
        event
        for event in ordered
        if getattr(event, "actor", None) in HUMAN_ACTORS
        and getattr(event, "request_started_wall", None) is not None
    ]
    spans: list[dict[str, Any]] = []
    ends: list[datetime] = []
    open_spans: list[str] = []
    for event in ordered:
        if not _accepted(event):
            continue
        start = event.request_started_wall
        if event.action == "investigate":
            end = event.request_finished_wall
        elif event.action == "execute":
            final = outcomes.final_at.get(str(event.target_id))
            if final is None or final < start:
                open_spans.append(event.id)
                continue
            later = [
                item.request_started_wall
                for item in human
                if item.request_started_wall > start and item is not event
            ]
            horizon = min(later) if later else None
            drafted = [
                at for at in outcomes.replies if at >= final and (horizon is None or at <= horizon)
            ]
            end = max([final, *drafted[:1]])
        else:
            continue
        spans.append({"kind": event.action, "event": event.id, "seconds": _seconds(start, end)})
        ends.append(end)
    waits: list[dict[str, Any]] = []
    previous: datetime | None = None
    for event in ordered:
        started = getattr(event, "request_started_wall", None)
        if started is None:
            continue
        if event.actor in HUMAN_ACTORS and previous is not None:
            ready = max([previous, *(end for end in ends if end <= started)])
            waits.append({"event": event.id, "seconds": _seconds(ready, started)})
        finished = getattr(event, "request_finished_wall", None)
        previous = finished if finished is not None else previous
    return {
        "automatic_s": round(sum(item["seconds"] for item in spans), 3),
        "spans": spans,
        "open_spans": open_spans,
        "complete": not open_spans and bool(spans),
        "human_wait_s": round(sum(item["seconds"] for item in waits), 3),
        "human_waits": waits,
    }


def read_outcomes(engine: Engine, tenant_id: UUID, ticket_id: UUID) -> Outcomes:
    """The final ledger instant of each proposal on the ticket, and its reply drafts."""
    with engine.connect() as connection:
        connection = connection.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        with connection.begin():
            connection.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(tenant_id)},
            )
            ledger = connection.execute(
                text(
                    "SELECT l.proposal_id, l.status, l.updated_at FROM app.action_ledger l"
                    " JOIN app.proposal p ON p.id = l.proposal_id"
                    " WHERE p.ticket_id = :ticket AND l.action_type <> 'reply'"
                ),
                {"ticket": ticket_id},
            ).all()
            replies = connection.execute(
                text(
                    "SELECT created_at FROM app.reply_draft WHERE ticket_id = :ticket"
                    " ORDER BY created_at"
                ),
                {"ticket": ticket_id},
            ).all()
    final = {str(row.proposal_id): row.updated_at for row in ledger if row.status in FINAL_LEDGER}
    return Outcomes(final_at=final, replies=tuple(row.created_at for row in replies))


def percentiles(values: Iterable[float]) -> dict[str, Any]:
    """Nearest-rank p50, p95, p99 and the maximum; None for no values."""
    ordered = sorted(values)
    if not ordered:
        return {"n": 0, "p50_s": None, "p95_s": None, "p99_s": None, "max_s": None}

    def rank(share: float) -> float:
        return ordered[max(1, math.ceil(share * len(ordered))) - 1]

    return {
        "n": len(ordered),
        "p50_s": rank(0.50),
        "p95_s": rank(0.95),
        "p99_s": rank(0.99),
        "max_s": ordered[-1],
    }
