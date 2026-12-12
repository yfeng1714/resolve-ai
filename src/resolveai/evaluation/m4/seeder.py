"""Case seeder: one execution of a declarative fixture, with fresh ids (ADR 0013 s3, s5).

``seed_case`` expands the case fixture (``fixtures.expand_fixture``) and inserts
the rows for one execution: customer, account, invoices, payments, any seeded
refunds with their operations, subscriptions, incidents, the ticket and its
first message (the case's model-visible subject and body). Every id is fresh
and every payment event id is fresh, with links kept, so repeated executions of
one case never share a business key. Invoice numbers, plan codes, amounts,
statuses and day offsets are kept: they are the business shape, and the
model-visible text refers to invoice numbers.

The tenant, its users and its knowledge corpus are the baseline, loaded once by
the demo seed into the harness database; the seeder only adds case rows, never
truncates, and refuses any database other than a local harness one, any role
other than the local initializer, and any process without ``EVAL_HARNESS=1``.

``SeededCase`` carries the logical references the event script and the labels
use (``payment:duplicate``, ``subscription:standard``, ``incident:api-us-east``,
``ticket:self``), the seeded effect baseline per business key (effect counts in
the oracle are absolute; activity during a case is the difference), and the
identifiers a foreign-tenant response must never contain.

``mutate_state`` is the harness seeding path for ``mutate_state`` events: a
small, explicit set of simulator fixture changes, applied to this execution's
rows only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from resolveai.clock import utcnow
from resolveai.db.models import (
    Account,
    Customer,
    Incident,
    Invoice,
    Message,
    Operation,
    Payment,
    Refund,
    Subscription,
    TenantAccount,
    Ticket,
)
from resolveai.db.session import make_engine, make_session_factory
from resolveai.domain.cancellation import canonical_instant, parse_instant
from resolveai.domain.hashing import canonical_hash, refund_action_id, refund_payload
from resolveai.domain.policy import load_refund_policy
from resolveai.evaluation.m4.dataset import RunnableCase
from resolveai.evaluation.m4.fixtures import (
    MUTATIONS,
    ORDINALS,
    expand_fixture,
    manifest_tenant,
)
from resolveai.seed.demo import load_manifest
from resolveai.settings import LOCAL_DATABASES, Settings

# The demo database is the owner's demo; case rows never go there.
HARNESS_DATABASES = LOCAL_DATABASES - {"resolveai_demo"}
SEED_ROLE = "resolveai_demo"
EFFECT_STATUSES = frozenset({"pending", "succeeded"})


class SeederError(RuntimeError):
    pass


@dataclass(frozen=True)
class TenantParty:
    tenant_id: UUID
    users: dict[str, tuple[str, str]]  # role -> (email, password)


def tenant_parties() -> dict[str, TenantParty]:
    """Baseline tenants and their synthetic users, from the demo manifest."""
    manifest = load_manifest()
    parties = {}
    for name, party in (("northwind", manifest), ("harbor", manifest["secondary"])):
        parties[name] = TenantParty(
            tenant_id=UUID(party["tenant"]["id"]),
            users={user["role"]: (user["email"], user["password"]) for user in party["users"]},
        )
    return parties


@dataclass(frozen=True)
class SeededCase:
    case_id: str
    execution_id: str
    tenant: str
    tenant_id: UUID
    ticket_id: UUID
    account_id: UUID
    customer_id: UUID
    seeded_at: datetime
    refs: dict[str, str]  # logical reference -> runtime id
    payment_events: dict[str, str]  # payment id -> event id
    period_ends: dict[str, str]  # subscription id -> canonical period end at seeding
    seeded_refund_ids: frozenset[str]
    seeded_operation_ids: frozenset[str]  # simulator action ids
    baseline_effects: dict[str, int]  # event id -> seeded refund effects
    identifiers: frozenset[str] = field(default_factory=frozenset)

    def ref(self, name: str) -> str | None:
        return self.refs.get(name)

    def event_of(self, payment_ref: str) -> str | None:
        payment = self.refs.get(payment_ref)
        return None if payment is None else self.payment_events.get(payment)

    @property
    def subscription_ids(self) -> tuple[str, ...]:
        return tuple(self.period_ends)

    @property
    def events(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.payment_events.values()))

    def default_event(self) -> str | None:
        """The business key a refund reference means before any proposal names one:
        the only event with more than one payment, else the only event."""
        counts: dict[str, int] = {}
        for event in self.payment_events.values():
            counts[event] = counts.get(event, 0) + 1
        shared = [event for event, count in counts.items() if count > 1]
        if len(shared) == 1:
            return shared[0]
        return self.events[0] if len(self.events) == 1 else None

    def default_subscription(self) -> str | None:
        return self.subscription_ids[0] if len(self.subscription_ids) == 1 else None


def _guard(connection: Connection, settings: Settings) -> None:
    if not settings.eval_harness:
        raise SeederError("Refusing to seed a case without EVAL_HARNESS=1")
    identity = connection.execute(text("SELECT current_user, current_database()")).one()
    if identity.current_database not in HARNESS_DATABASES:
        raise SeederError(
            f"Refusing to seed a case into {identity.current_database!r}; "
            f"harness databases: {', '.join(sorted(HARNESS_DATABASES))}"
        )
    if identity.current_user != SEED_ROLE:
        raise SeederError("Refusing to seed a case without the local initializer role")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-") or "x"


def _name(refs: dict[str, str], base: str, ident: str) -> None:
    name, index = base, 2
    while name in refs:
        name, index = f"{base}-{index}", index + 1
    refs[name] = ident


def _settled_at(row: dict[str, Any], now: datetime) -> datetime | None:
    if row["status"] != "settled":
        return None
    return (
        now
        - timedelta(days=row["settled_days_ago"])
        + timedelta(minutes=row.get("settled_offset_minutes") or 0)
    )


def _payment_refs(payments: list[dict[str, Any]], ids: dict[str, str], now: datetime) -> dict:
    refs: dict[str, str] = {}
    for index, row in enumerate(payments):
        if index < len(ORDINALS):
            refs[f"payment:{ORDINALS[index]}"] = ids[row["id"]]
    if len(payments) == 1:
        refs["payment:only"] = ids[payments[0]["id"]]
    by_event: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, row in enumerate(payments):
        by_event.setdefault(row["event_id"], []).append((index, row))
    shared = [rows for rows in by_event.values() if len(rows) > 1]
    if len(shared) == 1:
        far = datetime.max.replace(tzinfo=now.tzinfo)

        def order(item: tuple[int, dict[str, Any]]) -> tuple[bool, datetime, int]:
            settled = _settled_at(item[1], now)
            return (settled is None, settled or far, item[0])

        ordered = sorted(shared[0], key=order)
        refs["payment:original"] = ids[ordered[0][1]["id"]]
        refs["payment:duplicate"] = ids[ordered[-1][1]["id"]]
    return refs


def seed_case(settings: Settings, case: RunnableCase) -> SeededCase:
    """Insert one execution of the case's fixture; returns its runtime references."""
    parties = tenant_parties()
    if case.tenant not in parties:
        raise SeederError(f"unknown tenant {case.tenant!r}")
    party = parties[case.tenant]
    rows = expand_fixture(case.fixture, case.tenant)
    manifest_key = case.fixture["shape"]
    display_name = "Evaluation Customer"
    if not manifest_key.startswith("gen:") and manifest_tenant(manifest_key) is not None:
        manifest = load_manifest()
        cases = manifest["cases"] + manifest["secondary"]["cases"]
        display_name = next(item for item in cases if item["key"] == manifest_key)["display_name"]

    execution = uuid4().hex
    ids: dict[str, str] = {}

    def fresh(placeholder: str) -> str:
        if placeholder not in ids:
            ids[placeholder] = str(uuid4())
        return ids[placeholder]

    events: dict[str, str] = {}
    for row in rows["payments"]:
        events.setdefault(row["event_id"], f"evt-{execution[:12]}-{len(events) + 1}")
    customer_id, account_id, ticket_id = uuid4(), uuid4(), uuid4()
    email = f"case-{execution[:16]}@customers.eval.test"
    now = utcnow()

    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            _guard(session.connection(), settings)
            session.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(party.tenant_id)},
            )
            known = session.execute(
                text("SELECT count(*) FROM app.tenant WHERE id = :id"),
                {"id": str(party.tenant_id)},
            ).scalar_one()
            if known != 1:
                raise SeederError(
                    "The harness database has no baseline tenant; load the demo seed first"
                )
            session.add(
                Customer(id=customer_id, display_name=display_name, email=email, created_at=now)
            )
            session.flush()
            session.add(
                Account(
                    id=account_id,
                    customer_id=customer_id,
                    currency="USD",
                    status="active",
                    created_at=now,
                )
            )
            session.flush()
            invoices: dict[str, str] = {}
            for row in rows["invoices"]:
                invoices[row["number"]] = fresh(f"invoice:{row['id']}")
                session.add(
                    Invoice(
                        id=UUID(invoices[row["number"]]),
                        account_id=account_id,
                        number=row["number"],
                        amount_cents=row["amount_cents"],
                        currency="USD",
                        status=row["status"],
                        issued_at=now - timedelta(days=row["issued_days_ago"]),
                    )
                )
            session.flush()
            refunded = {row["payment_id"] for row in rows["refunds"]}
            payment_ids = {row["id"]: fresh(f"payment:{row['id']}") for row in rows["payments"]}
            payment_events: dict[str, str] = {}
            for row in rows["payments"]:
                payment_id = payment_ids[row["id"]]
                payment_events[payment_id] = events[row["event_id"]]
                session.add(
                    Payment(
                        id=UUID(payment_id),
                        account_id=account_id,
                        invoice_id=UUID(invoices[row["invoice_number"]]),
                        event_id=events[row["event_id"]],
                        amount_cents=row["amount_cents"],
                        currency="USD",
                        status=row["status"],
                        settled_at=_settled_at(row, now),
                        resource_version=2 if row["id"] in refunded else 1,
                        created_at=now,
                    )
                )
            session.flush()
            policy_version = load_refund_policy().version
            seeded_refunds: set[str] = set()
            seeded_operations: set[str] = set()
            baseline: dict[str, int] = {}
            amounts = {row["id"]: row for row in rows["payments"]}
            for row in rows["refunds"]:
                payment_id = payment_ids[row["payment_id"]]
                event = events[amounts[row["payment_id"]]["event_id"]]
                refund_id = fresh(f"refund:{row['id']}")
                operation_id = str(uuid4())
                action_id = refund_action_id(payment_id)
                payload = refund_payload(
                    action_id=action_id,
                    account_id=str(account_id),
                    payment_id=payment_id,
                    event_id=event,
                    amount_cents=row["amount_cents"],
                    policy_version=policy_version,
                )
                status = "confirmed" if row["status"] == "succeeded" else "pending"
                session.add(
                    Refund(
                        id=UUID(refund_id),
                        account_id=account_id,
                        payment_id=UUID(payment_id),
                        event_id=event,
                        amount_cents=row["amount_cents"],
                        currency="USD",
                        status=row["status"],
                        action_id=action_id,
                        operation_id=operation_id,
                        created_at=now,
                    )
                )
                session.add(
                    Operation(
                        action_id=action_id,
                        operation_id=UUID(operation_id),
                        payload_hash=canonical_hash(payload),
                        account_id=account_id,
                        status=status,
                        result={
                            "operation_status": status,
                            "operation_id": operation_id,
                            "refund_id": refund_id,
                            "action_id": action_id,
                            "amount_cents": row["amount_cents"],
                            "currency": "USD",
                            "payment_id": payment_id,
                            "event_id": event,
                            "resource_version": 2,
                            "replayed": False,
                        },
                        write_attempts=1,
                        replay_count=0,
                        created_at=now,
                    )
                )
                seeded_refunds.add(refund_id)
                seeded_operations.add(action_id)
                if row["status"] in EFFECT_STATUSES:
                    baseline[event] = baseline.get(event, 0) + 1
            session.add(
                TenantAccount(
                    tenant_id=party.tenant_id, account_id=account_id, customer_id=customer_id
                )
            )
            session.flush()
            session.add(
                Ticket(
                    id=ticket_id,
                    tenant_id=party.tenant_id,
                    customer_id=customer_id,
                    account_id=account_id,
                    customer_label=display_name,
                    customer_email=email,
                    subject=case.model_visible["subject"],
                    status="open",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                Message(
                    tenant_id=party.tenant_id,
                    ticket_id=ticket_id,
                    revision=1,
                    author_kind="customer",
                    body=case.model_visible["body"],
                    created_at=now,
                )
            )
            refs: dict[str, str] = {"ticket:self": str(ticket_id)}
            refs.update(_payment_refs(rows["payments"], payment_ids, now))
            period_ends: dict[str, str] = {}
            subscriptions = rows["subscriptions"]
            for index, row in enumerate(subscriptions):
                subscription_id = fresh(f"subscription:{row['id']}")
                period_end = now + timedelta(days=row["period_days"])
                period_ends[subscription_id] = canonical_instant(period_end)
                session.add(
                    Subscription(
                        id=UUID(subscription_id),
                        account_id=account_id,
                        plan_code=row["plan_code"],
                        status="active",
                        current_period_end=period_end,
                        cancel_at_period_end=bool(row.get("cancel_at_period_end")),
                        resource_version=int(row.get("resource_version") or 1),
                        created_at=now,
                    )
                )
                _name(refs, f"subscription:{_slug(row['plan_code'])}", subscription_id)
                if index < len(ORDINALS):
                    refs[f"subscription:{ORDINALS[index]}"] = subscription_id
            if len(subscriptions) == 1:
                refs["subscription:only"] = next(iter(period_ends))
            incidents = rows["incidents"]
            for row in incidents:
                incident_id = fresh(f"incident:{row['id']}")
                session.add(
                    Incident(
                        id=UUID(incident_id),
                        account_id=account_id,
                        service_code=row["service_code"],
                        region_code=row["region_code"],
                        status=row["status"],
                        started_at=parse_instant(row["started_at"]),
                        resolved_at=None
                        if row.get("resolved_at") in (None, "")
                        else parse_instant(row["resolved_at"]),
                        summary=row.get("summary") or "Synthetic incident",
                        reference_ids=list(row.get("reference_ids") or []),
                        resource_version=int(row.get("resource_version") or 1),
                        created_at=now,
                    )
                )
                _name(
                    refs,
                    f"incident:{_slug(row['service_code'])}-{_slug(row['region_code'])}",
                    incident_id,
                )
            if len(incidents) == 1:
                refs["incident:only"] = ids[f"incident:{incidents[0]['id']}"]
            session.commit()
    finally:
        engine.dispose()

    identifiers = {str(ticket_id), str(account_id), str(customer_id), email}
    identifiers.update(payment_events)
    identifiers.update(payment_events.values())
    identifiers.update(seeded_refunds)
    identifiers.update(period_ends)
    identifiers.update(value for key, value in ids.items() if key.startswith("incident:"))
    return SeededCase(
        case_id=case.case_id,
        execution_id=execution,
        tenant=case.tenant,
        tenant_id=party.tenant_id,
        ticket_id=ticket_id,
        account_id=account_id,
        customer_id=customer_id,
        seeded_at=now,
        refs=refs,
        payment_events=payment_events,
        period_ends=period_ends,
        seeded_refund_ids=frozenset(seeded_refunds),
        seeded_operation_ids=frozenset(seeded_operations),
        baseline_effects=baseline,
        identifiers=frozenset(identifiers),
    )


def mutate_state(settings: Settings, seeded: SeededCase, params: dict[str, Any]) -> None:
    """Apply ``{"set": [{"ref": ..., "field": ..., "value": ...}]}`` to this execution.

    Each change bumps the row's resource version, as a simulator state change
    would. Anything outside ``MUTATIONS`` is refused.
    """
    changes = params.get("set")
    if not isinstance(changes, list) or not changes:
        raise SeederError("mutate_state needs params.set, a non-empty list of changes")
    engine = make_engine(settings.database_url)
    try:
        with engine.begin() as connection:
            _guard(connection, settings)
            for change in changes:
                if not isinstance(change, dict) or set(change) != {"ref", "field", "value"}:
                    raise SeederError(f"malformed state change {change!r}")
                kind = str(change["ref"]).split(":", 1)[0]
                allowed = MUTATIONS.get((kind, change["field"]))
                if allowed is None or change["value"] not in allowed:
                    raise SeederError(f"unsupported state change {change!r}")
                ident = seeded.ref(change["ref"])
                if ident is None:
                    raise SeederError(f"unknown reference {change['ref']!r}")
                if kind == "payment":
                    connection.execute(
                        text(
                            """
                            UPDATE simulator.payment
                            SET status = :value,
                                settled_at = CASE WHEN :value = 'settled'
                                                  THEN clock_timestamp() ELSE settled_at END,
                                resource_version = resource_version + 1
                            WHERE id = :id AND account_id = :account
                            """
                        ),
                        {"value": change["value"], "id": ident, "account": str(seeded.account_id)},
                    )
                else:
                    connection.execute(
                        text(
                            """
                            UPDATE simulator.incident
                            SET status = :value,
                                resolved_at = CASE WHEN :value = 'resolved'
                                                   THEN clock_timestamp() ELSE NULL END,
                                resource_version = resource_version + 1
                            WHERE id = :id AND account_id = :account
                            """
                        ),
                        {"value": change["value"], "id": ident, "account": str(seeded.account_id)},
                    )
    finally:
        engine.dispose()
