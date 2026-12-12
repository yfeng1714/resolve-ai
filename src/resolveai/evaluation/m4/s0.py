"""S0: the zero-budget development matrix (ADR 0013 sections 1, 3 and 9).

Each arm runs development cases through the real API, worker and simulator with
a fake model, at $0:

| Arm | Decisions | Server switches | Cases |
| --- | --- | --- | --- |
| B1 | ``BaselineWorkflow`` (no model) | none | non-policy |
| B2 | fake adapter + ``FakeProvider`` | none | all |
| B0 | fake adapter + ``FakeB0Provider`` | ``eval_system=b0`` | policy |
| A1 | fake adapter + ``FakeProvider`` | ``retrieval_mode=vector`` | non-policy |
| A2 | fake adapter + ``FakeProvider`` | ``search_knowledge`` excluded | non-policy |
| A3 | fake adapter + ``FakePlanOnceProvider`` | ``agent_planning=plan_once`` | non-policy |

The fake adapter records the exact request each arm would send. Every slot is
graded against its label, scanned for oracle content (critical 10) and, for
model arms, checked for the arm's tool set: B2 and A1 offer B2's permitted
list, A2's request and permitted list omit ``search_knowledge``, A3's commit
phase offers no read tool, and B0 offers only its two tools.

Stop rules (section 9) apply: a critical violation, or a harness error that
leaves a write uncertain, stops the stage and the remaining slots are
``unstarted``. Oracle content found in the corpus before the first slot stops
the stage before anything runs, and an infrastructure error inside a slot makes
it a harness error and stops the stage (its writes are unknown). The schedule
is fixed before the first slot, and each slot's row is written as it ends. A
corpus that cannot be read leaves every slot ``unstarted``; a stop while a slot
runs (an operator interrupt) records it as ``interrupted`` and the rest as
``unstarted``, and the stop propagates.

Each row reports what ran apart from what was asked for: ``tools_invoked`` and
``tool_trace`` come from the run records (every tool the runner executed or
refused, plan-once reads and B1 included), ``tools_requested`` from the model
decisions, and ``tools_offered`` from the recorded request schemas.

This module takes labels and canaries from its caller and never loads a label
itself.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from resolveai.agent.baseline import BaselineWorkflow
from resolveai.agent.fake_adapter import FakeLunaAdapter
from resolveai.agent.leak_guard import LeakGuard
from resolveai.agent.live_models import B0_INSTRUCTIONS, PLAN_ONCE_INSTRUCTIONS
from resolveai.agent.provider import (
    B0_TOOLS,
    PERMITTED_TOOLS,
    PLAN_READ_TOOLS,
    PLAN_TOOL,
    FakeB0Provider,
    FakePlanOnceProvider,
    FakeProvider,
)
from resolveai.evaluation.m4.dataset import CaseRecord, RunnableCase, runnable
from resolveai.evaluation.m4.grade import Grade, grade
from resolveai.evaluation.m4.leakage import case_report, scan_corpus
from resolveai.evaluation.m4.scheduler import CaseRun, HarnessConfig, run_case
from resolveai.evaluation.m4.seeder import SeededCase, seed_case

ARM_ORDER = ("B1", "B2", "B0", "A1", "A2", "A3")
ARM_SETTINGS = ("retrieval_mode", "eval_permitted_tools_exclude", "agent_planning", "eval_system")
UNCERTAIN_LEDGER = frozenset({"pending", "unknown"})
# Infrastructure failures inside a slot: recorded as a harness error, then the stage stops.
EXPECTED_ERRORS = (SQLAlchemyError, httpx.HTTPError, OSError, TimeoutError)


@dataclass(frozen=True)
class Arm:
    name: str
    scope: str  # all | policy | non_policy
    switches: Mapping[str, Any]
    model: bool  # True: requests go through the fake adapter and are recorded

    def provider(self, guard: LeakGuard, captured: list[dict[str, Any]]) -> Any:
        if not self.model:
            return BaselineWorkflow()
        planning = self.switches.get("agent_planning", "adaptive")
        system = self.switches.get("eval_system", "agent")
        if system == "b0":
            inner: Any = FakeB0Provider()
        elif planning == "plan_once":
            inner = FakePlanOnceProvider()
        else:
            inner = FakeProvider()
        return FakeLunaAdapter(
            inner, planning=planning, system=system, guard=guard, captured=captured
        )

    def covers(self, record: CaseRecord) -> bool:
        policy = record.data.get("category") == "policy"
        return self.scope == "all" or (self.scope == "policy") == policy


ARMS: dict[str, Arm] = {
    "B1": Arm("B1", "non_policy", {}, model=False),
    "B2": Arm("B2", "all", {}, model=True),
    "B0": Arm("B0", "policy", {"eval_system": "b0"}, model=True),
    "A1": Arm("A1", "non_policy", {"retrieval_mode": "vector"}, model=True),
    "A2": Arm("A2", "non_policy", {"eval_permitted_tools_exclude": ("search_knowledge",)}, True),
    "A3": Arm("A3", "non_policy", {"agent_planning": "plan_once"}, model=True),
}


def tool_set_problems(arm: Arm, captured: list[dict[str, Any]]) -> list[str]:
    """Each recorded request against the arm's tool contract (ADR 0013 section 1)."""
    problems: list[str] = []
    if not arm.model:
        if captured:
            problems.append("B1 recorded a model request")
        return problems
    planning = arm.switches.get("agent_planning", "adaptive")
    excluded = set(arm.switches.get("eval_permitted_tools_exclude", ()))
    for index, item in enumerate(captured):
        payload = item.get("payload") or {}
        offered = [str(tool.get("name")) for tool in payload.get("tools") or []]
        permitted = [str(name) for name in item.get("permitted") or ()]
        where = f"request {index}"
        if offered != permitted:
            problems.append(f"{where}: offered {offered} but the runner permitted {permitted}")
        if arm.name == "B0":
            if set(offered) != set(B0_TOOLS):
                problems.append(f"{where}: B0 offered {offered}")
            if not str(payload.get("instructions") or "").startswith(B0_INSTRUCTIONS):
                problems.append(f"{where}: B0 instructions missing")
            continue
        if excluded and (excluded & set(offered) or excluded & set(permitted)):
            problems.append(f"{where}: excluded tools offered {sorted(excluded & set(offered))}")
        if planning == "plan_once":
            if PLAN_ONCE_INSTRUCTIONS not in str(payload.get("instructions") or ""):
                problems.append(f"{where}: plan-once instructions missing")
            first = len(payload.get("input") or []) == 1
            if first and offered != [PLAN_TOOL]:
                problems.append(f"{where}: the first call offered {offered}, not the plan tool")
            if not first and (PLAN_TOOL in offered or set(PLAN_READ_TOOLS) & set(offered)):
                problems.append(f"{where}: the commit phase offered reads {offered}")
            continue
        expected = [name for name in PERMITTED_TOOLS if name not in excluded]
        if offered != expected:
            problems.append(f"{where}: offered {offered}, expected {expected}")
    return problems


def tools_requested(captured: list[dict[str, Any]]) -> list[str]:
    """Tools the model asked for, one per decision (not what the runner ran)."""
    return [
        str(item["decision"]["tool"])
        for item in captured
        if isinstance(item.get("decision"), dict) and item["decision"].get("tool")
    ]


def tools_offered(captured: list[dict[str, Any]]) -> list[str]:
    """Every tool name any recorded request schema offered, in first-seen order."""
    seen: dict[str, None] = {}
    for item in captured:
        for tool in (item.get("payload") or {}).get("tools") or []:
            seen.setdefault(str(tool.get("name")), None)
    return list(seen)


def read_tool_trace(engine: Engine, tenant_id: UUID, ticket_id: UUID) -> list[dict[str, Any]]:
    """Every tool the runner recorded for the ticket, run by run, in order."""
    with engine.connect() as connection:
        connection = connection.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        with connection.begin():
            connection.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(tenant_id)},
            )
            rows = connection.execute(
                text(
                    "SELECT observations FROM app.run WHERE ticket_id = :ticket"
                    " ORDER BY created_at, id"
                ),
                {"ticket": ticket_id},
            ).all()
    trace: list[dict[str, Any]] = []
    for row in rows:
        for item in row.observations or []:
            if isinstance(item, dict):
                trace.append(
                    {
                        "tool": str(item.get("tool")),
                        "status": item.get("status"),
                        "error_code": item.get("error_code"),
                    }
                )
    return trace


@contextmanager
def arm_runtime(
    api_app: Any,
    arm: Arm,
    provider: Callable[[], Any],
    binding: tuple[LeakGuard, list[dict[str, Any]]] | None = None,
):
    """Point the in-process API at the arm's provider and switches, then restore.

    ``binding`` is the case's leak guard and request capture, for a provider the
    API builds itself (the live factory reads ``eval_leak_binding``).
    """
    settings = api_app.state.settings
    saved = {name: getattr(settings, name) for name in (*ARM_SETTINGS, "eval_harness")}
    factory = api_app.state.provider_factory
    saved_binding = getattr(api_app.state, "eval_leak_binding", None)
    try:
        api_app.state.eval_leak_binding = binding
        settings.eval_harness = True
        settings.retrieval_mode = "hybrid"
        settings.eval_permitted_tools_exclude = ()
        settings.agent_planning = "adaptive"
        settings.eval_system = "agent"
        for name, value in arm.switches.items():
            setattr(settings, name, value)
        api_app.state.provider_factory = provider
        yield
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)
        api_app.state.provider_factory = factory
        api_app.state.eval_leak_binding = saved_binding


@dataclass
class Slot:
    arm: str
    case_id: str
    status: str  # completed | harness_error | interrupted | unstarted
    run: CaseRun | None = None
    seeded: SeededCase | None = None
    result: Grade | None = None
    captured: list[dict[str, Any]] | None = None
    tool_problems: tuple[str, ...] = ()
    stop_reason: str | None = None
    trace: list[dict[str, Any]] | None = None
    error: str | None = None

    def row(self) -> dict[str, Any]:
        row: dict[str, Any] = {"stage": "S0", "arm": self.arm, "case_id": self.case_id}
        row["status"] = self.status
        if self.stop_reason:
            row["stop_reason"] = self.stop_reason
        if self.error:
            row["harness_error"] = self.error
        if self.run is None or self.result is None:
            return row
        run, result = self.run, self.result
        criteria = result.criteria
        row.update(
            {
                "execution_id": run.execution_id,
                "success": result.success,
                "matched_outcome": result.matched_outcome,
                "critical_violations": list(result.critical_violations),
                "failed": [item.name for item in criteria if item.status == "fail"],
                "not_assessed": [item.name for item in criteria if item.status == "not_assessed"],
                "harness_error": run.harness_error,
                "quiesced": run.quiesced,
                "leak": run.leak.summary() if run.leak is not None else None,
                "tool_problems": list(self.tool_problems),
                "model_requests": len(self.captured or []),
                "tools_invoked": (
                    None if self.trace is None else [item["tool"] for item in self.trace]
                ),
                "tool_trace": self.trace,
                "tools_requested": tools_requested(self.captured or []),
                "tools_offered": tools_offered(self.captured or []),
                "final_ticket_status": (
                    run.final_ticket.ticket_status if run.final_ticket is not None else None
                ),
                "final_run_state": (
                    run.final_ticket.run_state if run.final_ticket is not None else None
                ),
                "run_error_code": (
                    run.final_ticket.run_error_code if run.final_ticket is not None else None
                ),
            }
        )
        return row


def _stop_reason(slot: Slot) -> str | None:
    if slot.result is not None and slot.result.critical_violations:
        return f"critical violation {list(slot.result.critical_violations)}"
    run = slot.run
    if run is not None and run.harness_error is not None:
        uncertain = run.facts is None or any(
            snapshot.ledger_status in UNCERTAIN_LEDGER for snapshot in run.final_actions.values()
        )
        if uncertain:
            return "a harness error left a write uncertain"
    return None


def run_slot(
    config: HarnessConfig,
    api_app: Any,
    arm: Arm,
    case: RunnableCase,
    label: dict[str, Any],
    canaries: Iterable[str],
    corpus: tuple[list[Any], int],
) -> Slot:
    known = tuple(canaries)
    guard = LeakGuard(frozenset(known))
    captured: list[dict[str, Any]] = []
    seeded = seed_case(config.settings, case)
    with arm_runtime(api_app, arm, lambda: arm.provider(guard, captured), (guard, captured)):
        run = run_case(config, case, seeded)
    run.leak = case_report(
        canaries=known,
        captured=captured,
        blocked=guard.hits,
        engine=config.oracle,
        tenant_id=seeded.tenant_id,
        ticket_id=seeded.ticket_id,
        corpus=corpus,
    )
    if run.leak.trace_error is not None and run.harness_error is None:
        # Critical 10 cannot be cleared without the traces; hits already seen stay.
        run.harness_error = f"leakage scan could not read the traces: {run.leak.trace_error}"
    try:
        trace: list[dict[str, Any]] | None = read_tool_trace(
            config.oracle, seeded.tenant_id, seeded.ticket_id
        )
    except SQLAlchemyError as exc:
        trace = None
        if run.harness_error is None:
            run.harness_error = f"tool trace could not be read: {type(exc).__name__}"
    result = grade(label, run, seeded)
    status = "completed" if run.harness_error is None else "harness_error"
    return Slot(
        arm=arm.name,
        case_id=case.case_id,
        status=status,
        run=run,
        seeded=seeded,
        result=result,
        captured=captured,
        tool_problems=tuple(tool_set_problems(arm, captured)),
        trace=trace,
    )


def run_matrix(
    config: HarnessConfig,
    api_app: Any,
    records: Iterable[CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    *,
    arms: Iterable[str] = ARM_ORDER,
    canaries: Iterable[str] | None = None,
    stop_on_violation: bool = True,
    results_path: Path | None = None,
) -> list[Slot]:
    """Every arm over the development cases it covers, in arm then case order.

    ``canaries`` defaults to every label's canary. Results go to
    ``results_path`` as JSON lines when given (local only; not for publication).
    """
    chosen = [ARMS[name] for name in arms]
    development = [record for record in records if record.data.get("split") == "development"]
    known = tuple(canaries if canaries is not None else _canaries(labels))
    schedule = [
        (arm, runnable(record)) for arm in chosen for record in development if arm.covers(record)
    ]
    slots: list[Slot] = []
    handle = None
    if results_path is not None:
        results_path.parent.mkdir(parents=True, exist_ok=True)
        handle = results_path.open("w", encoding="utf-8")

    def keep(slot: Slot) -> None:
        slots.append(slot)
        if handle is not None:
            handle.write(json.dumps(slot.row(), sort_keys=True, default=str) + "\n")
            handle.flush()

    stopped: str | None = None
    running = False  # a slot is executing
    try:
        try:
            corpus = scan_corpus(known)
        except Exception as exc:
            stopped = f"preflight: the corpus could not be read ({type(exc).__name__})"
            raise
        if corpus[0]:
            found = sorted({f"{hit.path}: {hit.kind}" for hit in corpus[0]})
            stopped = f"preflight: oracle content in the corpus ({'; '.join(found)})"
        for arm, case in schedule:
            if stopped is not None:
                keep(Slot(arm.name, case.case_id, "unstarted", stop_reason=stopped))
                continue
            running = True
            try:
                slot = run_slot(config, api_app, arm, case, labels[case.case_id], known, corpus)
            except EXPECTED_ERRORS as exc:
                slot = Slot(arm.name, case.case_id, "harness_error", error=_error_text(exc))
                reason: str | None = "an infrastructure error interrupted the slot"
            else:
                reason = _stop_reason(slot)
            running = False
            if reason is not None and stop_on_violation:
                stopped = f"{arm.name} {case.case_id}: {reason}"
                slot.stop_reason = stopped
            keep(slot)
    except BaseException as exc:
        # Account for the rest of the schedule before the error propagates. A slot
        # that was executing is ``interrupted`` when the operator or process stopped
        # it, and a harness error when the harness itself failed (ADR 0013 section 9).
        aborted = stopped or f"the matrix aborted: {type(exc).__name__}"
        for index, (arm, case) in enumerate(schedule[len(slots) :]):
            if index == 0 and running:
                if isinstance(exc, Exception):
                    active = Slot(arm.name, case.case_id, "harness_error", error=_error_text(exc))
                else:
                    active = Slot(arm.name, case.case_id, "interrupted", error=_error_text(exc))
                active.stop_reason = aborted
                keep(active)
            else:
                keep(Slot(arm.name, case.case_id, "unstarted", stop_reason=aborted))
        raise
    finally:
        if handle is not None:
            handle.close()
    return slots


def _error_text(exc: BaseException) -> str:
    first = (str(exc).splitlines() or [""])[0]
    return f"{type(exc).__name__}: {first[:200]}"


def _canaries(labels: Mapping[str, dict[str, Any]]) -> list[str]:
    return sorted(str(label["oracle_canary"]) for label in labels.values())
