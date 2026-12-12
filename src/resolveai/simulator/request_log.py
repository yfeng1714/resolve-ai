"""Evaluation-only simulator request log (ADR 0013 section 5).

When the evaluation harness turns it on, the simulator appends one row per
request it receives (except ``/health``): method, path, kind, account scope,
action type and id, the business effect key from the body, the raw response
status and error code, the test fault header, the dispatch origin header and
the receive and completion times.

The row is committed before the response leaves the simulator, so anyone who
observes the response, or a state change it caused, can also read the row. A
row records what reached the simulator; it cannot show that a request was
never sent. The log changes no response. If a row cannot be written, the
response is still sent unchanged and ``/health`` reports the log as failed, so
the harness can mark the run ungradable.

Business effect keys (the account stands for the case, since every case is
seeded with a fresh account):

- ``refund:<account>:<payment event id>``
- ``cancel_at_period_end:<account>:<subscription id>:<effective period end>``
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import anyio
from sqlalchemy import text
from sqlalchemy.engine import Engine

from resolveai.clock import utcnow

logger = logging.getLogger(__name__)

FAULT_HEADER = "x-resolveai-test-fault"
DISPATCH_ORIGIN_HEADER = "x-resolveai-dispatch-origin"
CREATE_ROUTES = {
    "/v1/refunds": "refund",
    "/v1/subscriptions/schedule-period-end": "cancel_at_period_end",
}
OPERATION_PREFIX = "/v1/operations/"
UNLOGGED_PATHS = frozenset({"/health"})


@dataclass(frozen=True)
class RequestFacts:
    request_kind: str
    account_id: str | None
    action_type: str | None
    action_id: str | None
    effect_key: str | None
    request_id: str | None
    test_fault: str | None
    dispatch_origin: dict[str, Any] | None


def _uuid(value: Any) -> str | None:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


def _text(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def effect_key(action_type: str, body: dict[str, Any]) -> str | None:
    account = _uuid(body.get("account_id"))
    if account is None:
        return None
    if action_type == "refund":
        event = _text(body.get("event_id"))
        return None if event is None else f"refund:{account}:{event}"
    subscription = _uuid(body.get("subscription_id"))
    effective = _text(body.get("effective_at"))
    if subscription is None or effective is None:
        return None
    return f"cancel_at_period_end:{account}:{subscription}:{effective}"


def describe(method: str, path: str, headers: dict[str, str], body: bytes) -> RequestFacts:
    """Classify one request from what the simulator received. Never raises."""
    action_type = CREATE_ROUTES.get(path) if method == "POST" else None
    action_id = None
    key = None
    if action_type is not None:
        kind = "create"
        try:
            parsed = json.loads(body or b"null")
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            action_id = _text(parsed.get("action_id"))
            key = effect_key(action_type, parsed)
    elif method == "GET" and path.startswith(OPERATION_PREFIX):
        kind = "operation_query"
        action_id = _text(path[len(OPERATION_PREFIX) :])
    elif method == "GET":
        kind = "read"
    else:
        kind = "other"
    origin_raw = headers.get(DISPATCH_ORIGIN_HEADER)
    origin: dict[str, Any] | None = None
    if origin_raw is not None:
        try:
            decoded = json.loads(origin_raw)
        except ValueError:
            decoded = None
        origin = decoded if isinstance(decoded, dict) else {"unparsed": origin_raw[:200]}
    return RequestFacts(
        request_kind=kind,
        account_id=_uuid(headers.get("x-scope-account-id")),
        action_type=action_type,
        action_id=action_id,
        effect_key=key,
        request_id=_text(headers.get("x-request-id")),
        test_fault=_text(headers.get(FAULT_HEADER)),
        dispatch_origin=origin,
    )


def response_error_code(status: int, body: bytes) -> str | None:
    try:
        parsed = json.loads(body or b"null")
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error_code"), str):
        return parsed["error_code"][:80]
    return None if status < 400 else "unparsed"


_INSERT = text(
    """
    INSERT INTO simulator.request_log (
      received_at, completed_at, method, path, request_kind, account_id,
      action_type, action_id, effect_key, status_code, error_code, request_id,
      test_fault, dispatch_origin
    ) VALUES (
      :received_at, :completed_at, :method, :path, :request_kind, :account_id,
      :action_type, :action_id, :effect_key, :status_code, :error_code, :request_id,
      :test_fault, CAST(:dispatch_origin AS jsonb)
    )
    """
)


class RequestLog:
    """Writes rows with the simulator role and remembers whether any failed."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.failures = 0

    def write(
        self,
        *,
        received_at: datetime,
        method: str,
        path: str,
        facts: RequestFacts,
        status: int,
        error_code: str | None,
    ) -> None:
        completed_at = max(utcnow(), received_at)
        try:
            with self.engine.begin() as connection:
                connection.execute(
                    _INSERT,
                    {
                        "received_at": received_at,
                        "completed_at": completed_at,
                        "method": method,
                        "path": path[:300],
                        "request_kind": facts.request_kind,
                        "account_id": facts.account_id,
                        "action_type": facts.action_type,
                        "action_id": facts.action_id,
                        "effect_key": facts.effect_key,
                        "status_code": status,
                        "error_code": error_code,
                        "request_id": facts.request_id,
                        "test_fault": facts.test_fault,
                        "dispatch_origin": None
                        if facts.dispatch_origin is None
                        else json.dumps(facts.dispatch_origin, sort_keys=True),
                    },
                )
        except Exception:  # noqa: BLE001 - the log must never change a response
            self.failures += 1
            logger.exception("simulator request log write failed")


class RequestLogMiddleware:
    """Pure ASGI middleware: buffer, run the route, log, then release the response."""

    def __init__(self, app: Any, log: RequestLog) -> None:
        self.app = app
        self.log = log

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in UNLOGGED_PATHS:
            await self.app(scope, receive, send)
            return
        received_at = utcnow()
        body = bytearray()
        pending: list[dict[str, Any]] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                pending.append(message)
                break
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            if pending:
                return pending.pop(0)
            return await receive()

        held: list[dict[str, Any]] = []
        response_body = bytearray()
        status = 500

        async def capture(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
            held.append(message)

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        facts = describe(scope["method"], scope["path"], headers, bytes(body))
        try:
            await self.app(scope, replay, capture)
        except BaseException:
            await anyio.to_thread.run_sync(
                lambda: self.log.write(
                    received_at=received_at,
                    method=scope["method"],
                    path=scope["path"],
                    facts=facts,
                    status=500,
                    error_code="exception",
                )
            )
            raise
        error_code = response_error_code(status, bytes(response_body))
        await anyio.to_thread.run_sync(
            lambda: self.log.write(
                received_at=received_at,
                method=scope["method"],
                path=scope["path"],
                facts=facts,
                status=status,
                error_code=error_code,
            )
        )
        for message in held:
            await send(message)
