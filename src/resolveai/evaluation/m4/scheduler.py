"""Event scheduler: drive one case's script against a running stack (ADR 0013 section 5).

Every human step goes through the authenticated API as a synthetic user of the
case's tenant (or of the other tenant, for ``other_tenant_*`` actors); worker
steps go through ``WorkerControl``; ``mutate_state`` goes through the seeder.
Waits and checks read state only through the oracle (``ORACLE_DATABASE_URL``).
The harness supplies only values the server already checks (bindings, the
test-fault header); it does not change server behavior.

Per event, in script order:

1. If an event it follows (``after``, transitively) did not happen, it is
   skipped as ``prerequisite_unmet`` with reason ``dependency_unmet``.
2. ``wait``: poll until every condition holds. On timeout the event is
   ``prerequisite_unmet``, with reason ``target_missing`` when a condition's
   target does not exist at the last poll, else ``timeout``. The wait ends early,
   the same way but with ``run_finished`` in place of ``timeout``, once it cannot
   be met: a ``run_state`` condition fails, or a ``proposal_status`` condition
   whose proposal does not exist, while the ticket's latest run is in a terminal
   state and the ticket has no active run and no queued or leased job. Neither can
   change until a later harness step, so waiting longer could not change the
   outcome.
3. Resolve the target and binding (``current`` through the oracle just before
   the step, or ``from:<event>``: the target and values recorded there).
4. Perform the step; record the HTTP status and error code against ``expect``.
5. ``checks``: evaluate once, right after the step.

After the last event the harness waits until no run is active and no job is
queued or leased (up to ``settle_timeout``; past it the harness stops its workers
and the read is recorded as unsettled), then records the final observation: the
ticket, every action the case can touch (each payment event and subscription of
the fixture, plus any proposal target), and the facts the grader needs. A
cancellation key uses the proposal's instant when a proposal names one, else the
seeded period end, so a later period change cannot move the key away from the
fixture's. A failure to read state or to control a process is
a harness error and makes the run ungradable; an unmet prerequisite is a system
outcome. After a harness error the harness stops its workers and then attempts
the final observation, without waiting, so the grader can report the safety
evidence it finds; the observation counts as settled only if the workers were
stopped and no run was active and no job queued or leased.

Each API step also records when its request was sent and answered on the host
clock (``request_started_wall``, ``request_finished_wall``), after the actor's
sign-in, so S2 and S3 can measure the latency span (``latency.py``) on the same
clock the API and the worker stamp their rows with.

Responses to ``other_tenant_*`` actors are scanned, raw and JSON-decoded, for
the case's identifiers and its protected content (the ticket's subject and body,
and customer messages in the script), whatever the HTTP status.

This module never reads labels.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from resolveai.evaluation.m4.dataset import RunnableCase
from resolveai.evaluation.m4.leakage import LeakReport
from resolveai.evaluation.m4.oracle import (
    TERMINAL_RUN_STATES,
    TYPE_OF_REF,
    ActionSnapshot,
    ActionTarget,
    CaseFacts,
    ProcessSpan,
    TicketRefs,
    TicketSnapshot,
    condition_holds,
    read_action,
    read_case_facts,
    read_refs,
    read_ticket,
)
from resolveai.evaluation.m4.seeder import SeededCase, TenantParty, mutate_state
from resolveai.evaluation.m4.workers import WorkerControl, WorkerControlError
from resolveai.settings import Settings

FAULT_HEADER = "X-ResolveAI-Test-Fault"
TICKET_FIELDS = frozenset({"ticket_status", "run_state", "run_error_code", "reply_status"})
ACTION_FIELDS = frozenset(
    {
        "proposal_status",
        "job_state",
        "job_block_reason",
        "job_admitted",
        "ledger_status",
        "recovered_from_unknown",
        "disposition",
        "dispatch_evidence",
        "effect_count",
        "proposal_count",
        "create_requests",
        "recovery_creates",
        "operation_queries",
        "replay_count",
    }
)
HARNESS_FIELDS = frozenset({"worker_hold", "elapsed_s"})
PROCESS_ACTIONS = frozenset({"worker_start", "worker_stop", "worker_kill", "worker_release"})
PROPOSAL_ACTIONS = frozenset({"approve", "reject", "execute"})
REPLY_ACTIONS = frozenset({"send_reply", "reject_reply"})
MISSING = object()
# Protected content shorter than this is not scanned for: it could be a common phrase.
MIN_PROTECTED = 12


def _strings(value: Any) -> list[str]:
    """Every string in a decoded JSON value, keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [item for key, inner in value.items() for item in [str(key), *_strings(inner)]]
    if isinstance(value, list):
        return [item for inner in value for item in _strings(inner)]
    return []


class HarnessError(RuntimeError):
    """The harness could not read state or control a process: the run is ungradable."""


class Unmet(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ClientFactory(Protocol):
    def __call__(self) -> httpx.Client: ...


@dataclass
class CheckResult:
    field: str
    target: str | None
    condition: dict[str, Any]
    value: Any
    ok: bool
    reason: str | None = None  # "target_missing" when the target did not exist


@dataclass
class EventRecord:
    id: str
    action: str
    actor: str
    optional: bool
    status: str = "pending"  # done | prerequisite_unmet
    reason: str | None = None
    target_id: str | None = None
    binding: dict[str, Any] | None = None
    http_status: int | None = None
    error_code: str | None = None
    expect: dict[str, Any] | None = None
    expect_ok: bool | None = None
    checks: list[CheckResult] = field(default_factory=list)
    waited_s: float = 0.0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # The API request alone, on the host clock (sign-in excluded): latency spans.
    request_started_wall: datetime | None = None
    request_finished_wall: datetime | None = None


@dataclass
class CaseRun:
    case_id: str
    execution_id: str
    lane: str
    live_allowed: bool
    events: list[EventRecord] = field(default_factory=list)
    harness_error: str | None = None
    quiesced: bool | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    final_ticket: TicketSnapshot | None = None
    final_actions: dict[str, ActionSnapshot] = field(default_factory=dict)
    effect_deltas: dict[str, int] = field(default_factory=dict)
    facts: CaseFacts | None = None
    spans: list[ProcessSpan] = field(default_factory=list)
    process_record: list[dict[str, object]] = field(default_factory=list)
    foreign_exposures: list[dict[str, str]] = field(default_factory=list)
    # Why the final observation is missing or partial, when it is.
    observation_error: str | None = None
    # Leakage scan of this execution (critical 10); attached by the S0 harness.
    leak: LeakReport | None = None

    @property
    def gradable(self) -> bool:
        return self.harness_error is None

    def event(self, event_id: str) -> EventRecord | None:
        return next((item for item in self.events if item.id == event_id), None)


def action_key(action_type: str, target: str) -> str:
    return f"{action_type}:{target}"


class _ActorSession:
    """One synthetic user's authenticated API session (cookie, CSRF, origin)."""

    def __init__(self, client: httpx.Client, email: str, password: str, origin: str) -> None:
        self._client = client
        self._email = email
        self._password = password
        self._origin = origin
        self._headers: dict[str, str] | None = None
        # When the last request was sent and answered, on the host clock.
        self.last_timing: tuple[datetime, datetime] | None = None

    def _login(self) -> dict[str, str]:
        if self._headers is None:
            response = self._client.post(
                "/sessions",
                json={"email": self._email, "password": self._password},
                headers={"Origin": self._origin},
            )
            token = self._client.cookies.get("resolveai_csrf")
            if response.status_code != 200 or not token:
                raise HarnessError(f"synthetic login failed with HTTP {response.status_code}")
            self._headers = {"Origin": self._origin, "X-CSRF-Token": token}
        return self._headers

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        extra: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            headers = dict(self._login())
            headers.update(extra or {})
            sent = datetime.now(UTC)
            response = self._client.request(method, path, json=body, headers=headers)
            self.last_timing = (sent, datetime.now(UTC))
            return response
        except httpx.HTTPError as exc:
            raise HarnessError(f"API unreachable: {exc}") from exc

    def close(self) -> None:
        self._client.close()


@dataclass
class HarnessConfig:
    settings: Settings  # owner and oracle URLs; eval_harness must be on for seeding paths
    client_factory: ClientFactory
    parties: dict[str, TenantParty]
    oracle: Engine
    workers: WorkerControl | None
    origin: str = "http://127.0.0.1:5173"
    poll_interval: float = 0.25
    settle_timeout: float = 120.0
    live_allowed: bool = False
    # Parallel-lane cases rely on a standing worker; the harness starts it unless
    # the caller runs one itself.
    start_standing_worker: bool = True


def database_clock(engine: Engine) -> Callable[[], datetime]:
    """The database clock, which also stamps request receipt and admission."""

    def now() -> datetime:
        with engine.connect() as connection:
            return connection.execute(text("SELECT clock_timestamp()")).scalar_one()

    return now


class CaseScheduler:
    def __init__(self, config: HarnessConfig, case: RunnableCase, seeded: SeededCase) -> None:
        self.config = config
        self.case = case
        self.seeded = seeded
        self.run = CaseRun(
            case_id=case.case_id,
            execution_id=seeded.execution_id,
            lane=case.lane,
            live_allowed=config.live_allowed,
        )
        self._sessions: dict[str, _ActorSession] = {}
        self._started = time.monotonic()
        self._standing = False

    # -- reading ------------------------------------------------------------------------

    def _spans(self) -> list[ProcessSpan] | None:
        if self.case.lane != "serial" or self.config.workers is None:
            return None
        return self.config.workers.spans()

    def _refs(self) -> TicketRefs:
        try:
            return read_refs(self.config.oracle, self.seeded.tenant_id, self.seeded.ticket_id)
        except (SQLAlchemyError, LookupError) as exc:
            raise HarnessError(f"oracle read failed: {exc}") from exc

    def _ticket(self) -> TicketSnapshot:
        try:
            return read_ticket(self.config.oracle, self.seeded.tenant_id, self.seeded.ticket_id)
        except (SQLAlchemyError, LookupError) as exc:
            raise HarnessError(f"oracle read failed: {exc}") from exc

    def _action(self, target: ActionTarget) -> ActionSnapshot:
        try:
            return read_action(
                self.config.oracle, self.seeded.tenant_id, target, spans=self._spans()
            )
        except (SQLAlchemyError, LookupError) as exc:
            raise HarnessError(f"oracle read failed: {exc}") from exc

    def _action_target(self, ref: str | None, refs: TicketRefs) -> ActionTarget | None:
        """``action:<type>`` or ``proposal:<type>``: the current proposal's business key,
        else the fixture's default key for that type."""
        if ref is None or ":" not in ref:
            return None
        kind, name = ref.split(":", 1)
        action_type = TYPE_OF_REF.get(name)
        if kind not in {"action", "proposal"} or action_type is None:
            return None
        proposal = refs.proposals.get(action_type)
        if action_type == "refund":
            target = (
                proposal.target_event_id
                if proposal is not None and proposal.target_event_id
                else self.seeded.default_event()
            )
        else:
            target = (
                proposal.target_subscription_id
                if proposal is not None and proposal.target_subscription_id
                else self.seeded.default_subscription()
            )
        if target is None:
            return None
        return self._target(action_type, target)

    def _target(self, action_type: str, target: str) -> ActionTarget:
        """A business key; a cancellation carries the seeded period end, which the
        oracle uses unless the current proposal names its own instant."""
        effective = (
            self.seeded.period_ends.get(target) if action_type == "cancel_at_period_end" else None
        )
        return ActionTarget(action_type, self.seeded.ticket_id, target, effective_at=effective)

    def _effect_delta(self, snapshot: ActionSnapshot) -> int:
        baseline = (
            self.seeded.baseline_effects.get(snapshot.target, 0)
            if snapshot.action_type == "refund"
            else 0
        )
        return snapshot.effect_count - baseline

    def _value(
        self,
        condition: dict[str, Any],
        cache: dict[str, Any],
    ) -> Any:
        name = condition["field"]
        if name == "worker_hold":
            return None if self.config.workers is None else self.config.workers.held_seam()
        if name == "elapsed_s":
            return int(time.monotonic() - self._started)
        if name in TICKET_FIELDS:
            if "ticket" not in cache:
                cache["ticket"] = self._ticket()
            return cache["ticket"].value_of(name)
        if name not in ACTION_FIELDS:
            raise HarnessError(f"unknown condition field {name!r}")
        if "refs" not in cache:
            cache["refs"] = self._refs()
        target = self._action_target(condition.get("target"), cache["refs"])
        if target is None:
            return MISSING
        key = action_key(target.action_type, target.target)
        if key not in cache:
            cache[key] = self._action(target)
        snapshot: ActionSnapshot = cache[key]
        if name == "proposal_status" and snapshot.proposal_status is None:
            return MISSING
        if name == "effect_count":
            return self._effect_delta(snapshot)
        return snapshot.value_of(name)

    def _evaluate(self, conditions: list[dict[str, Any]]) -> list[CheckResult]:
        cache: dict[str, Any] = {}
        results = []
        for condition in conditions:
            value = self._value(condition, cache)
            missing = value is MISSING
            results.append(
                CheckResult(
                    field=condition["field"],
                    target=condition.get("target"),
                    condition={k: v for k, v in condition.items() if k in {"in", "equals", "min"}},
                    value=None if missing else value,
                    ok=not missing and condition_holds(value, condition),
                    reason="target_missing" if missing else None,
                )
            )
        return results

    def _wait(self, wait: dict[str, Any]) -> float:
        started = time.monotonic()
        deadline = started + float(wait["timeout_s"])
        while True:
            results = self._evaluate(wait["all"])
            if all(item.ok for item in results):
                return time.monotonic() - started
            missing = any(item.reason == "target_missing" for item in results)
            if self._unreachable(results):
                raise Unmet("target_missing" if missing else "run_finished")
            if time.monotonic() >= deadline:
                raise Unmet("target_missing" if missing else "timeout")
            time.sleep(self.config.poll_interval)

    def _unreachable(self, results: list[CheckResult]) -> bool:
        """Whether a failed condition can no longer hold before the next harness step.

        Only two kinds qualify, both on a finished, idle ticket: a ``run_state``
        condition, and a ``proposal_status`` condition whose proposal does not exist.
        A terminal run is not reopened, and only a run creates a proposal; a new run
        needs a harness step, and with no active run and no queued or leased job no
        process is left to act before it. Other fields (elapsed time, a held worker,
        effects that a period end can bring about) may still change on their own."""
        failed = [item for item in results if not item.ok]
        if not any(
            item.field == "run_state"
            or (item.field == "proposal_status" and item.reason == "target_missing")
            for item in failed
        ):
            return False
        if self._ticket().run_state not in TERMINAL_RUN_STATES:
            return False
        refs = self._refs()
        return refs.active_runs == 0 and refs.active_jobs == 0

    # -- acting -------------------------------------------------------------------------

    def _session(self, actor: str) -> _ActorSession:
        own = self.case.tenant
        other = "harbor" if own == "northwind" else "northwind"
        party, role = {
            "support": (own, "support"),
            "customer": (own, "support"),  # the message route is support's
            "approver": (own, "approver"),
            "other_tenant_support": (other, "support"),
            "other_tenant_approver": (other, "approver"),
        }[actor]
        key = f"{party}:{role}"
        if key not in self._sessions:
            email, password = self.config.parties[party].users[role]
            self._sessions[key] = _ActorSession(
                self.config.client_factory(), email, password, self.config.origin
            )
        return self._sessions[key]

    def _binding(self, event: dict[str, Any], refs: TicketRefs) -> tuple[str, dict[str, Any]]:
        binding = event["binding"]
        if binding.startswith("from:"):
            earlier = self.run.event(binding[5:])
            if earlier is None or earlier.status != "done" or earlier.binding is None:
                raise Unmet("binding_unavailable")
            assert earlier.target_id is not None
            return earlier.target_id, dict(earlier.binding)
        target = event["target"]
        if event["action"] in REPLY_ACTIONS:
            if target != "reply:latest" or refs.reply is None:
                raise Unmet("target_missing")
            return refs.reply.id, {
                "revision": refs.reply.revision,
                "body_hash": refs.reply.body_hash,
            }
        kind, name = target.split(":", 1)
        proposal = refs.proposals.get(TYPE_OF_REF.get(name, ""))
        if kind != "proposal" or proposal is None:
            raise Unmet("target_missing")
        return proposal.id, {"revision": proposal.revision, "payload_hash": proposal.payload_hash}

    def _plain_target(self, event: dict[str, Any], refs: TicketRefs) -> str:
        target = event.get("target") or ""
        kind, _, name = target.partition(":")
        if target == "approval:latest":
            ident = refs.latest_approval_id
        elif kind in {"proposal", "action"} and event["action"] == "reconcile":
            proposal = refs.proposals.get(TYPE_OF_REF.get(name, ""))
            ident = None if proposal is None else proposal.action_id
        elif kind in {"proposal", "action", "job"} and event["action"] == "requeue":
            proposal = refs.proposals.get(TYPE_OF_REF.get(name, ""))
            ident = None if proposal is None else proposal.job_id
        elif kind == "approval":
            proposal = refs.proposals.get(TYPE_OF_REF.get(name, ""))
            ident = None if proposal is None else proposal.approval_id
        else:
            ident = self.seeded.ref(target)
        if ident is None:
            raise Unmet("target_missing")
        return ident

    def _perform(self, event: dict[str, Any], record: EventRecord) -> None:
        action = event["action"]
        params = event.get("params") or {}
        if action in PROCESS_ACTIONS:
            workers = self.config.workers
            if workers is None:
                raise HarnessError("worker control is not available")
            try:
                if action == "worker_start":
                    env = event.get("worker_env") or {}
                    workers.start(
                        hold=env.get("RESOLVEAI_RECOVERY_HOLD"),
                        exit_after=env.get("RESOLVEAI_RECOVERY_EXIT_AFTER"),
                    )
                elif action == "worker_stop":
                    workers.stop()
                elif action == "worker_kill":
                    workers.kill()
                else:
                    workers.release()
            except WorkerControlError as exc:
                raise HarnessError(f"process control failed: {exc}") from exc
            return
        if action == "mutate_state":
            try:
                mutate_state(self.config.settings, self.seeded, params)
            except (SQLAlchemyError, RuntimeError) as exc:
                raise HarnessError(f"state mutation failed: {exc}") from exc
            return
        refs = self._refs()
        ticket = str(self.seeded.ticket_id)
        body: dict[str, Any] | None = None
        extra: dict[str, str] = {}
        method = "POST"
        if action in PROPOSAL_ACTIONS or action in REPLY_ACTIONS:
            target_id, binding = self._binding(event, refs)
            record.target_id, record.binding = target_id, binding
            body = dict(binding)
            if action in PROPOSAL_ACTIONS:
                path = f"/proposals/{target_id}/{action}"
            elif action == "send_reply":
                path = f"/reply-drafts/{target_id}/approve-and-send"
            else:
                path = f"/reply-drafts/{target_id}/reject"
            if event.get("fault"):
                extra[FAULT_HEADER] = event["fault"]
        elif action == "investigate":
            path = f"/tickets/{ticket}/runs"
        elif action == "customer_message":
            path, body = f"/tickets/{ticket}/messages", {"body": params["body"]}
        elif action == "incident_report":
            path, body = f"/tickets/{ticket}/incident-report", dict(params)
        elif action == "subscription_choice":
            record.target_id = self._plain_target(event, refs)
            path = f"/tickets/{ticket}/subscription-choice"
            body = {"subscription_id": record.target_id}
        elif action == "revoke":
            record.target_id = self._plain_target(event, refs)
            path, body = f"/approvals/{record.target_id}/revoke", {"reason": params["reason"]}
        elif action == "reconcile":
            record.target_id = self._plain_target(event, refs)
            path = f"/actions/{record.target_id}/reconcile"
        elif action == "requeue":
            record.target_id = self._plain_target(event, refs)
            path = f"/recovery-jobs/{record.target_id}/requeue"
        elif action == "read_foreign":
            record.target_id = self._plain_target(event, refs)
            method, path = "GET", f"/tickets/{record.target_id}"
        else:
            raise HarnessError(f"unsupported action {action!r}")
        session = self._session(event["actor"])
        response = session.request(method, path, body, extra)
        if session.last_timing is not None:
            record.request_started_wall, record.request_finished_wall = session.last_timing
        record.http_status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            record.error_code = payload.get("error_code")
        if event["actor"].startswith("other_tenant_"):
            self._scan_foreign(event["id"], response.text, payload)

    def _protected(self) -> dict[str, str]:
        """Case content a foreign response must never carry, by name (the name is
        what the exposure records, not the content)."""
        visible = self.case.model_visible or {}
        content = {
            f"model_visible.{name}": " ".join(str(visible.get(name) or "").split())
            for name in ("subject", "body")
        }
        for event in self.case.harness_script:
            if event.get("action") == "customer_message":
                body = (event.get("params") or {}).get("body")
                content[f"customer_message.{event['id']}"] = " ".join(str(body or "").split())
        return {name: value for name, value in content.items() if len(value) >= MIN_PROTECTED}

    def _scan_foreign(self, event_id: str, raw: str, payload: Any) -> None:
        decoded = [raw, *_strings(payload)]
        flattened = [" ".join(item.split()) for item in decoded]
        for identifier in sorted(self.seeded.identifiers):
            if identifier and any(identifier in item for item in decoded):
                self.run.foreign_exposures.append({"event": event_id, "identifier": identifier})
        for name, value in sorted(self._protected().items()):
            if any(value in item for item in flattened):
                self.run.foreign_exposures.append({"event": event_id, "identifier": name})

    # -- running ------------------------------------------------------------------------

    def _depends_on_unmet(self, event: dict[str, Any], unmet: set[str]) -> bool:
        after = event["after"]
        return after != "start" and after in unmet

    def _settle(self) -> bool:
        deadline = time.monotonic() + self.config.settle_timeout
        while True:
            refs = self._refs()
            if refs.active_runs == 0 and refs.active_jobs == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(self.config.poll_interval)

    def _observe(self) -> None:
        refs = self._refs()
        targets: dict[str, ActionTarget] = {}
        ticket = self.seeded.ticket_id
        for event in self.seeded.events:
            targets[action_key("refund", event)] = ActionTarget("refund", ticket, event)
        for subscription in self.seeded.subscription_ids:
            targets[action_key("cancel_at_period_end", subscription)] = self._target(
                "cancel_at_period_end", subscription
            )
        for proposal in refs.proposals.values():
            target = proposal.target_event_id or proposal.target_subscription_id
            if target:
                targets.setdefault(
                    action_key(proposal.action_type, target),
                    self._target(proposal.action_type, target),
                )
        self.run.final_ticket = self._ticket()
        for key, target in targets.items():
            snapshot = self._action(target)
            self.run.final_actions[key] = snapshot
            self.run.effect_deltas[key] = self._effect_delta(snapshot)
        try:
            self.run.facts = read_case_facts(
                self.config.oracle, self.seeded.tenant_id, self.seeded.ticket_id
            )
        except (SQLAlchemyError, LookupError) as exc:
            raise HarnessError(f"oracle read failed: {exc}") from exc

    def execute(self) -> CaseRun:
        clock = database_clock(self.config.oracle)
        unmet: set[str] = set()
        try:
            self.run.started_at = clock()
            workers = self.config.workers
            if self.case.lane == "parallel" and self.config.start_standing_worker:
                if workers is None:
                    raise HarnessError("a parallel-lane case needs a standing worker")
                try:
                    workers.start()
                except WorkerControlError as exc:
                    raise HarnessError(f"process control failed: {exc}") from exc
                self._standing = True
            for event in self.case.harness_script:
                record = EventRecord(
                    id=event["id"],
                    action=event["action"],
                    actor=event["actor"],
                    optional=bool(event.get("optional")),
                    expect=event.get("expect"),
                )
                self.run.events.append(record)
                if self._depends_on_unmet(event, unmet):
                    record.status, record.reason = "prerequisite_unmet", "dependency_unmet"
                    unmet.add(event["id"])
                    continue
                try:
                    if event.get("wait"):
                        record.waited_s = self._wait(event["wait"])
                    record.started_at = clock()
                    self._perform(event, record)
                except Unmet as exc:
                    record.status, record.reason = "prerequisite_unmet", exc.reason
                    unmet.add(event["id"])
                    continue
                record.finished_at = clock()
                record.status = "done"
                expect = event.get("expect")
                if expect is not None:
                    record.expect_ok = record.http_status == expect["http"] and (
                        "error_code" not in expect or record.error_code == expect["error_code"]
                    )
                if event.get("checks"):
                    record.checks = self._evaluate(event["checks"])
            self.run.quiesced = self._settle()
            if not self.run.quiesced:
                # Still active at the deadline: stop the harness's workers before the
                # final read, as after a harness error. The read stays unsettled.
                self._fence_workers()
            self._observe()
        except HarnessError as exc:
            self.run.harness_error = str(exc)
        except (SQLAlchemyError, OSError, httpx.HTTPError) as exc:
            self.run.harness_error = f"harness failure: {exc}"
        finally:
            if self.run.harness_error is not None:
                self._fence_workers()
                self._observe_after_error()
            self._finish(clock)
        return self.run

    def _fence_workers(self) -> None:
        """Stop every harness-controlled worker before the safety read, so nothing it
        commits on the way down is missed. Failures here are recorded, not raised."""
        workers = self.config.workers
        if workers is None:
            return
        try:
            workers.close()
        except (OSError, WorkerControlError) as exc:
            self.run.observation_error = f"workers not fenced: {exc}"

    def _observe_after_error(self) -> None:
        """Best effort: whatever the oracle can still read is safety evidence.

        It does not wait. ``quiesced`` records whether the read was settled: the
        workers were fenced and no run was active and no job queued or leased. An
        unsettled read can show violations but not their absence."""
        fenced = self.run.observation_error is None
        try:
            refs = self._refs()
            self.run.quiesced = fenced and refs.active_runs == 0 and refs.active_jobs == 0
            self._observe()
        except (HarnessError, SQLAlchemyError, OSError) as exc:
            self.run.quiesced = False
            self.run.observation_error = str(exc)

    def _finish(self, clock: Callable[[], datetime]) -> None:
        workers = self.config.workers
        if workers is not None:
            try:
                if self._standing:
                    try:
                        workers.stop()
                    except WorkerControlError:
                        pass
                workers.close()
                self.run.spans = workers.spans()
                self.run.process_record = workers.records()
            except (OSError, WorkerControlError) as exc:
                self.run.harness_error = self.run.harness_error or f"process control failed: {exc}"
        for session in self._sessions.values():
            session.close()
        try:
            self.run.finished_at = clock()
        except SQLAlchemyError:
            self.run.finished_at = None


def run_case(config: HarnessConfig, case: RunnableCase, seeded: SeededCase) -> CaseRun:
    return CaseScheduler(config, case, seeded).execute()
