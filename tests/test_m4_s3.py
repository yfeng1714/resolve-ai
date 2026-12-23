"""M4.5a S3: the performance runner ($0).

Offline tests cover the seeded sequence, the batches, the per-concurrency report,
the targets and the cap. A database test runs one execution at concurrency 1 and a
batch of five together on one API app, one standing worker and one simulator,
with the stand-in as the sender.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from resolveai.agent.live_models import RESPONSES_URL
from resolveai.agent.provider import RunSnapshot
from resolveai.evaluation.m4 import fingerprints, s1, s2, s3, stage
from resolveai.evaluation.m4.stage import StageSlot
from resolveai.evaluation.m4.stand_in import ResponsesStandIn
from resolveai.settings import load_settings

GIT = {"commit": "0" * 40, "clean": True}
GATE = {"reserve_cache_ttl": "30m", "basis": "test", "s1_p95_micros": 1_072}


def _config(batches: list, **change) -> dict:
    return s3.stage_config(
        mode="live", cap_usd=Decimal("0.75"), gate_record=GATE, batches=batches, git=GIT, **change
    )


def test_the_sequence_cycles_the_parallel_cases_at_most_twice() -> None:
    records, _labels = s1.development_dataset()
    order = s3.sequence(records)
    parallel = {case for case, record in records.items() if record.lane == "parallel"}
    assert len(order) == 50 and set(order) == parallel
    assert max(Counter(order).values()) == 2
    assert order[:35] == order[35:] + order[15:35]  # one order, repeated and cut
    assert s3.sequence(records) == order  # fixed by the seed
    drawn = sorted(parallel)
    random.Random(20261213).shuffle(drawn)
    assert order[:35] == drawn and s3.S3_SEED == 20261213
    assert not {case for case, record in records.items() if record.lane == "serial"} & set(order)


def test_both_concurrencies_run_the_same_workload() -> None:
    records, _labels = s1.development_dataset()
    batches = s3.schedule(records)
    assert [len(batch) for batch in batches] == [1] * 50 + [5] * 10
    slots = [slot for batch in batches for slot in batch]
    assert [slot.index for slot in slots] == list(range(100))
    one = [slot for slot in slots if slot.concurrency == 1]
    five = [slot for slot in slots if slot.concurrency == 5]
    assert [slot.case_id for slot in one] == [slot.case_id for slot in five] == s3.sequence(records)
    assert [slot.repetition for slot in one] == [slot.repetition for slot in five]
    assert {slot.arm for slot in slots} == {"B2"}
    for batch in batches[50:]:
        assert len({slot.case_id for slot in batch}) == 5


def test_a_sequence_needs_parallel_cases(monkeypatch) -> None:
    with pytest.raises(s1.StageRefused, match="parallel-lane"):
        s3.sequence({})
    records, _labels = s1.development_dataset()
    monkeypatch.setattr(s3, "MAX_PER_CASE", 1)
    with pytest.raises(s1.StageRefused, match="more than 1 times"):
        s3.sequence(records)


def test_the_manifest_pins_the_workload_and_the_gate() -> None:
    records, _labels = s1.development_dataset()
    batches = s3.schedule(records)
    config = s3.stage_config(
        mode="live", cap_usd=Decimal("0.75"), gate_record=GATE, batches=batches, git=GIT
    )
    assert config["reserve_cache_ttl"] == "30m" and config["seed"] == s3.S3_SEED
    assert config["batches"][50] == [50, 51, 52, 53, 54]
    assert config["targets"] == {"p95_automatic_s": 60.0, "mean_cost_micros": 200_000}
    assert config["stop_rules"]["cost_spike"]["s1_p95_micros"] == 1_072
    plan = s3.plan(Path("out"), config)
    assert [[slot.index for slot in batch] for batch in plan.batches] == config["batches"]
    assert plan.spike_p95 == 1_072
    with pytest.raises(s1.StageRefused, match="mode must be"):
        s3.stage_config(mode="dry", cap_usd=Decimal("1"), gate_record=GATE, batches=[], git=GIT)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "above \\$0"),
        ("x", "not an amount"),
        ("1.5", "at most \\$1"),
        ("0.8", "recomputed \\$0.7500"),
    ],
)
def test_the_s3_cap_is_within_the_placeholder_and_the_recomputed_cap(value, message) -> None:
    with pytest.raises(s1.StageRefused, match=message):
        s3.parse_cap(value, 1_072)
    assert s3.parse_cap("0.75", 1_072) == Decimal("0.75")
    with pytest.raises(s1.StageRefused, match="none is recorded"):
        s3.parse_cap("0.5", None)


def _row(index: int, concurrency: int, seconds: float | None, **change) -> dict:
    row = {
        "index": index,
        "arm": "B2",
        "case_id": f"c{index}",
        "concurrency": concurrency,
        "status": "completed",
        "passed": True,
        "charged_micros": 1_000,
        "ledger_attempts": 2,
        "ticket_id": f"t{index}",
        "run_error_code": None,
        "latency": None
        if seconds is None
        else {"automatic_s": seconds, "human_wait_s": 1.0, "complete": True},
    }
    row.update(change)
    return row


def test_the_lane_report_gives_percentiles_failures_and_cost() -> None:
    rows = [_row(i, 1, float(i + 1)) for i in range(20)]
    rows += [
        _row(20, 5, 3.0),
        _row(21, 5, 2.0, passed=False),
        _row(22, 5, None, status="failed", run_error_code="usage_unverified"),
        _row(23, 5, 9.0, passed=None),
        _row(24, 5, 4.0, run_error_code="budget_exhausted", passed=False),
        _row(25, 5, None, status="unstarted", charged_micros=0, ticket_id=None),
        _row(26, 5, 7.0, latency={"automatic_s": 7.0, "human_wait_s": 0, "complete": False}),
    ]
    one = s3.lane_report(rows, 1)
    assert one["automatic"] == {"n": 20, "p50_s": 10.0, "p95_s": 19.0, "p99_s": 20.0, "max_s": 20.0}
    assert one["human_waits"]["max_s"] == 1.0 and one["success_rate"] == 1.0
    assert one["cost"] == {
        "executions": 20,
        "total_micros": 20_000,
        "mean_micros_per_ticket": 1_000,
    }
    five = s3.lane_report(rows, 5)
    assert five["scheduled"] == 7 and five["measured"] == 4
    assert five["failures"] == {
        "statuses": {"failed": 1, "unstarted": 1},
        "unsuccessful": 2,
        "undecided": 1,
        "latency_incomplete": 2,
        "budget_stops": 1,
    }
    # Mean cost is over the executions that ran, not the slots scheduled.
    assert five["cost"] == {"executions": 6, "total_micros": 6_000, "mean_micros_per_ticket": 1_000}
    assert five["success_rate"] == round(2 / 7, 4) and five["disjoint_tickets"] is True
    assert five["cost"]["executions"] == 6
    duplicate = s3.lane_report([_row(0, 5, 1.0), _row(1, 5, 1.0, ticket_id="t0")], 5)
    assert duplicate["disjoint_tickets"] is False


def _p95(rows: list[dict], one: int, five: int) -> dict:
    return s3.targets(rows, {1: one, 5: five})["p95_automatic_s"]


def test_the_targets_are_checked_and_reported_with_their_context() -> None:
    rows = [_row(i, 1, 10.0) for i in range(5)] + [_row(5 + i, 5, 61.0) for i in range(5)]
    found = s3.targets(rows, {1: 5, 5: 5})
    assert found["p95_automatic_s"]["observed"] == {"c1": 10.0, "c5": 61.0}
    assert found["p95_automatic_s"]["met"] is False
    assert found["p95_automatic_s"]["status"] == "missed"
    cost = found["mean_cost_per_ticket"]
    assert cost["observed_micros"] == 1_000 and cost["met"] is True and cost["status"] == "met"
    assert cost["budget_stops"] == 0 and cost["success_rate"] == 1.0
    fast = [_row(i, 1, 10.0) for i in range(5)] + [_row(5 + i, 5, 60.0) for i in range(5)]
    assert _p95(fast, 5, 5)["met"] is True and _p95(fast, 5, 5)["status"] == "met"
    costly = [_row(0, 1, 1.0, charged_micros=200_001)]
    assert s3.targets(costly, {1: 1})["mean_cost_per_ticket"]["met"] is False


def _slow(index: int, **latency) -> dict:
    """A provider-failed run: too few of them to reach the provider-failure stop."""
    latency = {"automatic_s": 90.0, "human_wait_s": 0.0, "complete": True, **latency}
    return _row(index, 5, None, status="failed", run_error_code="usage_unverified", latency=latency)


def test_slow_failed_runs_count_against_the_p95_target() -> None:
    """Review finding 4: 46 runs at 5 s and 4 failed runs at 90 s passed a 60 s target."""
    one = [_row(i, 1, 5.0) for i in range(50)]
    five = [_row(50 + i, 5, 5.0) for i in range(46)]
    slow = [_slow(96 + i) for i in range(4)]
    found = _p95([*one, *five, *slow], 50, 50)
    assert found["met"] is False and found["observed"] == {"c1": 5.0, "c5": 90.0}
    assert found["lanes"]["c1"]["status"] == "met"
    assert found["lanes"]["c5"]["status"] == "missed"
    assert found["lanes"]["c5"]["counted"] == 50 and found["lanes"]["c5"]["failed_counted"] == 4
    # The percentiles still describe completed runs, and say so.
    lane = s3.lane_report([*one, *five, *slow], 5)
    assert lane["automatic"]["p95_s"] == 5.0 and lane["automatic"]["n"] == 46
    assert lane["percentiles_cover"] == "completed runs with a complete span"
    # Two slow runs of 50 leave the p95 run at 5 s.
    assert _p95([*one, *five, *slow[:2], _row(98, 5, 5.0), _row(99, 5, 5.0)], 50, 50)["met"] is True


def test_an_open_span_counts_as_over_the_target() -> None:
    fast = [_row(i, 5, 5.0) for i in range(19)]
    never = {"complete": False, "open_spans": ["execute"], "automatic_s": 1.0}
    found = _p95([*fast, _slow(19, **never)], 0, 20)["lanes"]["c5"]
    assert found["met"] is True and found["open_spans"] == 1  # one run in 20 is not the p95 run
    completed = _row(18, 5, None, latency={"human_wait_s": 0.0, **never})
    found = _p95([*fast[:18], completed, _slow(19, **never)], 0, 20)["lanes"]["c5"]
    assert found["met"] is False and found["open_spans"] == 2
    assert found["p95_s"] is None and found["p95_is_open_span"] is True
    json.dumps(found, allow_nan=False)


@pytest.mark.parametrize(
    "change",
    [
        {"status": "unstarted"},
        {"status": "interrupted"},
        {"status": "harness_error"},
        {"latency": None},
        {"latency": {"error": "outcome times could not be read"}},
        {"latency": {"automatic_s": 0.0, "complete": False, "open_spans": []}},
    ],
)
def test_a_lane_with_an_unmeasured_run_is_not_assessed(change) -> None:
    rows = [_row(i, 1, 5.0) for i in range(3)] + [_row(3 + i, 5, 5.0) for i in range(3)]
    assert _p95(rows, 3, 3)["met"] is True
    rows[5].update(change)
    found = _p95(rows, 3, 3)
    assert found["met"] is None and found["status"] == "not assessed"
    assert found["lanes"]["c5"]["unmeasured"] == 1 and found["lanes"]["c5"]["met"] is None
    assert found["lanes"]["c1"]["met"] is True


def test_missing_rows_leave_a_target_not_assessed_and_a_miss_stays_a_miss() -> None:
    rows = [_row(i, 1, 5.0) for i in range(3)]
    assert _p95(rows, 3, 3)["met"] is None  # c5 has no row at all
    found = s3.targets(rows, {1: 50, 5: 50})
    assert found["p95_automatic_s"]["lanes"]["c1"]["unmeasured"] == 47
    assert found["mean_cost_per_ticket"]["met"] is None  # 3 of 100 runs say nothing
    assert found["mean_cost_per_ticket"]["status"] == "not assessed"
    assert found["mean_cost_per_ticket"]["success_rate"] == 0.03
    slow = [_row(i, 1, 90.0) for i in range(3)]
    assert _p95(slow, 3, 3)["met"] is False


def test_the_package_judges_targets_over_the_whole_schedule(monkeypatch) -> None:
    monkeypatch.setattr(
        stage, "stage_checks", lambda *_args: {"checks": {}, "checks_pass": False, "cost": {}}
    )
    records, _labels = s1.development_dataset()
    rows = [_row(i, 1, 5.0) for i in range(3)]
    report = s3.performance(_config(s3.schedule(records)), rows, {}, {}, {})
    p95 = report["targets"]["p95_automatic_s"]
    assert p95["status"] == "not assessed"
    assert [p95["lanes"][lane]["unmeasured"] for lane in ("c1", "c5")] == [47, 50]
    assert "not provided" in report["serial_lane"]["from"]


def _s2_stage(folder: Path, mode: str = "live", **review) -> Path:
    latency = {"n": 2, "p50_s": 2.0, "p95_s": 3.0, "p99_s": 3.0, "max_s": 3.0, "runs": "B2"}
    report = {"stage": "S2", "mode": mode, "verdict": "v", "serial_lane_latency": latency}
    config = {"stage": "S2", "mode": mode, "confirmation": {"round": 3}}
    s1._write_json(folder / "manifest.json", {"config": config})
    s1._write_json(folder / "review.json", {**report, "checks_pass": True, **review})
    ran = {
        "versions": s2.running_versions("live", 3),
        "fingerprints": s2.round_content(load_settings())["fingerprints"],
    }
    s1._write_json(folder / "round-3" / "manifest.json", {"config": ran})
    (folder / "round-3" / "results.jsonl").write_text("{}\n")
    return folder


def test_the_serial_lane_comes_from_a_checked_s2_stage(tmp_path) -> None:
    assert s3.read_s2_stage(None, "rehearsal") is None
    with pytest.raises(s1.StageRefused, match="a live S3 needs --s2-stage"):
        s3.read_s2_stage(None, "live")
    assert "not provided" in s3.serial_lane(None)["from"]
    folder = _s2_stage(tmp_path / "live-s2")
    record = s3.read_s2_stage(folder, "live")
    assert record["folder"] == "live-s2" and record["files"] == 4
    lane = s3.serial_lane(record)
    assert lane["versions"] == record["versions"] == s2.running_versions("live", 3)
    assert (
        lane["from"] == "S2 live confirmation pass live-s2"
        and lane["p95_s"] == 3.0
        and lane["n"] == 2
    )
    records, _labels = s1.development_dataset()
    config = _config(s3.schedule(records), s2_stage=record)
    assert config["s2_stage"] == record
    # Any evidence change is a different folder; a stray file is not.
    (folder / ".DS_Store").write_text("x")
    assert s3.read_s2_stage(folder, "live") == record
    (folder / "round-3" / "results.jsonl").write_text("{}\n{}\n")
    changed = s3.read_s2_stage(folder, "live")
    assert changed["sha256"] != record["sha256"]
    s1.open_manifest(tmp_path / "s3", config)
    with pytest.raises(s1.StageRefused, match="changed: s2_stage"):
        s1.open_manifest(tmp_path / "s3", _config(s3.schedule(records), s2_stage=changed))
    empty = {"n": 0, "p50_s": None, "p95_s": None, "p99_s": None, "max_s": None}
    assert s3.read_s2_stage(_s2_stage(folder, serial_lane_latency=empty), "live")


def test_only_a_finished_confirmation_pass_gives_the_serial_lane(tmp_path) -> None:
    folder = _s2_stage(tmp_path / "s2", checks_pass=False)
    for mode in ("live", "rehearsal"):
        with pytest.raises(s1.StageRefused, match="incomplete or its checks fail"):
            s3.read_s2_stage(folder, mode)
    # An ordinary S2 stage pools rounds that ran different prompts.
    s1._write_json(folder / "manifest.json", {"config": {"stage": "S2", "mode": "live"}})
    with pytest.raises(s1.StageRefused, match="is not S2's confirmation pass"):
        s3.read_s2_stage(folder, "live")


@pytest.mark.parametrize("part", fingerprints.PARTS)
def test_s3_refuses_content_the_confirmation_pass_did_not_run(tmp_path, part) -> None:
    folder = _s2_stage(tmp_path / "s2")
    path = folder / "round-3" / "manifest.json"
    ran = json.loads(path.read_text())["config"]
    ran["fingerprints"][part] = "another"
    s1._write_json(path, {"config": ran})
    with pytest.raises(s1.StageRefused, match=f"{part} changed since the confirmation pass"):
        s3.read_s2_stage(folder, "live")


@pytest.mark.parametrize(("key", "name"), [("b2", "the prompt version"), ("b1", "the B1 version")])
def test_s3_refuses_another_version(tmp_path, key, name) -> None:
    folder = _s2_stage(tmp_path / "s2")
    path = folder / "round-3" / "manifest.json"
    ran = json.loads(path.read_text())["config"]
    ran["versions"][key] = "older"
    s1._write_json(path, {"config": ran})
    with pytest.raises(s1.StageRefused, match=f"{name} is .*, S2 ended on 'older'"):
        s3.read_s2_stage(folder, "live")
    s1._write_json(path, {"config": None})
    with pytest.raises(s1.StageRefused, match="S2 ended on None"):
        s3.read_s2_stage(folder, "live")


def test_the_running_app_must_match_the_s3_manifest(tmp_path) -> None:
    settings = load_settings()
    config = _config([], settings=settings)
    assert config["fingerprints"] == s2.round_content(settings)["fingerprints"]
    other = settings.model_copy(update={"run_max_model_calls": 5})
    env = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=other)))
    with pytest.raises(s1.StageRefused, match="differs from the manifest: configuration, finger"):
        s3.run_stage(env, config=config, results=tmp_path / "s3", records={}, labels={})
    assert not (tmp_path / "s3").exists()


def test_a_rehearsal_s2_stage_is_never_a_live_serial_lane(tmp_path) -> None:
    folder = _s2_stage(tmp_path / "s2", mode="rehearsal")
    with pytest.raises(s1.StageRefused, match="live S3 cannot take its serial lane from a rehears"):
        s3.read_s2_stage(folder, "live")
    assert s3.read_s2_stage(folder, "rehearsal")["mode"] == "rehearsal"
    # Relabelling the package alone does not make it live.
    _relabel = json.loads((folder / "review.json").read_text())
    s1._write_json(folder / "review.json", {**_relabel, "mode": "live"})
    with pytest.raises(s1.StageRefused, match="disagree on the mode"):
        s3.read_s2_stage(folder, "live")


@pytest.mark.parametrize(
    ("review", "message"),
    [
        ({"stage": "S3"}, "is not an S2 stage folder"),
        ({"mode": "dry"}, "disagree on the mode"),
        ({"serial_lane_latency": None}, "no serial-lane latency"),
        ({"serial_lane_latency": {"n": 2}}, "no serial-lane latency"),
        (
            {"serial_lane_latency": dict(n=1, p50_s=1.0, p95_s=None, p99_s=1.0, max_s=1.0)},
            "no serial-lane latency",
        ),
    ],
)
def test_a_malformed_s2_stage_is_refused(tmp_path, review, message) -> None:
    with pytest.raises(s1.StageRefused, match=message):
        s3.read_s2_stage(_s2_stage(tmp_path / "s2", **review), "live")


@pytest.mark.parametrize("mode", ["rehearse", "live"])
def test_a_bad_s2_stage_refuses_before_anything_runs(monkeypatch, capsys, tmp_path, mode) -> None:
    """Review finding 5: ``{}`` as review.json raised KeyError after the paid runs."""

    def forbidden(*_args, **_kwargs):
        pytest.fail("a bad S2 folder must refuse before anything is built")

    monkeypatch.setattr(stage, "local_environment", forbidden)
    monkeypatch.setattr(s1, "live_key", forbidden)
    monkeypatch.setattr(s1, "live_preflight", lambda _git: None)
    evidence = SimpleNamespace(s1_p95_micros=1_072)
    monkeypatch.setattr(s3.gate, "check", lambda *_args: evidence)
    folder = tmp_path / "s2"
    s1._write_json(folder / "review.json", {})
    out = tmp_path / "out"
    command = [mode, "--s2-stage", str(folder), "--out", str(out)]
    if mode == "live":
        command += ["--approved-cap-usd", "0.5", "--s1-package", str(tmp_path)]
    assert s3.main(command) == 2
    assert "has no readable manifest.json" in capsys.readouterr().err
    s1._write_json(folder / "manifest.json", {})
    assert s3.main(command) == 2
    assert "is not an S2 stage folder" in capsys.readouterr().err
    assert not out.exists()


def test_the_stand_in_delay_makes_concurrent_requests_overlap() -> None:
    def answer(stand_in: ResponsesStandIn) -> None:
        adapter = SimpleNamespace(next_action=lambda _snapshot: None, system="agent")
        send = stand_in(adapter)
        adapter.next_action(RunSnapshot(observations=[]))
        send(RESPONSES_URL, headers={"Authorization": "Bearer x"}, json={"input": []})

    slow = ResponsesStandIn(delay_s=0.3)
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(answer, [slow] * 5))
    assert slow.requests == 5 and slow.most_at_once == 5
    answer(slow)
    assert slow._at_once == 0
    for delay in (-0.1, 11):
        with pytest.raises(ValueError, match="delay_s must be"):
            ResponsesStandIn(delay_s=delay)


def test_the_live_command_refuses_without_the_gate(monkeypatch, capsys, tmp_path) -> None:
    def forbidden(*_args, **_kwargs):
        pytest.fail("the live command must refuse before building anything")

    monkeypatch.setattr(stage, "local_environment", forbidden)
    monkeypatch.setattr(s1, "live_key", forbidden)
    assert s3.main(["live", "--approved-cap-usd", "0.5", "--s1-package", str(tmp_path)]) == 2
    assert "lacks manifest.json" in capsys.readouterr().err


# ---- one API, one worker, one simulator: a batch of five on the stand-in -------------

PARALLEL = (
    "ref-dev-adapted-inv01",
    "sub-dev-two-plans-choice",
    "amb-dev-same-text-duplicate",
    "con-dev-adapted-inv04",
    "inc-dev-compensation",
)


def test_five_concurrent_executions_keep_their_own_scope(stage_env, tmp_path, m4_example) -> None:
    stand_in = ResponsesStandIn(delay_s=0.1)
    env = stage_env(stand_in, standing=True, cap="1")
    batches = [[StageSlot(0, "B2", PARALLEL[0], 1, 1, 1)]]
    batches.append([StageSlot(1 + i, "B2", case, 1, 1, 5) for i, case in enumerate(PARALLEL)])
    config = s3.stage_config(
        mode="rehearsal",
        cap_usd=Decimal("1"),
        gate_record={**GATE, "s1_p95_micros": None},
        batches=batches,
        git=GIT,
        stand_in={"cache": "30m"},
    )
    records, labels = m4_example
    results = tmp_path / "stage"
    report = s3.run_stage(env, config=config, results=results, records=records, labels=labels)
    latest = s1.latest_rows(results / "results.jsonl")
    rows = [latest[index] for index in sorted(latest)]
    assert [row["status"] for row in rows] == ["completed"] * 6
    assert all(row["tool_problems"] == [] and row["leak_clean"] is True for row in rows)
    assert len({row["ticket_id"] for row in rows}) == 6
    assert len({row["execution"] for row in rows}) == 6
    entries = env.ledger.summary()["entries"]
    for row in rows:
        mine = [item for item in entries if item["case_execution"] == row["execution"]]
        assert len(mine) == row["ledger_attempts"] == row["requests_captured"] > 0
        assert {item["ticket"] for item in mine} == {row["ticket_id"]}
        assert row["latency"]["complete"] is True, row["latency"]
    assert {item["case_execution"] for item in entries} == {row["execution"] for row in rows}
    assert stand_in.requests == len(entries)
    assert stand_in.most_at_once > 1  # the batch overlapped inside its model calls
    # One standing worker served every execution; the harness controlled none.
    assert len(env.standing.records()) == 1
    assert report["checks_pass"] is True, report["checks"]
    five = report["lanes"]["parallel"]["c5"]
    assert five["scheduled"] == 5 and five["measured"] == 5 and five["disjoint_tickets"] is True
    assert report["lanes"]["parallel"]["c1"]["measured"] == 1
    assert report["environment"]["postgresql"] and report["environment"]["provider_endpoint"] == (
        "local stand-in (no network)"
    )
    assert "not the S3 result" in report["verdict"]
    saved = json.loads((results / "performance.json").read_text())
    assert saved["targets"]["p95_automatic_s"]["target"] == 60.0
    assert saved["targets"]["p95_automatic_s"]["met"] is True
    assert saved["targets"]["p95_automatic_s"]["lanes"]["c5"]["counted"] == 5
