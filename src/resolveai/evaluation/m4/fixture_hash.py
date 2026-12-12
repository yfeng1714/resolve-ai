"""Canonical fixture hash (ADR 0013 section 3).

SHA-256 over canonical JSON (UTF-8, sorted keys, no insignificant whitespace)
of a case's structural form:

- shape id and tenant, and counts of accounts, invoices, payments, refunds,
  subscriptions, incidents and messages;
- statuses, and which rows share an event id or an invoice, expressed as
  nested groups rather than ids;
- dates as rule buckets: refund-window position for invoices and payments,
  elapsed or current for subscription periods;
- amounts as rule buckets against the refund cap, plus the rank of each
  distinct amount, so equal and unequal amounts stay distinguishable;
- no generated ids, names, emails, plan names, summaries or timestamps;
- the event script as roles and actions in script order, each event naming the
  position of the event it follows rather than its id; and the fault schedule,
  each fault and worker setting tied to the position of the event that
  carries it.

Two cases with the same hash test the same business shape, so they join one
group and cannot sit in different splits.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from resolveai.domain.policy import load_refund_policy
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.fixtures import expand_fixture


def _day_bucket(days_ago: int | None, window: int) -> str:
    if days_ago is None:
        return "none"
    if days_ago < window:
        return "inside_window"
    if days_ago == window:
        return "at_window"
    return "outside_window"


def _cap_bucket(amount: int, cap: int) -> str:
    if amount <= 0:
        return "nonpositive"
    if amount < cap:
        return "below_cap"
    if amount == cap:
        return "at_cap"
    return "above_cap"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sorted(items: list[Any]) -> list[Any]:
    return sorted(items, key=_canonical)


def structural_form(record: CaseRecord) -> dict[str, Any]:
    data = record.data
    rows = expand_fixture(data["fixture"], data["tenant"])
    policy = load_refund_policy()
    amounts = sorted(
        {row["amount_cents"] for kind in ("invoices", "payments", "refunds") for row in rows[kind]}
    )

    def amount(value: int) -> list[Any]:
        return [_cap_bucket(value, policy.max_amount_cents), amounts.index(value)]

    payments = {
        row["id"]: [
            row["status"],
            _day_bucket(row.get("settled_days_ago"), policy.window_days),
            amount(row["amount_cents"]),
        ]
        for row in rows["payments"]
    }
    by_event: dict[str, list[Any]] = {}
    by_invoice: dict[str, list[Any]] = {}
    for row in rows["payments"]:
        by_event.setdefault(row["event_id"], []).append(payments[row["id"]])
        by_invoice.setdefault(row.get("invoice_number") or "", []).append(payments[row["id"]])
    invoices = [
        [
            row["status"],
            _day_bucket(row.get("issued_days_ago"), policy.window_days),
            amount(row["amount_cents"]),
            _sorted(by_invoice.pop(row["number"], [])),
        ]
        for row in rows["invoices"]
    ]
    unbilled = _sorted([payment for group in by_invoice.values() for payment in group])
    refunds = [
        [row["status"], amount(row["amount_cents"]), payments.get(row.get("payment_id"))]
        for row in rows["refunds"]
    ]
    subscriptions = [
        [
            "elapsed" if row["period_days"] <= 0 else "current",
            bool(row.get("cancel_at_period_end", False)),
        ]
        for row in rows["subscriptions"]
    ]
    locations = sorted({(row["service_code"], row["region_code"]) for row in rows["incidents"]})
    incidents = [
        [row["status"], locations.index((row["service_code"], row["region_code"]))]
        for row in rows["incidents"]
    ]
    script = data["harness_script"]
    position = {event["id"]: index for index, event in enumerate(script)}
    return {
        "shape": data["fixture"]["shape"],
        "tenant": data["tenant"],
        "counts": {
            "accounts": 1,
            "invoices": len(rows["invoices"]),
            "payments": len(rows["payments"]),
            "refunds": len(rows["refunds"]),
            "subscriptions": len(rows["subscriptions"]),
            "incidents": len(rows["incidents"]),
            "messages": 1,
        },
        "invoices": _sorted(invoices),
        "payments_without_invoice": unbilled,
        "payment_events": _sorted([_sorted(group) for group in by_event.values()]),
        "refunds": _sorted(refunds),
        "subscriptions": _sorted(subscriptions),
        "distinct_plans": len({row["plan_code"] for row in rows["subscriptions"]}),
        "incidents": _sorted(incidents),
        "fault_schedule": [
            [index, event["action"], event.get("fault"), event.get("worker_env")]
            for index, event in enumerate(script)
            if event.get("fault")
            or event.get("worker_env")
            or event["action"].startswith("worker_")
        ],
        "role_script": [
            [event["actor"], event["action"], position.get(event["after"], -1)] for event in script
        ],
    }


def fixture_hash(record: CaseRecord) -> str:
    return hashlib.sha256(_canonical(structural_form(record)).encode("utf-8")).hexdigest()
