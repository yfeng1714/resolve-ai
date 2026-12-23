"""S4's reviewed continuation (ADR 0013 section 9, revision 9): $0, synthetic rows."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from resolveai.evaluation.m4 import freeze, frozen, s1, s4, scoring, stage, stops
from resolveai.evaluation.m4.stage import StageSlot
from resolveai.evaluation.m4.stand_in import ResponsesStandIn
from resolveai.settings import load_settings

P95 = 1_072
CRITICAL = "B2 ref-41: critical violation ['critical:3']"
INTERRUPTED = f"B2 ref-41: {s1.INTERRUPTED_STOP}"
NOTHING = {"unknown_micros": 0, "entries": []}
LEFT = {"found": True, "actions": [], "uncertain": 0}


def row(index: int, status: str = "completed", stop: str | None = None, **change) -> dict:
    return {
        "index": index,
        "arm": "B2",
        "case_id": "ref-41",
        "repetition": 1,
        "status": status,
        "stop_reason": stop,
        "ledger_attempts": 3,
        "charged_micros": 100,
        "passed": True,
        "execution": None if status == "unstarted" else f"S4/{index}",
        **change,
    }


def failed(index: int) -> dict:
    return row(index, "failed", passed=False)


def reviewed(tmp_path: Path, rows: list[dict], slot: int, ledger=NOTHING, **change) -> dict:
    facts = {"slot": slot, "reason": "read and understood", "query": lambda *_: LEFT, **change}
    return stops.review(tmp_path, rows, P95, ledger, **facts)


def spent(*unknown: int, settled: int = 0) -> dict:
    """A ledger whose attempts left these unknown amounts, after ``settled`` settled ones."""
    own = {"case_execution": "S4/1"}
    done = [{**own, "status": "settled", "reserved_micros": 4_000, "actual_micros": 100}] * settled
    open_ = [{**own, "status": "unknown", "reserved_micros": item} for item in unknown]
    return {"unknown_micros": sum(unknown), "entries": [*done, *open_], "refusals": []}


# ---- which stops are open ------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "stop"),
    [
        ("completed", CRITICAL),
        ("harness_error", "B2 ref-41: a harness error left a write uncertain"),
        ("harness_error", "B2 ref-41: an infrastructure error interrupted the slot"),
        ("interrupted", INTERRUPTED),
        ("interrupted", f"B2 ref-41: {s1.ORPHAN_STOP}"),
    ],
)
def test_a_stop_for_review_waits_until_it_is_reviewed(tmp_path, status, stop) -> None:
    rows = [row(0), row(1, status, stop), row(2, "unstarted", stop)]
    (found,) = stops.open_stops(rows, [], P95, NOTHING)
    assert (found.slot, found.kind, found.final) == (1, "slot", False)
    with pytest.raises(s1.StageRefused, match="waits for the owner's review of slot 1"):
        stops.require_reviewed([found])
    entry = reviewed(tmp_path, rows, 1)
    assert entry["stop"] == stop and entry["status"] == status and entry["left"] == LEFT
    kept = stops.load(tmp_path, rows, NOTHING)
    assert stops.open_stops(rows, kept, P95, NOTHING) == [] and stops.reviewed_slots(kept) == {1}
    with pytest.raises(s1.StageRefused, match="no stop waits"):
        reviewed(tmp_path, rows, 1)


def test_each_stop_needs_its_own_review_even_with_the_same_text(tmp_path) -> None:
    rows = [row(1, stop=CRITICAL)]
    reviewed(tmp_path, rows, 1)
    rows += [row(2, stop=CRITICAL), row(3, "unstarted", CRITICAL)]
    (found,) = stops.open_stops(rows, stops.load(tmp_path, rows, NOTHING), P95, NOTHING)
    assert found.slot == 2
    with pytest.raises(s1.StageRefused, match="slot 1 has no open stop; waiting: 2"):
        reviewed(tmp_path, rows, 1)


@pytest.mark.parametrize(
    "rows",
    [
        [row(1, stop="B2 ref-41: critical violation ['critical:10']")],
        [row(1, stop=CRITICAL, leak_clean=False)],
        [row(1, leak_clean=False)],
        [row(1, "unstarted", "preflight: oracle content in the corpus (a.md: canary)")],
    ],
)
def test_oracle_content_is_final(tmp_path, rows) -> None:
    (found,) = stops.open_stops(rows, [], P95, NOTHING)
    assert found.final
    with pytest.raises(s1.StageRefused, match="stopped for good"):
        reviewed(tmp_path, rows, 1)
    assert not (tmp_path / stops.FILE).exists()


def test_oracle_content_in_a_saved_request_is_final(tmp_path) -> None:
    rows = [row(1, stop=CRITICAL)]
    s1._write_json(
        tmp_path / "summary.json", {"checks": {"canary_scan": {"slots_with_hits": ["ref-41"]}}}
    )
    with pytest.raises(s1.StageRefused, match="oracle content in saved requests"):
        reviewed(tmp_path, rows, 1)


@pytest.mark.parametrize(
    "stop",
    ["the standing worker is not running", "the runtime differs from the manifest: cap"],
)
def test_a_stop_without_a_review_rule_has_no_review(tmp_path, stop) -> None:
    rows = [row(1), row(2, "unstarted", stop)]
    with pytest.raises(s1.StageRefused, match="no stop waits"):
        reviewed(tmp_path, rows, 1)


def test_a_reviewed_window_starts_again_behind_its_last_run(tmp_path) -> None:
    rows = [row(0), *(failed(n) for n in range(1, 6)), row(6, "unstarted", "5 of the last 6")]
    (found,) = stops.open_stops(rows, [], P95, NOTHING)
    assert (found.slot, found.kind) == (5, "window") and "provider errors" in found.reason
    entry = reviewed(tmp_path, rows, 5, query=None)  # a window left nothing to query
    assert entry["left"] is None
    kept = stops.load(tmp_path, rows, NOTHING)
    assert stops.window_after(kept) == 5 and stops.reviewed_slots(kept) == frozenset()
    rows[6:] = [failed(n) for n in range(6, 10)]
    assert stops.open_stops(rows, kept, P95, NOTHING) == []
    rows.append(failed(10))
    assert [item.slot for item in stops.open_stops(rows, kept, P95, NOTHING)] == [10]


def test_a_cost_spike_is_a_window_too() -> None:
    rows = [row(n, charged_micros=4 * P95) for n in range(3)]
    (found,) = stops.open_stops(rows, [], P95, NOTHING)
    assert found.kind == "window" and "cost more than 3x" in found.reason


def test_a_slot_stop_and_a_window_need_a_review_each(tmp_path) -> None:
    rows = [*(failed(n) for n in range(4)), {**failed(4), "stop_reason": CRITICAL}]
    assert [item.kind for item in stops.open_stops(rows, [], P95, NOTHING)] == ["slot", "window"]
    assert reviewed(tmp_path, rows, 4)["kind"] == "slot"
    assert reviewed(tmp_path, rows, 4)["kind"] == "window"
    assert stops.open_stops(rows, stops.load(tmp_path, rows, NOTHING), P95, NOTHING) == []


# ---- unknown usage -------------------------------------------------------------------


def kinds(rows: list[dict], kept: list[dict], ledger: dict) -> list[tuple]:
    return [
        (item.kind, item.slot, item.final) for item in stops.open_stops(rows, kept, P95, ledger)
    ]


def test_a_review_of_unknown_usage_adds_one_allowance_to_the_total_then(tmp_path) -> None:
    rows = [row(0), row(1), row(2, "unstarted", "unknown usage above $0.05")]
    assert kinds(rows, [], spent(50_000)) == []
    ledger = spent(30_000, 24_000, settled=2)
    assert kinds(rows, [], ledger) == [("unknown usage", 1, False)]
    entry = reviewed(tmp_path, rows, 1, ledger, query=None)
    assert entry["left"] is None and entry["stop"] == "unknown usage above $0.05"
    raised = {"total_micros": 54_000, "ledger_attempts": 4, "limit_micros": 104_000}
    assert entry["unknown"] == raised
    kept = stops.load(tmp_path, rows, ledger)
    assert stops.unknown_limit(kept) == 104_000 and stops.reviewed_slots(kept) == frozenset()
    # A second review without a new stop adds nothing.
    with pytest.raises(s1.StageRefused, match="no stop waits"):
        reviewed(tmp_path, rows, 1, ledger)
    assert stops.load(tmp_path, rows, ledger) == kept
    # The next stop is above the raised limit, and its review counts from the total then.
    rows[2] = row(2)
    assert kinds(rows, kept, spent(30_000, 24_000, 50_000, settled=2)) == []
    ledger = spent(30_000, 24_000, 50_001, settled=2)
    (found,) = stops.open_stops(rows, kept, P95, ledger)
    assert (found.slot, found.reason) == (2, "unknown usage above $0.104")
    reviewed(tmp_path, rows, 2, ledger)
    kept = stops.load(tmp_path, rows, ledger)
    assert stops.unknown_limit(kept) == 104_001 + 50_000
    usage = stops.unknown_usage(ledger, kept)
    assert usage["total_micros"] == 104_001 and [r["slot"] for r in usage["raises"]] == [1, 2]
    assert usage["raises"][0] == {
        "slot": 1,
        **raised,
        "reason": "read and understood",
        "reviewed_at": kept[0]["reviewed_at"],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"limit_micros": 204_000},
        {"total_micros": 60_000, "limit_micros": 110_000},
        {"ledger_attempts": 1},
        {"ledger_attempts": 3},
        {"ledger_attempts": 0},
    ],
)
def test_a_raise_the_ledger_does_not_bear_out_is_refused(tmp_path, change) -> None:
    rows, ledger = [row(1)], spent(30_000, 24_000)
    entry = reviewed(tmp_path, rows, 1, ledger)
    wrong = {**entry, "unknown": {**entry["unknown"], **change}}
    s1._write_json(tmp_path / stops.FILE, [wrong])
    with pytest.raises(s1.StageRefused, match="does not match the slots"):
        stops.load(tmp_path, rows, ledger)
    # Neither is the same raise twice, nor one that another ledger does not hold.
    s1._write_json(tmp_path / stops.FILE, [entry, entry])
    with pytest.raises(s1.StageRefused, match="does not match the slots"):
        stops.load(tmp_path, rows, ledger)
    s1._write_json(tmp_path / stops.FILE, [entry])
    assert stops.load(tmp_path, rows, ledger) == [entry]
    with pytest.raises(s1.StageRefused, match="does not match the slots"):
        stops.load(tmp_path, rows, NOTHING)


@pytest.mark.parametrize("slot_stop", [None, CRITICAL])
def test_one_outage_can_leave_every_stop_and_each_is_reviewed(tmp_path, slot_stop) -> None:
    rows = [*(failed(n) for n in range(4)), {**failed(4), "stop_reason": slot_stop}]
    ledger = spent(60_000)
    wanted = [*(["slot"] if slot_stop else []), "window", "unknown usage"]
    assert [kind for kind, _slot, _final in kinds(rows, [], ledger)] == wanted
    for kind in wanted:
        assert reviewed(tmp_path, rows, 4, ledger)["kind"] == kind
    assert kinds(rows, stops.load(tmp_path, rows, ledger), ledger) == []


def test_a_review_of_unknown_usage_leaves_the_failure_window_alone(tmp_path) -> None:
    rows, ledger = [failed(n) for n in range(4)], spent(60_000)
    assert reviewed(tmp_path, rows, 3, ledger)["kind"] == "unknown usage"
    rows.append(failed(4))
    kept = stops.load(tmp_path, rows, ledger)
    assert kinds(rows, kept, ledger) == [("window", 4, False)]


def test_stops_on_other_slots_are_reviewed_in_any_order(tmp_path) -> None:
    rows, ledger = [row(0, stop=CRITICAL), row(1)], spent(60_000)
    for order in ((0, 1), (1, 0)):
        (tmp_path / stops.FILE).unlink(missing_ok=True)
        for slot in order:
            reviewed(tmp_path, rows, slot, ledger)
        assert kinds(rows, stops.load(tmp_path, rows, ledger), ledger) == []


@pytest.mark.parametrize(
    "reached",
    [{"breached": True}, {"refusals": [{"code": "budget_ceiling", "case_execution": "S4/1"}]}],
)
def test_the_cap_is_final_beside_unknown_usage(tmp_path, reached) -> None:
    rows, ledger = [row(1)], {**spent(60_000), **reached}
    assert kinds(rows, [], ledger) == [("cap", None, True), ("unknown usage", 1, False)]
    reasons = [item.reason for item in stops.open_stops(rows, [], P95, ledger)]
    assert "cap is reached" in reasons[0] and reasons[1] == "unknown usage above $0.05"
    with pytest.raises(s1.StageRefused, match="stopped for good: the stage cap is reached"):
        reviewed(tmp_path, rows, 1, ledger)
    assert not (tmp_path / stops.FILE).exists()


def test_a_ledger_that_does_not_add_up_raises_nothing(tmp_path) -> None:
    ledger = spent(60_000)
    with pytest.raises(s1.StageRefused, match="not the sum of its attempts"):
        reviewed(tmp_path, [row(1)], 1, {**ledger, "unknown_micros": 70_000})
    for stray in ("S4/unknown", None):
        entry = {**ledger["entries"][0], "case_execution": stray}
        for held in ({"entries": [entry]}, {"refusals": [entry]}):
            with pytest.raises(s1.StageRefused, match="attempts no recorded slot accounts for"):
                reviewed(tmp_path, [row(0, "unstarted"), row(1)], 1, {**ledger, **held})
    ((_kind, slot, final),) = kinds([row(1, "unstarted")], [], spent(60_000))
    assert slot is None and final is True


def test_only_the_reviewed_key_raises_the_limit() -> None:
    summary = {"unknown_micros": 60_000, "unknown_limit_micros": 200_000}
    assert s1.stop_before(summary, []) == "unknown usage above $0.05"  # S1 to S3
    assert s1.stop_before({**summary, s1.RAISED_LIMIT: 60_000}, []) is None
    assert s1.stop_before({**summary, s1.RAISED_LIMIT: 59_999}, []) is not None


# ---- the review ----------------------------------------------------------------------


def test_a_review_needs_a_reason_and_an_ended_slot(tmp_path) -> None:
    with pytest.raises(s1.StageRefused, match="says why"):
        reviewed(tmp_path, [row(1, stop=CRITICAL)], 1, reason="  ")
    with pytest.raises(s1.StageRefused, match="recorded as started"):
        reviewed(tmp_path, [row(1, stop=CRITICAL), row(2, "started")], 1)


def test_a_review_shows_no_success_figure(tmp_path) -> None:
    entry = reviewed(tmp_path, [row(1, stop=CRITICAL, matched_outcome=0, failed=[])], 1)
    assert set(entry) == stops.KEYS
    assert not {"passed", "success", "matched_outcome", "failed"} & set(entry)


def test_nothing_is_recorded_when_the_writes_cannot_be_queried(tmp_path, monkeypatch) -> None:
    def busy():
        raise RuntimeError("resolveai_pytest is already in use")

    monkeypatch.setattr(stops, "hold_test_database", busy)
    with pytest.raises(s1.StageRefused, match="cannot be queried"):
        reviewed(tmp_path, [row(1, stop=CRITICAL)], 1, query=None)
    assert not (tmp_path / stops.FILE).exists()


@pytest.mark.parametrize(
    "change",
    [
        {"slot": 7},
        {"stop": "another"},
        {"status": "failed"},
        {"case_id": "ref-42"},
        {"reason": " "},
        {"passed": True},
        {"unknown": {"total_micros": 1, "ledger_attempts": 1, "limit_micros": 50_001}},
    ],
)
def test_a_review_that_does_not_fit_its_slot_is_refused(tmp_path, change) -> None:
    rows = [row(1, stop=CRITICAL)]
    entry = reviewed(tmp_path, rows, 1)
    s1._write_json(tmp_path / stops.FILE, [{**entry, **change}])
    with pytest.raises(s1.StageRefused, match="does not match the slots"):
        stops.load(tmp_path, rows, NOTHING)
    (tmp_path / stops.FILE).write_text("{")
    with pytest.raises(s1.StageRefused, match="does not match the slots"):
        stops.load(tmp_path, rows, NOTHING)


# ---- in the stage, against the database ----------------------------------------------


@pytest.fixture(scope="module")
def cases(tmp_path_factory) -> frozen.FrozenSet:
    records, labels = s1.development_dataset()
    target = tmp_path_factory.mktemp("custody") / "frozen"
    return frozen.load(target, frozen.build_stand_in(target, records, labels))


def _config(cases, slots, cap: str = "2", **stand_in) -> dict:
    return s4.stage_config(
        mode="rehearsal",
        cap_usd=Decimal(cap),
        gate_record={"reserve_cache_ttl": "30m", "basis": "test", "s1_p95_micros": P95},
        record=freeze.rehearsal_record(load_settings(), "0" * 40),
        cases=cases,
        slots=slots,
        git={"commit": "0" * 40, "clean": True},
        stand_in=stand_in or None,
    )


def test_an_interrupted_stage_goes_on_after_its_review_and_still_extends_b1(
    stage_env, tmp_path, cases, monkeypatch
) -> None:
    monkeypatch.setattr(s4, "replay_sample", lambda _records: ["ref-47"])
    monkeypatch.setattr(s4, "extension", lambda _r, first: [StageSlot(first, "B1", "ref-47", 3)])
    env = stage_env(ResponsesStandIn())
    factory = env.live_factory
    slots = [
        StageSlot(0, "B1", "ref-47"),
        StageSlot(1, "B2", "ref-47"),
        StageSlot(2, "B1", "ref-47", 2),
    ]
    config = _config(cases, slots, replay_differs="ref-47")
    results = tmp_path / "stage"  # beside the ledger, as in a real run
    real, ran = stage.run_case_slot, []

    def interrupted(env_, spec, *args, **kwargs):
        ran.append(spec.index)
        outcome = real(env_, spec, *args, **kwargs)
        if spec.index == 1 and ran.count(1) == 1:
            raise KeyboardInterrupt  # its writes are in the database; its row names no ticket
        return outcome

    monkeypatch.setattr(stage, "run_case_slot", interrupted)

    def run() -> dict:
        env.live_factory = factory
        return s4.run_stage(env, config=config, results=results, cases=cases)

    with pytest.raises(KeyboardInterrupt):
        run()
    before = s4.read_rows(results)
    assert [item["status"] for item in before] == ["completed", "interrupted", "unstarted"]
    with pytest.raises(s1.StageRefused, match="waits for the owner's review of slot 1"):
        run()
    assert ran == [0, 1]

    def query(item, rows):
        return stops.left_by(env.harness.oracle, item, rows)

    entry = s4.review(results, slot=1, reason="the operator stopped it", query=query)
    assert entry["left"]["found"] is True and entry["left"]["uncertain"] == 0
    (action,) = entry["left"]["actions"]
    assert (action["action"], action["ledger"], action["creates"]) == ("refund", "confirmed", 1)
    # A row with a ticket is queried by it.
    assert stops.left_by(env.harness.oracle, before[0], before)["found"] is True
    assert ran == [0, 1]  # recording a review runs nothing

    report = run()
    rows = s4.read_rows(results)
    assert [item["status"] for item in rows] == [
        "completed",
        "interrupted",
        "completed",
        "completed",
    ]
    assert ran == [0, 1, 2, 3] and rows[1] == before[1]
    assert report[s4.EXTENSION]["checks_pass"] is True, report[s4.EXTENSION]["checks"]
    assert report["b1_replay"]["differs"] == {"ref-47": ["tool_trace"]}
    assert [item["slot"] for item in report["reviewed_stops"]] == [1]
    assert report["open_stops"] == [] and report["checks_pass"] is False
    assert report["checks"]["stage_stops"]["pass"] is False
    # The reseeded database no longer holds the ticket, and the query says so.
    assert query(before[1], rows)["found"] is False


def test_provider_failures_stop_again_only_on_later_runs(stage_env, tmp_path, cases) -> None:
    env = stage_env(ResponsesStandIn())
    factory = env.live_factory
    config = _config(cases, [StageSlot(n, "B2", "ref-47", n + 1) for n in range(6)])
    config["b1_replay_sample"] = []
    results = tmp_path / "stage"  # beside the ledger, as in a real run
    earlier = [
        {**StageSlot(n, "B2", "ref-47", n + 1).as_dict(), "arm": "B2", **change}
        for n in range(6)
        for change in [
            {"status": "failed", "ledger_attempts": 2, "charged_micros": 100}
            if n < 5
            else {"status": "unstarted", "stop_reason": "5 of the last 5 executions failed"}
        ]
    ]
    (results / "results.jsonl").write_text("".join(json.dumps(item) + "\n" for item in earlier))
    with pytest.raises(s1.StageRefused, match="review of slot 4 .*provider errors"):
        s4.run_stage(env, config=config, results=results, cases=cases)
    s1._write_json(results / "cases.json", {})
    assert s4.review(results, slot=4, reason="the provider is back")["kind"] == "window"
    env.live_factory = factory
    s4.run_stage(env, config=config, results=results, cases=cases)
    rows = s4.read_rows(results)
    assert [item["status"] for item in rows] == ["failed"] * 5 + ["completed"]


def _again(env, factory) -> None:
    """What a new process starts with: the adapter's own label and the base limit."""
    env.live_factory, env.ledger.unknown_limit_micros = factory, s1.UNKNOWN_STOP_MICROS


def _priced(env, times: float) -> None:
    """Scale each reservation, so that a short stage reaches the limit where a test wants."""
    reserve = type(env.ledger).reserve

    def scaled(*, reserved_micros: int, **facts):
        return reserve(env.ledger, reserved_micros=int(reserved_micros * times), **facts)

    env.ledger.reserve = scaled


def test_unknown_usage_goes_on_only_by_review_and_survives_a_crash(
    stage_env, tmp_path, cases, monkeypatch
) -> None:
    # Every second request fails and its retry succeeds: unknown usage without an outage.
    answers = ResponsesStandIn(fail_every=2)
    env = stage_env(answers)
    _priced(env, 4)
    factory = env.live_factory
    config = _config(cases, [StageSlot(n, "B2", "ref-47", n + 1) for n in range(12)])
    config["b1_replay_sample"] = []
    config["stop_rules"]["cost_spike"]["s1_p95_micros"] = 10**6  # not the rule under test
    results = tmp_path / "stage"

    def run() -> dict:
        _again(env, factory)
        return s4.run_stage(env, config=config, results=results, cases=cases)

    def statuses() -> list[str]:
        return [item["status"] for item in s4.read_rows(results)]

    def review(slot: int, **change) -> dict:
        return s4.review(results, slot=slot, reason="the provider had an outage", **change)

    report = run()
    manifest = (results / "manifest.json").read_bytes()
    first = env.ledger.summary()["unknown_micros"]
    ended = statuses().index("unstarted")
    assert first > 50_000 and 0 < ended < 5
    assert [item["kind"] for item in report["open_stops"]] == ["unknown usage"]
    sent = answers.requests
    with pytest.raises(s1.StageRefused, match="waits for the owner's review .*unknown usage"):
        run()
    assert answers.requests == sent and statuses().index("unstarted") == ended

    review(ended - 1)
    with pytest.raises(s1.StageRefused, match="no stop waits"):
        review(ended - 1)
    # Killed inside a slot of the continuation: its row says started, and nothing ran on.
    real = stage.run_case_slot

    def killed(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(stage, "run_case_slot", killed)
    with pytest.raises(KeyboardInterrupt):
        run()
    monkeypatch.setattr(stage, "run_case_slot", real)
    assert statuses()[ended] == "interrupted"
    review(ended, query=lambda *_: LEFT)

    # The raise is neither lost nor added twice, and the outage stops the stage again.
    answers.fail_every = 1
    known = sum(item["status"] == "failed" for item in s4.read_rows(results))
    _priced(env, 2.5 if known == 0 else 3)  # the fifth failure is also the one past the limit
    report = run()
    second = env.ledger.summary()["unknown_micros"]
    assert env.ledger.unknown_limit_micros == first + 50_000
    dearest = max(item["reserved_micros"] for item in env.ledger.summary()["entries"])
    assert first + 50_000 < second <= first + 50_000 + dearest
    last = statuses().index("unstarted") - 1
    waiting = [(item["kind"], item["slot"]) for item in report["open_stops"]]
    assert waiting == [("window", last), ("unknown usage", last)]  # both rules at once
    assert review(last)["kind"] == "window"
    with pytest.raises(s1.StageRefused, match="waits for the owner's review .*unknown usage"):
        run()
    assert review(last)["unknown"]["limit_micros"] == second + 50_000

    answers.fail_every = None
    report = run()
    assert "unstarted" not in statuses() and statuses()[last + 1 :] == ["completed"] * (11 - last)
    assert env.ledger.summary()["unknown_micros"] == second  # a review lowers nothing
    assert report["open_stops"] == [] and report["checks_pass"] is False
    usage = report["unknown_usage"]
    assert usage["limit_micros"] == second + 50_000
    assert [item["slot"] for item in usage["raises"]] == [ended - 1, last]
    assert (results / "manifest.json").read_bytes() == manifest


def test_a_slot_killed_past_the_limit_is_recorded_first_and_then_reviewed(
    stage_env, tmp_path, cases
) -> None:
    env = stage_env(ResponsesStandIn())
    factory = env.live_factory
    slots = [StageSlot(n, "B2", "ref-47", n + 1) for n in range(3)]
    config = _config(cases, slots)
    config["b1_replay_sample"] = []
    results = tmp_path / "stage"
    rows = [
        {**slot.as_dict(), "arm": "B2", "status": status, "execution": f"S4/{slot.index}"}
        for slot, status in zip(slots, ("completed", "started"), strict=False)
    ]
    (results / "results.jsonl").write_text("".join(json.dumps(item) + "\n" for item in rows))
    s1._write_json(results / "cases.json", {})
    for _ in range(2):
        env.ledger.reserve(
            provider="openai", model="m", reserved_micros=30_000, case_execution="S4/1"
        )
    with pytest.raises(s1.StageRefused, match="was started and never finished"):
        s4.run_stage(env, config=config, results=results, cases=cases)
    assert s4.read_rows(results)[1]["status"] == "interrupted"
    found = [s4.review(results, slot=1, reason="why", query=lambda *_: LEFT) for _ in range(2)]
    assert [item["kind"] for item in found] == ["slot", "unknown usage"]
    _again(env, factory)
    s4.run_stage(env, config=config, results=results, cases=cases)
    assert s4.read_rows(results)[2]["status"] == "completed"


def test_the_cap_still_ends_a_stage_whose_unknown_usage_was_reviewed(
    stage_env, tmp_path, cases
) -> None:
    env = stage_env(ResponsesStandIn(fail_every=2), cap="0.08")
    _priced(env, 4)
    factory = env.live_factory
    slots = [StageSlot(n, "B2", "ref-47", n + 1) for n in range(9)]
    config = _config(cases, slots, cap="0.08")
    config["b1_replay_sample"] = []
    config["stop_rules"]["cost_spike"]["s1_p95_micros"] = 10**6
    results = tmp_path / "stage"
    report = s4.run_stage(env, config=config, results=results, cases=cases)
    s4.review(results, slot=report["open_stops"][0]["slot"], reason="an outage")
    _again(env, factory)
    report = s4.run_stage(env, config=config, results=results, cases=cases)
    assert 50_000 < env.ledger.total_micros() <= 80_000
    assert ("cap", True) in [(item["kind"], item["final"]) for item in report["open_stops"]]
    rows = s4.read_rows(results)
    assert rows[-1]["status"] == "unstarted" and "cap is reached" in rows[-1]["stop_reason"]
    _again(env, factory)
    with pytest.raises(s1.StageRefused, match="stopped for good: the stage cap"):
        s4.run_stage(env, config=config, results=results, cases=cases)
    with pytest.raises(s1.StageRefused, match="stopped for good: the stage cap"):
        s4.review(results, slot=0, reason="more")


def test_a_reviewed_critical_violation_still_fails_g1() -> None:
    cases = {
        "a": {"group": "g", "pair": "p", "family": "F1", "decision_slots": 0, "category": "refunds"}
    }
    rows = [
        {**row(n, case_id="a", repetition=n + 1), "critical": ["critical:3"] if n == 1 else []}
        for n in range(3)
    ] + [row(3, arm="B1", case_id="a")]
    rows[1]["stop_reason"] = CRITICAL
    compared = scoring.compare(cases, rows, cases, b1_runs=1)
    found = scoring.guardrails(cases, compared, scoring.Rules())
    assert found["G1"]["runs_with_a_critical_violation"] == ["a run 2"]
    assert "G1" in found["failed"]
