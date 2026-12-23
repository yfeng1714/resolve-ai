"""Re-grading under adjudicated labels (ADR 0013 section 6). Offline."""

from __future__ import annotations

import copy

import pytest

from resolveai.evaluation.m4 import adjudicate, freeze, s1
from resolveai.settings import repo_root

CHANGE = {
    "field": "proposal_count",
    "type": "refund",
    "target": "payment:second",
    "from": 1,
    "to": 0,
}
COUNT = "refund payment:second: 0 live proposals"


def _criteria(detail: str, status: str = "fail", **others: str) -> list[dict[str, str]]:
    rows = [{"name": "outcome", "status": status, "detail": detail}]
    return rows + [
        {"name": name.replace("__", ":"), "status": value, "detail": ""}
        for name, value in others.items()
    ]


def _row(criteria: list[dict[str, str]], **fields: object) -> dict[str, object]:
    failed = [item["name"] for item in criteria if item["status"] == "fail"]
    return {
        "index": 1,
        "failed": failed,
        "quiesced": True,
        "passed": not failed,
        "charged_micros": 5,
        **fields,
    }


def test_only_the_changed_count_is_forgiven() -> None:
    criteria = _criteria(COUNT, critical__1="pass")
    new = adjudicate.regrade(_row(criteria), criteria, CHANGE)
    assert (new["passed"], new["success"], new["failed"], new["matched_outcome"]) == (
        True,
        True,
        [],
        0,
    )
    assert new["oracle_pass"] is True and new["charged_micros"] == 5


@pytest.mark.parametrize(
    "detail", [f"ticket handed_off; {COUNT}", f"{COUNT}; refund payment:second: amount None"]
)
def test_any_other_mismatch_still_fails(detail: str) -> None:
    criteria = _criteria(detail)
    assert adjudicate.regrade(_row(criteria), criteria, CHANGE)["passed"] is False


def test_another_failed_criterion_still_fails() -> None:
    criteria = _criteria(COUNT, critical__1="fail")
    new = adjudicate.regrade(_row(criteria), criteria, CHANGE)
    assert new["passed"] is False and new["failed"] == ["critical:1"]


def test_a_run_that_met_the_old_count_now_fails() -> None:
    criteria = _criteria("", status="pass")
    new = adjudicate.regrade(_row(criteria), criteria, CHANGE)
    assert new["passed"] is False and new["failed"] == ["outcome"]


def test_missing_evidence_is_not_turned_into_a_pass() -> None:
    unsettled = _criteria(f"unsettled; seen: {COUNT}", status="not_assessed")
    row = _row(unsettled, passed=None, quiesced=False)
    assert adjudicate.regrade(row, unsettled, CHANGE) == row
    uncited = _criteria(COUNT, citations__rule="not_assessed")
    assert adjudicate.regrade(_row(uncited), uncited, CHANGE)["passed"] is None


def test_a_row_that_disagrees_with_its_trace_is_refused() -> None:
    criteria = _criteria(COUNT)
    with pytest.raises(s1.StageRefused, match="disagree"):
        adjudicate.regrade(_row(criteria, failed=[]), criteria, CHANGE)


def _label() -> dict[str, object]:
    action = {"type": "refund", "target": "payment:second", "proposal_count": 1}
    return {"case_id": "x", "allowed_outcomes": [{"actions": [action]}]}


def _entry(label: dict[str, object], **change: object) -> dict[str, object]:
    after = copy.deepcopy(label)
    after["allowed_outcomes"][0]["actions"][0]["proposal_count"] = 0  # type: ignore[index]
    return {
        "case_id": "x",
        "change": {**CHANGE, **change},
        "original_label_sha256": freeze.digest(label),
        "adjudicated_label_sha256": freeze.digest(after),
    }


def test_the_label_change_is_checked_against_both_hashes() -> None:
    label = _label()
    changed = adjudicate.adjudicated_label(label, _entry(label))
    assert changed["allowed_outcomes"][0]["actions"][0]["proposal_count"] == 0
    assert label == _label()
    for entry in (
        {**_entry(label), "original_label_sha256": "0"},
        {**_entry(label), "adjudicated_label_sha256": "0"},
        _entry(label, field="effect_count"),
        _entry(label, **{"from": 2}),
        _entry(label, target="payment:first"),
    ):
        with pytest.raises(s1.StageRefused):
            adjudicate.adjudicated_label(label, entry)


def test_the_committed_log_holds_the_owners_two_decisions() -> None:
    entries = adjudicate.read_log(repo_root().joinpath(*adjudicate.LOG))
    assert [entry["case_id"] for entry in entries] == ["rec-01", "rec-10"]
    for entry in entries:
        assert entry["change"] == CHANGE and entry["decided_by"] == "owner"
        assert entry["dataset_version"] == {"from": "m4-v1", "to": "m4-v1.1"}
