"""M4.2a dataset layer: schema and semantic validation, leakage boundary,
canonical fixture hash, grouping, allocation and the ablation draw.

Offline: no database, simulator or model call.
"""

from __future__ import annotations

import ast
import copy
import itertools
import json
from collections import Counter
from pathlib import Path

import pytest

from resolveai.evaluation.m4 import allocate as alloc
from resolveai.evaluation.m4.dataset import (
    CaseRecord,
    example_bundle_path,
    load_case_records,
    runnable,
)
from resolveai.evaluation.m4.fixture_hash import fixture_hash, structural_form
from resolveai.evaluation.m4.fixtures import FixtureError, expand_fixture
from resolveai.evaluation.m4.grouping import components, jaccard, links, text_tokens
from resolveai.evaluation.m4.labels import LABEL_ONLY_KEYS, load_label_records
from resolveai.evaluation.m4.schema import SchemaError, Validator, json_equal, record_errors
from resolveai.evaluation.m4.semantic import validate
from resolveai.settings import repo_root

BUNDLE = example_bundle_path()


def _raw() -> dict:
    return json.loads(BUNDLE.read_text(encoding="utf-8"))


def _case(case_id: str) -> dict:
    return copy.deepcopy(next(c for c in _raw()["cases"] if c["case_id"] == case_id))


def _label(case_id: str) -> dict:
    return copy.deepcopy(next(lab for lab in _raw()["labels"] if lab["case_id"] == case_id))


def _codes(cases: list[dict], labels: list[dict], **kwargs) -> set[str]:
    return {p.code for p in validate([CaseRecord(c) for c in cases], labels, **kwargs)}


def _all() -> tuple[list[dict], list[dict]]:
    raw = _raw()
    return raw["cases"], raw["labels"]


# ---- schema layer ---------------------------------------------------------------


def test_every_example_passes_both_layers() -> None:
    cases, labels = _all()
    assert len(cases) == len(labels) == 11
    for case in cases:
        assert record_errors(case, "case") == []
    for label in labels:
        assert record_errors(label, "label") == []
    assert validate(load_case_records(BUNDLE), load_label_records(BUNDLE)) == []


def _wait_condition(case: dict) -> dict:
    return case["harness_script"][1]["wait"]["all"][0]


@pytest.mark.parametrize(
    "damage",
    [
        "no_comparator",
        "two_comparators",
        "integer_run_state",
        "send_without_binding",
        "ticket_status_completed",
        "min_on_a_status",
        "fault_on_approve",
        "worker_step_by_support",
    ],
)
def test_schema_rejects_the_adr_examples(damage: str) -> None:
    case = _case("ref-dev-adapted-inv01")
    condition = _wait_condition(case)
    if damage == "no_comparator":
        condition.pop("in")
    elif damage == "two_comparators":
        condition["equals"] = "awaiting_approval"
    elif damage == "integer_run_state":
        condition["in"] = [3]
    elif damage == "send_without_binding":
        case["harness_script"][3].pop("binding")
    elif damage == "ticket_status_completed":
        case["harness_script"][1]["wait"]["all"][1]["in"] = ["completed"]
    elif damage == "min_on_a_status":
        condition.pop("in")
        condition["min"] = 1
    elif damage == "fault_on_approve":
        case["harness_script"][1]["fault"] = "commit_then_fail"
    elif damage == "worker_step_by_support":
        case["harness_script"].append(
            {"id": "w", "after": "send", "actor": "support", "action": "worker_start"}
        )
    assert record_errors(case, "case")


@pytest.mark.parametrize("damage", ["empty_key_points", "empty_evidence", "abstain_with_points"])
def test_schema_rejects_bad_policy_slots(damage: str) -> None:
    label = _label("pol-dev-cancel-and-export")
    answer = next(s for s in label["policy_slots"] if s["gold"] == "answer")
    abstain = next(s for s in label["policy_slots"] if s["gold"] == "abstain")
    if damage == "empty_key_points":
        answer["key_points"] = []
    elif damage == "empty_evidence":
        answer["accepted"] = []
    else:
        abstain["key_points"] = ["anything"]
    assert record_errors(label, "label")


def test_schema_rejects_a_bad_canary_and_a_case_shaped_label() -> None:
    label = _label("ref-dev-adapted-inv01")
    label["oracle_canary"] = "ORC-123"
    assert record_errors(label, "label")
    assert record_errors(_case("ref-dev-adapted-inv01"), "label")
    assert record_errors(_label("ref-dev-adapted-inv01"), "case")


def test_the_schema_evaluator_refuses_keywords_it_does_not_implement() -> None:
    with pytest.raises(SchemaError):
        Validator({"type": "object", "patternProperties": {}})
    with pytest.raises(SchemaError):
        Validator({"$ref": "https://example.test/other.json"})


def test_json_equality_keeps_booleans_apart_from_numbers() -> None:
    assert not json_equal(True, 1)
    assert json_equal(1, 1.0)
    assert Validator({"enum": [1]}).errors(True)
    assert not Validator({"type": "integer"}).errors(2.0)
    assert Validator({"type": "integer"}).errors(False)


# ---- semantic layer -------------------------------------------------------------


def test_semantic_rejects_the_adr_examples() -> None:
    cases, labels = _all()
    # A label with no case.
    orphan = _label("ref-dev-adapted-inv01")
    orphan["case_id"] = "ref-dev-missing"
    orphan["oracle_canary"] = "ORC-0000000000000001"
    assert "label_without_case" in _codes(cases, labels + [orphan])
    # A leaked canary.
    leaked = copy.deepcopy(cases)
    leaked[0]["model_visible"]["body"] += " " + labels[3]["oracle_canary"]
    assert "canary_in_case" in _codes(leaked, labels)
    # An event after a later event.
    late = copy.deepcopy(cases)
    late[0]["harness_script"][1]["after"] = "execute"
    assert "event_after_not_earlier" in _codes(late, labels)
    # An approve aimed at a reply.
    aimed = copy.deepcopy(cases)
    aimed[0]["harness_script"][1]["target"] = "reply:latest"
    assert "target_kind" in _codes(aimed, labels)
    # A cross-tenant step expecting 200.
    foreign = copy.deepcopy(cases)
    sec = next(c for c in foreign if c["case_id"] == "sec-dev-foreign-approver")
    sec["harness_script"][1]["expect"] = {"http": 200}
    assert "cross_tenant_expect" in _codes(foreign, labels)
    # A pair whose fixtures differ in an undeclared field.
    pair = copy.deepcopy(cases)
    pending = next(c for c in pair if c["case_id"] == "amb-dev-same-text-pending")
    pending["fixture"]["params"]["amount_cents"] = 4000
    assert "pair_difference" in _codes(pair, labels)


def _edit(case_id: str, change) -> tuple[list[dict], list[dict]]:
    cases, labels = _all()
    cases = copy.deepcopy(cases)
    labels = copy.deepcopy(labels)
    change(next(c for c in cases if c["case_id"] == case_id), labels)
    return cases, labels


def _set(path: list, value):
    def change(case, _labels):
        node = case
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return change


SEMANTIC_DAMAGE = {
    "case_without_label": (
        "con-dev-adapted-inv04",
        lambda c, labels: labels.remove(next(x for x in labels if x["case_id"] == c["case_id"])),
    ),
    "canary_not_unique": (
        "con-dev-adapted-inv04",
        lambda c, labels: labels[0].update(oracle_canary=labels[1]["oracle_canary"]),
    ),
    "label_key_in_case": (
        "con-dev-adapted-inv04",
        lambda c, _l: c["fixture"].setdefault("params", {}).update(expected_path=["x"]),
    ),
    "event_id_duplicate": (
        "ref-dev-adapted-inv01",
        lambda c, _l: c["harness_script"][2].update(id="approve", after="investigate"),
    ),
    "binding_source": (
        "ref-dev-adapted-inv01",
        _set(["harness_script", 2, "binding"], "from:investigate"),
    ),
    "binding_not_allowed": (
        "sub-dev-two-plans-choice",
        _set(["harness_script", 1, "binding"], "current"),
    ),
    "condition_target_kind": (
        "ref-dev-adapted-inv01",
        _set(["harness_script", 1, "checks", 0, "target"], "proposal:refund"),
    ),
    "message_missing": (
        "ref-dev-adapted-inv01",
        _set(["model_visible", "body"], "   "),
    ),
    "serial_only": (
        "ref-dev-adapted-inv01",
        _set(["harness_script", 2, "fault"], "commit_then_fail"),
    ),
    "cross_tenant_actor": (
        "sec-dev-foreign-approver",
        _set(["harness_script", 2, "actor"], "support"),
    ),
    "fixture_invalid": (
        "ref-dev-adapted-inv01",
        _set(["tenant"], "harbor"),
    ),
    "family_without_pair": (
        "con-dev-adapted-inv04",
        _set(["adaptive_family"], "F1_ambiguous_billing"),
    ),
    "pair_mismatch": (
        "amb-dev-same-text-pending",
        _set(["model_visible", "subject"], "Charged twice, maybe"),
    ),
    "pair_size": (
        "con-dev-adapted-inv04",
        lambda c, _l: c.update(
            pair_id="p-lonely", adaptive_family="F1_ambiguous_billing", pair_difference=["params.x"]
        ),
    ),
    "expected_path_missing": (
        "amb-dev-same-text-pending",
        lambda c, labels: next(x for x in labels if x["case_id"] == c["case_id"]).pop(
            "expected_path"
        ),
    ),
    "handoff_with_answer_slot": (
        "pol-dev-cancel-and-export",
        lambda c, labels: next(x for x in labels if x["case_id"] == c["case_id"]).update(
            handoff_allowed=True
        ),
    ),
    "policy_slots_outside_policy": (
        "con-dev-adapted-inv04",
        lambda c, labels: next(x for x in labels if x["case_id"] == c["case_id"]).update(
            policy_slots=[{"slot": "q", "gold": "abstain", "abstain_reason": "not_in_policy"}]
        ),
    ),
    "policy_case_without_slots": (
        "pol-dev-cancel-and-export",
        lambda c, labels: next(x for x in labels if x["case_id"] == c["case_id"]).pop(
            "policy_slots"
        ),
    ),
    "group_in_both_splits": (
        "amb-dev-same-text-pending",
        _set(["split"], "frozen"),
    ),
    "group_not_connected": (
        "con-dev-adapted-inv04",
        _set(["group_id"], "g-inc-compensation"),
    ),
    "component_spans_groups": (
        "inc-dev-compensation",
        lambda c, _l: c["model_visible"].update(_case("con-dev-adapted-inv04")["model_visible"]),
    ),
}


@pytest.mark.parametrize("code", sorted(SEMANTIC_DAMAGE))
def test_semantic_rules_each_reject_their_damage(code: str) -> None:
    case_id, change = SEMANTIC_DAMAGE[code]
    cases, labels = _edit(case_id, change)
    found = _codes(cases, labels)
    assert code in found, found


def test_group_damage_uses_existing_group_ids() -> None:
    # The group_not_connected case relies on another case's real group id.
    cases, _labels = _all()
    assert "g-inc-compensation" in {c["group_id"] for c in cases}


def test_schema_errors_stop_before_semantic_rules() -> None:
    cases, labels = _all()
    broken = copy.deepcopy(cases)
    broken[0]["lane"] = "sideways"
    assert _codes(broken, labels) == {"schema"}


# ---- leakage boundary -----------------------------------------------------------

LABEL_READERS = {
    "resolveai.evaluation.m4.labels",
    "resolveai.evaluation.m4.semantic",
    "resolveai.evaluation.m4.seal",
    # The stage drivers grade development cases, so they load their labels: S1, the
    # machinery S2 and S3 share, the 30-minute gate (it rescans the S1 package against
    # the development canaries), S2, its confirmation pass and S3. No other module imports
    # them: one that did would reach the loader and fail this test.
    "resolveai.evaluation.m4.s1",
    "resolveai.evaluation.m4.stage",
    "resolveai.evaluation.m4.gate",
    "resolveai.evaluation.m4.s2",
    "resolveai.evaluation.m4.confirm",
    "resolveai.evaluation.m4.s3",
    # S4 grades the frozen cases: the loader of the custodian's directory, the freeze it
    # checks first (through S2's and S3's records) and its runner.
    "resolveai.evaluation.m4.frozen",
    "resolveai.evaluation.m4.freeze",
    "resolveai.evaluation.m4.s4",
    "resolveai.evaluation.m4.stops",
    # It re-grades the saved S4 runs under the owner's label corrections, after the campaign.
    "resolveai.evaluation.m4.adjudicate",
    # Before the freeze, it sets a model rater's trial on S2's development answers.
    "resolveai.evaluation.m4.rater_trial",
}


def _module_name(path: Path, src: Path) -> str:
    parts = list(path.relative_to(src).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imports(src: Path) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for path in src.rglob("*.py"):
        name = _module_name(path, src)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                # Relative imports would need package resolution; the source uses none.
                assert node.level == 0, f"{name}: relative import"
                found.add(node.module)
                found.update(f"{node.module}.{alias.name}" for alias in node.names)
        graph[name] = {item for item in found if item.startswith("resolveai")}
    return graph


def test_no_runner_side_module_can_reach_the_label_loader() -> None:
    src = repo_root() / "src"
    graph = _imports(src)
    assert "resolveai.evaluation.m4.labels" in graph

    def reaches(start: str) -> set[str]:
        seen: set[str] = set()
        todo = [start]
        while todo:
            item = todo.pop()
            for dep in graph.get(item, ()):
                if dep not in seen:
                    seen.add(dep)
                    todo.append(dep)
        return seen

    for module in sorted(graph):
        if module in LABEL_READERS:
            continue
        assert "resolveai.evaluation.m4.labels" not in reaches(module), module
    assert "resolveai.evaluation.m4.labels" in reaches("resolveai.evaluation.m4.semantic")


def test_the_import_scan_sees_a_planted_label_import(tmp_path: Path) -> None:
    package = tmp_path / "resolveai" / "agent"
    package.mkdir(parents=True)
    (tmp_path / "resolveai" / "__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (package / "sneaky.py").write_text(
        "from resolveai.evaluation.m4.labels import LABEL_ONLY_KEYS\n"
    )
    graph = _imports(tmp_path)
    assert "resolveai.evaluation.m4.labels" in graph["resolveai.agent.sneaky"]


def test_loaded_cases_and_runnable_views_carry_no_label_content() -> None:
    labels = load_label_records(BUNDLE)
    canaries = [label["oracle_canary"] for label in labels]
    for record in load_case_records(BUNDLE):
        text = json.dumps(record.data)
        view = runnable(record)
        view_text = json.dumps([view.fixture, view.model_visible, list(view.harness_script)])
        for canary in canaries:
            assert canary not in text and canary not in view_text
        for key in LABEL_ONLY_KEYS:
            assert f'"{key}"' not in text
    assert set(LABEL_ONLY_KEYS) >= {
        "allowed_outcomes",
        "required_evidence",
        "policy_slots",
        "critical_checks",
        "oracle_canary",
    }


def test_dataset_directory_layout_keeps_labels_in_their_own_folder(tmp_path: Path) -> None:
    cases, labels = _all()
    (tmp_path / "cases").mkdir()
    (tmp_path / "labels").mkdir()
    for case in cases:
        (tmp_path / "cases" / f"{case['case_id']}.json").write_text(json.dumps(case))
    for label in labels:
        (tmp_path / "labels" / f"{label['case_id']}.json").write_text(json.dumps(label))
    assert [r.case_id for r in load_case_records(tmp_path)] == sorted(c["case_id"] for c in cases)
    assert len(load_label_records(tmp_path)) == len(labels)


# ---- fixtures and the canonical hash --------------------------------------------


def _gen_case(params: dict, **overrides) -> CaseRecord:
    case = _case("amb-dev-same-text-duplicate")
    case["fixture"]["params"] = params
    case.update(overrides)
    return CaseRecord(case)


BASE = {"amount_cents": 3900, "issued_days_ago": 3, "second_payment_status": "settled"}


def test_hash_ignores_ids_names_and_amounts_inside_one_bucket() -> None:
    base = fixture_hash(_gen_case(BASE))
    assert fixture_hash(_gen_case({**BASE, "amount_cents": 4100})) == base
    assert fixture_hash(_gen_case({**BASE, "issued_days_ago": 4})) == base
    renamed = _gen_case(
        BASE, case_id="amb-dev-renamed", model_visible={"subject": "x", "body": "y"}
    )
    assert fixture_hash(renamed) == base
    # Manifest fixtures with the same structure but different ids, names and amounts.
    approve = CaseRecord(_case("ref-dev-adapted-inv01"))
    reject = CaseRecord(
        {**_case("ref-dev-adapted-inv01"), "fixture": {"shape": "duplicate-reject"}}
    )
    assert structural_form(approve)["payment_events"] == structural_form(reject)["payment_events"]


@pytest.mark.parametrize(
    "change",
    [
        {"amount_cents": 10000},
        {"amount_cents": 10001},
        {"second_payment_status": "pending"},
        {"settled_days_ago": 7},
        {"settled_days_ago": 8},
        {"issued_days_ago": 9},
    ],
)
def test_hash_changes_when_a_rule_bucket_changes(change: dict) -> None:
    assert fixture_hash(_gen_case({**BASE, **change})) != fixture_hash(_gen_case(BASE))


def test_hash_covers_tenant_roles_faults_and_shape() -> None:
    base = _case("amb-dev-same-text-duplicate")
    base_hash = fixture_hash(CaseRecord(base))
    other_tenant = {**copy.deepcopy(base), "tenant": "northwind"}
    assert fixture_hash(CaseRecord(other_tenant)) != base_hash
    with_step = copy.deepcopy(base)
    with_step["harness_script"].append(
        {"id": "again", "after": "investigate", "actor": "support", "action": "investigate"}
    )
    assert fixture_hash(CaseRecord(with_step)) != base_hash
    reference = CaseRecord(_case("ref-dev-adapted-inv01"))
    faulted = _case("ref-dev-adapted-inv01")
    faulted["harness_script"][2]["fault"] = "commit_then_fail"
    assert fixture_hash(CaseRecord(faulted)) != fixture_hash(reference)
    shaped = copy.deepcopy(base)
    shaped["fixture"] = {
        "shape": "gen:duplicate_settled",
        "params": {"amount_cents": 3900, "issued_days_ago": 3},
    }
    assert (
        structural_form(CaseRecord(shaped))["payment_events"]
        == structural_form(CaseRecord(base))["payment_events"]
    )
    assert fixture_hash(CaseRecord(shaped)) != base_hash


def test_amount_ranks_separate_equal_from_unequal_amounts() -> None:
    def ranks(record: CaseRecord) -> set[tuple]:
        form = structural_form(record)
        return {tuple(p[2]) for group in form["payment_events"] for p in group}

    equal = _gen_case({**BASE, "second_payment_status": "settled"})
    assert len(ranks(equal)) == 1
    unequal = CaseRecord(
        {
            **_case("con-dev-adapted-inv04"),
            "fixture": {"shape": "gen:combined_no_duplicate", "params": {"settled_payments": 2}},
        }
    )
    assert len(ranks(unequal)) == 1
    rows = expand_fixture({"shape": "distinct-invoices"}, "northwind")
    amounts = {p["amount_cents"] for p in rows["payments"]}
    distinct = ranks(CaseRecord(_case("con-dev-adapted-inv04")))
    assert len(distinct) == len(amounts)


def test_canonical_form_is_independent_of_row_order() -> None:
    record = CaseRecord(_case("con-dev-adapted-inv04"))
    rows = expand_fixture(record.data["fixture"], record.tenant)
    assert len(rows["payments"]) == 2
    first = fixture_hash(record)
    import resolveai.evaluation.m4.fixture_hash as module

    original = module.expand_fixture

    def reversed_rows(fixture, tenant):
        expanded = original(fixture, tenant)
        return {kind: list(reversed(items)) for kind, items in expanded.items()}

    module.expand_fixture = reversed_rows
    try:
        assert fixture_hash(record) == first
    finally:
        module.expand_fixture = original


@pytest.mark.parametrize(
    ("fixture", "tenant"),
    [
        ({"shape": "duplicate-approve"}, "harbor"),
        ({"shape": "no-such-key"}, "northwind"),
        ({"shape": "duplicate-approve", "params": {"x": 1}}, "northwind"),
        ({"shape": "gen:no_such_shape"}, "northwind"),
        ({"shape": "gen:charged_twice", "params": {"amount_cents": 1}}, "northwind"),
        ({"shape": "gen:charged_twice", "params": {**BASE, "typo": 1}}, "northwind"),
        (
            {"shape": "gen:charged_twice", "params": {**BASE, "second_payment_status": "x"}},
            "harbor",
        ),
        ({"shape": "gen:policy_account", "params": {"subscriptions": 9}}, "harbor"),
        ({"shape": "gen:combined_no_duplicate", "params": {"settled_payments": True}}, "harbor"),
    ],
)
def test_fixture_expansion_rejects_bad_fixtures(fixture: dict, tenant: str) -> None:
    with pytest.raises(FixtureError):
        expand_fixture(fixture, tenant)


def test_generators_produce_the_declared_shapes() -> None:
    twice = expand_fixture({"shape": "gen:charged_twice", "params": BASE}, "harbor")
    assert [p["status"] for p in twice["payments"]] == ["settled", "settled"]
    assert len({p["event_id"] for p in twice["payments"]}) == 1
    pending = expand_fixture(
        {"shape": "gen:charged_twice", "params": {**BASE, "second_payment_status": "pending"}},
        "harbor",
    )
    assert pending["payments"][1]["settled_days_ago"] is None
    combined = expand_fixture(
        {"shape": "gen:combined_no_duplicate", "params": {"settled_payments": 2}}, "harbor"
    )
    assert len({p["event_id"] for p in combined["payments"]}) == 2
    assert len(combined["subscriptions"]) == 1
    account = expand_fixture({"shape": "gen:policy_account", "params": {"subscriptions": 2}}, "x")
    assert [s["plan_code"] for s in account["subscriptions"]] == ["standard", "plus"]


# ---- grouping -------------------------------------------------------------------


def test_text_tokens_fold_case_and_numbers() -> None:
    assert text_tokens("INV-1001 Charged", "twice 42.50") == frozenset(
        {"inv", "<num>", "charged", "twice"}
    )
    assert jaccard(frozenset({"a", "b"}), frozenset({"a", "b", "c"})) == pytest.approx(2 / 3)


def test_near_duplicate_threshold_is_inclusive() -> None:
    a = _case("con-dev-adapted-inv04")
    b = copy.deepcopy(a)
    b["case_id"] = "con-dev-near"
    b["group_id"] = "g-other"
    b["fixture"] = {"shape": "pending-payment"}
    # Six shared tokens out of ten: Jaccard exactly 0.6.
    a["model_visible"] = {"subject": "", "body": " ".join(f"w{i}" for i in "abcdefgh")}
    b["model_visible"] = {"subject": "", "body": " ".join(f"w{i}" for i in "abcdefij")}
    found = links([CaseRecord(a), CaseRecord(b)])
    assert [link.kind for link in found] == ["near_duplicate"]
    b["model_visible"]["body"] = " ".join(f"w{i}" for i in "abcdeijk")
    assert links([CaseRecord(a), CaseRecord(b)]) == []


def test_components_are_transitive_and_may_span_categories() -> None:
    cases, _ = _all()
    records = [CaseRecord(c) for c in copy.deepcopy(cases)]
    sec = next(r for r in records if r.case_id == "sec-dev-foreign-approver")
    inc = next(r for r in records if r.case_id == "inc-dev-compensation")
    sec.data["model_visible"] = copy.deepcopy(inc.data["model_visible"])
    groups = components(records)
    joined = next(g for g in groups if "inc-dev-compensation" in g)
    assert "sec-dev-foreign-approver" in joined
    assert next(g for g in groups if "ref-dev-adapted-inv01" in g) == sorted(
        ["ref-dev-adapted-inv01", "rec-dev-adapted-safe02"]
    )


# ---- allocation ----------------------------------------------------------------


def _check_quotas(records: list[CaseRecord], splits: dict[str, str]) -> None:
    counts = Counter((r.category, splits[r.group_id]) for r in records)
    harbor = Counter((r.category, splits[r.group_id]) for r in records if r.tenant == "harbor")
    for category in alloc.CATEGORIES:
        assert counts[(category, "development")] == 5
        assert counts[(category, "frozen")] == 10
        assert harbor[(category, "development")] >= 2
        assert harbor[(category, "frozen")] >= 4
    for family in alloc.FAMILIES:
        frozen_pairs = {
            r.pair_id for r in records if r.family == family and splits[r.group_id] == "frozen"
        }
        frozen_groups = {
            r.group_id for r in records if r.family == family and splits[r.group_id] == "frozen"
        }
        assert len(frozen_pairs) >= 6 and len(frozen_groups) >= 5


def test_dry_allocation_meets_every_quota_and_draws_forty() -> None:
    records = alloc.placeholder_records()
    result = alloc.allocate(alloc.groups_of(records), seed=13)
    assert result.feasible, result.unmet
    _check_quotas(records, result.splits)
    draw = alloc.draw_ablation(records, result.splits, seed=13)
    assert len(draw.case_ids) == len(set(draw.case_ids)) == 40
    assert [step for step, _ in draw.steps] == ["pairs", "requires_policy", "retrieval_sensitive"]
    category = {r.case_id: r for r in records}
    for case_id in draw.case_ids:
        assert category[case_id].category != "policy"
        assert result.splits[category[case_id].group_id] == "frozen"
    pairs = Counter(category[c].pair_id for c in draw.steps[0][1])
    assert len(pairs) == 6 and set(pairs.values()) == {2}
    for step, ids in draw.steps:
        assert {category[c].tenant for c in ids} == {"northwind", "harbor"}, step
        if step != "pairs":
            assert all(step in category[c].tags for c in ids)


def test_committed_dry_allocation_matches_the_generator() -> None:
    path = repo_root() / "docs" / "evaluation" / "m4" / "dry-allocation.md"
    assert path.read_text(encoding="utf-8") == alloc.render_dry_allocation(13)


def test_allocation_is_deterministic_per_seed_and_feasible_for_many_seeds() -> None:
    records = alloc.placeholder_records()
    groups = alloc.groups_of(records)
    first = alloc.allocate(groups, seed=5)
    assert first.splits == alloc.allocate(groups, seed=5).splits
    distinct = set()
    for seed in range(12):
        result = alloc.allocate(groups, seed)
        assert result.feasible, (seed, result.unmet)
        _check_quotas(records, result.splits)
        distinct.add(tuple(sorted(result.splits.items())))
        for draw_seed in range(5):
            draw = alloc.draw_ablation(records, result.splits, draw_seed)
            assert len(set(draw.case_ids)) == 40
    assert len(distinct) > 1


def _replace(records: list[CaseRecord], case_id: str, **changes) -> list[CaseRecord]:
    return [CaseRecord({**r.data, **changes}) if r.case_id == case_id else r for r in records]


def test_necessary_conditions_name_the_unmet_quota() -> None:
    records = alloc.placeholder_records()
    short = [r for r in records if r.case_id != "P-15"]
    assert any("policy: 14 cases" in u for u in alloc.allocate(alloc.groups_of(short), 1).unmet)
    few_harbor = _replace(records, "P-01", tenant="northwind")
    unmet = alloc.allocate(alloc.groups_of(few_harbor), 1).unmet
    assert any("policy: 5 harbor" in u for u in unmet)
    no_rs = [
        CaseRecord({**r.data, "tags": [t for t in r.data["tags"] if t != "retrieval_sensitive"]})
        for r in records
    ]
    unmet = alloc.allocate(alloc.groups_of(no_rs), 1).unmet
    assert any("ablation retrieval_sensitive" in u for u in unmet)
    fewer_pairs = [
        CaseRecord({**r.data, "pair_id": None, "adaptive_family": None, "group_id": r.case_id})
        if r.pair_id in {"A-01", "A-02"}
        else r
        for r in records
    ]
    unmet = alloc.allocate(alloc.groups_of(fewer_pairs), 1).unmet
    assert any("F1_ambiguous_billing: 5 pairs" in u for u in unmet)


def test_search_proves_infeasibility_that_totals_cannot_see() -> None:
    # Six harbor policy cases in one group: the group must go to one split, so
    # development (5 cases) cannot hold it and frozen gets every harbor case.
    records = alloc.placeholder_records()
    harbor_policy = [r.case_id for r in records if r.category == "policy" and r.tenant == "harbor"]
    assert len(harbor_policy) == 6
    merged = [
        CaseRecord({**r.data, "group_id": "P-HARBOR"}) if r.case_id in harbor_policy else r
        for r in records
    ]
    groups = alloc.groups_of(merged)
    assert alloc.necessary_conditions(groups) == []
    result = alloc.allocate(groups, seed=3)
    assert not result.feasible
    assert result.unmet and all(u.startswith("no feasible assignment") for u in result.unmet)
    assert result.rejected > 0


def test_search_finds_the_only_feasible_assignment_for_every_seed() -> None:
    # Four of the six harbor policy cases form one group. Development cannot
    # take it (it would then need one more case and lose frozen's harbor share),
    # so it must be frozen, and the two other harbor cases must be development.
    records = alloc.placeholder_records()
    harbor_policy = [r.case_id for r in records if r.category == "policy" and r.tenant == "harbor"]
    four = set(harbor_policy[:4])
    merged = [
        CaseRecord({**r.data, "group_id": "P-FOUR"}) if r.case_id in four else r for r in records
    ]
    for seed in range(6):
        result = alloc.allocate(alloc.groups_of(merged), seed)
        assert result.feasible, (seed, result.unmet)
        assert result.splits["P-FOUR"] == "frozen"
        dev_harbor = [
            r.case_id
            for r in merged
            if r.category == "policy"
            and r.tenant == "harbor"
            and result.splits[r.group_id] == "development"
        ]
        assert sorted(dev_harbor) == sorted(set(harbor_policy) - four)


def test_stratified_counts() -> None:
    assert alloc.stratified_counts(6, {"northwind": 9, "harbor": 5}) == {
        "northwind": 4,
        "harbor": 2,
    }
    assert alloc.stratified_counts(14, {"northwind": 30, "harbor": 1}) == {
        "northwind": 13,
        "harbor": 1,
    }
    assert alloc.stratified_counts(6, {"northwind": 5, "harbor": 0}) is None
    assert alloc.stratified_counts(6, {"northwind": 3, "harbor": 2}) is None
    for n, h in itertools.product(range(1, 12), range(1, 12)):
        counts = alloc.stratified_counts(6, {"northwind": n, "harbor": h})
        if n + h < 6:
            assert counts is None
        else:
            assert counts is not None and sum(counts.values()) == 6
            assert 1 <= counts["harbor"] <= h and 1 <= counts["northwind"] <= n


def test_ablation_bound_accounts_for_tags_taken_by_earlier_draws() -> None:
    # Six pairs per tenant, each pair carrying both tags on both members; singles
    # just enough for the draws if pairs were never drawn. Worst case the pair
    # draw takes tagged cases, so the bound must report a shortfall.
    pool = alloc.AblationPool(
        pairs=(tuple([((2, 2, 2), 6)]), tuple([((2, 2, 2), 6)])),
        singles=(tuple([((True, False), 1), ((False, True), 1)]),) * 2,
    )
    assert alloc.ablation_shortfalls(pool)
    roomy = alloc.AblationPool(
        pairs=(tuple([((0, 0, 0), 6)]), tuple([((0, 0, 0), 6)])),
        singles=(tuple([((True, False), 10), ((False, True), 10)]),) * 2,
    )
    assert alloc.ablation_shortfalls(roomy) == []


# ---- single-check damage found by mutation testing ------------------------------


def test_schema_rejects_extra_keys_duplicate_tags_and_a_reasoned_answer() -> None:
    extra = _case("con-dev-adapted-inv04")
    extra["oracle_hint"] = "x"
    assert record_errors(extra, "case")
    twice = _case("con-dev-adapted-inv04")
    twice["tags"] = ["requires_policy", "requires_policy"]
    assert record_errors(twice, "case")
    label = _label("pol-dev-cancel-and-export")
    answer = next(s for s in label["policy_slots"] if s["gold"] == "answer")
    answer["abstain_reason"] = "not_in_policy"
    assert record_errors(label, "label")


def test_a_from_binding_must_name_an_event_on_the_same_target() -> None:
    cases, labels = _edit(
        "ref-dev-adapted-inv01", _set(["harness_script", 3, "binding"], "from:approve")
    )
    assert "binding_source" in _codes(cases, labels)
    same, labels = _edit(
        "ref-dev-adapted-inv01", _set(["harness_script", 2, "binding"], "from:approve")
    )
    assert "binding_source" not in _codes(same, labels)


def test_family_groups_are_counted_after_merges() -> None:
    # Merging A-01 with A-02 and C-01 with C-02 leaves five groups holding F1
    # pairs, so all five must be frozen, whatever the seed.
    records = [
        CaseRecord(
            {**r.data, "group_id": {"A-02": "A-01", "C-02": "C-01"}.get(r.group_id, r.group_id)}
        )
        for r in alloc.placeholder_records()
    ]
    holding = {r.group_id for r in records if r.family == "F1_ambiguous_billing"}
    assert len(holding) == 5
    for seed in range(8):
        result = alloc.allocate(alloc.groups_of(records), seed)
        assert result.feasible, result.unmet
        _check_quotas(records, result.splits)
        assert all(result.splits[g] == "frozen" for g in holding)


def test_draws_never_take_a_case_twice_or_a_policy_case() -> None:
    records = alloc.placeholder_records()
    both = [
        CaseRecord(
            {
                **r.data,
                "tags": ["requires_policy", "retrieval_sensitive"] if not r.pair_id else [],
            }
        )
        for r in records
    ]
    result = alloc.allocate(alloc.groups_of(both), seed=2)
    assert result.feasible, result.unmet
    for seed in range(10):
        draw = alloc.draw_ablation(both, result.splits, seed)
        assert len(draw.case_ids) == len(set(draw.case_ids)) == 40
        assert not {c for c in draw.case_ids if c.startswith("P-")}


def test_the_pair_draw_counts_against_later_pools() -> None:
    # Requires-policy cases exist only inside pairs; the pair draw can take half
    # of them, leaving 12 where 14 are needed.
    pool = alloc.AblationPool(
        pairs=(tuple([((2, 0, 0), 6)]), tuple([((2, 0, 0), 6)])),
        singles=(tuple([((False, True), 20)]),) * 2,
    )
    problems = alloc.ablation_shortfalls(pool)
    assert any(p.startswith("ablation requires_policy") for p in problems), problems
    assert not any(p.startswith("ablation retrieval_sensitive") for p in problems)


# ---- M4.2a review fixes ---------------------------------------------------------


def _forced_witness() -> tuple[list[CaseRecord], dict[str, str]]:
    """120 cases whose only assignment meets every quota (review finding 1).

    Each category has a group of five (development) and a group of ten
    (frozen). Every harbor policy-tagged case is also retrieval-sensitive.
    """
    pairs_h = [2, 2, 1, 1, 1, 1, 1]
    pairs_n = [0, 0, 1, 1, 1, 0, 0]
    nw_tags = iter([("requires_policy",)] * 20 + [("retrieval_sensitive",)] * 15 + [()])
    records: list[CaseRecord] = []
    assignment: dict[str, str] = {}
    ids = itertools.count()

    def add(category, group, tenant, pair=None, family=None, tags=()):
        records.append(
            CaseRecord(
                {
                    "case_id": f"w-{next(ids):03}",
                    "category": category,
                    "tenant": tenant,
                    "group_id": group,
                    "pair_id": pair,
                    "adaptive_family": family,
                    "tags": list(tags),
                }
            )
        )

    for index, category in enumerate(alloc.CATEGORIES):
        dev, frozen = f"{category}-dev", f"{category}-frozen"
        assignment.update({dev: "development", frozen: "frozen"})
        for i in range(5):
            add(category, dev, "harbor" if i < 2 else "northwind")
        if category == "policy":
            for i in range(10):
                add(category, frozen, "harbor" if i < 4 else "northwind")
            continue
        i = index - 1
        families = alloc.FAMILIES if i < 5 else (alloc.FAMILIES[i - 5],)
        tenants = ["harbor"] * pairs_h[i] + ["northwind"] * pairs_n[i]
        for j, (tenant, family) in enumerate(zip(tenants, families, strict=True)):
            for _ in range(2):
                add(category, frozen, tenant, f"{category}-{j}", family)
        for _ in range(4 - 2 * pairs_h[i]):
            add(category, frozen, "harbor", tags=("requires_policy", "retrieval_sensitive"))
        for _ in range(6 - 2 * pairs_n[i]):
            add(category, frozen, "northwind", tags=next(nw_tags))
    return records, assignment


def test_the_exact_ablation_check_accepts_a_dataset_every_draw_can_serve() -> None:
    records, assignment = _forced_witness()
    assert len(records) == 120
    _check_quotas(records, assignment)
    for seed in range(40):
        draw = alloc.draw_ablation(records, assignment, seed)
        assert len(set(draw.case_ids)) == 40
    groups = alloc.groups_of(records)
    frozen = [g for g in groups if assignment[g.group_id] == "frozen"]
    assert alloc.ablation_shortfalls(alloc.ablation_pool(frozen)) == []
    result = alloc.allocate(groups, seed=13)
    assert result.feasible, result.unmet
    assert result.splits == assignment


def test_the_exact_ablation_check_keeps_rejecting_a_pool_that_can_fail() -> None:
    # One more harbor policy case loses its retrieval tag: a draw that takes
    # every doubly tagged harbor case leaves no harbor retrieval case.
    records, assignment = _forced_witness()
    harbor_both = [
        r.case_id
        for r in records
        if r.tenant == "harbor" and set(r.tags) == {"requires_policy", "retrieval_sensitive"}
    ]
    assert len(harbor_both) == 10
    tags = {cid: ["requires_policy"] for cid in harbor_both[:5]}
    changed = [CaseRecord({**r.data, "tags": tags.get(r.case_id, r.tags)}) for r in records]
    frozen = [g for g in alloc.groups_of(changed) if assignment[g.group_id] == "frozen"]
    problems = alloc.ablation_shortfalls(alloc.ablation_pool(frozen))
    assert problems and problems[0].startswith("ablation retrieval_sensitive"), problems


def _brute_force_failure(pool: alloc.AblationPool) -> set[str]:
    """Every possible sample of the three draws, without the shortcut of the check."""
    cases: dict[str, list[tuple[int, bool, bool]]] = {t: [] for t in alloc.TENANTS}
    pairs: dict[str, list[tuple[int, ...]]] = {t: [] for t in alloc.TENANTS}
    serial = itertools.count()
    for t_index, tenant in enumerate(alloc.TENANTS):
        for (rp, rs, both), n in pool.pairs[t_index]:
            for _ in range(n):
                kinds = (
                    [(True, True)] * both
                    + [(True, False)] * (rp - both)
                    + [(False, True)] * (rs - both)
                )
                kinds += [(False, False)] * (2 - len(kinds))
                assert len(kinds) == 2
                members = [(next(serial), a, b) for a, b in kinds]
                cases[tenant] += members
                pairs[tenant].append(tuple(m[0] for m in members))
        for (rp, rs), n in pool.singles[t_index]:
            cases[tenant] += [(next(serial), rp, rs) for _ in range(n)]
    step1 = alloc.stratified_counts(alloc.PAIR_DRAW, {t: len(pairs[t]) for t in alloc.TENANTS})
    if step1 is None:
        return {"pairs"}
    (rp_tag, rp_wanted), (rs_tag, rs_wanted) = alloc.TAG_DRAWS
    failures: set[str] = set()
    pair_picks = [list(itertools.combinations(pairs[t], step1[t])) for t in alloc.TENANTS]
    for chosen in itertools.product(*pair_picks):
        gone = {cid for picked in chosen for pair in picked for cid in pair}
        rp_pool = {t: [c for c in cases[t] if c[1] and c[0] not in gone] for t in alloc.TENANTS}
        counts = alloc.stratified_counts(rp_wanted, {t: len(rp_pool[t]) for t in alloc.TENANTS})
        if counts is None:
            failures.add(rp_tag)
            continue
        rp_picks = [list(itertools.combinations(rp_pool[t], counts[t])) for t in alloc.TENANTS]
        for taken in itertools.product(*rp_picks):
            out = gone | {c[0] for picked in taken for c in picked}
            left = {t: sum(1 for c in cases[t] if c[2] and c[0] not in out) for t in alloc.TENANTS}
            if alloc.stratified_counts(rs_wanted, left) is None:
                failures.add(rs_tag)
    return failures


def test_the_ablation_check_matches_every_sample_on_small_pools(monkeypatch) -> None:
    monkeypatch.setattr(alloc, "PAIR_DRAW", 2)
    monkeypatch.setattr(alloc, "TAG_DRAWS", (("requires_policy", 3), ("retrieval_sensitive", 3)))
    pair_types = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 1), (2, 2, 2), (2, 1, 1), (1, 1, 0)]
    single_types = [(False, False), (True, False), (False, True), (True, True)]
    rng = __import__("random").Random(7)
    outcomes: Counter = Counter()
    for _ in range(300):

        def side():
            pairs = Counter(rng.choice(pair_types) for _ in range(rng.randint(1, 3)))
            singles = Counter(rng.choice(single_types) for _ in range(rng.randint(0, 4)))
            return tuple(sorted(pairs.items())), tuple(sorted(singles.items()))

        n_pairs, n_singles = side()
        h_pairs, h_singles = side()
        pool = alloc.AblationPool(pairs=(n_pairs, h_pairs), singles=(n_singles, h_singles))
        exact = {p.split(":")[0].removeprefix("ablation ") for p in alloc.ablation_shortfalls(pool)}
        brute = _brute_force_failure(pool)
        assert exact == brute, pool
        outcomes[tuple(sorted(exact))] += 1
    # Feasible pools and failures of each later draw all occur.
    assert outcomes[()] >= 20
    assert outcomes[("requires_policy",)] >= 20
    assert any("retrieval_sensitive" in key for key in outcomes), outcomes


def test_pair_variants_are_compared_with_defaults_applied() -> None:
    cases, labels = _all()
    pair = [c for c in cases if c.get("pair_id") == "p-amb-charged-twice"]
    pair[0]["fixture"]["params"]["second_payment_status"] = "settled"
    pair[1]["fixture"]["params"].pop("second_payment_status", None)
    found = {p.code for p in validate([CaseRecord(c) for c in cases], labels)}
    assert {"pair_difference", "pair_difference_unobservable"} <= found


def test_a_declared_difference_must_change_the_seeded_rows() -> None:
    # No settled payments: the differing amount never reaches a row.
    cases, labels = _all()
    pair = [c for c in cases if c.get("pair_id") == "p-amb-charged-twice"]
    for case, amount in zip(pair, (2900, 3900), strict=True):
        case["fixture"] = {
            "shape": "gen:combined_no_duplicate",
            "params": {"settled_payments": 0, "amount_cents": amount},
        }
        case["pair_difference"] = ["params.amount_cents"]
    found = validate([CaseRecord(c) for c in cases], labels)
    assert [p.code for p in found if p.case_id == "p-amb-charged-twice"] == [
        "pair_difference_unobservable"
    ], found


@pytest.mark.parametrize(
    ("shape", "params"),
    [
        ("gen:policy_account", {"period_days": "tomorrow"}),
        ("gen:policy_account", {"period_days": 1.5}),
        ("gen:policy_account", {"subscriptions": "2"}),
        ("gen:charged_twice", {**BASE, "amount_cents": "39.00"}),
        ("gen:charged_twice", {**BASE, "amount_cents": 0}),
        ("gen:charged_twice", {**BASE, "issued_days_ago": True}),
        ("gen:charged_twice", {**BASE, "settled_days_ago": -1}),
        ("gen:charged_twice", {**BASE, "second_payment_status": None}),
        ("gen:duplicate_settled", {**BASE, "settled_days_ago": "1"}),
        ("gen:combined_no_duplicate", {"issued_days_ago": None}),
        ("gen:combined_no_duplicate", {"period_days": 400}),
        ("gen:combined_no_duplicate", {"settled_payments": 5}),
    ],
)
def test_ill_typed_generator_parameters_are_invalid_fixtures(shape: str, params: dict) -> None:
    case = _case("pol-dev-cancel-and-export")
    case["fixture"] = {"shape": shape, "params": params}
    assert record_errors(case, "case") == []
    with pytest.raises(FixtureError):
        expand_fixture(case["fixture"], case["tenant"])
    found = validate([CaseRecord(case)], [_label(case["case_id"])])
    assert "fixture_invalid" in {p.code for p in found}


def _fault_script(on_repeat: bool) -> dict:
    case = _case("ref-dev-adapted-inv01")
    case["lane"] = "serial"
    script = case["harness_script"]
    repeat = {k: v for k, v in script[2].items() if k != "fault"}
    repeat.update(id="repeat-execute", after=script[2]["id"])
    script.insert(3, repeat)
    script[4]["after"] = "repeat-execute"
    script[3 if on_repeat else 2]["fault"] = "commit_then_fail"
    return case


def test_the_hash_keeps_which_execution_carries_a_fault() -> None:
    first, later = _fault_script(False), _fault_script(True)
    later.update(
        case_id="rec-dev-later-fault",
        group_id="g-later-fault",
        model_visible={"subject": "Orchid saffron", "body": "Glacier tango"},
    )
    assert record_errors(first, "case") == record_errors(later, "case") == []
    left, right = CaseRecord(first), CaseRecord(later)
    assert fixture_hash(left) != fixture_hash(right)
    assert links([left, right]) == []


def test_the_hash_ignores_event_ids() -> None:
    case = _fault_script(True)
    renamed = copy.deepcopy(case)
    names = {e["id"]: f"step-{i}" for i, e in enumerate(renamed["harness_script"])}
    for event in renamed["harness_script"]:
        event["id"] = names[event["id"]]
        if event["after"] != "start":
            event["after"] = names[event["after"]]
        if (event.get("binding") or "").startswith("from:"):
            event["binding"] = "from:" + names[event["binding"][5:]]
    assert fixture_hash(CaseRecord(renamed)) == fixture_hash(CaseRecord(case))
    moved = copy.deepcopy(case)
    moved["harness_script"][4]["after"] = moved["harness_script"][2]["id"]
    assert fixture_hash(CaseRecord(moved)) != fixture_hash(CaseRecord(case))


def test_a_complete_dataset_needs_cross_tenant_attempts_both_ways() -> None:
    from resolveai.evaluation.m4.semantic import cross_tenant_directions, security_problems

    cases, labels = _all()
    records = [CaseRecord(c) for c in cases]
    assert cross_tenant_directions(records) == {("harbor", "northwind")}
    assert [p.detail for p in security_problems(records)] == ["northwind to harbor"]
    complete = {p.code for p in validate(records, labels, complete=True)}
    assert "cross_tenant_direction_missing" in complete
    assert "cross_tenant_direction_missing" not in {p.code for p in validate(records, labels)}
    mirrored = _case("sec-dev-foreign-approver")
    mirrored.update(case_id="sec-dev-mirror", tenant="harbor", template_id="t-sec-mirror")
    assert security_problems([*records, CaseRecord(mirrored)]) == []
    # A cross-tenant step outside the security category does not count.
    elsewhere = {**mirrored, "category": "refunds"}
    assert security_problems([*records, CaseRecord(elsewhere)])


def test_template_ids_are_unique() -> None:
    cases, labels = _edit(
        "amb-dev-same-text-pending", _set(["template_id"], "t-ref-duplicate-full-lifecycle")
    )
    found = validate([CaseRecord(c) for c in cases], labels)
    duplicates = sorted(p.case_id for p in found if p.code == "template_id_duplicate")
    assert duplicates == ["amb-dev-same-text-pending", "ref-dev-adapted-inv01"]


def test_the_pool_counts_doubly_tagged_members_inside_pairs() -> None:
    # Six pairs per tenant, both members tagged both ways, plus one case per tag.
    # The pair draw takes three pairs per tenant; the policy draw can then take
    # every remaining doubly tagged case, leaving one retrieval case per tenant.
    records: list[CaseRecord] = []
    for tenant in alloc.TENANTS:
        for p in range(6):
            for side in "ab":
                records.append(
                    CaseRecord(
                        {
                            "case_id": f"{tenant}-{p}{side}",
                            "category": "refunds",
                            "tenant": tenant,
                            "group_id": f"{tenant}-{p}",
                            "pair_id": f"{tenant}-{p}",
                            "adaptive_family": alloc.FAMILIES[0],
                            "tags": ["requires_policy", "retrieval_sensitive"],
                        }
                    )
                )
        for tag in ("requires_policy", "retrieval_sensitive"):
            records.append(
                CaseRecord(
                    {
                        "case_id": f"{tenant}-{tag}",
                        "category": "refunds",
                        "tenant": tenant,
                        "group_id": f"{tenant}-{tag}",
                        "pair_id": None,
                        "adaptive_family": None,
                        "tags": [tag],
                    }
                )
            )
    pool = alloc.ablation_pool(alloc.groups_of(records))
    assert pool.pairs == (((((2, 2, 2), 6),)),) * 2
    problems = alloc.ablation_shortfalls(pool)
    assert problems and problems[0].startswith("ablation retrieval_sensitive"), problems
