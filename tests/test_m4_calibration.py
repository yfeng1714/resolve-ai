"""M4.5a: the calibration change log and the latency span. Offline, $0."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from resolveai.agent.baseline import BaselineWorkflow
from resolveai.agent.live_models import PROMPT_VERSION
from resolveai.evaluation.m4 import calibration, s1
from resolveai.evaluation.m4.latency import Outcomes, case_latency, percentiles

DEVELOPMENT = ("ref-07", "sub-06", "amb-07", "pol-07")


def _entry(**change) -> dict:
    entry = {
        "id": "c-01",
        "date": "2026-12-13",
        "kinds": ["prompt"],
        "motivated_by": ["ref-07"],
        "summary": "Read refunds before proposing.",
        "diff": "INSTRUCTIONS: + 'read list_refunds first'",
        "versions": {"b2": {"from": "m4-dev-v1", "to": "m4-dev-v2"}},
        "rerun": {"B2": ["ref-07", "sub-06"]},
    }
    entry.update(change)
    return entry


def _log(tmp_path, *entries) -> object:
    path = tmp_path / "calibration-log.json"
    path.write_text(json.dumps({"about": "test", "entries": list(entries)}))
    return path


def _authorize(entry: dict, **change):
    arguments = {
        "development": DEVELOPMENT,
        "ran": DEVELOPMENT,
        "failed": {"B2": ["ref-07", "sub-06"], "B1": ["amb-07"]},
        "previous_versions": {"b2": "m4-dev-v1", "b1": "b1-m2-v1"},
        "versions": {"b2": "m4-dev-v2", "b1": "b1-m2-v1"},
    }
    arguments.update(change)
    return calibration.authorizing_entry([entry], 2, **arguments)


def test_the_committed_log_is_well_formed_and_describes_the_running_code() -> None:
    entries = calibration.load_log(calibration.log_path())
    records, _labels = s1.development_dataset()
    label = {"b2": "m4-dev-v1", "b1": "b1-m2-v1"}  # what S2 round 1 ran
    for entry in entries:
        named = set(entry["motivated_by"])
        if not calibration.is_confirmation(entry):
            named.update(case for cases in entry["rerun"].values() for case in cases)
        assert named <= set(records)
        for key, bump in entry["versions"].items():
            assert bump["from"] == label[key]
            label[key] = bump["to"]
    assert label == {"b2": PROMPT_VERSION, "b1": BaselineWorkflow.prompt_version}


def test_an_empty_log_renders() -> None:
    assert calibration.render([]) == "No calibration change is logged."


def test_a_well_formed_entry_loads_and_renders(tmp_path) -> None:
    entries = calibration.load_log(_log(tmp_path, _entry()))
    text = calibration.render(entries)
    assert "c-01 (2026-12-13, prompt)" in text
    assert "motivated by: ref-07" in text and "b2 m4-dev-v1 -> m4-dev-v2" in text
    assert "rerun: B2: ref-07, sub-06" in text
    assert "  diff:\n    INSTRUCTIONS: + 'read list_refunds first'" in text
    text = calibration.render([_entry(diff="- old line\n+ new line")])
    assert "    - old line\n    + new line\n" in text


def test_a_config_change_allows_a_b2_rerun(tmp_path) -> None:
    assert calibration.load_log(_log(tmp_path, _entry(kinds=["config"])))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"id": "c-02"}, "is not c-01"),
        ({"date": "13 December"}, "date"),
        ({"kinds": []}, "kinds"),
        ({"kinds": ["tone"]}, "kinds"),
        ({"kinds": ["prompt", "prompt"]}, "kinds"),
        ({"motivated_by": []}, "motivated_by"),
        ({"summary": " "}, "summary is empty"),
        ({"diff": ""}, "diff is empty"),
        ({"versions": {}}, "versions must bump exactly ['b2']"),
        ({"versions": {"b2": {"from": "v1", "to": "v1"}}}, "does not change"),
        ({"versions": {"b2": {"from": "v1"}}}, "must be {'from'"),
        ({"rerun": {"B0": ["pol-07"]}}, "rerun must map"),
        # Only the whole pass may say "all": part of it is not a confirmation pass.
        ({"rerun": {"B2": "all"}}, "rerun must map"),
        ({"rerun": {"B2": "all", "B0": "all"}}, "rerun must map"),
        ({"rerun": {"B2": []}}, "names no failed case"),
        ({"rerun": {"B2": ["ref-07", "ref-07"]}}, "repeats a case"),
        ({"rerun": {"B1": ["amb-07"]}}, "a B1 rerun needs a b1 change"),
        # Review finding 2: a B1 change does not buy B2 a second try.
        (
            {"kinds": ["b1"], "versions": {"b1": {"from": "b1-m2-v1", "to": "b1-m4-v1"}}},
            "a B2 rerun needs a prompt or config change",
        ),
    ],
)
def test_a_malformed_entry_is_refused(tmp_path, change, message) -> None:
    with pytest.raises(calibration.LogError, match=message.replace("[", r"\[").replace("(", r"\(")):
        calibration.load_log(_log(tmp_path, _entry(**change)))


def test_an_entry_with_unknown_or_missing_fields_is_refused(tmp_path) -> None:
    extra = _entry(reviewer="owner")
    with pytest.raises(calibration.LogError, match="unknown fields"):
        calibration.load_log(_log(tmp_path, extra))
    missing = _entry()
    del missing["diff"]
    with pytest.raises(calibration.LogError, match="missing fields"):
        calibration.load_log(_log(tmp_path, missing))
    with pytest.raises(calibration.LogError, match="not an object"):
        calibration.load_log(_log(tmp_path, "c-01"))


def test_the_confirmation_entry_is_the_last_one(tmp_path) -> None:
    last = _entry(rerun=dict(calibration.CONFIRMATION))
    entries = calibration.load_log(_log(tmp_path, last))
    assert "rerun: every development case, once (the confirmation pass" in (
        calibration.render(entries)
    )
    after = _entry(id="c-02", versions={"b2": {"from": "m4-dev-v2", "to": "m4-dev-v3"}})
    with pytest.raises(calibration.LogError, match="c-01 is the confirmation pass; no change"):
        calibration.load_log(_log(tmp_path, last, after))
    # The rest of its fields are checked like any other entry's.
    with pytest.raises(calibration.LogError, match="diff is empty"):
        calibration.load_log(_log(tmp_path, {**last, "diff": ""}))


def test_a_log_that_is_not_an_entry_list_is_refused(tmp_path) -> None:
    path = tmp_path / "calibration-log.json"
    path.write_text("[]")
    with pytest.raises(calibration.LogError, match="entries list"):
        calibration.load_log(path)
    with pytest.raises(calibration.LogError, match="unreadable"):
        calibration.load_log(tmp_path / "absent.json")


def test_a_b1_change_bumps_the_b1_version(tmp_path) -> None:
    entry = _entry(
        kinds=["b1"],
        versions={"b1": {"from": "b1-m2-v1", "to": "b1-m4-v2"}},
        rerun={"B1": ["amb-07"]},
    )
    assert calibration.load_log(_log(tmp_path, entry)) == [entry]
    authorized = _authorize(
        entry,
        versions={"b2": "m4-dev-v1", "b1": "b1-m4-v2"},
    )
    assert authorized is entry


def test_the_entry_authorizes_its_round() -> None:
    entry = _entry()
    assert _authorize(entry) is entry


def test_a_rerun_round_needs_its_entry() -> None:
    with pytest.raises(calibration.LogError, match=r"needs a logged change \(c-01\)"):
        calibration.authorizing_entry(
            [],
            2,
            development=DEVELOPMENT,
            ran=DEVELOPMENT,
            failed={},
            previous_versions={},
            versions={},
        )
    with pytest.raises(calibration.LogError, match=r"needs a logged change \(c-02\)"):
        calibration.authorizing_entry(
            [_entry()],
            3,
            development=DEVELOPMENT,
            ran=DEVELOPMENT,
            failed={},
            previous_versions={},
            versions={},
        )
    with pytest.raises(calibration.LogError, match="first pass"):
        calibration.authorizing_entry(
            [],
            1,
            development=(),
            ran=(),
            failed={},
            previous_versions={},
            versions={},
        )


@pytest.mark.parametrize(
    ("change", "arguments", "message"),
    [
        ({"motivated_by": ["frz-01"]}, {}, "frz-01 is not a development case"),
        ({"motivated_by": ["pol-07"]}, {"ran": ("ref-07",)}, "pol-07 has not run"),
        ({"rerun": {"B2": ["amb-07"]}}, {}, "B2 amb-07 is not a failed case"),
        ({"rerun": {"B2": ["frz-01"]}}, {}, "frz-01 is not a development case"),
        ({}, {"previous_versions": {"b2": "m4-dev-v0", "b1": "b1-m2-v1"}}, "the last round ran"),
        ({}, {"versions": {"b2": "m4-dev-v3", "b1": "b1-m2-v1"}}, "this round runs"),
        ({}, {"versions": {"b2": "m4-dev-v2", "b1": "b1-m4-v2"}}, "b1 version changed without"),
    ],
)
def test_an_entry_that_does_not_match_the_stage_is_refused(change, arguments, message) -> None:
    with pytest.raises(calibration.LogError, match=message):
        _authorize(_entry(**change), **arguments)


def test_the_log_hash_changes_with_the_log(tmp_path) -> None:
    path = _log(tmp_path, _entry())
    before = calibration.log_sha256(path)
    _log(tmp_path, _entry(summary="Changed."))
    assert calibration.log_sha256(path) != before


# ---- latency ------------------------------------------------------------------------

T0 = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _event(
    event_id: str,
    action: str,
    start: float | None,
    end: float | None,
    *,
    actor: str = "support",
    status: int = 200,
    target: str | None = None,
    done: str = "done",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=event_id,
        action=action,
        actor=actor,
        status=done,
        http_status=status,
        target_id=target,
        request_started_wall=None if start is None else _at(start),
        request_finished_wall=None if end is None else _at(end),
    )


def test_the_span_sums_runs_and_executes_and_leaves_out_human_waits() -> None:
    events = [
        _event("e1", "investigate", 0, 4),
        _event("e2", "approve", 10, 10.2, actor="approver"),
        _event("e3", "execute", 12, 12.1, actor="approver", status=202, target="p1"),
        _event("e4", "send_reply", 30, 30.5),
    ]
    outcomes = Outcomes(final_at={"p1": _at(15)}, replies=(_at(16),))
    latency = case_latency(events, outcomes)
    assert latency["spans"] == [
        {"kind": "investigate", "event": "e1", "seconds": 4.0},
        {"kind": "execute", "event": "e3", "seconds": 4.0},
    ]
    assert latency["automatic_s"] == 8.0 and latency["complete"] is True
    # approve waited from the run's end (4) to 10; execute from approve's answer (10.2)
    # to 12; send_reply from the reply draft (16) to 30.
    assert latency["human_waits"] == [
        {"event": "e2", "seconds": 6.0},
        {"event": "e3", "seconds": 1.8},
        {"event": "e4", "seconds": 14.0},
    ]
    assert latency["human_wait_s"] == 21.8


def test_an_execute_ends_at_its_outcome_when_no_reply_is_drafted_in_time() -> None:
    events = [
        _event("e1", "investigate", 0, 1),
        _event("e2", "execute", 2, 2.1, actor="approver", target="p1"),
        _event("e3", "customer_message", 5, 5.1),
    ]
    late = Outcomes(final_at={"p1": _at(3)}, replies=(_at(6),))
    assert case_latency(events, late)["spans"][1]["seconds"] == 1.0
    early = Outcomes(final_at={"p1": _at(3)}, replies=(_at(2.5), _at(4)))
    assert case_latency(events, early)["spans"][1]["seconds"] == 2.0


def test_an_execute_without_a_final_outcome_is_an_open_span() -> None:
    events = [
        _event("e1", "investigate", 0, 1),
        _event("e2", "execute", 2, 2.1, target="p1"),
        _event("e3", "execute", 3, 3.1, target="p2"),
    ]
    outcomes = Outcomes(final_at={"p2": _at(2.5)}, replies=())
    latency = case_latency(events, outcomes)
    assert latency["open_spans"] == ["e2", "e3"]
    assert latency["complete"] is False and latency["automatic_s"] == 1.0


def test_only_accepted_requests_start_a_span() -> None:
    events = [
        _event("e1", "investigate", 0, 1),
        _event("e2", "investigate", 2, 2.5, status=409),
        _event("e3", "execute", 3, 3.1, status=403, target="p1", actor="other_tenant_approver"),
        _event("e4", "investigate", 4, 5, done="prerequisite_unmet"),
        _event("e5", "investigate", None, None, done="done"),
        _event("e6", "worker_start", None, None, actor="harness"),
    ]
    latency = case_latency(events, Outcomes(final_at={"p1": _at(3.5)}, replies=()))
    assert [item["event"] for item in latency["spans"]] == ["e1"]
    assert [item["event"] for item in latency["human_waits"]] == ["e2", "e3", "e4"]


def test_no_accepted_span_is_not_a_complete_latency() -> None:
    latency = case_latency([], Outcomes(final_at={}, replies=()))
    assert latency["complete"] is False and latency["automatic_s"] == 0


def test_percentiles_are_nearest_rank() -> None:
    values = [float(value) for value in range(1, 101)]
    assert percentiles(values) == {
        "n": 100,
        "p50_s": 50.0,
        "p95_s": 95.0,
        "p99_s": 99.0,
        "max_s": 100.0,
    }
    assert percentiles([3.0]) == {"n": 1, "p50_s": 3.0, "p95_s": 3.0, "p99_s": 3.0, "max_s": 3.0}
    assert percentiles([])["p95_s"] is None
    assert copy.deepcopy(percentiles([2.0, 1.0]))["p50_s"] == 1.0
