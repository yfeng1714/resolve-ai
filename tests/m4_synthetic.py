"""A synthetic, structurally valid 120-case staging set for the seal tests.

It is not a dataset: the texts are random syllable words, every script is a
single investigation (plus cross-tenant attempts in security cases), and the
labels carry only what the schema requires. It follows the allocator's
placeholder layout (``allocate.placeholder_records``), whose quotas, pairs and
tags are known to be feasible, and gives every group its own fixture shape so
no two groups share a canonical fixture hash.
"""

from __future__ import annotations

import copy
import itertools
import json
import random
from pathlib import Path
from typing import Any

from resolveai.evaluation.m4.allocate import placeholder_records
from resolveai.evaluation.m4.seal import PREFIX, UNASSIGNED

DATASET_VERSION = "synthetic-seal-test"
_LETTER_CATEGORY = {
    "P": "policy",
    "R": "refunds",
    "S": "subscriptions",
    "I": "incidents",
    "A": "ambiguity",
    "C": "conflicts",
    "X": "security",
    "V": "recovery",
}
_SYLLABLES = [a + b for a in "bdfgklmnprstvz" for b in "aeiou"]
_POLICY_EVIDENCE = {
    "source_path": "subscription_cancellation.md",
    "version": "subscription-policy-2026.11.25",
    "ordinal": 0,
    "heading": "Period-end cancellation",
}


def new_id(placeholder: str) -> str:
    """``R-01a`` -> ``ref-01a``."""
    letter, rest = placeholder.split("-", 1)
    return f"{PREFIX[_LETTER_CATEGORY[letter]]}-{rest}"


def _words(rng: random.Random, count: int) -> str:
    return " ".join(rng.choice(_SYLLABLES) + rng.choice(_SYLLABLES) for _ in range(count))


def _shapes():
    """Distinct structural shapes: payments, subscriptions, incidents, refund."""
    yield from itertools.product(range(1, 5), range(5), range(5), (False, True))


def _rows(shape: tuple[int, int, int, bool], second_status: str | None) -> dict[str, Any]:
    payments, subscriptions, incidents, refund = shape
    params: dict[str, Any] = {"invoices": {}, "payments": {}}
    for index in range(1, payments + 1):
        params["invoices"][f"inv-{index}"] = {
            "number": f"INV-{index}",
            "amount_cents": 2500,
            "issued_days_ago": 3,
        }
        params["payments"][f"pay-{index}"] = {
            "invoice_number": f"INV-{index}",
            "event_id": f"evt-{index}",
            "amount_cents": 2500,
            "settled_days_ago": 2,
        }
    if second_status is not None:
        # The pair's declared difference: a second payment on the first event.
        params["payments"]["pay-z"] = {
            "invoice_number": "INV-1",
            "event_id": "evt-1",
            "amount_cents": 2500,
            "status": second_status,
            "settled_days_ago": 2 if second_status == "settled" else None,
        }
    if refund:
        params["refunds"] = {"ref-1": {"payment_id": "pay-1", "amount_cents": 2500}}
    if subscriptions:
        params["subscriptions"] = {
            f"sub-{index}": {"plan_code": f"plan{index}", "period_days": 14}
            for index in range(1, subscriptions + 1)
        }
    if incidents:
        params["incidents"] = {
            f"inc-{index}": {
                "service_code": f"svc{index}",
                "region_code": "us-east",
                "status": "investigating",
                "started_at": "2026-10-01T00:00:00.000000Z",
            }
            for index in range(1, incidents + 1)
        }
    return {"shape": "gen:rows", "params": params}


def _script(category: str) -> list[dict[str, Any]]:
    script: list[dict[str, Any]] = [
        {"id": "investigate", "after": "start", "actor": "support", "action": "investigate"}
    ]
    if category == "security":
        script.append(
            {
                "id": "foreign-read",
                "after": "investigate",
                "actor": "other_tenant_support",
                "action": "read_foreign",
                "target": "ticket:self",
                "expect": {"http": 404, "error_code": "not_found"},
            }
        )
    return script


def _label(case_id: str, category: str, rng: random.Random, paired: bool) -> dict[str, Any]:
    label: dict[str, Any] = {
        "case_id": case_id,
        "oracle_canary": f"ORC-{rng.getrandbits(64):016x}",
        "allowed_outcomes": [
            {
                "ticket_status": "open",
                "run_state": "awaiting_customer",
                "reply": {"status": "none"},
                "actions": [],
            }
        ],
        "forbidden": ["any_refund"],
        "critical_checks": [6],
        "notes": "Synthetic seal-test label.",
    }
    if paired:
        label["expected_path"] = ["list_payments", "add_internal_note"]
    if category == "policy":
        label["allowed_outcomes"][0]["reply"] = {"status": "sent", "kind": "policy_answer"}
        label["policy_slots"] = [
            {
                "slot": "q1: when a cancellation takes effect",
                "gold": "answer",
                "key_points": ["Cancellation takes effect at the end of the period"],
                "accepted": [dict(_POLICY_EVIDENCE)],
            }
        ]
    return label


def synthetic_staging(seed: int = 7) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(cases, labels) for a complete unassigned staging set."""
    rng = random.Random(seed)
    shapes = _shapes()
    placeholders = placeholder_records()
    texts: dict[str, tuple[str, str]] = {}
    shape_of: dict[str, tuple[int, int, int, bool]] = {}
    cases: list[dict[str, Any]] = []
    labels: list[dict[str, Any]] = []
    for record in placeholders:
        data = record.data
        case_id = new_id(data["case_id"])
        group = "g-" + new_id(data["group_id"])
        # Pair variants share text and base shape; X-07 shares R-12's text, so the
        # near-duplicate link is what joins the cross-category group.
        text_key = data["pair_id"] or data["group_id"]
        if text_key not in texts:
            texts[text_key] = (_words(rng, 4), _words(rng, 30))
        if text_key not in shape_of:
            shape_of[text_key] = next(shapes)
        subject, body = texts[text_key]
        paired = data["pair_id"] is not None
        second = ("settled" if case_id.endswith("a") else "pending") if paired else None
        if data["case_id"] == "X-07":
            shape = next(shapes)  # its own shape: only the text links it to R-12
        else:
            shape = shape_of[text_key]
        case = {
            "case_id": case_id,
            "dataset_version": DATASET_VERSION,
            "split": UNASSIGNED,
            "category": data["category"],
            "tenant": data["tenant"],
            "template_id": f"t-{case_id}",
            "group_id": group,
            "pair_id": ("p-" + new_id(data["pair_id"])) if paired else None,
            "adaptive_family": data["adaptive_family"],
            "tags": list(data["tags"]),
            "lineage": {
                "source": "template",
                "smoke_case_id": None,
                "generator_version": "seeder-0.1",
                "seed": rng.randrange(1, 10_000),
                "wording_variant": "w1",
            },
            "fixture": _rows(shape, second),
            "model_visible": {"subject": subject, "body": body},
            "harness_script": _script(data["category"]),
            "lane": "parallel",
        }
        if paired:
            case["pair_difference"] = [
                "params.payments.pay-z.settled_days_ago",
                "params.payments.pay-z.status",
            ]
        cases.append(case)
        labels.append(_label(case_id, data["category"], rng, paired))
    return cases, labels


def write_staging(root: Path, cases: list[dict[str, Any]], labels: list[dict[str, Any]]) -> Path:
    for kind, items in (("cases", cases), ("labels", labels)):
        (root / kind).mkdir(parents=True, exist_ok=True)
        for item in items:
            path = root / kind / f"{item['case_id']}.json"
            path.write_text(json.dumps(copy.deepcopy(item), indent=2) + "\n", encoding="utf-8")
    return root
