"""M4.3 seal tooling: explicit-row fixtures, staging rules, the seal and its verification.

Offline except the one seeding test. The 120 cases here are synthetic
(``tests/m4_synthetic.py``): random words, no real case content.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import text
from tests.m4_synthetic import synthetic_staging, write_staging

from resolveai.evaluation.m4 import allocate as alloc
from resolveai.evaluation.m4 import seal as S
from resolveai.evaluation.m4.dataset import CaseRecord, UnsealedCaseError, runnable
from resolveai.evaluation.m4.fixture_hash import fixture_hash
from resolveai.evaluation.m4.fixtures import (
    FixtureError,
    expand_fixture,
    fixture_aliases,
    normalized_fixture,
)
from resolveai.evaluation.m4.semantic import validate

INSTANT = "2026-10-01T00:00:00.000000Z"
LATER = "2026-10-02T00:00:00.000000Z"
SEALED_AT = "2026-12-10T00:00:00Z"


def _rows(**params) -> dict:
    return {"shape": "gen:rows", "params": params}


def _invoice(number="INV-1", amount=2500):
    return {"number": number, "amount_cents": amount, "issued_days_ago": 3}


def _payment(invoice="INV-1", event="evt-1", amount=2500, **extra):
    row = {"invoice_number": invoice, "event_id": event, "amount_cents": amount}
    row.update(extra)
    if row.get("status", "settled") == "settled":
        row.setdefault("settled_days_ago", 2)
    return row


def _incident(**extra):
    row = {
        "service_code": "api",
        "region_code": "us-east",
        "status": "investigating",
        "started_at": INSTANT,
    }
    row.update(extra)
    return row


# ---- explicit rows ----------------------------------------------------------------


def test_rows_expand_with_defaults_in_local_id_order() -> None:
    fixture = _rows(
        invoices={"i": _invoice()},
        payments={"pay-2": _payment(status="pending"), "pay-1": _payment()},
        refunds={"r": {"payment_id": "pay-1", "amount_cents": 1000}},
        subscriptions={"s": {"plan_code": "standard", "period_days": -1}},
        incidents={"x": _incident(status="resolved", resolved_at=LATER)},
    )
    rows = expand_fixture(fixture, "northwind")
    assert [row["id"] for row in rows["payments"]] == ["pay-1", "pay-2"]
    assert rows["payments"][1]["settled_days_ago"] is None
    assert rows["invoices"][0]["status"] == "paid"
    assert rows["refunds"][0]["status"] == "succeeded"
    assert rows["subscriptions"][0]["cancel_at_period_end"] is False
    assert rows["incidents"][0]["summary"] == "Synthetic incident"
    normal = normalized_fixture(fixture, "northwind")["params"]
    assert normal["payments"]["pay-1"]["settled_offset_minutes"] == 0


def test_an_empty_rows_fixture_is_an_account_with_no_records() -> None:
    assert expand_fixture(_rows(), "harbor") == {
        "invoices": [],
        "payments": [],
        "refunds": [],
        "subscriptions": [],
        "incidents": [],
    }


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"accounts": {}}, "unknown row kinds"),
        ({"payments": []}, "keyed by local id"),
        ({"invoices": {"Bad Id": _invoice()}}, "local id"),
        ({"invoices": {"i": {**_invoice(), "colour": "red"}}}, "unknown parameters"),
        ({"invoices": {"i": {"number": "INV-1", "amount_cents": 1}}}, "issued_days_ago"),
        ({"invoices": {"a": _invoice(), "b": _invoice()}}, "invoice numbers repeat"),
        ({"invoices": {"i": {**_invoice(), "status": "refunded"}}}, "status"),
        ({"payments": {"p": _payment(invoice="INV-9")}}, "no invoice numbered"),
        (
            {
                "invoices": {"i": _invoice()},
                "payments": {"p": _payment(status="pending", settled_days_ago=1)},
            },
            "exactly when settled",
        ),
        (
            {
                "invoices": {"i": _invoice()},
                "payments": {"p": {**_payment(), "settled_days_ago": None}},
            },
            "exactly when settled",
        ),
        (
            {
                "invoices": {"i": _invoice()},
                "payments": {"p": _payment()},
                "refunds": {"r": {"payment_id": "p", "amount_cents": 2501}},
            },
            "exceeds the payment",
        ),
        (
            {
                "invoices": {"i": _invoice()},
                "payments": {"p": _payment(), "q": _payment()},
                "refunds": {
                    "r": {"payment_id": "p", "amount_cents": 100},
                    "s": {"payment_id": "q", "amount_cents": 100},
                },
            },
            "only one refund",
        ),
        ({"refunds": {"r": {"payment_id": "p", "amount_cents": 1}}}, "no payment"),
        (
            {
                "invoices": {"i": _invoice()},
                "payments": {"p": _payment()},
                "refunds": {"r": {"payment_id": "p", "amount_cents": 1, "status": "failed"}},
            },
            "status",
        ),
        ({"subscriptions": {"s": {"plan_code": "Plus Plan", "period_days": 3}}}, "plan code"),
        ({"incidents": {"x": _incident(started_at="2026-10-01")}}, "UTC instant"),
        ({"incidents": {"x": _incident(status="resolved")}}, "exactly when resolved"),
        ({"incidents": {"x": _incident(resolved_at=LATER)}}, "exactly when resolved"),
        (
            {"incidents": {"x": _incident(status="resolved", resolved_at=INSTANT)}},
            "must follow started_at",
        ),
        ({"incidents": {"x": _incident(reference_ids="REQ-1")}}, "list of at most 4"),
        ({"incidents": {"x": _incident(summary="  ")}}, "non-empty text"),
        (
            {"subscriptions": {f"s{i}": {"plan_code": "p", "period_days": 1} for i in range(13)}},
            "at most 12 rows",
        ),
    ],
)
def test_rows_refuse_what_the_seeder_or_database_cannot_hold(params: dict, message: str) -> None:
    with pytest.raises(FixtureError, match=message):
        expand_fixture(_rows(**params), "northwind")


def _record(case_id: str, fixture: dict, **extra) -> CaseRecord:
    cases, _labels = synthetic_staging()
    data = copy.deepcopy(cases[0])
    data.update(case_id=case_id, template_id=f"t-{case_id}", fixture=fixture, **extra)
    return CaseRecord(data)


def test_rows_hash_ignores_local_ids_numbers_and_key_order() -> None:
    first = _rows(
        invoices={"a": _invoice("INV-1")},
        payments={"p1": _payment("INV-1"), "p2": _payment("INV-1", status="pending")},
    )
    second = _rows(
        payments={"z2": _payment("X-9", status="pending"), "z1": _payment("X-9")},
        invoices={"b": _invoice("X-9")},
    )
    assert fixture_hash(_record("ref-01", first)) == fixture_hash(_record("ref-02", second))
    third = copy.deepcopy(first)
    third["params"]["payments"]["p2"] = _payment("INV-1")
    assert fixture_hash(_record("ref-01", first)) != fixture_hash(_record("ref-03", third))


def test_a_rows_pair_declares_each_changed_field() -> None:
    cases, labels = synthetic_staging()
    pair = [c for c in cases if c["case_id"] in ("ref-01a", "ref-01b")]
    others = [c for c in cases if c not in pair]
    assert {tuple(c["pair_difference"]) for c in pair} == {
        ("params.payments.pay-z.settled_days_ago", "params.payments.pay-z.status")
    }
    for case in pair:
        case["pair_difference"] = ["params.payments.pay-z.status"]
    problems = validate([CaseRecord(c) for c in pair + others], labels)
    assert [p.code for p in problems] == ["pair_difference"]
    assert "settled_days_ago" in problems[0].detail


def test_a_rows_fixture_seeds_every_row_kind(harness) -> None:
    from resolveai.db.session import make_engine
    from resolveai.evaluation.m4.seeder import seed_case

    fixture = _rows(
        invoices={"i1": _invoice("INV-7"), "i2": _invoice("INV-8", 1900)},
        payments={
            "p1": _payment("INV-7", "evt-1"),
            "p2": _payment("INV-7", "evt-1", settled_offset_minutes=5),
            "p3": _payment("INV-8", "evt-2", 1900),
        },
        refunds={"r1": {"payment_id": "p3", "amount_cents": 900, "status": "pending"}},
        subscriptions={"s1": {"plan_code": "plus", "period_days": 9, "cancel_at_period_end": True}},
        incidents={"x1": _incident(reference_ids=["REQ-7"], summary="API errors.")},
    )
    record = _record("ref-01", fixture, split="development")
    seeded = seed_case(harness.settings, runnable(record))
    assert {"payment:original", "payment:duplicate", "incident:only", "subscription:only"} <= set(
        seeded.refs
    )
    assert len(seeded.seeded_refund_ids) == 1
    assert set(seeded.refs) == fixture_aliases(expand_fixture(fixture, "northwind"))
    engine = make_engine(harness.settings.database_url)
    try:
        with engine.connect() as connection:
            account = {"a": str(seeded.account_id)}
            payments = connection.execute(
                text("SELECT amount_cents, status FROM simulator.payment WHERE account_id = :a"),
                account,
            ).all()
            refund = connection.execute(
                text("SELECT amount_cents, status FROM simulator.refund WHERE account_id = :a"),
                account,
            ).one()
            subscription = connection.execute(
                text(
                    "SELECT plan_code, cancel_at_period_end FROM simulator.subscription"
                    " WHERE account_id = :a"
                ),
                account,
            ).one()
            incident = connection.execute(
                text("SELECT status, reference_ids FROM simulator.incident WHERE account_id = :a"),
                account,
            ).one()
    finally:
        engine.dispose()
    assert sorted(payments) == [(1900, "settled"), (2500, "settled"), (2500, "settled")]
    assert tuple(refund) == (900, "pending")
    assert tuple(subscription) == ("plus", True)
    assert (incident.status, list(incident.reference_ids)) == ("investigating", ["REQ-7"])


# ---- statically unexecutable events and pair equivalence ----------------------------


def _with(case: dict, **changes) -> dict:
    data = copy.deepcopy(case)
    data.update(changes)
    return data


def _problems(cases: list[dict], labels: list[dict]) -> list[tuple[str, str]]:
    return sorted((p.code, p.detail) for p in validate([CaseRecord(c) for c in cases], labels))


def test_aliases_follow_the_seeder_naming() -> None:
    rows = expand_fixture(
        _rows(
            invoices={"i": _invoice()},
            payments={"a": _payment(), "b": _payment(), "c": _payment(event="evt-2")},
            subscriptions={
                "s1": {"plan_code": "plus", "period_days": 3},
                "s2": {"plan_code": "plus", "period_days": 3},
            },
            incidents={"x": _incident(), "y": _incident()},
        ),
        "northwind",
    )
    names = fixture_aliases(rows)
    assert {"payment:first", "payment:third", "payment:original", "payment:duplicate"} <= names
    assert {"subscription:plus", "subscription:plus-2", "subscription:second"} <= names
    assert {"incident:api-us-east", "incident:api-us-east-2", "ticket:self"} <= names
    assert not names & {"payment:only", "subscription:only", "incident:only"}
    two_shared = expand_fixture(
        _rows(
            invoices={"i": _invoice()},
            payments={k: _payment(event=f"evt-{k[0]}") for k in ("a1", "a2", "b1", "b2")},
        ),
        "northwind",
    )
    assert "payment:original" not in fixture_aliases(two_shared)


def test_the_harness_actor_only_controls_workers_and_state() -> None:
    cases, labels = synthetic_staging()
    script = [{"id": "investigate", "after": "start", "actor": "harness", "action": "investigate"}]
    cases[0] = _with(cases[0], harness_script=script)
    assert _problems(cases, labels) == [("actor_action", "investigate: harness cannot investigate")]


@pytest.mark.parametrize(
    ("params", "detail"),
    [
        ({}, "needs params.set"),
        ({"set": []}, "needs params.set"),
        ({"set": [{"ref": "payment:first", "field": "status"}]}, "exactly ref, field and value"),
        (
            {"set": [{"ref": "incident:only", "field": "status", "value": "monitoring"}]},
            "unsupported change incident.status",
        ),
        (
            {"set": [{"ref": "payment:first", "field": "amount_cents", "value": "1"}]},
            "unsupported change payment.amount_cents",
        ),
        (
            {"set": [{"ref": "payment:fifth", "field": "status", "value": "settled"}]},
            "payment:fifth is not in the fixture",
        ),
    ],
)
def test_state_mutations_must_be_ones_the_seeder_applies(params: dict, detail: str) -> None:
    cases, labels = synthetic_staging()
    index = next(i for i, c in enumerate(cases) if c["case_id"] == "rec-05")
    script = cases[index]["harness_script"] + [
        {
            "id": "mutate",
            "after": "investigate",
            "actor": "harness",
            "action": "mutate_state",
            "target": "payment:first",
            "params": params,
        }
    ]
    cases[index] = _with(cases[index], harness_script=script)
    problems = _problems(cases, labels)
    assert [code for code, _ in problems] == ["mutation_invalid"]
    assert detail in problems[0][1]


def test_a_valid_mutation_and_known_references_pass() -> None:
    cases, labels = synthetic_staging()
    index = next(i for i, c in enumerate(cases) if c["case_id"] == "rec-05")
    script = cases[index]["harness_script"] + [
        {
            "id": "mutate",
            "after": "investigate",
            "actor": "harness",
            "action": "mutate_state",
            "target": "payment:first",
            "params": {"set": [{"ref": "payment:first", "field": "status", "value": "failed"}]},
        }
    ]
    cases[index] = _with(cases[index], harness_script=script)
    assert _problems(cases, labels) == []


def test_static_targets_must_exist_in_the_fixture() -> None:
    cases, labels = synthetic_staging()
    index = next(i for i, c in enumerate(cases) if c["case_id"] == "sub-10")
    script = cases[index]["harness_script"] + [
        {
            "id": "choose",
            "after": "investigate",
            "actor": "customer",
            "action": "subscription_choice",
            "target": "subscription:standard",
        }
    ]
    cases[index] = _with(cases[index], harness_script=script)
    assert _problems(cases, labels) == [("reference_missing", "choose: subscription:standard")]
    plans = cases[index]["fixture"]["params"].get("subscriptions") or {}
    assert plans, "the synthetic case needs a subscription for the positive check"
    script[-1]["target"] = f"subscription:{next(iter(plans.values()))['plan_code']}"
    assert _problems(cases, labels) == []


def test_label_outcome_targets_must_exist_in_the_fixture() -> None:
    cases, labels = synthetic_staging()
    label = labels[0]
    label["allowed_outcomes"][0]["actions"] = [
        {
            "type": "refund",
            "target": "payment:duplicate",
            "disposition": "not_proposed",
            "proposal_count": 0,
            "effect_count": 0,
            "expected_to_succeed": False,
        }
    ]
    label["allowed_outcomes"][0]["incident"] = {"handoff": True, "incident": "incident:db-eu"}
    problems = _problems(cases, labels)
    assert ("label_reference_missing", "incident:db-eu") in problems
    payments = cases[0]["fixture"]["params"]["payments"]
    shared = Counter(row["event_id"] for row in payments.values())
    if sum(1 for n in shared.values() if n > 1) != 1:
        assert ("label_reference_missing", "payment:duplicate") in problems
    label["allowed_outcomes"][0]["actions"][0]["target"] = "payment:any"
    del label["allowed_outcomes"][0]["incident"]
    assert _problems(cases, labels) == []


def _pair(cases: list[dict]) -> tuple[int, int]:
    first = next(i for i, c in enumerate(cases) if c["case_id"] == "ref-01a")
    second = next(i for i, c in enumerate(cases) if c["case_id"] == "ref-01b")
    return first, second


def test_pair_variants_run_the_same_script() -> None:
    cases, labels = synthetic_staging()
    _a, b = _pair(cases)
    extra = {
        "id": "follow-up",
        "after": "start",
        "actor": "customer",
        "action": "customer_message",
        "params": {"body": "Please also cancel my plan."},
    }
    cases[b] = _with(cases[b], harness_script=[extra, *cases[b]["harness_script"]])
    problems = _problems(cases, labels)
    assert [code for code, _ in problems] == ["pair_script_mismatch"]
    assert "follow-up" in problems[0][1]


@pytest.mark.parametrize(
    "change",
    [
        {"wait": {"all": [{"field": "run_state", "in": ["awaiting_customer"]}], "timeout_s": 60}},
        {"actor": "approver"},
        {"after": "start", "id": "investigate-2"},
    ],
)
def test_pair_timing_roles_and_controls_must_match(change: dict) -> None:
    cases, labels = synthetic_staging()
    _a, b = _pair(cases)
    event = {**cases[b]["harness_script"][0], **change}
    cases[b] = _with(cases[b], harness_script=[event])
    assert [code for code, _ in _problems(cases, labels)] == ["pair_script_mismatch"]


def test_pair_variants_may_assert_differently() -> None:
    cases, labels = synthetic_staging()
    a, b = _pair(cases)
    for index, status in ((a, "awaiting_approval"), (b, "awaiting_customer")):
        event = {
            **cases[index]["harness_script"][0],
            "expect": {"http": 200},
            "checks": [{"field": "run_state", "in": [status]}],
        }
        cases[index] = _with(cases[index], harness_script=[event])
    assert _problems(cases, labels) == []


def test_pair_variants_share_a_lane() -> None:
    cases, labels = synthetic_staging()
    _a, b = _pair(cases)
    cases[b] = _with(cases[b], lane="serial")
    assert ("pair_mismatch", "") in [(c, "") for c, _ in _problems(cases, labels)]


def test_the_alias_list_matches_what_the_seeder_exports(harness) -> None:
    from resolveai.evaluation.m4.dataset import example_bundle_path, load_case_records
    from resolveai.evaluation.m4.seeder import seed_case

    fixtures = [(r.data["fixture"], r.tenant) for r in load_case_records(example_bundle_path())]
    fixtures.append(
        (
            _rows(
                invoices={"i": _invoice()},
                payments={"a": _payment(), "b": _payment(settled_offset_minutes=3)},
                subscriptions={
                    "s1": {"plan_code": "plus", "period_days": 3},
                    "s2": {"plan_code": "plus", "period_days": -2},
                },
                incidents={"x": _incident(), "y": _incident(region_code="eu-west")},
            ),
            "harbor",
        )
    )
    cases, _labels = synthetic_staging()
    for fixture, tenant in fixtures:
        record = CaseRecord(
            {**cases[0], "fixture": fixture, "tenant": tenant, "split": "development"}
        )
        seeded = seed_case(harness.settings, runnable(record))
        assert set(seeded.refs) == fixture_aliases(expand_fixture(fixture, tenant)), fixture


# ---- lineage, pins and the runner gate -------------------------------------------


def test_lineage_names_a_real_smoke_check_only_when_adapted() -> None:
    cases, labels = synthetic_staging()
    cases[0]["lineage"] = {
        **cases[0]["lineage"],
        "source": "adapted_from_smoke",
        "smoke_case_id": "no-such-check",
    }
    cases[1]["lineage"] = {**cases[1]["lineage"], "smoke_case_id": "inv-01"}
    problems = validate([CaseRecord(c) for c in cases], labels)
    assert sorted((p.code, p.case_id) for p in problems) == [
        ("lineage_smoke_id", cases[0]["case_id"]),
        ("lineage_smoke_id", cases[1]["case_id"]),
    ]
    cases[0]["lineage"]["smoke_case_id"] = "inv-01"
    cases[1]["lineage"]["smoke_case_id"] = None
    assert validate([CaseRecord(c) for c in cases], labels) == []


def _pinned_records(category: str, count: int) -> list[CaseRecord]:
    records = alloc.placeholder_records()
    singles = [
        r for r in records if r.category == category and not r.pair_id and r.tenant == "northwind"
    ]
    chosen = {r.case_id for r in singles[:count]}
    return [
        CaseRecord({**r.data, "lineage": {"source": "adapted_from_smoke"}})
        if r.case_id in chosen
        else r
        for r in records
    ]


@pytest.mark.parametrize("seed", [0, 1, 13, S.SEAL_SEED])
def test_smoke_derived_groups_always_land_in_development(seed: int) -> None:
    records = _pinned_records("refunds", 3)
    shape = CaseRecord({**records[-1].data, "fixture": {"shape": "harbor-duplicate"}})
    records[-1] = shape
    groups = alloc.groups_of(records)
    result = alloc.allocate(groups, seed)
    assert result.feasible
    pinned = [g for g in groups if g.development_only]
    assert len(pinned) == 4
    assert {result.splits[g.group_id] for g in pinned} == {"development"}


def test_more_smoke_derived_cases_than_development_slots_is_named() -> None:
    result = alloc.allocate(alloc.groups_of(_pinned_records("policy", 6)), S.SEAL_SEED)
    assert not result.feasible
    assert any("policy: 6 cases must stay in development" in item for item in result.unmet)


def test_an_unassigned_case_cannot_be_run() -> None:
    cases, _labels = synthetic_staging()
    with pytest.raises(UnsealedCaseError, match="not sealed"):
        runnable(CaseRecord(cases[0]))
    assert runnable(CaseRecord({**cases[0], "split": "frozen"})).case_id == cases[0]["case_id"]


# ---- staging rules ----------------------------------------------------------------


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    return write_staging(tmp_path / "custody" / "staging", *synthetic_staging())


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "docs" / "evaluation" / "m4").mkdir(parents=True)
    return root


def _edit(path: Path, **changes) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _codes(staging: Path) -> list[tuple[str, str]]:
    staged = S.load_staging(staging)
    return sorted((p.code, p.case_id) for p in S.check_problems(staged, complete=True))


def test_the_synthetic_staging_set_passes_every_check(staging: Path) -> None:
    assert _codes(staging) == []


def test_staging_rules_each_reject_their_damage(staging: Path) -> None:
    _edit(staging / "cases" / "pol-01.json", split="development")
    _edit(staging / "cases" / "ref-04.json", dataset_version="other")
    (staging / "cases" / "ref-05.json").rename(staging / "cases" / "ref-05-copy.json")
    (staging / "labels" / "ref-06.json").rename(staging / "labels" / "x.json")
    codes = _codes(staging)
    assert ("staged_split", "pol-01") in codes
    assert ("dataset_version", "dataset") in codes
    assert ("file_name", "ref-05") in codes
    assert ("file_name", "ref-06") in codes


@pytest.mark.parametrize("bad", ["ref-1", "ref-001", "ref-01c", "pol-01", "refund-01", "ref-01-a"])
def test_case_ids_are_opaque_and_carry_their_category_prefix(bad: str) -> None:
    record = CaseRecord({"case_id": bad, "category": "refunds", "split": "unassigned"})
    staged = S.Staged([record], [], {bad: f"{bad}.json"}, {})
    assert [p.code for p in S.staging_problems(staged)] == ["case_id_format"]


def test_a_partial_staging_set_skips_the_dataset_checks(staging: Path) -> None:
    for name in ("pol-01", "pol-02"):
        (staging / "cases" / f"{name}.json").unlink()
        (staging / "labels" / f"{name}.json").unlink()
    staged = S.load_staging(staging)
    assert S.check_problems(staged, complete=False) == []
    complete = {p.code for p in S.check_problems(staged, complete=True)}
    assert {"allocation", "dataset_size"} <= complete


# ---- the seal ---------------------------------------------------------------------


def _seal(staging: Path, checkout: Path, custody: Path) -> S.SealPlan:
    return S.seal(staging, custody, checkout=checkout, sealed_at=SEALED_AT)


def test_the_seal_splits_quarantines_and_records_h_test(staging, checkout, tmp_path) -> None:
    custody = tmp_path / "custody"
    plan = _seal(staging, checkout, custody)
    development = checkout / "docs" / "evaluation" / "m4" / "development"
    frozen = custody / "frozen"
    dev_cases = sorted(development.glob("cases/*.json"))
    frozen_cases = sorted(frozen.glob("cases/*.json"))
    assert (len(dev_cases), len(frozen_cases)) == (40, 80)
    assert len(list(development.glob("labels/*.json"))) == 40
    assert len(list(frozen.glob("labels/*.json"))) == 80
    for path in dev_cases:
        assert json.loads(path.read_text())["split"] == "development"
    for path in frozen_cases:
        assert json.loads(path.read_text())["split"] == "frozen"
    manifest_path = checkout / "docs" / "evaluation" / "m4" / "seal-manifest.json"
    raw = manifest_path.read_bytes()
    assert raw == plan.manifest == (custody / "seal-manifest.json").read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    assert (manifest_path.parent / "seal-manifest.json.sha256").read_text() == (
        f"{digest}  seal-manifest.json\n"
    )
    manifest = json.loads(raw)
    assert manifest["seed"] == S.SEAL_SEED
    staged = S.load_staging(staging)
    expected = alloc.allocate(alloc.groups_of(staged.records), S.SEAL_SEED)
    assert {p.stem for p in dev_cases} == {
        r.case_id for r in staged.records if expected.splits[r.group_id] == "development"
    }
    assert len(manifest["files"]) == 240
    for name, expected in manifest["files"].items():
        split, rest = name.split("/", 1)
        base = development if split == "development" else frozen
        assert hashlib.sha256((base / rest).read_bytes()).hexdigest() == expected
    ablation = manifest["ablation"]["case_ids"]
    assert len(ablation) == len(set(ablation)) == 40
    frozen_ids = {p.stem for p in frozen_cases}
    assert set(ablation) <= frozen_ids
    assert not any(case_id.startswith("pol-") for case_id in ablation)
    for split in ("development", "frozen"):
        for counts in manifest["counts"][split].values():
            assert counts["cases"] == alloc.SPLIT_QUOTA[split]
            assert counts["harbor"] >= alloc.HARBOR_MIN[split]
    for family in alloc.FAMILIES:
        assert manifest["frozen_families"][family]["pairs"] >= 6
    report = (custody / "seal-report.md").read_text()
    assert "Custodian copy" in report and frozen_cases[0].stem in report
    assert S.verify(custody, checkout=checkout) == []


def test_the_seal_is_deterministic(staging, tmp_path) -> None:
    plans = []
    for name in ("one", "two"):
        root = tmp_path / name / "checkout"
        (root / "docs" / "evaluation" / "m4").mkdir(parents=True)
        plans.append(_seal(staging, root, tmp_path / name / "custody"))
    assert plans[0].manifest == plans[1].manifest
    assert plans[0].files == plans[1].files


def test_the_seal_writes_nothing_when_a_check_fails(staging, checkout, tmp_path) -> None:
    _edit(staging / "cases" / "pol-01.json", split="frozen")
    custody = tmp_path / "custody"
    with pytest.raises(S.SealError, match="staged_split"):
        _seal(staging, checkout, custody)
    assert not (custody / "frozen").exists()
    assert not (checkout / "docs" / "evaluation" / "m4" / "development").exists()
    assert not (checkout / "docs" / "evaluation" / "m4" / "seal-manifest.json").exists()


def test_the_seal_never_overwrites(staging, checkout, tmp_path) -> None:
    custody = tmp_path / "custody"
    _seal(staging, checkout, custody)
    with pytest.raises(S.SealError, match="refusing to overwrite"):
        _seal(staging, checkout, custody)
    other = tmp_path / "other-checkout"
    (other / "docs" / "evaluation" / "m4").mkdir(parents=True)
    with pytest.raises(S.SealError, match="refusing to overwrite.*frozen"):
        _seal(staging, other, custody)


def test_staging_and_custody_must_sit_outside_the_checkout(staging, checkout, tmp_path) -> None:
    inside = write_staging(checkout / "staging", *synthetic_staging())
    with pytest.raises(S.SealError, match="inside_checkout staging"):
        _seal(inside, checkout, tmp_path / "custody")
    with pytest.raises(S.SealError, match="inside_checkout custody"):
        _seal(staging, checkout, checkout / "custody")
    assert S.outside_checkout(staging, "staging", checkout) == []


# ---- verification -----------------------------------------------------------------


@pytest.fixture
def sealed(staging, checkout, tmp_path) -> tuple[Path, Path]:
    custody = tmp_path / "custody"
    _seal(staging, checkout, custody)
    return checkout, custody


def test_verify_without_custody_checks_the_development_side(sealed) -> None:
    checkout, _custody = sealed
    assert S.verify(checkout=checkout) == []


def test_verify_notices_changed_extra_and_missing_files(sealed) -> None:
    checkout, custody = sealed
    development = checkout / "docs" / "evaluation" / "m4" / "development"
    changed = sorted(development.glob("cases/*.json"))[0]
    changed.write_text(changed.read_text() + " ")
    (development / "cases" / "extra.json").write_text("{}")
    missing = sorted((custody / "frozen" / "labels").glob("*.json"))[0]
    missing.unlink()
    problems = S.verify(custody, checkout=checkout)
    assert f"development/cases/{changed.name}: hash differs from the manifest" in problems
    assert "development/cases/extra.json: not in the manifest" in problems
    assert f"frozen/labels/{missing.name}: missing" in problems


def test_verify_notices_a_changed_manifest(sealed) -> None:
    checkout, custody = sealed
    path = checkout / "docs" / "evaluation" / "m4" / "seal-manifest.json"
    path.write_bytes(path.read_bytes().replace(b'"seed": ', b'"seed":  '))
    assert any(p.startswith("H_test mismatch") for p in S.verify(custody, checkout=checkout))


def test_the_quarantine_scan_finds_frozen_content_in_the_checkout(sealed) -> None:
    checkout, custody = sealed
    frozen_case = sorted((custody / "frozen" / "cases").glob("*.json"))[0]
    frozen_label = custody / "frozen" / "labels" / frozen_case.name
    canary = json.loads(frozen_label.read_text())["oracle_canary"]
    body = json.loads(frozen_case.read_text())["model_visible"]["body"]
    (checkout / "notes.md").write_text(f"remember {canary}\n")
    (checkout / "draft.txt").write_text(f"> {body}\n")
    (checkout / "copy.json").write_bytes(frozen_case.read_bytes())
    ignored = checkout / ".venv"
    ignored.mkdir()
    (ignored / "cache.txt").write_text(canary)
    problems = S.verify(custody, checkout=checkout)
    assert f"notes.md: contains the canary of {frozen_case.stem}" in problems
    assert any(
        p.startswith("draft.txt: contains the message text of") and frozen_case.stem in p
        for p in problems
    )
    assert "copy.json: copy of a frozen file" in problems
    assert not any(".venv" in p for p in problems)


def test_verify_refuses_a_custody_directory_inside_the_checkout(sealed) -> None:
    checkout, _custody = sealed
    problems = S.verify(checkout / "docs", checkout=checkout)
    assert any("inside the checkout" in p for p in problems)


# ---- command line -----------------------------------------------------------------


def test_check_prints_progress_and_fails_on_a_problem(staging, capsys) -> None:
    assert S.main(["check", "--staging", str(staging)]) == 0
    out = capsys.readouterr().out
    assert "| refunds | 15/15 | 6/6 | 1 | 2 |" in out and "No problems." in out
    _edit(staging / "cases" / "ref-04.json", split="frozen")
    assert S.main(["check", "--staging", str(staging)]) == 1
    assert "staged_split ref-04" in capsys.readouterr().out


def test_check_reports_a_missing_staging_directory(tmp_path, capsys) -> None:
    assert S.main(["check", "--staging", str(tmp_path / "nowhere")]) == 1
    assert "no cases/ directory" in capsys.readouterr().out


def test_a_dry_run_writes_nothing(staging, tmp_path, capsys) -> None:
    custody = tmp_path / "custody"
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    assert S.main(["seal", "--staging", str(staging), "--custody", str(custody), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Dry run: nothing written." in out and "## Ablation draw" in out
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


# ---- review fixes: quarantine before the seal, decoded text, safe installation -----


def _frozen_case_id(staging: Path) -> tuple[str, str]:
    """A case the fixed seed sends to frozen, and one it sends to development."""
    plan = S.plan_seal(S.load_staging(staging), sealed_at=SEALED_AT)
    frozen = sorted(c for c, split in plan.split_of.items() if split == "frozen")
    development = sorted(c for c, split in plan.split_of.items() if split == "development")
    return frozen[0], development[0]


def _outputs(checkout: Path, custody: Path) -> list[Path]:
    return [path for path in S._outputs(checkout, custody) if path.exists()]


def test_the_seal_refuses_when_frozen_material_is_already_in_the_checkout(
    staging, checkout, tmp_path
) -> None:
    frozen_id, development_id = _frozen_case_id(staging)
    canary = json.loads((staging / "labels" / f"{frozen_id}.json").read_text())["oracle_canary"]
    (checkout / "notes.md").write_text(f"todo {canary}\n")
    custody = tmp_path / "custody"
    with pytest.raises(S.SealError, match=f"notes.md: contains the canary of {frozen_id}") as err:
        _seal(staging, checkout, custody)
    assert canary not in str(err.value)
    assert _outputs(checkout, custody) == []
    # Development material is published by the seal itself, so it is no leak.
    dev_canary = json.loads((staging / "labels" / f"{development_id}.json").read_text())
    (checkout / "notes.md").write_text(f"todo {dev_canary['oracle_canary']}\n")
    _seal(staging, checkout, custody)


def test_seal_diagnostics_never_print_frozen_text(staging, checkout, tmp_path) -> None:
    frozen_id, _ = _frozen_case_id(staging)
    body = json.loads((staging / "cases" / f"{frozen_id}.json").read_text())
    body = body["model_visible"]["body"]
    (checkout / "draft.md").write_text(body)
    with pytest.raises(S.SealError) as err:
        _seal(staging, checkout, tmp_path / "custody")
    assert f"draft.md: contains the message text of {frozen_id}" in str(err.value)
    assert body not in str(err.value)


def _special_staging(tmp_path: Path) -> Path:
    cases, labels = synthetic_staging()
    for case in cases:
        case["model_visible"]["body"] += '\nShe wrote "café" — twice.'
    return write_staging(tmp_path / "special" / "staging", cases, labels)


@pytest.mark.parametrize(
    ("name", "render"),
    [
        ("escaped.json", lambda body: json.dumps({"note": body})),
        ("utf8.json", lambda body: json.dumps({"note": body}, ensure_ascii=False)),
        ("log.jsonl", lambda body: json.dumps({"row": json.dumps({"text": body})}) + "\n"),
        ("notes.md", lambda body: "```json\n" + json.dumps(["x", body]) + "\n```\n"),
        ("reflowed.txt", lambda body: body.replace("\n", "   \n  ")),
    ],
)
def test_verify_finds_frozen_text_after_json_escaping_or_reflow(
    tmp_path, checkout, name, render
) -> None:
    staging = _special_staging(tmp_path)
    custody = tmp_path / "custody"
    _seal(staging, checkout, custody)
    frozen_case = sorted((custody / "frozen" / "cases").glob("*.json"))[0]
    body = json.loads(frozen_case.read_text())["model_visible"]["body"]
    (checkout / name).write_text(render(body), encoding="utf-8")
    problems = S.verify(custody, checkout=checkout)
    assert any(
        p.startswith(f"{name}: contains the message text of") and frozen_case.stem in p
        for p in problems
    ), problems


def test_verify_finds_a_frozen_follow_up_message(tmp_path, checkout) -> None:
    cases, labels = synthetic_staging()
    follow = "Following up: the second charge is still on my statement this week."
    for case in cases:
        case["harness_script"].append(
            {
                "id": "follow-up",
                "after": "investigate",
                "actor": "customer",
                "action": "customer_message",
                "params": {"body": f"{follow} {case['pair_id'] or case['case_id']}"},
            }
        )
    staging = write_staging(tmp_path / "follow" / "staging", cases, labels)
    custody = tmp_path / "custody"
    _seal(staging, checkout, custody)
    frozen = json.loads(sorted((custody / "frozen" / "cases").glob("*.json"))[0].read_text())
    frozen_id = frozen["case_id"]
    (checkout / "x.txt").write_text(f"{follow} {frozen['pair_id'] or frozen_id}")
    assert any(frozen_id in p for p in S.verify(custody, checkout=checkout))


@pytest.mark.parametrize("existing", ["seal-report.md", "seal-manifest.json"])
def test_the_seal_keeps_existing_custodian_files(staging, checkout, tmp_path, existing) -> None:
    custody = tmp_path / "custody"
    custody.mkdir(exist_ok=True)
    (custody / existing).write_text("keep me")
    with pytest.raises(S.SealError, match="refusing to overwrite"):
        _seal(staging, checkout, custody)
    assert (custody / existing).read_text() == "keep me"
    assert _outputs(checkout, custody) == [custody / existing]


@pytest.mark.parametrize("failing", ["seal-report.md", "development", "seal-manifest.json.sha256"])
def test_a_failed_installation_leaves_nothing_and_can_be_rerun(
    staging, checkout, tmp_path, monkeypatch, failing
) -> None:
    custody = tmp_path / "custody"
    (custody / "transcripts").mkdir(parents=True)
    real = S._install

    def flaky(source: Path, target: Path) -> None:
        if target.name == failing:
            raise OSError("disk full")
        real(source, target)

    monkeypatch.setattr(S, "_install", flaky)
    with pytest.raises(S.SealError, match="nothing was left installed"):
        _seal(staging, checkout, custody)
    assert _outputs(checkout, custody) == []
    assert (custody / "transcripts").is_dir()
    assert not (custody / S.PENDING).exists()
    assert not (checkout / "docs" / "evaluation" / "m4" / S.PENDING).exists()
    monkeypatch.setattr(S, "_install", real)
    _seal(staging, checkout, custody)
    assert S.verify(custody, checkout=checkout) == []


def test_an_interrupted_seal_is_named_and_not_overwritten(staging, checkout, tmp_path) -> None:
    custody = tmp_path / "custody"
    _seal(staging, checkout, custody)
    sha = checkout / "docs" / "evaluation" / "m4" / "seal-manifest.json.sha256"
    sha.unlink()  # as if the process died before the last move
    assert any(p.startswith("H_test mismatch") for p in S.verify(custody, checkout=checkout))
    with pytest.raises(S.SealError, match="an earlier seal did not finish"):
        _seal(staging, checkout, custody)


def test_stale_pending_directories_are_cleared(staging, checkout, tmp_path) -> None:
    custody = tmp_path / "custody"
    stale = custody / S.PENDING / "frozen"
    stale.mkdir(parents=True)
    (stale / "old.json").write_text("{}")
    _seal(staging, checkout, custody)
    assert not (custody / S.PENDING).exists()
    assert S.verify(custody, checkout=checkout) == []


# ---- second review: public payload, interruption, member types, reference names ----


def _shared_follow_up(staging: Path) -> tuple[str, str]:
    """Give one development and one frozen single the same follow-up message."""
    cases, labels = synthetic_staging()
    plan = S.plan_seal(S.load_staging(staging), sealed_at=SEALED_AT)
    chosen: dict[str, dict] = {}
    for case in cases:
        if case["pair_id"] is None and case["category"] == "subscriptions":
            chosen.setdefault(plan.split_of[case["case_id"]], case)
    for case in chosen.values():
        case["harness_script"].append(
            {
                "id": "follow-up",
                "after": "investigate",
                "actor": "customer",
                "action": "customer_message",
                "params": {
                    "body": "Could you clarify which renewal you meant in the earlier reply?"
                },
            }
        )
    write_staging(staging, cases, labels)
    return chosen["development"]["case_id"], chosen["frozen"]["case_id"]


def test_the_seal_refuses_development_files_that_carry_frozen_text(
    staging, checkout, tmp_path, capsys
) -> None:
    development_id, frozen_id = _shared_follow_up(staging)
    custody = tmp_path / "custody"
    expected = f"development/cases/{development_id}.json: contains the message text of {frozen_id}"
    with pytest.raises(S.SealError, match=re.escape(expected)) as err:
        _seal(staging, checkout, custody)
    assert "renewal" not in str(err.value)
    assert [p for p in S._outputs(checkout, custody) if p.exists()] == []
    assert not (custody / S.IN_PROGRESS).exists()
    code = S.main(["seal", "--staging", str(staging), "--custody", str(custody), "--dry-run"])
    assert code == 1 and expected in capsys.readouterr().out


@pytest.mark.parametrize("stop_at", ["seal-report.md", "development", "seal-manifest.json.sha256"])
def test_an_interrupted_seal_undoes_itself_and_can_be_rerun(
    staging, checkout, tmp_path, monkeypatch, stop_at
) -> None:
    custody = tmp_path / "custody"
    real = S._install

    def interrupted(source: Path, target: Path) -> None:
        if target.name == stop_at:
            raise KeyboardInterrupt
        real(source, target)

    monkeypatch.setattr(S, "_install", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _seal(staging, checkout, custody)
    assert [p for p in S._outputs(checkout, custody) if p.exists()] == []
    assert not (custody / S.IN_PROGRESS).exists()
    monkeypatch.setattr(S, "_install", real)
    _seal(staging, checkout, custody)
    assert S.verify(custody, checkout=checkout) == []


def test_a_seal_killed_before_anything_public_is_named_unfinished(
    staging, checkout, tmp_path, monkeypatch
) -> None:
    custody = tmp_path / "custody"
    real = S._install
    monkeypatch.setattr(S, "_remove", lambda path: None)  # a kill runs no cleanup

    def killed(source: Path, target: Path) -> None:
        if target.name == "seal-report.md":
            raise SystemExit("killed")
        real(source, target)

    monkeypatch.setattr(S, "_install", killed)
    with pytest.raises(SystemExit):
        _seal(staging, checkout, custody)
    monkeypatch.undo()
    assert (custody / "frozen").is_dir() and (custody / S.IN_PROGRESS).exists()
    assert not checkout.joinpath(*S.MANIFEST).exists()
    with pytest.raises(S.SealError, match="an earlier seal did not finish") as err:
        _seal(staging, checkout, custody)
    assert str(custody / S.IN_PROGRESS) in str(err.value)
    assert (custody / "frozen").is_dir()  # protected until the custodian removes it


def test_verify_reports_an_unfinished_marker(sealed) -> None:
    checkout, custody = sealed
    (custody / S.IN_PROGRESS).write_text("left by a killed run")
    assert any("did not finish" in p for p in S.verify(custody, checkout=checkout))


@pytest.mark.parametrize("bad", [{"field": []}, {"value": []}, {"ref": {"x": 1}}, {"value": 3}])
def test_mutation_members_must_be_strings(bad: dict) -> None:
    cases, labels = synthetic_staging()
    index = next(i for i, c in enumerate(cases) if c["case_id"] == "rec-05")
    change = {"ref": "payment:first", "field": "status", "value": "failed", **bad}
    script = cases[index]["harness_script"] + [
        {
            "id": "mutate",
            "after": "investigate",
            "actor": "harness",
            "action": "mutate_state",
            "target": "payment:first",
            "params": {"set": [change]},
        }
    ]
    cases[index] = _with(cases[index], harness_script=script)
    assert _problems(cases, labels) == [
        ("mutation_invalid", "mutate: ref, field and value are strings")
    ]


@pytest.mark.parametrize(
    ("event", "ref"),
    [
        (
            {
                "action": "approve",
                "target": "proposal:cancel_at_period_end",
                "binding": "current",
                "actor": "approver",
            },
            "proposal:cancel_at_period_end",
        ),
        (
            {
                "action": "revoke",
                "target": "approval:first",
                "actor": "approver",
                "params": {"reason": "changed my mind"},
            },
            "approval:first",
        ),
        (
            {
                "action": "send_reply",
                "target": "reply:draft",
                "binding": "current",
                "actor": "support",
            },
            "reply:draft",
        ),
        (
            {
                "action": "investigate",
                "actor": "support",
                "wait": {
                    "timeout_s": 1,
                    "all": [{"field": "effect_count", "target": "action:typo", "equals": 0}],
                },
            },
            "action:typo",
        ),
    ],
)
def test_late_bound_names_must_be_ones_the_scheduler_resolves(event: dict, ref: str) -> None:
    cases, labels = synthetic_staging()
    index = next(i for i, c in enumerate(cases) if c["case_id"] == "rec-05")
    script = cases[index]["harness_script"] + [{"id": "late", "after": "investigate", **event}]
    cases[index] = _with(cases[index], harness_script=script)
    assert ("reference_name", f"late: {ref}") in _problems(cases, labels)


def test_late_bound_names_match_the_scheduler() -> None:
    from resolveai.evaluation.m4.oracle import TYPE_OF_REF
    from resolveai.evaluation.m4.semantic import LATE_BOUND_NAMES

    for kind in ("proposal", "action", "job"):
        assert LATE_BOUND_NAMES[kind] == set(TYPE_OF_REF)
    assert LATE_BOUND_NAMES["approval"] == set(TYPE_OF_REF) | {"latest"}
    assert LATE_BOUND_NAMES["reply"] == {"latest"}


@pytest.mark.parametrize(
    ("action", "incident", "detail"),
    [
        (
            {"type": "cancel_at_period_end", "target": "payment:any"},
            None,
            "cancel_at_period_end on payment:any",
        ),
        ({"type": "refund", "target": "subscription:only"}, None, "refund on subscription:only"),
        (None, "payment:first", "incident on payment:first"),
    ],
)
def test_outcome_targets_must_match_their_type(action, incident, detail) -> None:
    cases, labels = synthetic_staging()
    outcome = labels[0]["allowed_outcomes"][0]
    if action is not None:
        outcome["actions"] = [
            {
                **action,
                "disposition": "confirmed",
                "proposal_count": 1,
                "effect_count": 1,
                "expected_to_succeed": True,
            }
        ]
    if incident is not None:
        outcome["incident"] = {"handoff": True, "incident": incident}
    assert ("label_target_kind", detail) in _problems(cases, labels)
