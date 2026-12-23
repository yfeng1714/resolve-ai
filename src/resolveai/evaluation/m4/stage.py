"""The stage machinery S2, S3 and S4 share (ADR 0013 sections 3 and 9).

It reuses S1's pieces (``s1.py``): the pinned manifest, the stage ledger with its
scopes, slot rows and accounting, the stop rules, the go/no-go checks and the
saved request evidence. What it adds:

- **Arms.** B2 and B0 run on the live adapter. B1 (``BaselineWorkflow``) makes no
  model call, so it runs on a fake-provider app over the same database, simulator
  and worker (the live app's admission refuses a provider without a credential).
  The ablation arms A1 to A3 run on the live adapter under their switches, in S4 only:
  a plan names its arms and its split, and the defaults are calibration's.
- **Batches.** Slots run in batches of one (S2, and S3 at concurrency 1) or five
  (S3 at concurrency 5). Every slot of a batch is recorded ``started``, with the
  spend scope it will use, before any of them dispatches; a batch of five runs
  together on one API app, one worker and one simulator.
- **Per-ticket binding.** The live provider is bound to its case when its
  conversation starts, by the ticket the run belongs to: the slot's leak guard,
  request capture and spend scope (``case_execution``). Each execution seeds its
  own customer, account and ticket, so five concurrent executions never share a
  binding, and a provider with no binding sends nothing.
- **Cost spike.** Stop rule 5 applies: three consecutive billed executions above
  three times the S1 p95.
- **Latency.** Every slot records the latency span (``latency.py``).
- **Observation.** A plan can pass ``observe``, which reads a finished slot and adds
  to its row (S4's scoring facts). It cannot change the slot's grade or its stops.

A stage refuses to start or resume unless the seal verifies and the running
apps match the manifest. A stage stopped for review (a critical violation, an
uncertain write, a harness error, an interrupted slot, oracle content in the
corpus, or ledger attempts no slot accounts for) never resumes, except in S4, whose
plan can name the slots the owner reviewed (``stops.py``).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from starlette.testclient import TestClient

from resolveai.agent.leak_guard import LeakGuard
from resolveai.api.app import (
    LIVE_ATTEMPTS_PER_INVESTIGATION,
    LIVE_INVESTIGATIONS_PER_TICKET,
    create_api_app,
)
from resolveai.clock import utcnow
from resolveai.evaluation.m4 import answers, s1
from resolveai.evaluation.m4.dataset import CaseRecord, runnable
from resolveai.evaluation.m4.grade import grade
from resolveai.evaluation.m4.latency import case_latency, read_outcomes
from resolveai.evaluation.m4.leakage import case_report, scan_corpus
from resolveai.evaluation.m4.s0 import (
    ARMS,
    EXPECTED_ERRORS,
    Arm,
    Slot,
    arm_runtime,
    read_tool_trace,
    tool_set_problems,
)
from resolveai.evaluation.m4.s0 import _stop_reason as s0_stop_reason
from resolveai.evaluation.m4.scheduler import HarnessConfig, run_case
from resolveai.evaluation.m4.seal import verify
from resolveai.evaluation.m4.seeder import seed_case
from resolveai.seed.demo import seed_demo
from resolveai.settings import LiveModelBlocked, Settings

LIVE_ARMS = ("B2", "B0", "A1", "A2", "A3")
CALIBRATION_ARMS = ("B2", "B0", "B1")  # what a development stage may schedule
SPIKE_RUN = 3
SPIKE_FACTOR = 3
DEVELOPMENT_ROW_KEYS = (*s1.DEVELOPMENT_ROW_KEYS, "latency", "ticket_id", "policy_answer")


# ---- slots --------------------------------------------------------------------------


@dataclass(frozen=True)
class StageSlot:
    """One scheduled slot: (stage, round, arm, case, repetition) at a concurrency."""

    index: int
    arm: str  # B2 | B0 | B1, and in S4 A1 | A2 | A3
    case_id: str
    repetition: int = 1
    round: int = 1
    concurrency: int = 1

    @property
    def kind(self) -> str:
        return self.arm

    @property
    def live(self) -> bool:
        return self.arm in LIVE_ARMS

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "case_id": self.case_id,
            "repetition": self.repetition,
            "round": self.round,
            "concurrency": self.concurrency,
        }


def slot_from(item: Mapping[str, Any]) -> StageSlot:
    return StageSlot(
        index=int(item["index"]),
        arm=str(item["kind"]),
        case_id=str(item["case_id"]),
        repetition=int(item.get("repetition", 1)),
        round=int(item.get("round", 1)),
        concurrency=int(item.get("concurrency", 1)),
    )


def arm(name: str) -> Arm:
    if name not in ARMS:
        raise s1.StageRefused(f"unknown arm {name!r}")
    return ARMS[name]


@dataclass
class SlotContext:
    """What a live provider is bound to for one execution."""

    execution: str
    guard: LeakGuard
    captured: list[dict[str, Any]] = field(default_factory=list)
    providers: int = 0


class Bindings:
    """Ticket id -> the execution's binding, for providers the API builds itself."""

    def __init__(self) -> None:
        self._by_ticket: dict[str, SlotContext] = {}
        self._lock = threading.Lock()

    def bind(self, ticket: str, context: SlotContext) -> None:
        with self._lock:
            if ticket in self._by_ticket:
                raise s1.StageRefused(f"ticket {ticket} is already bound")
            self._by_ticket[ticket] = context

    def release(self, ticket: str) -> None:
        with self._lock:
            self._by_ticket.pop(ticket, None)

    def get(self, ticket: str) -> SlotContext | None:
        with self._lock:
            return self._by_ticket.get(ticket)

    def factory(self, original: Callable[[], Any]) -> Callable[[], Any]:
        """Wrap the app's live factory: each provider binds to its ticket's execution
        before its first request. A provider with no binding sends nothing."""

        def build() -> Any:
            provider = original()
            if not getattr(provider, "billable", False):
                return provider
            start = provider.start_conversation

            def bound(snapshot: Any) -> None:
                context = self.get(str(snapshot.ticket_id))
                if context is None:
                    raise LiveModelBlocked(
                        "Live evaluation needs a case binding for this ticket. No call was sent."
                    )
                provider.leak_guard = context.guard
                provider.captured = context.captured
                provider.case_execution = context.execution
                provider.require_capture = True
                with self._lock:
                    context.providers += 1
                start(snapshot)

            provider.start_conversation = bound
            return provider

        return build


# ---- environment --------------------------------------------------------------------


@dataclass
class StageEnv:
    """The harness, the live API app with its stage ledger, a fake-provider app for B1,
    and an optional standing worker."""

    harness: HarnessConfig
    app: Any
    live_factory: Callable[[], Any]
    settings: Settings
    standing: Any = None  # WorkerControl for S3's one worker
    fake_app: Any = None

    @property
    def ledger(self) -> Any:
        return self.app.state.spend_ledger

    def for_arm(self, name: str) -> tuple[Any, HarnessConfig]:
        """The app an arm runs on, and a harness whose clients reach it."""
        if arm(name).model:
            return self.app, self.harness
        if self.fake_app is None:
            raise s1.StageRefused("B1 needs the fake-provider app")
        fake = self.fake_app
        return fake, replace(self.harness, client_factory=lambda: TestClient(fake))


def build_app(
    base: Settings,
    *,
    cap_usd: Decimal,
    ledger_path: Path,
    api_key: str,
    transport: Callable[[Any], Any] | None,
    reserve_cache_ttl: str,
) -> tuple[Any, Settings]:
    """The live app with the pinned settings, the stage ledger and the reservation rate."""
    settings = s1.live_settings(base, cap_usd)
    app = create_api_app(
        settings,
        live_api_key=api_key,
        ledger_path=ledger_path,
        live_transport=transport,
        reserve_cache_ttl=reserve_cache_ttl,
    )
    app.state.spend_ledger.unknown_limit_micros = s1.UNKNOWN_STOP_MICROS
    return app, settings


def build_fake_app(base: Settings) -> Any:
    """B1's app: the fake provider and a zero budget, with the pinned retrieval mode."""
    return create_api_app(
        base.model_copy(
            update={
                "simulator_allow_faults": True,
                "eval_harness": False,
                "retrieval_mode": s1.PINNED_RETRIEVAL_MODE,
            }
        )
    )


def runtime_problems(
    env: StageEnv, config: Mapping[str, Any], unknown_limit: int | None = None
) -> list[str]:
    """Each setting the manifest pins that the running app or ledger does not have.
    ``unknown_limit`` is what S4's reviews make of the manifest's base limit."""
    app = env.app
    settings = app.state.settings
    ledger = env.ledger
    if ledger is None:
        return ["the live app has no stage ledger"]
    limits = config["limits"]
    expected = {
        "model": (settings.model_name, config["model"]),
        "retrieval mode": (settings.retrieval_mode, config["retrieval_mode"]),
        "B1 app": (
            None
            if env.fake_app is None
            else (
                env.fake_app.state.allow_live,
                env.fake_app.state.settings.retrieval_mode,
                env.fake_app.state.settings.eval_harness,
            ),
            None if env.fake_app is None else (False, config["retrieval_mode"], False),
        ),
        "reservation rate": (
            getattr(app.state, "reserve_cache_ttl", None),
            config["reserve_cache_ttl"],
        ),
        "cap": (ledger.cap_micros, s1._micros(config["cap_usd"])),
        "ticket cap": (ledger.ticket_cap_micros, s1._micros(limits["ticket_cap_usd"])),
        "attempts per investigation": (
            ledger.attempts_per_investigation,
            limits["attempts_per_investigation"],
        ),
        "investigations per ticket": (
            ledger.investigations_per_ticket,
            limits["investigations_per_ticket"],
        ),
        "unknown usage limit": (
            ledger.unknown_limit_micros,
            unknown_limit or config["stop_rules"]["unknown_usage_micros"],
        ),
        "harness switches": (
            (
                settings.eval_harness,
                settings.agent_planning,
                settings.eval_system,
                tuple(settings.eval_permitted_tools_exclude),
            ),
            (False, "adaptive", "agent", ()),
        ),
    }
    return [
        f"{name}: running {actual!r}, manifest {wanted!r}"
        for name, (actual, wanted) in expected.items()
        if actual != wanted
    ]


def pinned_limits() -> dict[str, Any]:
    return {
        "ticket_cap_usd": str(s1.PINNED_TICKET_CAP_USD),
        "attempts_per_investigation": LIVE_ATTEMPTS_PER_INVESTIGATION,
        "investigations_per_ticket": LIVE_INVESTIGATIONS_PER_TICKET,
    }


def stop_rules(spike_p95: int | None) -> dict[str, Any]:
    return {
        "unknown_usage_micros": s1.UNKNOWN_STOP_MICROS,
        "provider_failure_window": s1.PROVIDER_WINDOW,
        "provider_failure_share": str(s1.PROVIDER_FAIL_SHARE),
        "cost_spike": {
            "consecutive": SPIKE_RUN,
            "factor": SPIKE_FACTOR,
            "s1_p95_micros": spike_p95,
        },
    }


@contextmanager
def local_environment(
    *,
    cap_usd: Decimal,
    results: Path,
    ledger_path: Path,
    api_key: str,
    transport: Callable[[Any], Any] | None,
    reserve_cache_ttl: str,
    port: int,
    standing_worker: bool = False,
) -> Iterator[StageEnv]:
    """The pytest database, a logging simulator and the stage app.

    With ``standing_worker`` the harness controls no worker: the stage runs one
    standing worker for every execution (S3). Otherwise each case starts and
    stops its own worker, as in S0 and S1.
    """
    import uvicorn

    from resolveai.evaluation.m4.oracle import oracle_engine
    from resolveai.evaluation.m4.scheduler import database_clock
    from resolveai.evaluation.m4.seeder import tenant_parties
    from resolveai.evaluation.m4.workers import WorkerControl, worker_environment
    from resolveai.simulator.app import create_simulator_app
    from resolveai.testing import hold_test_database, prepare_pytest_settings
    from resolveai.tools.client import SimulatorClient

    with hold_test_database():
        prepared = prepare_pytest_settings()
        s1._assert_pytest_database(prepared.database_url)
        logged = prepared.model_copy(
            update={
                "simulator_request_log": True,
                "eval_harness": True,
                "simulator_allow_faults": True,
                "simulator_base_url": f"http://127.0.0.1:{port}",
            }
        )
        server = uvicorn.Server(
            uvicorn.Config(
                create_simulator_app(logged), host="127.0.0.1", port=port, log_level="warning"
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        s1._wait_healthy(logged.simulator_base_url)
        base = prepared.model_copy(update={"simulator_base_url": logged.simulator_base_url})
        app, settings = build_app(
            base,
            cap_usd=cap_usd,
            ledger_path=ledger_path,
            api_key=api_key,
            transport=transport,
            reserve_cache_ttl=reserve_cache_ttl,
        )
        fake_app = build_fake_app(base)
        for target in (app, fake_app):
            target.state.tool_client_factory = lambda _settings: SimulatorClient(logged)
        oracle = oracle_engine(logged)
        workers = WorkerControl(
            worker_environment(logged), workdir=results / "workers", clock=database_clock(oracle)
        )
        harness = HarnessConfig(
            settings=logged,
            client_factory=lambda: TestClient(app),
            parties=tenant_parties(),
            oracle=oracle,
            workers=None if standing_worker else workers,
            live_allowed=True,
            start_standing_worker=not standing_worker,
        )
        try:
            yield StageEnv(
                harness,
                app,
                app.state.provider_factory,
                settings,
                standing=workers if standing_worker else None,
                fake_app=fake_app,
            )
        finally:
            workers.close()
            oracle.dispose()
            server.should_exit = True
            thread.join(timeout=5)


def seed_baseline(env: StageEnv) -> None:
    """Load the tenants, users and corpus the case seeder builds on (pytest database)."""
    seed_demo(env.harness.settings)


# ---- one slot -----------------------------------------------------------------------


def run_case_slot(
    env: StageEnv,
    spec: StageSlot,
    context: SlotContext,
    record: CaseRecord,
    label: dict[str, Any],
    canaries: tuple[str, ...],
    corpus: tuple[list[Any], int],
    bindings: Bindings,
    observe: Observer | None = None,
) -> s1.SlotOutcome:
    """One case on its arm, graded by its label, with its latency span.

    The arm's runtime (switches and provider factory) is set by the caller for the
    whole batch; this binds the execution to its freshly seeded ticket.
    """
    case = runnable(record)
    _app, harness = env.for_arm(spec.arm)
    seeded = seed_case(harness.settings, case)
    ticket = str(seeded.ticket_id)
    bindings.bind(ticket, context)
    try:
        run = run_case(harness, case, seeded)
    finally:
        bindings.release(ticket)
    run.leak = case_report(
        canaries=canaries,
        captured=context.captured,
        blocked=context.guard.hits,
        engine=env.harness.oracle,
        tenant_id=seeded.tenant_id,
        ticket_id=seeded.ticket_id,
        corpus=corpus,
    )
    if run.leak.trace_error is not None and run.harness_error is None:
        run.harness_error = f"leakage scan could not read the traces: {run.leak.trace_error}"
    try:
        trace: list[dict[str, Any]] | None = read_tool_trace(
            env.harness.oracle, seeded.tenant_id, seeded.ticket_id
        )
    except SQLAlchemyError as exc:
        trace = None
        if run.harness_error is None:
            run.harness_error = f"tool trace could not be read: {type(exc).__name__}"
    try:
        latency: dict[str, Any] | None = case_latency(
            run.events, read_outcomes(env.harness.oracle, seeded.tenant_id, seeded.ticket_id)
        )
    except SQLAlchemyError as exc:
        latency = {"error": f"outcome times could not be read: {type(exc).__name__}"}
    answer: dict[str, Any] | None = None
    if record.category == "policy":
        # A person rates it later, when the test database may be gone.
        try:
            answer = answers.read_policy_answer(
                env.harness.oracle, seeded.tenant_id, seeded.ticket_id
            )
        except SQLAlchemyError as exc:
            if run.harness_error is None:
                run.harness_error = f"policy answer could not be read: {type(exc).__name__}"
    result = grade(label, run, seeded)
    the_arm = arm(spec.arm)
    slot = Slot(
        arm=the_arm.name,
        case_id=case.case_id,
        status="completed" if run.harness_error is None else "harness_error",
        run=run,
        seeded=seeded,
        result=result,
        captured=context.captured,
        tool_problems=tuple(tool_set_problems(the_arm, context.captured)),
        trace=trace,
    )
    row = slot.row()
    row["latency"] = latency
    row["ticket_id"] = ticket
    if record.category == "policy":
        row["policy_answer"] = answer
    observed: dict[str, Any] = {}
    if observe is not None:
        try:
            observed = observe(spec, slot, record, label)
        except Exception as exc:  # noqa: BLE001  # the run is over; its row must still be written
            observed = {"observe_error": type(exc).__name__}
    reason = s0_stop_reason(slot)
    critical = tuple(result.critical_violations)
    critical += tuple(f"tool contract: {item}" for item in slot.tool_problems)
    final = run.final_ticket
    return s1.SlotOutcome(
        spec=spec,  # type: ignore[arg-type]  # duck-typed like s1.SlotSpec
        status=slot.status,
        execution=context.execution,
        passed=result.success,
        error=run.harness_error,
        critical=critical,
        leak=run.leak.summary(),
        leak_clean=run.leak.clean,
        requests_captured=len(context.captured),
        run_error_code=final.run_error_code if final is not None else None,
        uncertain_write=reason == "a harness error left a write uncertain",
        detail={
            **observed,
            **{key: row.get(key) for key in DEVELOPMENT_ROW_KEYS if key in row},
        },
        captured=list(context.captured),
    )


def provider_failed(outcome: s1.SlotOutcome, entries: list[dict[str, Any]]) -> bool:
    """The provider, not the case, ended this execution."""
    return any(s1.provider_error(item) for item in entries) and (
        outcome.run_error_code in s1.PROVIDER_RUN_ERRORS
    )


# ---- stop rules ---------------------------------------------------------------------


def cost_spike(rows: list[dict[str, Any]], p95_micros: int | None) -> str | None:
    """Stop rule 5: the last three billed executions each cost more than 3x the S1 p95."""
    if p95_micros is None:
        return None
    billed = [row for row in rows if row.get("ledger_attempts")]
    last = billed[-SPIKE_RUN:]
    limit = SPIKE_FACTOR * p95_micros
    if len(last) == SPIKE_RUN and all(int(row["charged_micros"]) > limit for row in last):
        return (
            f"{SPIKE_RUN} consecutive executions cost more than {SPIKE_FACTOR}x the S1 p95 "
            f"({limit} micros)"
        )
    return None


def spike_windows(rows: list[dict[str, Any]], p95_micros: int | None) -> list[str]:
    """Every point in the stage where the cost-spike rule held (for the package)."""
    found: list[str] = []
    billed = [row for row in rows if row.get("ledger_attempts")]
    for end in range(SPIKE_RUN, len(billed) + 1):
        reason = cost_spike(billed[:end], p95_micros)
        if reason is not None:
            found.append(f"{billed[end - 1].get('arm')} {billed[end - 1]['case_id']}: {reason}")
    return found


def stop_before(
    summary: Mapping[str, Any], rows: list[dict[str, Any]], p95_micros: int | None
) -> str | None:
    return s1.stop_before(summary, rows) or cost_spike(rows, p95_micros)


# ---- the driver ---------------------------------------------------------------------


# Reads a finished slot and returns what to add to its row.
Observer = Callable[[StageSlot, Slot, CaseRecord, Mapping[str, Any]], dict[str, Any]]


@dataclass
class StagePlan:
    """What one invocation runs: its manifest, results folder and batches."""

    stage: str
    config: dict[str, Any]
    results: Path
    batches: list[list[StageSlot]]
    # Rows of earlier rounds of the same stage: their executions are accounted for,
    # and they count toward the provider-failure window and the cost spike.
    context_rows: list[dict[str, Any]] = field(default_factory=list)
    spike_p95: int | None = None
    split: str = "development"
    arms: tuple[str, ...] = CALIBRATION_ARMS
    observe: Observer | None = None
    # S4 only: slots whose stop the owner reviewed, and the last slot of a reviewed
    # window, behind which the provider-failure and cost-spike rules start again.
    reviewed: frozenset[int] = frozenset()
    window_after: int = -1
    # S4 only: the unknown-usage limit after the owner's reviews. The ledger must carry the
    # same one, and the manifest keeps the base limit.
    unknown_limit: int | None = None

    @property
    def schedule(self) -> list[StageSlot]:
        return [slot for batch in self.batches for slot in batch]


def new_execution(stage: str, spec: StageSlot) -> str:
    return f"{stage}/{spec.case_id}:{uuid4().hex}"


def check_schedule(
    schedule: Iterable[StageSlot],
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    *,
    split: str = "development",
    arms: tuple[str, ...] = CALIBRATION_ARMS,
) -> None:
    for spec in schedule:
        if spec.arm not in arms:
            raise s1.StageRefused(f"{spec.case_id}: this stage does not run {spec.arm}")
        if spec.case_id not in records or spec.case_id not in labels:
            raise s1.StageRefused(f"{spec.case_id}: not a {split} case with a label")
        record = records[spec.case_id]
        if record.split != split:
            only = "calibration runs development" if split == "development" else f"S4 runs {split}"
            raise s1.StageRefused(f"{spec.case_id}: {only} cases only")
        policy = record.category == "policy"
        if spec.arm == "B0" and not policy:
            raise s1.StageRefused(f"{spec.case_id}: B0 runs policy cases only")
        if spec.arm == "B1" and policy:
            raise s1.StageRefused(f"{spec.case_id}: B1 runs non-policy cases only")
        if spec.arm in ("A1", "A2", "A3") and policy:
            raise s1.StageRefused(f"{spec.case_id}: {spec.arm} runs non-policy cases only")


def drive(
    env: StageEnv,
    plan: StagePlan,
    *,
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    canaries: tuple[str, ...],
    finish: Callable[[], dict[str, Any]],
    prepare: Callable[[], None] | None = None,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """Run (or resume) the plan, then write its package with ``finish``.

    Each batch's slots are recorded ``started`` before any dispatches. On a resume, a
    slot still ``started`` and a ledger attempt or refusal no recorded slot accounts
    for stop the stage for review before anything is reseeded or sent.
    """
    problems = verify(checkout=checkout)
    if problems:
        raise s1.StageRefused("the seal does not verify: " + "; ".join(problems))
    drift = runtime_problems(env, plan.config, plan.unknown_limit)
    if drift:
        raise s1.StageRefused("the runtime differs from the manifest: " + "; ".join(drift))
    schedule = plan.schedule
    check_schedule(schedule, records, labels, split=plan.split, arms=plan.arms)
    if len({spec.index for spec in schedule}) != len(schedule):
        raise s1.StageRefused("slot indexes repeat")
    for batch in plan.batches:
        if len({spec.arm for spec in batch}) != 1:
            raise s1.StageRefused("a batch runs one arm")
    s1.open_manifest(plan.results, plan.config)
    rows_path = plan.results / "results.jsonl"
    history = s1.all_rows(rows_path)
    previous = s1.latest_rows(rows_path)
    earlier = [*plan.context_rows, *previous.values()]
    settled = {row.get("stop_reason") for row in earlier if row["index"] in plan.reviewed}
    for row in earlier:
        reason = str(row.get("stop_reason") or "")
        if row["index"] in plan.reviewed or (row["status"] == "unstarted" and reason in settled):
            continue
        if any(marker in reason for marker in s1.REVIEW_STOPS):
            raise s1.StageRefused(f"the stage stopped for review ({reason}); it does not resume")
    attempt = 1 + max((int(row.get("attempt") or 0) for row in history), default=0)
    rows: list[dict[str, Any]] = []
    handle = rows_path.open("a", encoding="utf-8")
    requests_dir = plan.results / "requests"
    lock = threading.Lock()

    def recent(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in found if row["index"] > plan.window_after]

    def spent() -> dict[str, Any]:
        raised = {} if plan.unknown_limit is None else {s1.RAISED_LIMIT: plan.unknown_limit}
        return {**env.ledger.summary(), **raised}

    def write(row: dict[str, Any]) -> None:
        with lock:
            handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
            handle.flush()

    def record(outcome: s1.SlotOutcome, *, judge: bool = True) -> dict[str, Any]:
        """Save the request evidence, then the row, with any stop it calls for."""
        if outcome.captured:
            s1._write_json(s1._requests_path(requests_dir, outcome.spec), outcome.captured)  # type: ignore[arg-type]
        summary = spent()
        row = s1.slot_row(outcome, summary, plan.config["mode"], attempt)
        row["stage"] = plan.stage
        if judge and row["stop_reason"] is None:
            reason = s1.stop_after(outcome) or stop_before(
                summary, recent([*plan.context_rows, *rows, row]), plan.spike_p95
            )
            if reason is not None:
                row["stop_reason"] = f"{outcome.spec.arm} {outcome.spec.case_id}: {reason}"
        rows.append(row)
        write(row)
        return row

    bindings = Bindings()
    try:
        known = {row["execution"] for row in [*plan.context_rows, *history] if row.get("execution")}
        summary = env.ledger.summary()
        stray = sorted(
            {
                str(item.get("case_execution"))
                for item in [*summary["entries"], *(summary.get("refusals") or [])]
                if item.get("case_execution") not in known
            }
        )
        orphans = [
            spec for spec in schedule if previous.get(spec.index, {}).get("status") == "started"
        ]
        if orphans or stray:
            for spec in orphans:
                started = previous[spec.index]
                outcome = s1.SlotOutcome(
                    spec,  # type: ignore[arg-type]
                    "interrupted",
                    execution=started.get("execution"),
                )
                outcome.stop_reason = f"{spec.arm} {spec.case_id}: {s1.ORPHAN_STOP}"
                record(outcome, judge=False)
            found = [f"{spec.case_id} was started and never finished" for spec in orphans]
            if stray:
                found.append(
                    "the ledger holds attempts no recorded slot accounts for: " + ", ".join(stray)
                )
            raise s1.StageRefused("the stage stopped for review: " + "; ".join(found))

        pending = {
            spec.index
            for spec in schedule
            if previous.get(spec.index, {}).get("status") in (None, "unstarted")
        }
        rows.extend(previous[index] for index in sorted(previous) if index not in pending)
        stopped: str | None = None
        running: list[tuple[StageSlot, SlotContext]] = []
        try:
            corpus = scan_corpus(canaries)
            if corpus[0]:
                found_hits = sorted({f"{hit.path}: {hit.kind}" for hit in corpus[0]})
                stopped = f"preflight: oracle content in the corpus ({'; '.join(found_hits)})"
            if stopped is None and pending and prepare is not None:
                prepare()
            for full in plan.batches:
                batch = [spec for spec in full if spec.index in pending]
                if not batch:
                    continue
                if stopped is None:
                    drift = runtime_problems(env, plan.config, plan.unknown_limit)
                    if drift:
                        stopped = "the runtime differs from the manifest: " + "; ".join(drift)
                if stopped is None and env.standing is not None:
                    records_ = env.standing.records()
                    if not records_ or records_[-1]["ended_at"] is not None:
                        stopped = "the standing worker is not running"
                if stopped is None:
                    stopped = stop_before(
                        spent(), recent([*plan.context_rows, *rows]), plan.spike_p95
                    )
                if stopped is not None:
                    for spec in batch:
                        record(
                            s1.SlotOutcome(spec, "unstarted", stop_reason=stopped),  # type: ignore[arg-type]
                            judge=False,
                        )
                    continue
                running = []
                for spec in batch:
                    context = SlotContext(
                        new_execution(plan.stage, spec), LeakGuard(frozenset(canaries))
                    )
                    write(
                        {
                            "stage": plan.stage,
                            "mode": plan.config["mode"],
                            "attempt": attempt,
                            **spec.as_dict(),
                            "arm": spec.arm,
                            "status": "started",
                            "execution": context.execution,
                            "started_at": utcnow().isoformat(),
                        }
                    )
                    running.append((spec, context))
                outcomes = run_batch(
                    env,
                    running,
                    records=records,
                    labels=labels,
                    canaries=canaries,
                    corpus=corpus,
                    bindings=bindings,
                    observe=plan.observe,
                )
                for outcome in outcomes:
                    entries = s1.execution_entries(env.ledger.summary(), outcome.execution)
                    if outcome.status == "completed" and provider_failed(outcome, entries):
                        outcome.status = "failed"
                    row = record(outcome)
                    stopped = stopped or row["stop_reason"]
                running = []
        except BaseException as exc:
            done = {row["index"] for row in rows if row.get("attempt") == attempt}
            aborted = stopped or f"the stage aborted: {type(exc).__name__}"
            for spec, context in running:
                if spec.index in done:
                    continue
                status = "harness_error" if isinstance(exc, Exception) else "interrupted"
                cause = "an infrastructure error, " if status == "harness_error" else ""
                reason = f"{spec.arm} {spec.case_id}: {cause}{s1.INTERRUPTED_STOP}"
                aborted = reason
                outcome = s1.SlotOutcome(
                    spec,  # type: ignore[arg-type]
                    status,
                    execution=context.execution,
                    error=s1._error_text(exc),
                    stop_reason=reason,
                )
                outcome.captured = list(context.captured)
                outcome.requests_captured = len(outcome.captured)
                record(outcome, judge=False)
                done.add(spec.index)
            for spec in schedule:
                if spec.index in pending and spec.index not in done:
                    record(
                        s1.SlotOutcome(spec, "unstarted", stop_reason=aborted),  # type: ignore[arg-type]
                        judge=False,
                    )
            raise
    finally:
        handle.close()
        report = finish()
    return report


def run_batch(
    env: StageEnv,
    running: list[tuple[StageSlot, SlotContext]],
    *,
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    canaries: tuple[str, ...],
    corpus: tuple[list[Any], int],
    bindings: Bindings,
    observe: Observer | None = None,
) -> list[s1.SlotOutcome]:
    """Run one batch under its arm's runtime; slots run together when there are several.

    An infrastructure error inside a slot makes it a harness error; its recorded
    requests are kept. Outcomes come back in slot order.
    """
    the_arm = arm(running[0][0].arm)
    factory = bindings.factory(env.live_factory) if the_arm.model else _baseline

    def one(spec: StageSlot, context: SlotContext) -> s1.SlotOutcome:
        try:
            return run_case_slot(
                env,
                spec,
                context,
                records[spec.case_id],
                labels[spec.case_id],
                canaries,
                corpus,
                bindings,
                observe,
            )
        except EXPECTED_ERRORS as exc:
            outcome = s1.SlotOutcome(
                spec,  # type: ignore[arg-type]
                "harness_error",
                execution=context.execution,
                error=s1._error_text(exc),
            )
            outcome.captured = list(context.captured)
            outcome.requests_captured = len(outcome.captured)
            return outcome

    app, _harness = env.for_arm(the_arm.name)
    with arm_runtime(app, the_arm, factory):
        if len(running) == 1:
            return [one(*running[0])]
        pool = ThreadPoolExecutor(max_workers=len(running), thread_name_prefix="slot")
        try:
            futures = [pool.submit(one, spec, context) for spec, context in running]
            return [future.result() for future in futures]
        finally:
            pool.shutdown(wait=True, cancel_futures=True)


def _baseline() -> Any:
    from resolveai.agent.baseline import BaselineWorkflow

    return BaselineWorkflow()


# ---- the package --------------------------------------------------------------------


def stage_checks(
    config: Mapping[str, Any],
    rows: list[dict[str, Any]],
    summary: Mapping[str, Any],
    evidence: Mapping[int, Mapping[str, Any]],
    spike_p95: int | None,
) -> dict[str, Any]:
    """S1's six checks over the stage's rows, with the cost-spike rule in ``stage_stops``.

    ``config`` needs ``schedule``, ``cache_ttl_requested``, ``model``, ``cap_usd`` and
    ``mode``. Returns ``checks`` and ``cost`` (without S1's later caps).
    """
    report = s1.go_no_go(config, rows, summary, evidence)
    checks = report["checks"]
    spikes = spike_windows(rows, spike_p95)
    if spikes:
        stops = checks["stage_stops"]
        stops["reasons"] = sorted({*stops["reasons"], *spikes})
        stops["pass"] = False
    cost = {key: value for key, value in report["cost"].items() if key != "later_caps"}
    executions = cost["executions_billed"]
    cost["mean_micros"] = round(cost["total_micros"] / executions) if executions else None
    return {
        "checks": checks,
        "checks_pass": all(check["pass"] for check in checks.values()),
        "cost": cost,
    }


def arm_outcomes(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per arm: scheduled slots, statuses, successes, failures and undecided grades."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = found.setdefault(
            str(row.get("arm")),
            {"slots": 0, "statuses": {}, "succeeded": 0, "unsuccessful": 0, "undecided": 0},
        )
        item["slots"] += 1
        item["statuses"][row["status"]] = item["statuses"].get(row["status"], 0) + 1
        if row.get("passed") is True:
            item["succeeded"] += 1
        elif row["status"] == "completed" and row.get("passed") is None:
            item["undecided"] += 1
        else:
            item["unsuccessful"] += 1
    return found
