import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from resolveai.agent.provider import FakeProvider
from resolveai.agent.runner import InvestigationRunner
from resolveai.api.present import ticket_detail, ticket_summary
from resolveai.api.security import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    Actor,
    Principal,
    actor_from_cookie,
    authenticate,
    require_write_guards,
    session_lifetime,
)
from resolveai.clock import utcnow
from resolveai.db.models import Run, Ticket, UserSession
from resolveai.db.session import make_engine, make_session_factory
from resolveai.domain.passwords import hash_token
from resolveai.errors import APIError
from resolveai.http import envelope, request_id_from
from resolveai.locale import get_locale, push_locale, reset_locale
from resolveai.retrieval.corpus import get_evidence
from resolveai.services.audit import audit
from resolveai.services.execution import (
    approve_proposal,
    execute_proposal,
    reconcile_action,
    reject_proposal,
    reject_reply,
    send_reply,
)
from resolveai.services.input import invalidate_pending_intent
from resolveai.services.replies import append_message
from resolveai.settings import (
    LiveModelBlocked,
    Settings,
    ensure_live_limits,
    load_settings,
    repo_root,
)
from resolveai.tools.client import FAULT_HEADER, SimulatorClient, accepted_fault


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=4000)


class ChoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subscription_id: UUID


class IncidentReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_code: str = Field(min_length=1, max_length=32)
    region_code: str = Field(min_length=1, max_length=32)
    reported_started_at: str = Field(min_length=20, max_length=40)
    request_id: str | None = None


class RevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    payload_hash: str = Field(min_length=64, max_length=64)


class RevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)


class ReplyRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    body_hash: str = Field(min_length=64, max_length=64)


def _runtime_view(settings: Settings) -> dict[str, object]:
    """Nonsecret process facts. Credentials are never included."""
    return {
        "model_provider": settings.model_provider,
        "model_name": settings.model_name,
        "llm_budget_usd": str(settings.llm_budget_usd),
        "allow_live": settings.allow_live,
        "run_max_model_calls": settings.run_max_model_calls,
        "run_max_tool_calls": settings.run_max_tool_calls,
        "run_max_replans": settings.run_max_replans,
    }


# ADR 0013 section 9. Fixed in code: ordinary settings cannot loosen them.
LIVE_ATTEMPTS_PER_INVESTIGATION = 24
LIVE_INVESTIGATIONS_PER_TICKET = 3
S1_RESERVE_CACHE_TTL = "12h"


def create_api_app(
    settings: Settings | None = None,
    live_api_key: str = "",
    ledger_path: Path | None = None,
    live_transport: Callable[[Any], Any] | None = None,
    reserve_cache_ttl: str = S1_RESERVE_CACHE_TTL,
) -> FastAPI:
    """``live_transport`` builds a sender for each live provider; None is the network.

    ``reserve_cache_ttl`` is the cache-write rate live attempts reserve at: the 12-hour
    rate unless a stage passed the 30-minute reservation gate (``evaluation/m4/gate.py``).
    """
    from resolveai.agent.pricing import CACHE_WRITE_RATES

    if reserve_cache_ttl not in CACHE_WRITE_RATES:
        raise ValueError(f"reserve_cache_ttl must be one of {sorted(CACHE_WRITE_RATES)}")
    settings = settings or load_settings()
    app = FastAPI(title="ResolveAI")
    app.state.settings = settings
    engine = make_engine(settings.api_database_url)
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.auth_factory = make_session_factory(make_engine(settings.auth_database_url))
    app.state.allow_live = False
    app.state.provider_factory = FakeProvider
    app.state.case_execution = None
    app.state.spend_ledger = None
    app.state.reserve_cache_ttl = reserve_cache_ttl
    # An evaluation harness binds (guard, captured) for the case it runs. A live
    # provider built under ``eval_harness`` scans and records every request with that
    # binding; without one it refuses before dispatch (ADR 0013 section 3).
    app.state.eval_leak_binding = None
    if settings.allow_live:
        from resolveai.agent.live_models import OpenAILunaProvider
        from resolveai.agent.spend import SpendLedger

        if not live_api_key:
            raise LiveModelBlocked(
                "Live mode requires the owner API key to be passed in process memory"
            )
        ensure_live_limits(settings)
        ledger = SpendLedger(
            ledger_path or (repo_root() / "eval" / "results" / "luna-spend.json"),
            cap_micros=int(settings.llm_budget_usd * 1_000_000),
            ticket_cap_micros=int(settings.live_ticket_cap_usd * 1_000_000),
            attempts_per_investigation=LIVE_ATTEMPTS_PER_INVESTIGATION,
            investigations_per_ticket=LIVE_INVESTIGATIONS_PER_TICKET,
        )
        app.state.allow_live = True
        app.state.spend_ledger = ledger

        def live_provider() -> OpenAILunaProvider:
            provider = OpenAILunaProvider(
                ledger=ledger,
                api_key=live_api_key,
                reserve_cache_ttl=reserve_cache_ttl,
                planning=settings.agent_planning,
                system=settings.eval_system,
            )
            provider.case_execution = app.state.case_execution
            if live_transport is not None:
                provider.transport = live_transport(provider)
            if settings.eval_harness:
                from resolveai.agent.leak_guard import LeakGuard

                binding = app.state.eval_leak_binding
                guard, captured = binding if binding is not None else (LeakGuard(), None)
                provider.leak_guard = guard
                provider.captured = captured
                provider.require_capture = True
            return provider

        app.state.provider_factory = live_provider
    app.state.tool_client_factory = SimulatorClient
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.web_origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "X-CSRF-Token",
            "X-Request-Id",
            "X-ResolveAI-Locale",
            FAULT_HEADER,
        ],
    )

    @app.middleware("http")
    async def request_ids(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.request_id = request_id_from(request.headers.get("x-request-id"))
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    @app.middleware("http")
    async def locales(request: Request, call_next):  # type: ignore[no-untyped-def]
        header = request.headers.get("x-resolveai-locale") or request.headers.get("accept-language")
        token = push_locale(header)
        try:
            response = await call_next(request)
            response.headers["Content-Language"] = get_locale()
            return response
        finally:
            reset_locale(token)

    def get_db(request: Request) -> Iterator[Session]:
        request.state.actor = actor_from_cookie(request)
        db = request.app.state.session_factory()
        actor = request.state.actor
        if actor is not None:
            db.info["tenant_id"] = str(actor.tenant_id)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def current_actor(request: Request, db: Session = Depends(get_db)) -> Actor:
        del db
        actor = getattr(request.state, "actor", None)
        if actor is None:
            raise APIError(401, "unauthenticated", "Sign in required")
        return actor

    def guarded_actor(request: Request, actor: Actor = Depends(current_actor)) -> Actor:
        require_write_guards(request, actor)
        return actor

    def _ticket(db: Session, actor: Actor, ticket_id: UUID) -> Ticket:
        ticket = db.get(Ticket, ticket_id)
        if ticket is None or ticket.tenant_id != actor.tenant_id:
            raise APIError(404, "not_found", "Ticket was not found")
        return ticket

    def _detail(db: Session, actor: Actor, ticket_id: UUID, request: Request) -> Response:
        payload = ticket_detail(db, actor, ticket_id)
        payload["process"] = _runtime_view(settings)
        return envelope(
            data=payload,
            request_id=request.state.request_id,
        )

    @app.get("/health")
    def health(request: Request) -> Response:
        database = "ok"
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception:  # noqa: BLE001 - do not leak the database URL
            database = "unavailable"
        code = 200 if database == "ok" else 503
        return envelope(
            data={
                "service": "api",
                "database": database,
                **_runtime_view(settings),
            },
            request_id=request.state.request_id,
            error_code=None if code == 200 else "unavailable",
            status_code=code,
        )

    @app.post("/sessions")
    def login(body: LoginRequest, request: Request) -> Response:
        if request.headers.get("origin", "") != settings.web_origin:
            raise APIError(403, "csrf", "Origin was rejected")
        auth = request.app.state.auth_factory()
        try:
            found: Principal | None = authenticate(auth, body.email, body.password)
        finally:
            auth.close()
        if found is None:
            raise APIError(401, "invalid_credentials", "Sign-in failed")
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = utcnow()
        db = request.app.state.session_factory()
        db.info["tenant_id"] = str(found.tenant_id)
        try:
            db.add(
                UserSession(
                    tenant_id=found.tenant_id,
                    user_id=found.user_id,
                    token_hash=hash_token(token),
                    csrf_hash=hash_token(csrf),
                    expires_at=now + session_lifetime(settings.session_ttl_hours),
                    created_at=now,
                )
            )
            audit(
                db,
                tenant_id=found.tenant_id,
                event_type="login",
                actor_user_id=found.user_id,
                payload={"role": found.role},
            )
            db.commit()
        except Exception as exc:
            db.rollback()
            raise APIError(503, "unavailable", "Sign-in could not be saved") from exc
        finally:
            db.close()
        response = envelope(
            data={
                "email": found.email,
                "display_name": found.display_name,
                "role": found.role,
            },
            request_id=request.state.request_id,
        )
        max_age = settings.session_ttl_hours * 3600
        response.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            samesite="lax",
            secure=False,
            max_age=max_age,
            path="/",
        )
        response.set_cookie(
            CSRF_COOKIE,
            csrf,
            httponly=False,
            samesite="lax",
            secure=False,
            max_age=max_age,
            path="/",
        )
        return response

    @app.get("/sessions/current")
    def current(request: Request, actor: Actor = Depends(current_actor)) -> Response:
        return envelope(
            data={"email": actor.email, "display_name": actor.display_name, "role": actor.role},
            request_id=request.state.request_id,
        )

    @app.delete("/sessions/current")
    def logout(
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        row = db.get(UserSession, actor.session_id)
        if row is not None:
            db.delete(row)
        audit(
            db,
            tenant_id=actor.tenant_id,
            event_type="logout",
            actor_user_id=actor.user_id,
            payload={},
        )
        response = envelope(data={"signed_out": True}, request_id=request.state.request_id)
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(CSRF_COOKIE, path="/")
        return response

    @app.get("/tickets")
    def list_tickets(
        request: Request,
        actor: Actor = Depends(current_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        rows = db.scalars(
            select(Ticket)
            .where(Ticket.tenant_id == actor.tenant_id)
            .order_by(Ticket.updated_at.desc())
        ).all()
        return envelope(
            data={"tickets": [ticket_summary(row) for row in rows]},
            request_id=request.state.request_id,
        )

    @app.get("/tickets/{ticket_id}")
    def get_ticket(
        ticket_id: UUID,
        request: Request,
        actor: Actor = Depends(current_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        return _detail(db, actor, ticket_id, request)

    @app.get("/evidence/{evidence_id}")
    def read_evidence(
        evidence_id: UUID,
        request: Request,
        actor: Actor = Depends(current_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        evidence = get_evidence(
            db,
            tenant_id=actor.tenant_id,
            role=actor.role,
            evidence_id=evidence_id,
        )
        if evidence is None:
            raise APIError(404, "not_found", "Evidence was not found")
        return envelope(data=evidence, request_id=request.state.request_id)

    @app.post("/tickets/{ticket_id}/messages")
    def post_message(
        ticket_id: UUID,
        body: MessageRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        if actor.role != "support":
            raise APIError(403, "denied", "Messages require the support role")
        ticket = db.scalar(
            select(Ticket)
            .where(Ticket.id == ticket_id, Ticket.tenant_id == actor.tenant_id)
            .with_for_update()
        )
        if ticket is None:
            raise APIError(404, "not_found", "Ticket was not found")
        append_message(db, ticket=ticket, author_kind="operator", body=body.body)
        invalidate_pending_intent(db, ticket)
        from resolveai.services.incident import invalidate_incident_reply
        from resolveai.services.recovery import cancel_pre_admission

        invalidate_incident_reply(db, ticket)
        cancel_pre_admission(db, ticket)
        ticket.updated_at = utcnow()
        return _detail(db, actor, ticket_id, request)

    @app.post("/tickets/{ticket_id}/subscription-choice")
    def choose_subscription(
        ticket_id: UUID,
        body: ChoiceRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        if actor.role != "support":
            raise APIError(403, "denied", "Only support can record a subscription choice")
        ticket = db.scalar(
            select(Ticket)
            .where(Ticket.id == ticket_id, Ticket.tenant_id == actor.tenant_id)
            .with_for_update()
        )
        if ticket is None:
            raise APIError(404, "not_found", "Ticket was not found")
        from resolveai.services.cancellation import record_subscription_choice

        tools = request.app.state.tool_client_factory(settings)
        try:
            record_subscription_choice(
                db,
                actor=actor,
                ticket=ticket,
                subscription_id=body.subscription_id,
                tools=tools,
            )
        finally:
            tools.close()
        ticket.updated_at = utcnow()
        return _detail(db, actor, ticket_id, request)

    @app.post("/tickets/{ticket_id}/incident-report")
    def record_incident(
        ticket_id: UUID,
        body: IncidentReportRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        if actor.role != "support":
            raise APIError(403, "denied", "Only support can record an incident report")
        ticket = db.scalar(
            select(Ticket)
            .where(Ticket.id == ticket_id, Ticket.tenant_id == actor.tenant_id)
            .with_for_update()
        )
        if ticket is None:
            raise APIError(404, "not_found", "Ticket was not found")
        from resolveai.services.incident import record_incident_report

        record_incident_report(
            db,
            actor=actor,
            ticket=ticket,
            service_code=body.service_code,
            region_code=body.region_code,
            reported_started_at=body.reported_started_at,
            request_id=body.request_id,
        )
        ticket.updated_at = utcnow()
        return _detail(db, actor, ticket_id, request)

    @app.post("/tickets/{ticket_id}/runs")
    def start_run(
        ticket_id: UUID,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        ticket = _ticket(db, actor, ticket_id)
        tools = request.app.state.tool_client_factory(request.app.state.settings)
        try:
            runner = InvestigationRunner(
                session=db,
                settings=request.app.state.settings,
                tools=tools,
                provider=request.app.state.provider_factory(),
                actor=actor,
                ticket=ticket,
            )
            runner.start(allow_live=bool(request.app.state.allow_live))
        finally:
            tools.close()
        return _detail(db, actor, ticket_id, request)

    @app.get("/runs/{run_id}")
    def get_run(
        run_id: UUID,
        request: Request,
        actor: Actor = Depends(current_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        run = db.get(Run, run_id)
        if run is None or run.tenant_id != actor.tenant_id:
            raise APIError(404, "not_found", "Run was not found")
        detail = ticket_detail(db, actor, run.ticket_id)
        run_payload = next(item for item in detail["runs"] if item["id"] == str(run.id))
        return envelope(
            data={
                "run": run_payload,
                "proposals": [
                    item for item in detail["proposals"] if item["run_id"] == str(run.id)
                ],
                "actions": detail["actions"],
                "replies": [item for item in detail["replies"] if item["id"]],
            },
            request_id=request.state.request_id,
        )

    @app.post("/proposals/{proposal_id}/approve")
    def approve(
        proposal_id: UUID,
        body: RevisionRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        proposal = approve_proposal(
            db,
            actor=actor,
            proposal_id=proposal_id,
            revision=body.revision,
            payload_hash=body.payload_hash,
            ttl_seconds=request.app.state.settings.approval_ttl_seconds,
        )
        return _detail(db, actor, proposal.ticket_id, request)

    @app.post("/proposals/{proposal_id}/reject")
    def reject(
        proposal_id: UUID,
        body: RevisionRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        tools = request.app.state.tool_client_factory(request.app.state.settings)
        try:
            proposal = reject_proposal(
                db,
                actor=actor,
                proposal_id=proposal_id,
                revision=body.revision,
                payload_hash=body.payload_hash,
                tools=tools,
                ttl_seconds=request.app.state.settings.approval_ttl_seconds,
            )
        finally:
            tools.close()
        return _detail(db, actor, proposal.ticket_id, request)

    @app.post("/approvals/{approval_id}/revoke")
    def revoke(
        approval_id: UUID,
        body: RevokeRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        from resolveai.services.grants import revoke_approval

        created = revoke_approval(db, actor=actor, approval_id=approval_id, reason=body.reason)
        from resolveai.db.models import Approval, Proposal

        approval = db.get(Approval, created.approval_id)
        if approval is None:
            raise APIError(404, "not_found", "Approval was not found")
        proposal = db.get(Proposal, approval.proposal_id)
        if proposal is None:
            raise APIError(404, "not_found", "Approval was not found")
        return _detail(db, actor, proposal.ticket_id, request)

    @app.post("/proposals/{proposal_id}/execute")
    def execute(
        proposal_id: UUID,
        body: RevisionRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        from resolveai.db.models import Proposal

        proposal = db.get(Proposal, proposal_id)
        if proposal is None or proposal.tenant_id != actor.tenant_id:
            raise APIError(404, "not_found", "Proposal was not found")
        fault = accepted_fault(request.app.state.settings, request.headers.get(FAULT_HEADER))
        tools = request.app.state.tool_client_factory(request.app.state.settings)
        try:
            execute_proposal(
                db,
                actor=actor,
                proposal_id=proposal_id,
                revision=body.revision,
                payload_hash=body.payload_hash,
                tools=tools,
                fault=fault,
                model_name=request.app.state.settings.model_name,
            )
        finally:
            tools.close()
        return _detail(db, actor, proposal.ticket_id, request)

    @app.post("/actions/{action_id}/reconcile")
    def reconcile(
        action_id: str,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        tools = request.app.state.tool_client_factory(request.app.state.settings)
        try:
            ledger = reconcile_action(db, actor=actor, action_id=action_id, tools=tools)
        finally:
            tools.close()
        if ledger.proposal_id is None:
            raise APIError(404, "not_found", "Action was not found")
        from resolveai.db.models import Proposal

        proposal = db.get(Proposal, ledger.proposal_id)
        if proposal is None:
            raise APIError(404, "not_found", "Action was not found")
        return _detail(db, actor, proposal.ticket_id, request)

    @app.post("/recovery-jobs/{job_id}/requeue")
    def requeue_job(
        job_id: UUID,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        from resolveai.services.recovery import requeue_queries

        job = requeue_queries(db, actor=actor, job_id=job_id)
        from resolveai.db.models import Proposal

        proposal = db.get(Proposal, job.proposal_id)
        if proposal is None:
            raise APIError(404, "not_found", "Recovery job was not found")
        return _detail(db, actor, proposal.ticket_id, request)

    @app.get("/recovery-jobs/{job_id}/consistency")
    def recovery_consistency(
        job_id: UUID,
        request: Request,
        actor: Actor = Depends(current_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        from resolveai.services.recovery import consistency_report

        report = consistency_report(db, tenant_id=actor.tenant_id, job_id=job_id)
        if not report["consistent"]:
            raise APIError(
                409,
                "inconsistent_recovery",
                "Settled recovery does not match the ledger",
            )
        return envelope(data=report, request_id=request.state.request_id)

    @app.post("/reply-drafts/{reply_id}/approve-and-send")
    def approve_and_send(
        reply_id: UUID,
        body: ReplyRevisionRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        draft = send_reply(
            db,
            actor=actor,
            reply_id=reply_id,
            revision=body.revision,
            body_hash_value=body.body_hash,
        )
        return _detail(db, actor, draft.ticket_id, request)

    @app.post("/reply-drafts/{reply_id}/reject")
    def reject_draft(
        reply_id: UUID,
        body: ReplyRevisionRequest,
        request: Request,
        actor: Actor = Depends(guarded_actor),
        db: Session = Depends(get_db),
    ) -> Response:
        from resolveai.db.models import ReplyDraft

        existing = db.get(ReplyDraft, reply_id)
        if existing is None or existing.tenant_id != actor.tenant_id:
            raise APIError(404, "not_found", "Reply draft was not found")
        reject_reply(
            db,
            actor=actor,
            reply_id=reply_id,
            revision=body.revision,
            body_hash_value=body.body_hash,
        )
        return _detail(db, actor, existing.ticket_id, request)

    @app.exception_handler(APIError)
    async def handle_api_error(request: Request, exc: APIError) -> Response:
        return envelope(
            data=None,
            request_id=getattr(request.state, "request_id", "unknown"),
            error_code=exc.error_code,
            message=exc.message,
            retryable=exc.retryable,
            status_code=exc.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, _exc: RequestValidationError) -> Response:
        return envelope(
            data=None,
            request_id=getattr(request.state, "request_id", "unknown"),
            error_code="validation",
            message="Request was rejected",
            status_code=422,
        )

    return app


app = create_api_app()
