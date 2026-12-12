"""Semantic pre-seal validator (ADR 0013 section 3, second validation layer).

The schema layer checks one record at a time. This layer checks the rules that
span records: case, label and template ids are unique and case and label ids
pair one to one; an adapted case names a real smoke check and a template case
names none; the ``harness`` actor performs only worker and state-mutation steps;
every static reference (ticket, payment, subscription, incident and the others
the seeder could name) in a script or a label outcome is one the seeded fixture
exports, and every state mutation is one the seeder applies; canaries are unique and never
appear in a case; no label field name appears in a case; events follow earlier
events; ``from:`` bindings name earlier events on the same target; each action
and each check aims at the right kind of target; message bodies are present;
cross-tenant steps expect 403 or 404; worker and fault steps sit only in the
serial lane; pairs share group, tenant, family, lane and text, run the same
script apart from its assertions (``checks``, ``expect``), and their fixtures,
with every default parameter applied, differ exactly in the declared fields
and expand to different rows; pair variants carry ``expected_path``;
``handoff_allowed`` never comes with an ``answer`` slot; only policy cases have
policy slots; fixtures expand; declared groups match the link components and
never span both splits; and, for a complete dataset, the allocation quotas
and security cases that attempt cross-tenant access in both directions.

Every problem has a stable code so tests and reports can name the rule.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from resolveai.evaluation.m4.allocate import allocate, groups_of
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.fixtures import (
    MUTATIONS,
    STATIC_REF_KINDS,
    FixtureError,
    expand_fixture,
    fixture_aliases,
    normalized_fixture,
)
from resolveai.evaluation.m4.grouping import components, links
from resolveai.evaluation.m4.labels import LABEL_ONLY_KEYS
from resolveai.evaluation.m4.schema import record_errors
from resolveai.settings import repo_root


@dataclass(frozen=True)
class Problem:
    code: str
    case_id: str
    detail: str = ""


BINDING_ACTIONS = {"approve", "reject", "execute", "send_reply", "reject_reply"}
# Allowed target kinds per action; None means the action takes no target.
ACTION_TARGETS: dict[str, frozenset[str] | None] = {
    "investigate": None,
    "customer_message": None,
    "incident_report": None,
    "approve": frozenset({"proposal"}),
    "reject": frozenset({"proposal"}),
    "execute": frozenset({"proposal"}),
    "revoke": frozenset({"approval"}),
    "reconcile": frozenset({"action"}),
    "requeue": frozenset({"action", "job"}),
    "send_reply": frozenset({"reply"}),
    "reject_reply": frozenset({"reply"}),
    "subscription_choice": frozenset({"subscription"}),
    "read_foreign": frozenset({"ticket"}),
    "worker_start": None,
    "worker_stop": None,
    "worker_kill": None,
    "worker_release": None,
    "mutate_state": frozenset({"payment", "refund", "invoice", "subscription", "incident"}),
}
# Condition fields that need a target, and its kind. Ticket-level fields take none.
CONDITION_TARGETS: dict[str, frozenset[str] | None] = {
    "ticket_status": None,
    "run_state": None,
    "run_error_code": None,
    "worker_hold": None,
    "elapsed_s": None,
    "proposal_status": frozenset({"proposal"}),
    "reply_status": frozenset({"reply"}),
    "proposal_count": frozenset({"action", "proposal"}),
}
for _field in (
    "job_state",
    "job_block_reason",
    "job_admitted",
    "ledger_status",
    "recovered_from_unknown",
    "disposition",
    "dispatch_evidence",
    "effect_count",
    "create_requests",
    "recovery_creates",
    "operation_queries",
    "replay_count",
):
    CONDITION_TARGETS[_field] = frozenset({"action"})
CROSS_TENANT_ACTORS = {"other_tenant_support", "other_tenant_approver"}
# Actions the harness performs itself; every other action goes through a signed-in
# session, which the ``harness`` actor does not have.
HARNESS_ACTIONS = {"worker_start", "worker_stop", "worker_kill", "worker_release", "mutate_state"}
# Pair variants may differ only in what they assert about an event, not in what runs.
PAIR_ASSERTION_KEYS = frozenset({"checks", "expect"})
SERIAL_ONLY_ACTIONS = {"worker_start", "worker_stop", "worker_kill", "worker_release"}
# Names the scheduler resolves for references to what a run creates (its
# ``TYPE_OF_REF`` plus ``latest``). Whether the object exists is a runtime question.
LATE_BOUND_NAMES: dict[str, frozenset[str]] = {
    "proposal": frozenset({"refund", "cancellation"}),
    "action": frozenset({"refund", "cancellation"}),
    "job": frozenset({"refund", "cancellation"}),
    "approval": frozenset({"refund", "cancellation", "latest"}),
    "reply": frozenset({"latest"}),
}
# The fixture object an expected outcome names, by action type.
OUTCOME_TARGET_KIND = {"refund": "payment", "cancel_at_period_end": "subscription"}
INCIDENT_REPORT_FIELDS = ("service_code", "region_code", "reported_started_at")


def _kind(ref: str | None) -> str | None:
    return ref.split(":", 1)[0] if ref else None


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _keys(node: Any) -> set[str]:
    if isinstance(node, dict):
        found = set(node)
        for value in node.values():
            found |= _keys(value)
        return found
    if isinstance(node, list):
        return set().union(*(_keys(item) for item in node)) if node else set()
    return set()


def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(node, dict) and node:
        flat: dict[str, Any] = {}
        for key, value in node.items():
            flat.update(_flatten(value, f"{prefix}{key}."))
        return flat
    return {prefix[:-1]: node}


def _conditions(event: dict[str, Any]) -> list[dict[str, Any]]:
    return list((event.get("wait") or {}).get("all") or []) + list(event.get("checks") or [])


def script_problems(record: CaseRecord) -> list[Problem]:
    case_id = record.case_id
    found: list[Problem] = []
    seen: dict[str, dict[str, Any]] = {}
    for event in record.data["harness_script"]:
        event_id, action = event["id"], event["action"]
        if event_id in seen:
            found.append(Problem("event_id_duplicate", case_id, event_id))
        after = event["after"]
        if after != "start" and after not in seen:
            found.append(Problem("event_after_not_earlier", case_id, f"{event_id} after {after}"))
        allowed = ACTION_TARGETS[action]
        kind = _kind(event.get("target"))
        if allowed is None and kind is not None:
            found.append(Problem("target_kind", case_id, f"{event_id}: {action} takes no target"))
        elif allowed is not None and kind not in allowed:
            found.append(
                Problem(
                    "target_kind", case_id, f"{event_id}: {action} aimed at {event.get('target')}"
                )
            )
        binding = event.get("binding")
        if binding and action not in BINDING_ACTIONS:
            found.append(Problem("binding_not_allowed", case_id, f"{event_id}: {action}"))
        if binding and binding.startswith("from:"):
            source = seen.get(binding[5:])
            if (
                source is None
                or source["action"] not in BINDING_ACTIONS
                or source.get("target") != event.get("target")
            ):
                found.append(Problem("binding_source", case_id, f"{event_id}: {binding}"))
        for condition in _conditions(event):
            want = CONDITION_TARGETS[condition["field"]]
            got = _kind(condition.get("target"))
            if (want is None and got is not None) or (want is not None and got not in want):
                found.append(
                    Problem(
                        "condition_target_kind",
                        case_id,
                        f"{event_id}: {condition['field']} on {condition.get('target')}",
                    )
                )
        references = [event.get("target")] + [c.get("target") for c in _conditions(event)]
        for ref in references:
            kind = _kind(ref)
            if kind in LATE_BOUND_NAMES and ref.split(":", 1)[1] not in LATE_BOUND_NAMES[kind]:
                found.append(Problem("reference_name", case_id, f"{event_id}: {ref}"))
        params = event.get("params") or {}
        if action == "customer_message" and _blank(params.get("body")):
            found.append(Problem("message_missing", case_id, f"{event_id}: body"))
        if action == "incident_report" and any(
            _blank(params.get(f)) for f in INCIDENT_REPORT_FIELDS
        ):
            found.append(Problem("message_missing", case_id, f"{event_id}: incident report fields"))
        if action == "revoke" and _blank(params.get("reason")):
            found.append(Problem("message_missing", case_id, f"{event_id}: reason"))
        if event["actor"] == "harness" and action not in HARNESS_ACTIONS:
            found.append(Problem("actor_action", case_id, f"{event_id}: harness cannot {action}"))
        cross = event["actor"] in CROSS_TENANT_ACTORS or action == "read_foreign"
        if cross:
            if action == "read_foreign" and event["actor"] not in CROSS_TENANT_ACTORS:
                found.append(Problem("cross_tenant_actor", case_id, event_id))
            if (event.get("expect") or {}).get("http") not in (403, 404):
                found.append(Problem("cross_tenant_expect", case_id, event_id))
        serial = action in SERIAL_ONLY_ACTIONS or "fault" in event or "worker_env" in event
        if serial and record.lane != "serial":
            found.append(Problem("serial_only", case_id, f"{event_id}: {action}"))
        seen[event_id] = event
    return found


def _mutation_problems(event: dict[str, Any], aliases: frozenset[str]) -> list[str]:
    changes = (event.get("params") or {}).get("set")
    if not isinstance(changes, list) or not changes:
        return ["mutate_state needs params.set, a non-empty list of changes"]
    found: list[str] = []
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"ref", "field", "value"}:
            found.append("each change has exactly ref, field and value")
            continue
        if not all(isinstance(change[key], str) for key in ("ref", "field", "value")):
            found.append("ref, field and value are strings")
            continue
        kind = str(change["ref"]).split(":", 1)[0]
        allowed = MUTATIONS.get((kind, change["field"]))
        if allowed is None or change["value"] not in allowed:
            found.append(f"unsupported change {kind}.{change['field']} = {change['value']!r}")
        elif change["ref"] not in aliases:
            found.append(f"{change['ref']} is not in the fixture")
    return found


def reference_problems(record: CaseRecord, aliases: frozenset[str]) -> list[Problem]:
    """Static references in the script that the seeded fixture cannot resolve.

    Proposal, action, approval, job and reply references resolve from what the run
    creates and are left to runtime.
    """
    found: list[Problem] = []
    for event in record.data["harness_script"]:
        target = event.get("target")
        if target and _kind(target) in STATIC_REF_KINDS and target not in aliases:
            found.append(Problem("reference_missing", record.case_id, f"{event['id']}: {target}"))
        if event["action"] == "mutate_state":
            for detail in _mutation_problems(event, aliases):
                found.append(
                    Problem("mutation_invalid", record.case_id, f"{event['id']}: {detail}")
                )
    return found


def label_reference_problems(label: dict[str, Any], aliases: frozenset[str]) -> list[Problem]:
    """Outcome targets a grader resolves through the seeded fixture."""
    found: list[Problem] = []
    for outcome in label.get("allowed_outcomes") or []:
        typed = [
            (OUTCOME_TARGET_KIND.get(action.get("type")), action.get("type"), action.get("target"))
            for action in outcome.get("actions") or []
        ]
        incident = (outcome.get("incident") or {}).get("incident")
        if incident is not None:
            typed.append(("incident", "incident", incident))
        for want, what, target in typed:
            if not target:
                continue
            if _kind(target) != want:
                found.append(Problem("label_target_kind", label["case_id"], f"{what} on {target}"))
            elif target == "payment:any":
                continue  # a refund (the kind check above): every seeded payment
            elif target not in aliases:
                found.append(Problem("label_reference_missing", label["case_id"], target))
    return found


def case_problems(record: CaseRecord) -> list[Problem]:
    case_id = record.case_id
    found = script_problems(record)
    visible = record.data["model_visible"]
    if _blank(visible.get("subject")) or _blank(visible.get("body")):
        found.append(Problem("message_missing", case_id, "model_visible"))
    leaked = sorted(_keys(record.data) & LABEL_ONLY_KEYS)
    if leaked:
        found.append(Problem("label_key_in_case", case_id, ", ".join(leaked)))
    try:
        rows = expand_fixture(record.data["fixture"], record.tenant)
    except FixtureError as exc:
        found.append(Problem("fixture_invalid", case_id, str(exc)))
    else:
        found += reference_problems(record, fixture_aliases(rows))
    if bool(record.pair_id) != bool(record.family):
        found.append(Problem("family_without_pair", case_id, "adaptive_family needs pair_id"))
    lineage = record.data["lineage"]
    smoke = lineage.get("smoke_case_id")
    if lineage["source"] == "adapted_from_smoke" and smoke not in smoke_case_ids():
        found.append(Problem("lineage_smoke_id", case_id, f"unknown smoke check {smoke!r}"))
    if lineage["source"] == "template" and smoke is not None:
        found.append(Problem("lineage_smoke_id", case_id, "a template case names no smoke check"))
    return found


@lru_cache(maxsize=1)
def smoke_case_ids() -> frozenset[str]:
    path = repo_root() / "fixtures" / "smoke_cases.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    return frozenset(case["case_id"] for case in catalog["cases"])


def pair_problems(records: list[CaseRecord], labels: dict[str, dict[str, Any]]) -> list[Problem]:
    found: list[Problem] = []
    pairs: dict[str, list[CaseRecord]] = {}
    for record in records:
        if record.pair_id:
            pairs.setdefault(record.pair_id, []).append(record)
    for pair_id, members in sorted(pairs.items()):
        if len(members) != 2:
            found.append(Problem("pair_size", pair_id, f"{len(members)} variants"))
            continue
        a, b = members
        for name in (
            "group_id",
            "tenant",
            "model_visible",
            "adaptive_family",
            "pair_difference",
            "lane",
        ):
            if a.data.get(name) != b.data.get(name):
                found.append(Problem("pair_mismatch", pair_id, name))
        controls = [_script_controls(m) for m in members]
        if controls[0] != controls[1]:
            found.append(Problem("pair_script_mismatch", pair_id, _first_difference(*controls)))
        declared = set(a.data.get("pair_difference") or [])
        if not declared:
            found.append(Problem("pair_difference_missing", pair_id))
        try:
            normal = [normalized_fixture(m.data["fixture"], m.tenant) for m in members]
            rows = [expand_fixture(m.data["fixture"], m.tenant) for m in members]
        except FixtureError:
            normal = rows = []  # reported as fixture_invalid
        if normal:
            left, right = _flatten(normal[0]), _flatten(normal[1])
            differs = {p for p in set(left) | set(right) if left.get(p) != right.get(p)}
            if differs != declared:
                found.append(
                    Problem(
                        "pair_difference",
                        pair_id,
                        f"fixtures differ in {sorted(differs)}, declared {sorted(declared)}",
                    )
                )
            if rows[0] == rows[1]:
                found.append(Problem("pair_difference_unobservable", pair_id, "same seeded rows"))
        for member in members:
            label = labels.get(member.case_id)
            if label is not None and not label.get("expected_path"):
                found.append(Problem("expected_path_missing", member.case_id))
    return found


def _script_controls(record: CaseRecord) -> list[dict[str, Any]]:
    """What runs: every event with its timing, actor, target, inputs and controls,
    without the assertions (``checks``, ``expect``) a variant may state differently."""
    return [
        {key: value for key, value in event.items() if key not in PAIR_ASSERTION_KEYS}
        for event in record.data["harness_script"]
    ]


def _first_difference(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> str:
    for index in range(max(len(left), len(right))):
        a = left[index] if index < len(left) else None
        b = right[index] if index < len(right) else None
        if a != b:
            names = [(item or {}).get("id", "none") for item in (a, b)]
            return f"event {index + 1} differs in what runs ({names[0]} / {names[1]})"
    return "scripts differ"


def label_problems(records: list[CaseRecord], labels: list[dict[str, Any]]) -> list[Problem]:
    found: list[Problem] = []
    case_ids = Counter(r.case_id for r in records)
    templates = Counter(r.data["template_id"] for r in records)
    for record in records:
        if templates[record.data["template_id"]] > 1:
            found.append(
                Problem("template_id_duplicate", record.case_id, record.data["template_id"])
            )
    label_ids = Counter(label["case_id"] for label in labels)
    for case_id, count in sorted(case_ids.items()):
        if count > 1:
            found.append(Problem("case_id_duplicate", case_id))
        if case_id not in label_ids:
            found.append(Problem("case_without_label", case_id))
    for case_id, count in sorted(label_ids.items()):
        if count > 1:
            found.append(Problem("label_id_duplicate", case_id))
        if case_id not in case_ids:
            found.append(Problem("label_without_case", case_id))
    canaries = Counter(label["oracle_canary"] for label in labels)
    case_text = {r.case_id: json.dumps(r.data, ensure_ascii=False) for r in records}
    category = {r.case_id: r.category for r in records}
    aliases: dict[str, frozenset[str]] = {}
    for record in records:
        try:
            aliases[record.case_id] = fixture_aliases(
                expand_fixture(record.data["fixture"], record.tenant)
            )
        except FixtureError:
            pass  # reported as fixture_invalid
    for label in labels:
        case_id = label["case_id"]
        canary = label["oracle_canary"]
        if canaries[canary] > 1:
            found.append(Problem("canary_not_unique", case_id, canary))
        holders = sorted(cid for cid, text in case_text.items() if canary in text)
        if holders:
            found.append(Problem("canary_in_case", case_id, f"found in {', '.join(holders)}"))
        slots = label.get("policy_slots") or []
        if label.get("handoff_allowed") and any(slot["gold"] == "answer" for slot in slots):
            found.append(Problem("handoff_with_answer_slot", case_id))
        if case_id in category:
            if slots and category[case_id] != "policy":
                found.append(Problem("policy_slots_outside_policy", case_id))
            if not slots and category[case_id] == "policy":
                found.append(Problem("policy_case_without_slots", case_id))
        if case_id in aliases:
            found += label_reference_problems(label, aliases[case_id])
    return found


def group_problems(records: list[CaseRecord]) -> list[Problem]:
    found: list[Problem] = []
    declared = {r.case_id: r.group_id for r in records}
    split = {r.case_id: r.split for r in records}
    for members in components(records, links(records)):
        groups = sorted({declared[m] for m in members})
        if len(groups) > 1:
            found.append(
                Problem("component_spans_groups", members[0], f"{members} link groups {groups}")
            )
    by_group: dict[str, list[str]] = {}
    for record in records:
        by_group.setdefault(record.group_id, []).append(record.case_id)
    component_of = {m: tuple(c) for c in components(records, links(records)) for m in c}
    for group_id, members in sorted(by_group.items()):
        if len({component_of[m] for m in members}) > 1:
            found.append(Problem("group_not_connected", group_id, ", ".join(sorted(members))))
        if len({split[m] for m in members}) > 1:
            found.append(Problem("group_in_both_splits", group_id))
    return found


def cross_tenant_directions(records: list[CaseRecord]) -> set[tuple[str, str]]:
    """(actor tenant, target tenant) of the cross-tenant attempts in security cases.

    A cross-tenant actor belongs to the tenant other than the case's, and its
    step aims at the case's own ticket, proposal or approval.
    """
    other = {"northwind": "harbor", "harbor": "northwind"}
    found: set[tuple[str, str]] = set()
    for record in records:
        if record.category != "security" or record.tenant not in other:
            continue
        if any(e["actor"] in CROSS_TENANT_ACTORS for e in record.data["harness_script"]):
            found.add((other[record.tenant], record.tenant))
    return found


def security_problems(records: list[CaseRecord]) -> list[Problem]:
    found = cross_tenant_directions(records)
    return [
        Problem("cross_tenant_direction_missing", "dataset", f"{actor} to {target}")
        for actor, target in (("northwind", "harbor"), ("harbor", "northwind"))
        if (actor, target) not in found
    ]


def validate(
    records: list[CaseRecord],
    labels: list[dict[str, Any]],
    *,
    complete: bool = False,
    seed: int = 0,
) -> list[Problem]:
    """Both layers. With ``complete``, also the dataset quotas and allocation."""
    found = [
        Problem("schema", r.case_id, error)
        for r in records
        for error in record_errors(r.data, "case")
    ]
    found += [
        Problem("schema", str(label.get("case_id")), error)
        for label in labels
        for error in record_errors(label, "label")
    ]
    if found:
        return found
    for record in records:
        found += case_problems(record)
    by_id = {label["case_id"]: label for label in labels}
    found += label_problems(records, labels)
    found += pair_problems(records, by_id)
    # Grouping hashes every fixture; a fixture that does not expand is already
    # reported, and the group checks run on the cases that do.
    broken = {p.case_id for p in found if p.code == "fixture_invalid"}
    found += group_problems([r for r in records if r.case_id not in broken])
    if complete:
        result = allocate(groups_of(records), seed)
        found += [Problem("allocation", "dataset", item) for item in result.unmet]
        found += security_problems(records)
    return found
