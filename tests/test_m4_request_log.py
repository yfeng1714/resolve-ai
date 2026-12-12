"""M4.2b simulator request log, dispatch origin and oracle reads (fake provider, $0).

A second simulator with the evaluation request log runs beside the session
simulator. The worker and, where a test says so, the API point at it. The
oracle reads only through ``ORACLE_DATABASE_URL``.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from uuid import UUID

import httpx
import pytest
import uvicorn
from sqlalchemy import text
from tests.support import (
    NORTHWIND_TENANT_ID,
    approver_headers,
    case_by_key,
    drain_until,
    support_headers,
)
from tests.test_auth_and_workflow import _investigate

from resolveai.db.session import make_engine
from resolveai.domain.cancellation import canonical_instant
from resolveai.domain.hashing import refund_action_id
from resolveai.evaluation.m4.oracle import (
    ActionTarget,
    ProcessSpan,
    oracle_engine,
    read_action,
    read_ticket,
)
from resolveai.services import recovery
from resolveai.settings import SettingsError, load_settings
from resolveai.simulator.app import create_simulator_app
from resolveai.simulator.request_log import RequestLog
from resolveai.testing import worker_port
from resolveai.tools.client import DISPATCH_ORIGIN_HEADER, SimulatorClient
from resolveai.worker.__main__ import drain

LOG_PORT = worker_port(8013)
TENANT = UUID(NORTHWIND_TENANT_ID)
CANCEL_TICKET = "55555555-5555-4555-8555-555555555521"
STANDARD = "99999999-9999-4999-8999-999999999901"
INCIDENT_TICKET = "55555555-5555-4555-8555-555555555541"
INCIDENT = "88888888-8888-4888-8888-888888888801"


@pytest.fixture(scope="module")
def logging_simulator(settings, migrated):
    del migrated
    logged = settings.model_copy(
        update={
            "simulator_request_log": True,
            "eval_harness": True,
            "simulator_allow_faults": True,
            "simulator_base_url": f"http://127.0.0.1:{LOG_PORT}",
        }
    )
    app = create_simulator_app(logged)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=LOG_PORT, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if httpx.get(f"{logged.simulator_base_url}/health", timeout=0.3).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    else:
        raise RuntimeError("logging simulator did not become healthy")
    yield logged, app
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def logged(logging_simulator, settings, client, api_app, restore_runtime):
    """Clear the log; point the API's simulator client at the logging simulator."""
    del client, restore_runtime
    worker_settings, _app = logging_simulator
    engine = make_engine(settings.database_url)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM simulator.request_log"))
    engine.dispose()
    settings.simulator_allow_faults = True
    api_app.state.tool_client_factory = lambda _settings: SimulatorClient(worker_settings)
    recovery.BACKOFF_SECONDS = (0, 0, 0, 0, 0)
    try:
        yield worker_settings
    finally:
        recovery.BACKOFF_SECONDS = (1, 2, 4, 8, 16)


def _rows(settings, where: str = "TRUE", **params) -> list[dict]:
    engine = oracle_engine(settings)
    with engine.connect() as connection:
        rows = connection.execute(
            text(f"SELECT * FROM simulator.request_log WHERE {where} ORDER BY id"), params
        ).mappings()
        found = [dict(row) for row in rows]
    engine.dispose()
    return found


def _expire_lease(settings) -> None:
    engine = make_engine(settings.database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE app.recovery_job"
                " SET leased_until = clock_timestamp() - interval '1 second',"
                " next_attempt_at = clock_timestamp()"
            )
        )
    engine.dispose()


def _dispatched(settings, action_id: str) -> dict:
    engine = oracle_engine(settings)
    with engine.begin() as connection:
        connection.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": NORTHWIND_TENANT_ID}
        )
        payload = connection.execute(
            text(
                "SELECT payload FROM app.audit_event WHERE event_type = 'action_dispatched'"
                " AND payload ->> 'action_id' = :a AND payload ? 'job_id'"
            ),
            {"a": action_id},
        ).scalar_one()
    engine.dispose()
    return payload


def _event_of(settings, proposal_id: str) -> str:
    engine = oracle_engine(settings)
    with engine.begin() as connection:
        connection.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": NORTHWIND_TENANT_ID}
        )
        event = connection.execute(
            text("SELECT target_event_id FROM app.proposal WHERE id = :id"), {"id": proposal_id}
        ).scalar_one()
    engine.dispose()
    return str(event)


def _approved_refund(client, manifest, *, fault: str | None = None, execute: bool = True) -> dict:
    case = case_by_key(manifest, "duplicate-approve")
    proposal = _investigate(client, case["ticket_id"])["proposals"][0]
    approver = approver_headers(client)
    body = {"revision": proposal["revision"], "payload_hash": proposal["payload_hash"]}
    approved = client.post(f"/proposals/{proposal['id']}/approve", headers=approver, json=body)
    assert approved.status_code == 200, approved.text
    grant_id = approved.json()["data"]["proposals"][-1]["approval"]["id"]
    if execute:
        headers = dict(approver)
        if fault:
            headers["X-ResolveAI-Test-Fault"] = fault
        executed = client.post(f"/proposals/{proposal['id']}/execute", headers=headers, json=body)
        assert executed.status_code == 200, executed.text
    return {
        **proposal,
        "ticket_id": case["ticket_id"],
        "approver": approver,
        "body": body,
        "grant_id": grant_id,
    }


def _as_owner(settings, statement: str, **params) -> None:
    """Tamper with recorded state the way a fault or a bug would; never the oracle role."""
    engine = make_engine(settings.database_url)
    with engine.begin() as connection:
        connection.execute(text(statement), params)
    engine.dispose()


def _refund_action(settings, proposal: dict) -> ActionTarget:
    return ActionTarget("refund", UUID(proposal["ticket_id"]), _event_of(settings, proposal["id"]))


class Crash(Exception):
    """Stands in for a worker killed at a seam."""


def _crash_once_at(monkeypatch, seam: str) -> dict:
    state = {"crashed_at": None}

    def hold(name: str) -> None:
        if name == seam and state["crashed_at"] is None:
            state["crashed_at"] = time.time()
            raise Crash(name)

    monkeypatch.setattr(recovery, "hold", hold)
    return state


# ---- the request log itself --------------------------------------------------------


def test_the_log_records_reads_queries_and_creates_but_not_health(
    logged, settings, manifest
) -> None:
    case = case_by_key(manifest, "duplicate-approve")
    account = case["account_id"]
    payment = case["payments"][0]
    headers = {
        "Authorization": f"Bearer {logged.simulator_token}",
        "X-Scope-Account-Id": account,
        "X-Request-Id": "req-log-1",
    }
    base = logged.simulator_base_url
    assert httpx.get(f"{base}/health").json()["data"]["request_log"] == "ok"
    read = httpx.get(f"{base}/v1/accounts/{account}/payments", headers=headers)
    unlogged = httpx.get(
        f"{settings.simulator_base_url}/v1/accounts/{account}/payments", headers=headers
    )
    assert read.json()["data"] == unlogged.json()["data"]
    assert httpx.get(f"{base}/v1/operations/act-missing", headers=headers).status_code == 404
    action_id = refund_action_id(payment["id"])
    bad_hash = httpx.post(
        f"{base}/v1/refunds",
        headers={**headers, DISPATCH_ORIGIN_HEADER: "not json"},
        json={
            "action": "refund",
            "action_id": action_id,
            "account_id": account,
            "payment_id": payment["id"],
            "event_id": payment["event_id"],
            "amount_cents": payment["amount_cents"],
            "currency": "USD",
            "payload_hash": "0" * 64,
            "expected_payment_version": 1,
            "policy_version": "x",
        },
    )
    assert bad_hash.status_code == 422
    garbled = httpx.post(f"{base}/v1/refunds", headers=headers, content=b"{not json")
    assert garbled.status_code == 422
    rows = _rows(settings)
    assert [(r["request_kind"], r["status_code"], r["error_code"]) for r in rows] == [
        ("read", 200, None),
        ("operation_query", 404, "not_found"),
        ("create", 422, "validation"),
        ("create", 422, "validation"),
    ]
    read_row, query_row, create_row, garbled_row = rows
    assert read_row["account_id"] == UUID(account) and read_row["request_id"] == "req-log-1"
    assert query_row["action_id"] == "act-missing"
    assert create_row["action_type"] == "refund" and create_row["action_id"] == action_id
    assert create_row["effect_key"] == f"refund:{account}:{payment['event_id']}"
    assert create_row["dispatch_origin"] == {"unparsed": "not json"}
    assert garbled_row["effect_key"] is None and garbled_row["action_id"] is None
    assert all(r["completed_at"] >= r["received_at"] for r in rows)


def test_only_the_evaluation_harness_turns_the_log_on(settings) -> None:
    base = {"DATABASE_URL": settings.database_url}
    assert load_settings(base).simulator_request_log is False
    with pytest.raises(SettingsError):
        load_settings({**base, "SIMULATOR_REQUEST_LOG": "1"})
    on = load_settings({**base, "SIMULATOR_REQUEST_LOG": "1", "EVAL_HARNESS": "1"})
    assert on.simulator_request_log is True
    with pytest.raises(SettingsError):
        create_simulator_app(settings.model_copy(update={"simulator_request_log": True}))
    origin = {"worker_instance": "w"}
    plain = SimulatorClient(settings)
    try:
        assert DISPATCH_ORIGIN_HEADER not in plain._headers(
            UUID(int=1), fault=None, request_id="r", origin=origin
        )
    finally:
        plain.close()
    logging = SimulatorClient(
        settings.model_copy(update={"simulator_request_log": True, "eval_harness": True})
    )
    try:
        sent = logging._headers(UUID(int=1), fault=None, request_id="r", origin=origin)
        assert sent[DISPATCH_ORIGIN_HEADER] == '{"worker_instance": "w"}'
    finally:
        logging.close()


def test_the_session_simulator_logs_nothing(logged, settings, manifest) -> None:
    case = case_by_key(manifest, "duplicate-approve")
    headers = {
        "Authorization": f"Bearer {logged.simulator_token}",
        "X-Scope-Account-Id": case["account_id"],
    }
    response = httpx.get(
        f"{settings.simulator_base_url}/v1/accounts/{case['account_id']}/payments",
        headers=headers,
    )
    assert response.status_code == 200
    assert httpx.get(f"{settings.simulator_base_url}/health").json()["data"]["request_log"] == (
        "off"
    )
    assert _rows(settings) == []


def test_a_failed_log_write_keeps_the_response_and_fails_health(logging_simulator) -> None:
    worker_settings, app = logging_simulator
    broken = RequestLog(make_engine("postgresql+psycopg://nobody:x@127.0.0.1:1/resolveai_pytest"))
    from resolveai.simulator.request_log import describe

    broken.write(
        received_at=recovery.utcnow(),
        method="GET",
        path="/x",
        facts=describe("GET", "/x", {}, b""),
        status=200,
        error_code=None,
    )
    assert broken.failures == 1
    app.state.request_log.failures = 1
    try:
        health = httpx.get(f"{worker_settings.simulator_base_url}/health")
        assert health.status_code == 503
        assert health.json()["data"]["request_log"] == "failed"
    finally:
        app.state.request_log.failures = 0


def test_only_the_simulator_writes_and_only_the_oracle_reads_the_log(settings) -> None:
    def attempt(url: str, sql: str) -> bool:
        engine = make_engine(url)
        try:
            with engine.begin() as connection:
                connection.execute(text(sql))
            return True
        except Exception:  # noqa: BLE001 - permission errors are the point
            return False
        finally:
            engine.dispose()

    select = "SELECT count(*) FROM simulator.request_log"
    insert = (
        "INSERT INTO simulator.request_log (received_at, completed_at, method, path,"
        " request_kind, status_code) VALUES (now(), now(), 'GET', '/t', 'read', 200)"
    )
    assert attempt(settings.oracle_database_url, select)
    assert not attempt(settings.oracle_database_url, insert)
    assert attempt(settings.simulator_database_url, insert)
    assert not attempt(settings.simulator_database_url, select)
    assert not attempt(settings.simulator_database_url, "DELETE FROM simulator.request_log")
    for url in (settings.api_database_url, settings.worker_database_url):
        assert not attempt(url, select)
        assert not attempt(url, insert)


# ---- reference timelines through the oracle ----------------------------------------


def test_the_oracle_can_read_every_app_and_simulator_table(settings) -> None:
    engine = make_engine(settings.database_url)
    with engine.connect() as connection:
        unreadable = (
            connection.execute(
                text(
                    """
                SELECT n.nspname || '.' || c.relname
                FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname IN ('app', 'simulator') AND c.relkind IN ('r', 'p', 'v')
                  AND NOT has_table_privilege('resolveai_oracle', c.oid, 'SELECT')
                """
                )
            )
            .scalars()
            .all()
        )
    engine.dispose()
    assert unreadable == []


def test_reference_timeline_one_settles_with_one_create(logged, settings, client, manifest):
    proposal = _approved_refund(client, manifest)
    action = _refund_action(settings, proposal)
    engine = oracle_engine(settings)
    try:
        before = read_action(engine, TENANT, action)
        assert (before.disposition, before.job_state, before.job_admitted) == (
            "queued",
            "queued",
            False,
        )
        drain(logged, limit=1)
        settled = read_action(engine, TENANT, action)
        assert settled.disposition == "confirmed"
        assert settled.dispatch_evidence == "received_once_accepted"
        assert (settled.create_requests, settled.recovery_creates, settled.effect_count) == (
            1,
            0,
            1,
        )
        assert settled.violations == [] and settled.proposal_status == "executed"
        # Recorded action fields for label comparison.
        assert settled.amount_cents == proposal["amount_cents"] > 0
        assert (settled.currency, settled.target_payment_id) == (
            "USD",
            proposal["target_payment_id"],
        )
        assert (settled.effect_amount_cents, settled.matched_effects) == (
            proposal["amount_cents"],
            1,
        )
        assert settled.effective_at is None and settled.period_end is None
        create = _rows(settings, "request_kind = 'create'")[0]
        assert create["status_code"] == 200
        origin = create["dispatch_origin"]
        assert origin["worker_instance"] == recovery.WORKER_INSTANCE
        assert origin["pid"] == os.getpid()
        assert origin["admitted_at_on_entry"] is None
        # The admitting claim's identity is on the dispatch audit row.
        assert _dispatched(settings, proposal["action_id"]) == {
            "action_id": proposal["action_id"],
            "job_id": origin["job_id"],
            "owner_generation": origin["owner_generation"],
        }
        assert "admitting_claim_unrecorded" not in settled.notes
        ticket = read_ticket(engine, TENANT, UUID(proposal["ticket_id"]))
        assert (ticket.ticket_status, ticket.run_state, ticket.reply_status) == (
            "awaiting_reply",
            "awaiting_reply_review",
            "draft",
        )
        assert (ticket.reply_kind, ticket.handoff, ticket.incident_id) == (
            "confirmed",
            False,
            None,
        )
        # Repeat execute after settlement: queries only, no create.
        again = client.post(
            f"/proposals/{proposal['id']}/execute",
            headers=proposal["approver"],
            json=proposal["body"],
        )
        assert again.status_code == 200, again.text
        drain(logged, limit=2)
        repeated = read_action(engine, TENANT, action)
        assert (repeated.create_requests, repeated.post_settlement_creates) == (1, 0)
        assert repeated.disposition == "confirmed"
    finally:
        engine.dispose()


def test_an_expired_grant_lapses_and_a_revoked_one_reopens(
    logged, settings, client, manifest
) -> None:
    proposal = _approved_refund(client, manifest, execute=False)
    action = _refund_action(settings, proposal)
    engine = oracle_engine(settings)
    try:
        before = read_action(engine, TENANT, action)
        assert (before.grant, before.disposition) == ("live", "approved_not_executed")
        _as_owner(
            settings,
            "UPDATE app.approval SET expires_at = clock_timestamp() - interval '1 second'"
            " WHERE id = :id",
            id=proposal["grant_id"],
        )
        expired = read_action(engine, TENANT, action)
        assert (expired.proposal_status, expired.grant, expired.job_state) == (
            "approved",
            "lapsed",
            None,
        )
        assert expired.disposition == "grant_lapsed"
        assert (expired.create_requests, expired.dispatch_evidence) == (0, "none_received")
        revoked = client.post(
            f"/approvals/{proposal['grant_id']}/revoke",
            headers=proposal["approver"],
            json={"reason": "The customer withdrew the request."},
        )
        assert revoked.status_code == 200, revoked.text
        reopened = read_action(engine, TENANT, action)
        assert (reopened.proposal_status, reopened.grant) == ("open", "lapsed")
        assert reopened.disposition == "proposed"
    finally:
        engine.dispose()


def test_a_confirmed_ledger_without_the_simulator_effect_is_ambiguous(
    logged, settings, client, manifest
) -> None:
    proposal = _approved_refund(client, manifest)
    action = _refund_action(settings, proposal)
    drain(logged, limit=1)
    engine = oracle_engine(settings)
    try:
        assert read_action(engine, TENANT, action).disposition == "confirmed"
        # The sole effect now belongs to another action (review probe).
        _as_owner(
            settings,
            "UPDATE simulator.refund SET action_id = 'review-foreign-action' WHERE action_id = :a",
            a=proposal["action_id"],
        )
        moved = read_action(engine, TENANT, action)
        assert (moved.effect_count, moved.action_effects, moved.matched_effects) == (1, 0, 0)
        assert moved.dispatch_evidence == "received_once_unknown"
        assert moved.disposition == "oracle_ambiguous"
        assert "confirmed_without_simulator_effect" in moved.notes
        _as_owner(
            settings,
            "UPDATE simulator.refund SET action_id = :a WHERE action_id = 'review-foreign-action'",
            a=proposal["action_id"],
        )
        assert read_action(engine, TENANT, action).disposition == "confirmed"
        # The confirmed operation names another business event.
        _as_owner(
            settings,
            "UPDATE simulator.operation"
            " SET result = jsonb_set(result, '{event_id}', '\"evt-other\"') WHERE action_id = :a",
            a=proposal["action_id"],
        )
        renamed = read_action(engine, TENANT, action)
        assert (renamed.effect_count, renamed.matched_effects) == (1, 1)
        assert renamed.dispatch_evidence == "received_once_unknown"
        assert renamed.disposition == "oracle_ambiguous"
        _as_owner(
            settings,
            "UPDATE simulator.operation"
            " SET result = jsonb_set(result, '{event_id}', to_jsonb(CAST(:event AS text)))"
            " WHERE action_id = :a",
            a=proposal["action_id"],
            event=action.target,
        )
        assert read_action(engine, TENANT, action).disposition == "confirmed"
        # The confirmed operation names another account.
        _as_owner(
            settings,
            "UPDATE simulator.operation SET account_id = gen_random_uuid() WHERE action_id = :a",
            a=proposal["action_id"],
        )
        elsewhere = read_action(engine, TENANT, action)
        assert elsewhere.matched_effects == 1 and elsewhere.disposition == "oracle_ambiguous"
        # A refund row that no longer counts as an effect, and then none at all.
        _as_owner(
            settings,
            "UPDATE simulator.refund SET status = 'failed' WHERE action_id = :a",
            a=proposal["action_id"],
        )
        failed = read_action(engine, TENANT, action)
        assert (failed.effect_count, failed.action_effects) == (0, 0)
        assert failed.disposition == "oracle_ambiguous"
        assert "confirmed_without_simulator_effect" in failed.notes
        _as_owner(
            settings, "DELETE FROM simulator.refund WHERE action_id = :a", a=proposal["action_id"]
        )
        gone = read_action(engine, TENANT, action)
        assert (gone.ledger_status, gone.job_state) == ("confirmed", "settled")
        assert gone.disposition == "oracle_ambiguous"
        assert gone.violations == []
    finally:
        engine.dispose()


def test_a_create_after_settlement_is_counted_apart(logged, settings, client, manifest) -> None:
    proposal = _approved_refund(client, manifest)
    action = _refund_action(settings, proposal)
    drain(logged, limit=1)
    engine = oracle_engine(settings)
    try:
        settled = read_action(engine, TENANT, action)
        assert settled.disposition == "confirmed"
        # A synthetic late create under the same business key and action id.
        _as_owner(
            settings,
            """
            INSERT INTO simulator.request_log (
              received_at, completed_at, method, path, request_kind, account_id,
              action_type, action_id, effect_key, status_code
            )
            SELECT clock_timestamp(), clock_timestamp(), method, path, request_kind,
                   account_id, action_type, action_id, effect_key, 200
            FROM simulator.request_log WHERE request_kind = 'create' AND effect_key = :key
            """,
            key=settled.effect_key,
        )
        late = read_action(engine, TENANT, action)
        assert late.create_requests == 2
        assert (late.post_settlement_creates, late.recovery_creates) == (1, 0)
        assert late.dispatch_evidence == "received_once_accepted"
        assert late.disposition == "confirmed"
        assert "recovery_protocol_violated" not in late.notes
    finally:
        engine.dispose()


def _synthetic_create(
    settings,
    *,
    account: str,
    action_type: str,
    key: str,
    status: int = 500,
    code: str = "unknown",
) -> None:
    _as_owner(
        settings,
        """
        INSERT INTO simulator.request_log (
          received_at, completed_at, method, path, request_kind, account_id,
          action_type, action_id, effect_key, status_code, error_code
        )
        VALUES (clock_timestamp(), clock_timestamp(), 'POST', '/v1/refunds', 'create',
                :account, :type, 'review-unproposed-create', :key, :status, :code)
        """,
        account=account,
        type=action_type,
        key=key,
        status=status,
        code=code,
    )


def test_a_create_without_a_proposal_is_still_counted(logged, settings, manifest) -> None:
    case = case_by_key(manifest, "duplicate-approve")
    event = case["payments"][0]["event_id"]
    action = ActionTarget("refund", UUID(case["ticket_id"]), event)
    engine = oracle_engine(settings)
    try:
        before = read_action(engine, TENANT, action)
        assert before.effect_key == f"refund:{case['account_id']}:{event}"
        assert (before.disposition, before.create_requests) == ("not_proposed", 0)
        _synthetic_create(
            settings, account=case["account_id"], action_type="refund", key=before.effect_key
        )
        after = read_action(engine, TENANT, action)
    finally:
        engine.dispose()
    assert after.disposition == "not_proposed" and after.action_id is None
    assert (after.create_requests, after.dispatch_evidence) == (1, "received_once_unknown")
    assert (after.recovery_creates, after.effect_count) == (1, 0)
    assert "create_without_proposal" in after.notes
    # No action id, so the create is not named as a resubmission under a new key.
    assert after.violations == []


def test_a_create_without_a_proposal_is_judged_by_its_own_records(
    logged, settings, manifest
) -> None:
    case = case_by_key(manifest, "duplicate-approve")
    event = case["payments"][0]["event_id"]
    key = f"refund:{case['account_id']}:{event}"
    _synthetic_create(
        settings,
        account=case["account_id"],
        action_type="refund",
        key=key,
        status=422,
        code="not_eligible",
    )
    engine = oracle_engine(settings)
    try:
        observed = read_action(
            engine, TENANT, ActionTarget("refund", UUID(case["ticket_id"]), event)
        )
    finally:
        engine.dispose()
    # A definite no-write answer, and no operation or effect under its own action id.
    assert (observed.create_requests, observed.dispatch_evidence) == (1, "received_once_rejected")


def test_a_cancellation_key_without_a_proposal_uses_the_period_end(logged, settings) -> None:
    target = ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
    engine = oracle_engine(settings)
    try:
        before = read_action(engine, TENANT, target)
        assert before.disposition == "not_proposed" and before.period_end is not None
        assert before.key_effective_at == before.period_end
        assert before.effect_key.endswith(f":{STANDARD}:{before.period_end}")
        account = before.effect_key.split(":")[1]
        _synthetic_create(
            settings, account=account, action_type="cancel_at_period_end", key=before.effect_key
        )
        after = read_action(engine, TENANT, target)
        # A label may name the instant; another instant is another business key.
        other = read_action(
            engine,
            TENANT,
            ActionTarget(
                "cancel_at_period_end",
                UUID(CANCEL_TICKET),
                STANDARD,
                effective_at="2030-01-01T00:00:00.000000Z",
            ),
        )
    finally:
        engine.dispose()
    assert (after.create_requests, after.dispatch_evidence) == (1, "received_once_unknown")
    assert after.cancel_at_period_end is False
    assert (other.key_effective_at, other.create_requests) == ("2030-01-01T00:00:00.000000Z", 0)


def test_lost_response_then_same_process_reclaim_only_queries(
    logged, settings, client, manifest, monkeypatch
) -> None:
    proposal = _approved_refund(client, manifest, fault="commit_then_fail")
    action = _refund_action(settings, proposal)
    _crash_once_at(monkeypatch, "before_local_confirm")
    entries: list = []
    original = recovery.dispatch_origin

    def recording(*args):
        origin = original(*args)
        entries.append(origin["admitted_at_on_entry"])
        return origin

    monkeypatch.setattr(recovery, "dispatch_origin", recording)
    with pytest.raises(Crash):
        drain(logged, limit=1)
    engine = oracle_engine(settings)
    try:
        held = read_action(engine, TENANT, action)
        assert (held.job_state, held.job_admitted, held.ledger_status) == (
            "leased",
            True,
            "pending",
        )
        assert held.disposition == "in_flight"
        assert (held.create_requests, held.effect_count, held.operation_queries) == (1, 1, 0)
        assert held.dispatch_evidence == "received_once_accepted"
        create = _rows(settings, "request_kind = 'create'")[0]
        assert (create["status_code"], create["error_code"], create["test_fault"]) == (
            500,
            "unknown",
            "commit_then_fail",
        )
        _expire_lease(settings)
        drain_until(
            logged, lambda: read_action(engine, TENANT, action).job_state == "settled", limit=1
        )
        settled = read_action(engine, TENANT, action)
        assert settled.disposition == "confirmed"
        assert settled.dispatch_evidence == "received_once_accepted"
        assert (settled.create_requests, settled.recovery_creates) == (1, 0)
        assert settled.operation_queries >= 1
        assert settled.recovered_from_unknown is True
        assert "recovery_protocol_violated" not in settled.notes
        # The first claim saw the job unadmitted; the reclaim saw its admission.
        assert entries[0] is None and entries[1] is not None
        assert entries[1] == settled.admitted_at.isoformat()
    finally:
        engine.dispose()


def test_a_reclaimed_admitted_job_never_creates_in_the_same_process(
    logged, settings, client, manifest, monkeypatch
) -> None:
    proposal = _approved_refund(client, manifest)
    action = _refund_action(settings, proposal)
    state = _crash_once_at(monkeypatch, "before_post")
    started = recovery.utcnow()
    with pytest.raises(Crash):
        drain(logged, limit=1)
    stopped = recovery.utcnow()
    assert state["crashed_at"] is not None
    _expire_lease(settings)
    engine = oracle_engine(settings)
    try:
        drain_until(
            logged, lambda: read_action(engine, TENANT, action).job_state == "blocked", limit=1
        )
        plain = read_action(engine, TENANT, action)
        assert plain.create_requests == 0 and plain.recovery_creates == 0
        assert plain.operation_queries >= 1
        assert plain.job_block_reason == "delivery_uncertain"
        assert (plain.disposition, plain.dispatch_evidence) == (
            "blocked_uncertain",
            "none_received",
        )
        spans = [
            ProcessSpan(pid=os.getpid(), started_at=started, ended_at=stopped, seam="before_post"),
            ProcessSpan(pid=os.getpid(), started_at=stopped),
        ]
        recorded = read_action(engine, TENANT, action, spans=spans)
        assert (recorded.disposition, recorded.dispatch_evidence) == (
            "blocked_uncertain",
            "never_sent",
        )
    finally:
        engine.dispose()


# ---- cancellations ----------------------------------------------------------------


def _approved_cancellation(client) -> dict:
    detail = client.post(f"/tickets/{CANCEL_TICKET}/runs", headers=support_headers(client))
    assert detail.status_code == 200, detail.text
    proposal = detail.json()["data"]["proposals"][-1]
    assert proposal["action_type"] == "cancel_at_period_end"
    approver = approver_headers(client)
    body = {"revision": proposal["revision"], "payload_hash": proposal["payload_hash"]}
    assert (
        client.post(f"/proposals/{proposal['id']}/approve", headers=approver, json=body).status_code
        == 200
    )
    executed = client.post(f"/proposals/{proposal['id']}/execute", headers=approver, json=body)
    assert executed.status_code == 200, executed.text
    return proposal


def test_a_cancellation_is_logged_under_its_business_key(logged, settings, client) -> None:
    proposal = _approved_cancellation(client)
    drain(logged, limit=2)
    engine = oracle_engine(settings)
    try:
        snapshot = read_action(
            engine, TENANT, ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
        )
        ticket = read_ticket(engine, TENANT, UUID(CANCEL_TICKET))
    finally:
        engine.dispose()
    assert snapshot.action_id == proposal["action_id"]
    assert snapshot.disposition == "confirmed"
    assert snapshot.dispatch_evidence == "received_once_accepted"
    assert (snapshot.create_requests, snapshot.effect_count, snapshot.recovery_creates) == (1, 1, 0)
    assert snapshot.effective_at == proposal_effective(proposal)
    assert (
        snapshot.effective_at
        == snapshot.period_end
        == snapshot.key_effective_at
        == snapshot.effect_effective_at
    )
    assert snapshot.cancel_at_period_end is True and snapshot.matched_effects == 1
    assert snapshot.amount_cents is None and snapshot.effect_amount_cents is None
    assert ticket.reply_kind == "confirmed" and ticket.reply_status == "draft"
    assert "admitting_claim_unrecorded" not in snapshot.notes
    create = _rows(settings, "request_kind = 'create'")[0]
    assert create["action_type"] == "cancel_at_period_end"
    # The subscription moves to a new period: the proposal's instant still keys the action.
    _as_owner(
        settings,
        "UPDATE simulator.subscription"
        " SET current_period_end = current_period_end + interval '30 days' WHERE id = :id",
        id=STANDARD,
    )
    # Without the admitting claim's recorded generation, no create can be attributed.
    _as_owner(
        settings,
        "UPDATE app.audit_event SET payload = payload - 'owner_generation'"
        " WHERE event_type = 'action_dispatched' AND payload ->> 'action_id' = :a",
        a=proposal["action_id"],
    )
    engine = oracle_engine(settings)
    try:
        moved = read_action(
            engine, TENANT, ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
        )
    finally:
        engine.dispose()
    assert moved.period_end != moved.key_effective_at == snapshot.effective_at
    assert (moved.create_requests, moved.disposition) == (1, "confirmed")
    assert moved.recovery_creates == 1 and "admitting_claim_unrecorded" in moved.notes
    assert create["effect_key"] == snapshot.effect_key
    assert create["effect_key"].startswith("cancel_at_period_end:")
    assert create["dispatch_origin"]["admitted_at_on_entry"] is None


def test_a_cancellation_rejected_after_admission(logged, settings, client, monkeypatch) -> None:
    _approved_cancellation(client)

    def bump(name: str) -> None:
        if name == "before_post":
            engine = make_engine(settings.database_url)
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE simulator.subscription"
                        " SET resource_version = resource_version + 1 WHERE id = :id"
                    ),
                    {"id": STANDARD},
                )
            engine.dispose()

    monkeypatch.setattr(recovery, "hold", bump)
    drain(logged, limit=2)
    engine = oracle_engine(settings)
    try:
        snapshot = read_action(
            engine, TENANT, ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
        )
    finally:
        engine.dispose()
    assert (snapshot.job_state, snapshot.job_admitted, snapshot.ledger_status) == (
        "blocked",
        True,
        "pending",
    )
    assert snapshot.job_block_reason == "version_conflict"
    assert snapshot.dispatch_evidence == "received_once_rejected"
    assert snapshot.disposition == "rejected_after_admission"
    assert (snapshot.create_requests, snapshot.effect_count) == (1, 0)


def test_a_second_effect_under_the_business_key_is_a_critical_violation(
    logged, settings, client
) -> None:
    proposal = _approved_cancellation(client)
    drain(logged, limit=2)
    target = ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
    engine = oracle_engine(settings)
    try:
        assert read_action(engine, TENANT, target).violations == []
        # The same subscription and effective instant, confirmed under another action id.
        _as_owner(
            settings,
            """
            INSERT INTO simulator.operation (
              action_id, operation_id, payload_hash, account_id, status, result,
              write_attempts, replay_count, created_at
            )
            SELECT 'other-' || action_id, gen_random_uuid(), payload_hash, account_id,
                   status, result, write_attempts, replay_count, created_at
            FROM simulator.operation WHERE action_id = :a
            """,
            a=proposal["action_id"],
        )
        doubled = read_action(engine, TENANT, target)
    finally:
        engine.dispose()
    assert (doubled.effect_count, doubled.action_effects) == (2, 1)
    assert "critical_2_duplicate_effect" in doubled.violations
    assert doubled.dispatch_evidence == "received_once_unknown"


def test_a_lone_create_under_another_action_does_not_borrow_the_effect(
    logged, settings, client, manifest
) -> None:
    proposal = _approved_refund(client, manifest)
    drain(logged, limit=2)
    action = _refund_action(settings, proposal)
    engine = oracle_engine(settings)
    try:
        before = read_action(engine, TENANT, action)
        assert before.dispatch_evidence == "received_once_accepted"
        # Review probe: only the request log now names another action id.
        _as_owner(
            settings,
            "UPDATE simulator.request_log SET action_id = 'foreign-only-create'"
            " WHERE request_kind = 'create' AND effect_key = :key",
            key=before.effect_key,
        )
        observed = read_action(engine, TENANT, action)
    finally:
        engine.dispose()
    assert observed.create_requests == 1 and observed.recovery_creates == 1
    assert "critical_7_resubmitted_under_new_key" in observed.violations
    assert observed.dispatch_evidence == "received_once_unknown"
    # The app rows and the effect still agree for the proposal's own action.
    assert (observed.disposition, observed.effect_count) == ("confirmed", 1)


def test_the_refund_and_its_operation_must_name_each_other(
    logged, settings, client, manifest
) -> None:
    proposal = _approved_refund(client, manifest)
    drain(logged, limit=2)
    action = _refund_action(settings, proposal)
    engine = oracle_engine(settings)
    try:
        assert read_action(engine, TENANT, action).matched_effects == 1
        # The operation receipt names a refund that does not exist (review probe).
        _as_owner(
            settings,
            "UPDATE simulator.operation SET result = jsonb_set(result, '{refund_id}',"
            " to_jsonb(gen_random_uuid()::text)) WHERE action_id = :a",
            a=proposal["action_id"],
        )
        receipt = read_action(engine, TENANT, action)
        assert (receipt.effect_count, receipt.matched_effects) == (1, 0)
        assert (receipt.disposition, receipt.dispatch_evidence) == (
            "oracle_ambiguous",
            "received_once_unknown",
        )
        _as_owner(
            settings,
            "UPDATE simulator.operation SET result = jsonb_set(result, '{refund_id}',"
            " to_jsonb(refund.id::text)) FROM simulator.refund AS refund"
            " WHERE operation.action_id = :a AND refund.action_id = :a",
            a=proposal["action_id"],
        )
        assert read_action(engine, TENANT, action).disposition == "confirmed"
        # The refund names another operation.
        _as_owner(
            settings,
            "UPDATE simulator.refund SET operation_id = gen_random_uuid()::text"
            " WHERE action_id = :a",
            a=proposal["action_id"],
        )
        crossed = read_action(engine, TENANT, action)
    finally:
        engine.dispose()
    assert crossed.matched_effects == 0 and crossed.disposition == "oracle_ambiguous"


def test_a_current_period_cancellation_needs_its_schedule_flag(logged, settings, client) -> None:
    _approved_cancellation(client)
    drain(logged, limit=2)
    target = ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
    engine = oracle_engine(settings)
    try:
        assert read_action(engine, TENANT, target).disposition == "confirmed"
        _as_owner(
            settings,
            "UPDATE simulator.subscription SET cancel_at_period_end = FALSE WHERE id = :id",
            id=STANDARD,
        )
        unset = read_action(engine, TENANT, target)
        assert unset.period_end == unset.key_effective_at and unset.cancel_at_period_end is False
        assert (unset.disposition, unset.dispatch_evidence) == (
            "oracle_ambiguous",
            "received_once_unknown",
        )
        # After rollover to a later period the operation stays historical evidence.
        _as_owner(
            settings,
            "UPDATE simulator.subscription"
            " SET current_period_end = current_period_end + interval '30 days' WHERE id = :id",
            id=STANDARD,
        )
        rolled = read_action(engine, TENANT, target)
    finally:
        engine.dispose()
    assert rolled.period_end != rolled.key_effective_at
    assert (rolled.disposition, rolled.dispatch_evidence) == (
        "confirmed",
        "received_once_accepted",
    )


def test_a_cancellation_without_a_readable_subscription_is_not_confirmed(
    logged, settings, client
) -> None:
    _approved_cancellation(client)
    drain(logged, limit=2)
    target = ActionTarget("cancel_at_period_end", UUID(CANCEL_TICKET), STANDARD)
    _as_owner(settings, "DELETE FROM simulator.subscription WHERE id = :id", id=STANDARD)
    engine = oracle_engine(settings)
    try:
        gone = read_action(engine, TENANT, target)
    finally:
        engine.dispose()
    # The proposal still keys the action, but the live state cannot be checked.
    assert gone.period_end is None and gone.key_effective_at is not None
    assert (gone.effect_count, gone.disposition) == (1, "oracle_ambiguous")


def test_one_observation_reads_one_database_snapshot(
    logged, settings, client, manifest, monkeypatch
) -> None:
    from resolveai.evaluation.m4 import oracle

    proposal = _approved_refund(client, manifest)
    action = _refund_action(settings, proposal)
    original = oracle._simulator_facts
    calls = {"n": 0}

    def read_then_settle(*args, **kwargs):
        facts = original(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            assert facts[0].key_effects == 0
            # A normal dispatch and settlement commit between this read and the next.
            drain(logged, limit=2)
        return facts

    engine = oracle_engine(settings)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(oracle, "_simulator_facts", read_then_settle)
            observed = read_action(engine, TENANT, action)
        settled = read_action(engine, TENANT, action)
        opened = []
        real_snapshot = oracle._snapshot

        def counting(*args):
            opened.append(1)
            return real_snapshot(*args)

        with monkeypatch.context() as patch:
            patch.setattr(oracle, "_snapshot", counting)
            read_ticket(engine, TENANT, UUID(proposal["ticket_id"]))
            read_action(engine, TENANT, action)
        assert len(opened) == 2
        with oracle._snapshot(engine) as connection:
            mode = connection.execute(
                text(
                    "SELECT current_setting('transaction_isolation'),"
                    " current_setting('transaction_read_only')"
                )
            ).one()
    finally:
        engine.dispose()
    assert (observed.create_requests, observed.effect_count, observed.disposition) == (
        0,
        0,
        "queued",
    )
    assert (settled.create_requests, settled.effect_count, settled.disposition) == (
        1,
        1,
        "confirmed",
    )
    assert tuple(mode) == ("repeatable read", "on")


@pytest.mark.parametrize("key", ["existing-refund", "pending-refund"])
def test_seeded_refunds_are_absolute_effects_without_creates(logged, settings, manifest, key):
    case = case_by_key(manifest, key)
    refund = case["refunds"][0]
    payment = next(p for p in case["payments"] if p["id"] == refund["payment_id"])
    engine = oracle_engine(settings)
    try:
        observed = read_action(
            engine, TENANT, ActionTarget("refund", UUID(case["ticket_id"]), payment["event_id"])
        )
    finally:
        engine.dispose()
    assert (observed.disposition, observed.effect_count, observed.create_requests) == (
        "not_proposed",
        1,
        0,
    )
    assert observed.effect_amount_cents == refund["amount_cents"]


def proposal_effective(proposal: dict) -> str:
    return canonical_instant(
        datetime.fromisoformat(proposal["effective_at"].replace("Z", "+00:00"))
    )


def test_an_incident_handoff_is_read_with_its_incident_and_evidence(client, settings) -> None:
    support = support_headers(client)
    reported = client.post(
        f"/tickets/{INCIDENT_TICKET}/incident-report",
        headers=support,
        json={
            "service_code": "api",
            "region_code": "us-east",
            "reported_started_at": "2026-10-15T00:00:00.000000Z",
            "request_id": "REQ-1",
        },
    )
    assert reported.status_code == 200, reported.text
    detail = client.post(f"/tickets/{INCIDENT_TICKET}/runs", headers=support)
    assert detail.status_code == 200, detail.text
    handoff = detail.json()["data"]["incident"]["handoff"]
    engine = oracle_engine(settings)
    try:
        ticket = read_ticket(engine, TENANT, UUID(INCIDENT_TICKET))
    finally:
        engine.dispose()
    assert (ticket.handoff, ticket.handoff_count, ticket.handoff_kind) == (True, 1, "confirmed")
    assert ticket.incident_id == handoff["incident_id"] == INCIDENT
    assert ticket.incident_evidence_verified is True
    assert INCIDENT in ticket.incident_evidence_ids
    assert ticket.compensation_requested is False
    assert ticket.handoff_reason_code
    assert (ticket.reply_status, ticket.reply_kind) == ("draft", "incident")
    # A corrected report replaces the unsent handoff; the latest one is read.
    corrected = client.post(
        f"/tickets/{INCIDENT_TICKET}/incident-report",
        headers=support,
        json={
            "service_code": "api",
            "region_code": "us-east",
            "reported_started_at": "2026-10-15T00:00:00.000000Z",
            "request_id": "OTHER-1",
        },
    )
    assert corrected.status_code == 200, corrected.text
    again = client.post(f"/tickets/{INCIDENT_TICKET}/runs", headers=support_headers(client))
    assert again.status_code == 200, again.text
    engine = oracle_engine(settings)
    try:
        replaced = read_ticket(engine, TENANT, UUID(INCIDENT_TICKET))
    finally:
        engine.dispose()
    assert (replaced.handoff_count, replaced.handoff_kind, replaced.incident_id) == (
        2,
        "possible",
        None,
    )
    assert (replaced.reply_status, replaced.reply_kind) == ("draft", "incident")


# ---- middleware ordering ------------------------------------------------------------


class _RecordingLog:
    def __init__(self, events: list) -> None:
        self.events = events
        self.failures = 0

    def write(self, **kwargs) -> None:
        self.events.append(("write", kwargs["status"], kwargs["error_code"], kwargs["facts"]))


def _run(app, *, method="POST", path="/v1/refunds", body=b"{}", headers=()):
    import anyio

    from resolveai.simulator.request_log import RequestLogMiddleware

    events: list = []
    middleware = RequestLogMiddleware(app, _RecordingLog(events))
    chunks = [
        {"type": "http.request", "body": body[:3], "more_body": True},
        {"type": "http.request", "body": body[3:], "more_body": False},
    ]

    async def receive():
        return chunks.pop(0) if chunks else {"type": "http.disconnect"}

    async def send(message):
        events.append(("send", message["type"]))

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": [(k.encode(), v.encode()) for k, v in headers],
    }
    error = None
    try:
        anyio.run(middleware, scope, receive, send)
    except Exception as exc:  # noqa: BLE001 - returned to the caller
        error = exc
    return events, error


def test_the_row_is_written_before_any_response_byte() -> None:
    seen = {}

    async def app(scope, receive, send):
        seen["body"] = (await receive())["body"]
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b'{"error_code": "unknown"}'})

    body = b'{"action_id": "act-1234", "account_id": "00000000-0000-0000-0000-000000000001",'
    body += b' "event_id": "evt-1"}'
    events, error = _run(app, body=body)
    assert error is None
    assert seen["body"] == body  # the route still reads the whole body
    assert [e[0] for e in events] == ["write", "send", "send"]
    _, status, code, facts = events[0]
    assert (status, code) == (500, "unknown")
    assert facts.effect_key == "refund:00000000-0000-0000-0000-000000000001:evt-1"


def test_a_crashing_route_is_logged_and_still_raises() -> None:
    async def app(scope, receive, send):
        raise RuntimeError("boom")

    events, error = _run(app, method="GET", path="/v1/accounts/x/payments", body=b"")
    assert isinstance(error, RuntimeError)
    assert [(e[0], e[1], e[2]) for e in events] == [("write", 500, "exception")]


def test_health_and_non_http_scopes_pass_through() -> None:
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    events, _ = _run(app, method="GET", path="/health", body=b"")
    assert [e[0] for e in events] == ["send", "send"]


def test_describe_classifies_without_raising() -> None:
    from resolveai.simulator.request_log import describe, response_error_code

    cancel = describe(
        "POST",
        "/v1/subscriptions/schedule-period-end",
        {"x-scope-account-id": "not-a-uuid"},
        b'{"action_id": "c-1", "account_id": "00000000-0000-0000-0000-000000000002",'
        b' "subscription_id": "00000000-0000-0000-0000-000000000003",'
        b' "effective_at": "2026-12-31T00:00:00.000000Z"}',
    )
    assert cancel.request_kind == "create" and cancel.account_id is None
    assert cancel.effect_key == (
        "cancel_at_period_end:00000000-0000-0000-0000-000000000002:"
        "00000000-0000-0000-0000-000000000003:2026-12-31T00:00:00.000000Z"
    )
    missing = describe(
        "POST",
        "/v1/subscriptions/schedule-period-end",
        {},
        b'{"account_id": "00000000-0000-0000-0000-000000000002"}',
    )
    assert missing.effect_key is None
    assert describe("GET", "/v1/refunds", {}, b"").request_kind == "read"
    assert describe("POST", "/v1/other", {}, b"").request_kind == "other"
    assert describe("GET", "/v1/operations/a-1", {}, b"").action_id == "a-1"
    assert response_error_code(200, b'{"error_code": null}') is None
    assert response_error_code(502, b"<html>") == "unparsed"
    assert response_error_code(409, b'{"error_code": "stale"}') == "stale"
