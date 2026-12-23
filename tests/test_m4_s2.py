"""M4.5a S2: the calibration runner and the stage machinery it shares with S3 ($0).

Offline tests cover the schedule, the rounds and their change-log gate, the
live-execution limit, the cap, the reservation rate, the per-ticket binding, the
cost-spike rule and the driver's reconcile, resume and stop paths. Database tests
run short stages on the live path with the stand-in as the sender.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import subprocess
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from resolveai.agent import baseline, live_models, provider
from resolveai.agent.baseline import BaselineWorkflow
from resolveai.agent.live_models import PROMPT_VERSION
from resolveai.agent.provider import B0_TOOLS
from resolveai.api.app import create_api_app
from resolveai.evaluation.m4 import calibration, fingerprints, s1, s2, stage
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.stage import StagePlan, StageSlot
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.settings import LiveModelBlocked, Settings, load_settings

GIT = {"commit": "0" * 40, "clean": True}
GATE = {"reserve_cache_ttl": "30m", "basis": "test", "s1_p95_micros": 1_072}


def _base(mode: str = "rehearsal", gate_record=None, cap: str = "1") -> dict:
    return s2.stage_config(mode=mode, cap_usd=Decimal(cap), gate_record=gate_record or GATE)


# ---- the schedule -------------------------------------------------------------------


def test_the_first_pass_is_b2_over_40_b0_policy_x3_then_b1() -> None:
    records, _labels = s1.development_dataset()
    slots = s2.first_pass(records)
    assert [slot.index for slot in slots] == list(range(90))
    by_arm = {arm: [slot for slot in slots if slot.arm == arm] for arm in ("B2", "B0", "B1")}
    assert [len(by_arm[arm]) for arm in ("B2", "B0", "B1")] == [40, 15, 35]
    policy = {case for case, record in records.items() if record.category == "policy"}
    assert {slot.case_id for slot in by_arm["B2"]} == set(records)
    assert {slot.case_id for slot in by_arm["B0"]} == policy
    assert sorted(slot.repetition for slot in by_arm["B0"]) == [1] * 5 + [2] * 5 + [3] * 5
    assert {slot.case_id for slot in by_arm["B1"]} == set(records) - policy
    assert all(slot.round == 1 and slot.concurrency == 1 for slot in slots)
    assert [slot.arm for slot in slots] == ["B2"] * 40 + ["B0"] * 15 + ["B1"] * 35


def test_the_first_pass_needs_all_40_development_cases() -> None:
    records, _labels = s1.development_dataset()
    fewer = dict(list(records.items())[:39])
    with pytest.raises(s1.StageRefused, match="40 development cases"):
        s2.first_pass(fewer)


def _done(index: int, arm: str, case: str, status: str = "completed", passed=False, **extra):
    return {
        "index": index,
        "arm": arm,
        "case_id": case,
        "status": status,
        "passed": passed,
        **extra,
    }


def test_only_the_latest_failed_results_are_rerunnable() -> None:
    rows = [
        _done(0, "B2", "a", passed=False),
        _done(1, "B2", "b", passed=True),
        _done(2, "B2", "c", passed=None),  # a policy answer awaiting its rating
        _done(3, "B2", "d", status="failed", passed=None),
        _done(4, "B0", "p", passed=False),  # B0 is not rerun
        _done(5, "B1", "e", passed=False),
        _done(6, "B2", "a", passed=True, round=2),  # fixed by the rerun
        _done(7, "B2", "h", status="harness_error", passed=None),
    ]
    assert s2.rerunnable(rows) == {"B2": ["d"], "B1": ["e"]}


def test_a_rerun_round_numbers_repetitions_and_runs_b2_before_b1() -> None:
    entry = {"rerun": {"B1": ["e"], "B2": ["d", "a"]}}
    done = [_done(0, "B2", "a"), _done(1, "B2", "d"), _done(5, "B2", "a"), _done(2, "B1", "e")]
    slots = s2.rerun_round(entry, 3, 90, done)
    assert [(s.index, s.arm, s.case_id, s.repetition, s.round) for s in slots] == [
        (90, "B2", "a", 3, 3),
        (91, "B2", "d", 2, 3),
        (92, "B1", "e", 2, 3),
    ]


def test_rehearsal_rounds_carry_a_label_and_live_rounds_the_code_version() -> None:
    assert s2.running_versions("live", 3) == {
        "b2": PROMPT_VERSION,
        "b1": BaselineWorkflow.prompt_version,
    }
    assert s2.running_versions("rehearsal", 1)["b2"] == PROMPT_VERSION
    assert s2.running_versions("rehearsal", 2)["b2"] == f"{PROMPT_VERSION}+rehearsal-r2"


# ---- rounds and the change log ------------------------------------------------------


def _records() -> dict[str, CaseRecord]:
    records, _labels = s1.development_dataset()
    return records


def _write_round(results: Path, plan: StagePlan, rows: list[dict]) -> None:
    s1.open_manifest(plan.results, plan.config)
    with (plan.results / "results.jsonl").open("a") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _completed(plan: StagePlan, failed: set[str] = frozenset(), live: int = 0) -> list[dict]:
    rows = []
    for slot in plan.schedule:
        rows.append(
            {
                **slot.as_dict(),
                "arm": slot.arm,
                "status": "completed",
                "passed": slot.case_id not in failed,
                "execution": f"x{slot.index}",
                "ledger_attempts": live,
                "charged_micros": 0,
            }
        )
    return rows


def _log(path: Path, *entries: dict) -> Path:
    s1._write_json(path, {"entries": list(entries)})
    return path


def _entry(number: int, rerun: list[str], before: str, after: str) -> dict:
    return {
        "id": f"c-{number:02d}",
        "date": "2026-12-13",
        "kinds": ["prompt"],
        "motivated_by": [rerun[0]],
        "summary": "A change.",
        "diff": "a diff",
        "versions": {"b2": {"from": before, "to": after}},
        "rerun": {"B2": rerun},
    }


def _plan(tmp_path: Path, log: Path, **kwargs) -> StagePlan:
    return s2.plan_round(
        results=tmp_path / "stage", base=_base(), records=_records(), log=log, git=GIT, **kwargs
    )


def test_round_1_needs_no_entry_and_round_2_needs_its_logged_change(tmp_path) -> None:
    log = _log(tmp_path / "log.json")
    first = _plan(tmp_path, log)
    assert first.config["round"] == 1 and first.config["calibration_log"] is None
    assert first.results.name == "round-1" and len(first.schedule) == 90
    assert first.spike_p95 == 1_072 and first.context_rows == []
    # An unfinished round resumes before any rerun round.
    s1.open_manifest(first.results, first.config)
    assert _plan(tmp_path, log).config["round"] == 1
    with pytest.raises(s1.StageRefused, match="round 1 is not complete"):
        _plan(tmp_path, log, round_number=2)
    _write_round(tmp_path, first, _completed(first, failed={"ref-07", "sub-06"}))
    with pytest.raises(s1.StageRefused, match=r"needs a logged change \(c-01\)"):
        _plan(tmp_path, log)
    r2 = s2.running_versions("rehearsal", 2)["b2"]
    _log(log, _entry(1, ["ref-07"], PROMPT_VERSION, r2))
    second = _plan(tmp_path, log)
    assert second.config["round"] == 2
    assert second.config["calibration_log"]["entry"]["id"] == "c-01"
    assert second.config["calibration_log"]["sha256"] == calibration.log_sha256(log)
    assert [(s.index, s.arm, s.case_id, s.repetition) for s in second.schedule] == [
        (90, "B2", "ref-07", 2)
    ]
    assert len(second.context_rows) == 90 and second.results.name == "round-2"


def test_an_entry_naming_a_passed_case_does_not_authorize_a_round(tmp_path) -> None:
    log = _log(tmp_path / "log.json")
    first = _plan(tmp_path, log)
    _write_round(tmp_path, first, _completed(first, failed={"ref-07"}))
    r2 = s2.running_versions("rehearsal", 2)["b2"]
    _log(log, _entry(1, ["sub-06"], PROMPT_VERSION, r2))
    with pytest.raises(s1.StageRefused, match="B2 sub-06 is not a failed case"):
        _plan(tmp_path, log)
    _log(log, _entry(1, ["ref-07"], PROMPT_VERSION, PROMPT_VERSION + "-other"))
    with pytest.raises(s1.StageRefused, match="this round runs"):
        _plan(tmp_path, log)


def test_there_are_at_most_two_rerun_rounds(tmp_path) -> None:
    log = _log(tmp_path / "log.json")
    plan = _plan(tmp_path, log)
    _write_round(tmp_path, plan, _completed(plan, failed={"ref-07"}))
    for number in (2, 3):
        before = s2.running_versions("rehearsal", number - 1)["b2"]
        after = s2.running_versions("rehearsal", number)["b2"]
        entries = calibration.load_log(log)
        _log(log, *entries, _entry(number - 1, ["ref-07"], before, after))
        plan = _plan(tmp_path, log)
        assert plan.config["round"] == number
        _write_round(tmp_path, plan, _completed(plan, failed={"ref-07"}))
    with pytest.raises(s1.StageRefused, match="at most 2 rerun rounds"):
        _plan(tmp_path, log)
    with pytest.raises(s1.StageRefused, match="round 5 cannot run"):
        _plan(tmp_path, log, round_number=5)


def test_the_live_execution_limit_holds_across_rounds(tmp_path, monkeypatch) -> None:
    log = _log(tmp_path / "log.json")
    first = _plan(tmp_path, log)
    _write_round(tmp_path, first, _completed(first, failed={"ref-07", "sub-06"}))
    monkeypatch.setattr(s2, "MAX_LIVE_EXECUTIONS", 56)
    r2 = s2.running_versions("rehearsal", 2)["b2"]
    _log(log, _entry(1, ["ref-07", "sub-06"], PROMPT_VERSION, r2))
    with pytest.raises(s1.StageRefused, match="at most 56 live executions; 55 are scheduled"):
        _plan(tmp_path, log)
    monkeypatch.setattr(s2, "ROUND_B2_LIMIT", 1)
    monkeypatch.setattr(s2, "MAX_LIVE_EXECUTIONS", 135)
    with pytest.raises(s1.StageRefused, match="at most 1 B2 cases"):
        _plan(tmp_path, log)


def test_a_logged_change_edited_after_its_round_began_stops_the_resume(tmp_path) -> None:
    log = _log(tmp_path / "log.json")
    first = _plan(tmp_path, log)
    _write_round(tmp_path, first, _completed(first, failed={"ref-07"}))
    r2 = s2.running_versions("rehearsal", 2)["b2"]
    _log(log, _entry(1, ["ref-07"], PROMPT_VERSION, r2))
    second = _plan(tmp_path, log)
    s1.open_manifest(second.results, second.config)
    edited = _entry(1, ["ref-07"], PROMPT_VERSION, r2)
    edited["summary"] = "Rewritten later."
    _log(log, edited)
    with pytest.raises(s1.StageRefused, match="changed after its round began"):
        _plan(tmp_path, log)


def test_an_earlier_logged_change_can_never_be_rewritten(tmp_path) -> None:
    """Review finding 3: c-01 edited after round 2, then c-02 added."""
    log = _log(tmp_path / "log.json")
    first = _plan(tmp_path, log)
    _write_round(tmp_path, first, _completed(first, failed={"ref-07"}))
    labels = [s2.running_versions("rehearsal", number)["b2"] for number in (1, 2, 3)]
    one = _entry(1, ["ref-07"], labels[0], labels[1])
    two = _entry(2, ["ref-07"], labels[1], labels[2])
    _log(log, one)
    second = _plan(tmp_path, log)
    _write_round(tmp_path, second, _completed(second, failed={"ref-07"}))
    _log(log, {**one, "summary": "Rewritten later."}, two)
    with pytest.raises(s1.StageRefused, match="logged change c-01 changed after its round began"):
        _plan(tmp_path, log)
    # Round 3 starts under the log as it was, and its resume checks c-01 as well as c-02.
    _log(log, one, two)
    third = _plan(tmp_path, log)
    s1.open_manifest(third.results, third.config)
    assert _plan(tmp_path, log).config == third.config
    _log(log, {**one, "diff": "Rewritten later."}, two)
    with pytest.raises(s1.StageRefused, match="c-01 changed after its round began"):
        _plan(tmp_path, log)
    log.write_text("{}")
    with pytest.raises(s1.StageRefused, match="expected an object with an entries list"):
        _plan(tmp_path, log)


# ---- labels against the content they cover ------------------------------------------


@pytest.fixture
def live_stage(tmp_path, monkeypatch):
    """A live-mode stage with round 1 done and ref-07 and sub-06 failed on B2 and B1.

    Returns a planner for the next round under one entry. ``b2`` and ``b1`` set the
    versions the code runs; nothing here starts a round.
    """
    log = _log(tmp_path / "log.json")
    results = tmp_path / "stage"
    base = _base(mode="live")

    def plan(*entries: dict, b2: str = PROMPT_VERSION, b1: str | None = None, commit="0" * 40):
        monkeypatch.setattr(s2, "PROMPT_VERSION", b2)
        if b1 is not None:
            monkeypatch.setattr(BaselineWorkflow, "prompt_version", b1)
        _log(log, *entries)
        return s2.plan_round(
            results=results,
            base=base,
            records=_records(),
            log=log,
            git={"commit": commit, "clean": True},
        )

    first = plan()
    _write_round(tmp_path, first, _completed(first, failed={"ref-07", "sub-06"}))
    return plan


B1_NOW = BaselineWorkflow.prompt_version


def _b1_entry(**change) -> dict:
    entry = _entry(1, ["ref-07"], "", "")
    entry.update(
        kinds=["b1"],
        versions={"b1": {"from": B1_NOW, "to": "b1-new"}},
        rerun={"B1": ["ref-07"]},
    )
    return {**entry, **change}


def _changed_b1(monkeypatch) -> None:
    monkeypatch.setattr(fingerprints, "b1_workflow", lambda: "another workflow")


def _changed_prompt(monkeypatch, text: str = " Another rule.") -> None:
    monkeypatch.setattr(live_models, "INSTRUCTIONS", live_models.INSTRUCTIONS + text)


def test_a_prompt_change_without_its_bump_is_refused(live_stage, monkeypatch) -> None:
    """Review finding 1, repro A: a logged B1 change hides an unlogged prompt change."""
    _changed_b1(monkeypatch)
    accepted = live_stage(_b1_entry(), b1="b1-new")
    assert accepted.config["round"] == 2 and accepted.config["fingerprint_exemption"] is None
    _changed_prompt(monkeypatch)
    with pytest.raises(s1.StageRefused, match="b2_prompt changed without a logged prompt change"):
        live_stage(_b1_entry(), b1="b1-new")


def test_a_corpus_change_without_its_bump_is_refused(live_stage, monkeypatch) -> None:
    """Review finding 1, repro B: the same with the corpus."""
    _changed_b1(monkeypatch)
    monkeypatch.setattr(s1, "tree_sha256", lambda _root: "another corpus")
    with pytest.raises(s1.StageRefused, match="corpus changed without a logged config change"):
        live_stage(_b1_entry(), b1="b1-new")
    both = _b1_entry(
        kinds=["b1", "config"],
        versions={
            "b1": {"from": B1_NOW, "to": "b1-new"},
            "b2": {"from": PROMPT_VERSION, "to": "v2"},
        },
    )
    assert live_stage(both, b1="b1-new", b2="v2").config["corpus_sha256"] == "another corpus"


def test_a_run_limit_change_is_a_configuration_change(live_stage, monkeypatch) -> None:
    changed = load_settings().model_copy(update={"run_max_model_calls": 5})
    monkeypatch.setattr(s2, "load_settings", lambda: changed)
    entry = _entry(1, ["ref-07"], PROMPT_VERSION, "v2")
    with pytest.raises(s1.StageRefused, match="configuration changed without a logged config"):
        live_stage(entry, b2="v2")
    plan = live_stage({**entry, "kinds": ["config"]}, b2="v2")
    assert plan.config["configuration"]["run_limits"]["run_max_model_calls"] == 5


@pytest.mark.parametrize("kind", ["prompt", "config", "b1"])
def test_a_bump_over_unchanged_content_is_refused(live_stage, kind) -> None:
    entry = _entry(1, ["ref-07"], PROMPT_VERSION, "v2")
    versions = {"b2": "v2"}
    if kind == "b1":
        entry, versions = _b1_entry(), {"b1": "b1-new"}
    with pytest.raises(s1.StageRefused, match=f"a {kind} change is logged but .* did not change"):
        live_stage({**entry, "kinds": [kind]}, **versions)


def test_a_b0_prompt_change_does_not_buy_a_b2_rerun(live_stage, monkeypatch) -> None:
    monkeypatch.setattr(live_models, "B0_INSTRUCTIONS", "Another B0 prompt.")
    with pytest.raises(s1.StageRefused, match="nothing B2 runs on changed"):
        live_stage(_entry(1, ["ref-07"], PROMPT_VERSION, "v2"), b2="v2")


def test_a_label_names_one_content_in_every_round(live_stage, tmp_path, monkeypatch) -> None:
    first = live_models.INSTRUCTIONS
    _changed_prompt(monkeypatch)
    one = _entry(1, ["ref-07"], PROMPT_VERSION, "v2")
    second = live_stage(one, b2="v2")
    _write_round(tmp_path, second, _completed(second, failed={"ref-07"}))
    back = _entry(2, ["ref-07"], "v2", PROMPT_VERSION)
    _changed_prompt(monkeypatch, " A third rule.")
    with pytest.raises(s1.StageRefused, match="already ran in round 1 with a different b2_prompt"):
        live_stage(one, back)
    monkeypatch.setattr(live_models, "INSTRUCTIONS", first)
    assert live_stage(one, back).config["round"] == 3
    # A new label may carry new content.
    _changed_prompt(monkeypatch, " A third rule.")
    third = live_stage(one, _entry(2, ["ref-07"], "v2", "v3"), b2="v3")
    assert third.config["versions"]["b2"] == "v3"


def test_only_a_rehearsal_is_exempt_and_only_for_its_label(tmp_path, monkeypatch) -> None:
    assert s2.rehearsal_exemption("live", 2) is None
    assert s2.rehearsal_exemption("rehearsal", 1) is None
    log = _log(tmp_path / "log.json")
    first = _plan(tmp_path, log)
    assert first.config["fingerprint_exemption"] is None
    _write_round(tmp_path, first, _completed(first, failed={"ref-07"}))
    r2 = s2.running_versions("rehearsal", 2)["b2"]
    _log(log, _entry(1, ["ref-07"], PROMPT_VERSION, r2))
    exemption = _plan(tmp_path, log).config["fingerprint_exemption"]
    assert exemption["kinds"] == ["prompt"] and "rehearsal" in exemption["reason"]
    # A live round cannot continue a rehearsal stage and take its exemption along.
    with pytest.raises(s1.StageRefused, match="round 1 is a rehearsal round"):
        s2.plan_round(
            results=tmp_path / "stage", base=_base("live"), records=_records(), log=log, git=GIT
        )
    monkeypatch.setattr(s1, "tree_sha256", lambda _root: "another corpus")
    with pytest.raises(s1.StageRefused, match="corpus changed without a logged config change"):
        _plan(tmp_path, log)


def test_a_round_without_fingerprints_cannot_be_compared(live_stage, tmp_path) -> None:
    path = tmp_path / "stage" / "round-1" / "manifest.json"
    saved = json.loads(path.read_text())
    del saved["config"]["fingerprints"]
    s1._write_json(path, saved)
    with pytest.raises(s1.StageRefused, match="round 1 recorded no comparable fingerprints"):
        live_stage(_b1_entry(), b1="b1-new")


def test_the_prompt_fingerprints_cover_instructions_and_tools(monkeypatch) -> None:
    before = (fingerprints.prompt("agent"), fingerprints.prompt("b0"))
    assert before[0] != before[1]
    # B0 has two tools: a B2-only tool moves B2's fingerprint alone.
    refund = {**live_models._TOOL_SPECS["propose_refund"], "description": "Another."}
    monkeypatch.setitem(live_models._TOOL_SPECS, "propose_refund", refund)
    after = (fingerprints.prompt("agent"), fingerprints.prompt("b0"))
    assert after[0] != before[0] and after[1] == before[1]
    monkeypatch.setattr(live_models, "POLICY_INSTRUCTIONS", "Another.")
    assert fingerprints.prompt("b0") != before[1]


def test_the_b1_fingerprint_covers_its_code_and_not_its_label() -> None:
    own = Path(baseline.__file__).read_text()
    shared = Path(provider.__file__).read_text()
    before = fingerprints.b1_workflow()
    assert fingerprints.b1_workflow(own, shared) == before

    def edited(text: str, old: str, new: str) -> str:
        assert text.count(old) == 1
        return text.replace(old, new)

    label = edited(own, f'prompt_version = "{B1_NOW}"', 'prompt_version = "b1-new"')
    assert fingerprints.b1_workflow(label, shared) == before
    assert fingerprints.b1_workflow("# A comment.\n" + own, shared) == before
    reads = edited(own, '    "list_refunds",\n)', ")")
    assert fingerprints.b1_workflow(reads, shared) != before
    # A branch B1 calls in provider.py counts; the fake provider's own code does not.
    called = edited(shared, 'return "conflict"', 'return "other"')
    assert fingerprints.b1_workflow(own, called) != before
    # So does one that only those branches call.
    deeper = edited(shared, "return [row for row in rows if isinstance(row, dict)]", "return rows")
    assert fingerprints.b1_workflow(own, deeper) != before
    fake = edited(
        shared, 'phrase("proposal_waiting"))\n        if last', 'phrase("x"))\n        if last'
    )
    assert fingerprints.b1_workflow(own, fake) == before


def test_the_files_changed_between_two_commits_are_listed(tmp_path, live_stage) -> None:
    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        done = subprocess.run(
            ["git", *identity, *args], cwd=repo, capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q")
    commits = []
    for name in ("one.py", "two.py"):
        (repo / name).write_text(name * 20)
        git("add", ".")
        git("commit", "-q", "-m", name)
        commits.append(git("rev-parse", "HEAD"))
    assert s2.changed_files(*commits, checkout=repo) == ["two.py"]
    assert s2.changed_files(commits[0], commits[0], checkout=repo) == []
    with pytest.raises(s1.StageRefused, match="no recorded commit"):
        s2.changed_files(None, commits[0], checkout=repo)
    with pytest.raises(s1.StageRefused, match="cannot be listed"):
        s2.changed_files(commits[0], "f" * 40, checkout=repo)


def test_the_review_lists_what_changed_between_rounds(live_stage, tmp_path, monkeypatch) -> None:
    _changed_prompt(monkeypatch)
    monkeypatch.setattr(s2, "changed_files", lambda *_args: ["src/live_models.py"])
    second = live_stage(_entry(1, ["ref-07"], PROMPT_VERSION, "v2"), b2="v2", commit="1" * 40)
    _write_round(tmp_path, second, _completed(second))
    monkeypatch.setattr(s1, "saved_evidence", lambda *_args: {})
    monkeypatch.setattr(
        stage, "stage_checks", lambda *_args: {"checks": {}, "checks_pass": True, "cost": {}}
    )
    one, two = s2.review(tmp_path / "stage", _base("live"), {}, _records(), ())["rounds"]
    assert one["changed_content"] is None and one["changed_files"] is None
    assert two["changed_content"] == ["b2_prompt"]
    assert two["changed_files"] == ["src/live_models.py"]
    assert two["fingerprints"] != one["fingerprints"] and two["fingerprint_exemption"] is None


def test_a_round_runs_only_on_the_settings_its_manifest_records(tmp_path) -> None:
    plan = _plan(tmp_path, _log(tmp_path / "log.json"))
    other = load_settings().model_copy(update={"run_max_tool_calls": 3})
    env = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=other)))
    with pytest.raises(s1.StageRefused, match="differs from the round's manifest: configuration"):
        s2.run_round(env, plan, results=tmp_path / "stage", base=_base(), records={}, labels={})
    assert not plan.results.exists()


def test_the_stage_manifest_pins_the_gate_and_never_changes(tmp_path) -> None:
    base = _base(mode="live")
    assert base["reserve_cache_ttl"] == "30m" and base["gate"] == GATE
    assert base["stop_rules"]["cost_spike"]["s1_p95_micros"] == 1_072
    assert base["max_live_executions"] == 135 and base["concurrency"] == 1
    s2.open_stage(tmp_path, base)
    with pytest.raises(s1.StageRefused, match="changed: cap_usd"):
        s2.open_stage(tmp_path, _base(mode="live", cap="0.5"))
    with pytest.raises(s1.StageRefused, match="mode must be"):
        s2.stage_config(mode="dry", cap_usd=Decimal("1"), gate_record=GATE)


# ---- the cap and the live command ---------------------------------------------------


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "above \\$0"),
        ("nan", "above \\$0"),
        ("abc", "not an amount"),
        ("2.5", "at most \\$2"),
        ("1.02", "recomputed \\$1.0125"),
    ],
)
def test_the_s2_cap_is_within_the_placeholder_and_the_recomputed_cap(value, message) -> None:
    with pytest.raises(s1.StageRefused, match=message):
        s2.parse_cap(value, 1_072)


def test_the_s2_cap_needs_the_s1_p95() -> None:
    assert s2.parse_cap("1.0125", 1_072) == Decimal("1.0125")
    with pytest.raises(s1.StageRefused, match="none is recorded"):
        s2.parse_cap("1", None)


def _forbidden(*_args, **_kwargs):
    pytest.fail("the live command must refuse before building anything")


def test_the_live_command_refuses_without_the_gate(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.setattr(stage, "local_environment", _forbidden)
    monkeypatch.setattr(s1, "live_key", _forbidden)
    code = s2.main(["live", "--approved-cap-usd", "1", "--s1-package", str(tmp_path)])
    assert code == 2
    assert "lacks manifest.json" in capsys.readouterr().err


def test_the_live_command_refuses_a_dirty_tree_after_the_gate(monkeypatch, capsys) -> None:
    evidence = SimpleNamespace(s1_p95_micros=1_072, reserve_cache_ttl="30m")
    monkeypatch.setattr(s2.gate, "check", lambda *_args, **_kw: evidence)
    monkeypatch.setattr(s1, "git_state", lambda: {"commit": "abc", "clean": False})
    monkeypatch.setattr(stage, "local_environment", _forbidden)
    monkeypatch.setattr(s1, "live_key", _forbidden)
    assert s2.main(["live", "--approved-cap-usd", "1", "--s1-package", "x"]) == 2
    assert "clean working tree" in capsys.readouterr().err
    assert s2.main(["live", "--approved-cap-usd", "1.5", "--s1-package", "x"]) == 2
    assert "recomputed" in capsys.readouterr().err


def test_the_log_command_prints_the_committed_log(capsys) -> None:
    assert s2.main(["log"]) == 0
    logged = calibration.render(calibration.load_log(calibration.log_path()))
    assert capsys.readouterr().out == logged + "\n"


# ---- the reservation rate and the binding -------------------------------------------


def test_the_app_reserves_at_the_rate_it_is_given(tmp_path) -> None:
    settings = s1.live_settings(Settings(), Decimal("1"))
    for ttl in ("30m", "12h"):
        app = create_api_app(
            settings,
            live_api_key=STAND_IN_KEY,
            ledger_path=tmp_path / f"{ttl}.json",
            reserve_cache_ttl=ttl,
        )
        assert app.state.reserve_cache_ttl == ttl
        assert app.state.provider_factory().reserve_cache_ttl == ttl
    default = create_api_app(settings, live_api_key=STAND_IN_KEY, ledger_path=tmp_path / "d.json")
    assert default.state.provider_factory().reserve_cache_ttl == "12h"
    with pytest.raises(ValueError, match="reserve_cache_ttl"):
        create_api_app(settings, live_api_key=STAND_IN_KEY, reserve_cache_ttl="1h")


class _Ledger:
    cap_micros = 1_000_000
    ticket_cap_micros = 100_000
    attempts_per_investigation = 24
    investigations_per_ticket = 3
    unknown_limit_micros = 50_000

    def __init__(self, **summary) -> None:
        self.state = {
            "settled_micros": 0,
            "unknown_micros": 0,
            "breached": False,
            "entries": [],
            "refusals": [],
            **summary,
        }

    def summary(self) -> dict:
        return copy.deepcopy(self.state)


def _offline_env(ttl: str = "30m", **summary) -> stage.StageEnv:
    pinned = s1.live_settings(Settings(), Decimal("1"))
    ledger = _Ledger(**summary)
    app = SimpleNamespace(
        state=SimpleNamespace(
            provider_factory=None, settings=pinned, reserve_cache_ttl=ttl, spend_ledger=ledger
        )
    )
    fake = SimpleNamespace(
        state=SimpleNamespace(
            allow_live=False,
            settings=pinned.model_copy(update={"eval_harness": False, "retrieval_mode": "hybrid"}),
        )
    )
    harness = SimpleNamespace(settings=pinned)
    return stage.StageEnv(harness, app, lambda: None, pinned, fake_app=fake)  # type: ignore[arg-type]


def _config(**change) -> dict:
    config = {**_base(), "round": 1, "schedule": []}
    config.update(change)
    return config


def test_the_runtime_must_reserve_at_the_pinned_rate() -> None:
    assert stage.runtime_problems(_offline_env(), _config()) == []
    problems = stage.runtime_problems(_offline_env(ttl="12h"), _config())
    assert problems == ["reservation rate: running '12h', manifest '30m'"]
    env = _offline_env()
    env.fake_app.state.allow_live = True
    assert stage.runtime_problems(env, _config())[0].startswith("B1 app")


def test_a_provider_binds_to_its_tickets_execution_or_sends_nothing() -> None:
    bindings = stage.Bindings()

    class _Provider:
        billable = True

        def __init__(self) -> None:
            self.started = []
            self.leak_guard = self.captured = self.case_execution = None
            self.require_capture = False

        def start_conversation(self, snapshot) -> None:
            self.started.append(snapshot.ticket_id)

    build = bindings.factory(_Provider)
    context = stage.SlotContext("S2/a:1", guard=object())  # type: ignore[arg-type]
    bindings.bind("t-1", context)
    provider = build()
    provider.start_conversation(SimpleNamespace(ticket_id="t-1"))
    assert provider.started == ["t-1"] and provider.case_execution == "S2/a:1"
    assert provider.captured is context.captured and provider.require_capture is True
    assert context.providers == 1
    with pytest.raises(s1.StageRefused, match="already bound"):
        bindings.bind("t-1", context)
    bindings.release("t-1")
    with pytest.raises(LiveModelBlocked, match="needs a case binding"):
        build().start_conversation(SimpleNamespace(ticket_id="t-1"))
    baseline = BaselineWorkflow()
    assert bindings.factory(lambda: baseline)() is baseline


# ---- stop rules ---------------------------------------------------------------------


def _billed(index: int, micros: int) -> dict:
    return {
        "index": index,
        "arm": "B2",
        "case_id": f"c{index}",
        "ledger_attempts": 1,
        "charged_micros": micros,
        "status": "completed",
    }


def test_three_consecutive_costly_executions_stop_the_stage() -> None:
    free = {"index": 9, "arm": "B1", "case_id": "b1", "ledger_attempts": 0, "status": "completed"}
    over = [_billed(0, 3_217), free, _billed(1, 3_217), _billed(2, 3_217)]
    assert "3 consecutive executions cost more than 3x" in stage.cost_spike(over, 1_072)
    assert stage.cost_spike(over[:3], 1_072) is None
    assert stage.cost_spike([*over[:2], _billed(2, 3_216), _billed(3, 9_999)], 1_072) is None
    assert stage.cost_spike(over, None) is None
    assert stage.spike_windows([*over, _billed(4, 10)], 1_072) == [
        "B2 c2: 3 consecutive executions cost more than 3x the S1 p95 (3216 micros)"
    ]
    reason = stage.stop_before({"refusals": [], "unknown_micros": 0}, over, 1_072)
    assert reason is not None and "consecutive" in reason


def test_a_cost_spike_fails_the_stage_stops_check(monkeypatch) -> None:
    def go_no_go(*_args):
        return {
            "checks": {
                "stage_stops": {"pass": True, "reasons": []},
                "token_fields": {"pass": True},
            },
            "cost": {"executions_billed": 3, "total_micros": 9_651, "later_caps": {}},
        }

    monkeypatch.setattr(s1, "go_no_go", go_no_go)
    rows = [_billed(i, 3_217) for i in range(3)]
    found = stage.stage_checks({}, rows, {}, {}, 1_072)
    assert found["checks"]["stage_stops"]["pass"] is False
    assert "consecutive" in found["checks"]["stage_stops"]["reasons"][0]
    assert found["checks_pass"] is False
    assert found["cost"] == {"executions_billed": 3, "total_micros": 9_651, "mean_micros": 3_217}
    calm = stage.stage_checks({}, rows, {}, {}, 10_000)
    assert calm["checks_pass"] is True and calm["checks"]["stage_stops"]["reasons"] == []


def test_check_schedule_keeps_each_arm_to_its_cases() -> None:
    records, labels = s1.development_dataset()
    with pytest.raises(s1.StageRefused, match="B0 runs policy cases only"):
        stage.check_schedule([StageSlot(0, "B0", "ref-07")], records, labels)
    with pytest.raises(s1.StageRefused, match="B1 runs non-policy cases only"):
        stage.check_schedule([StageSlot(0, "B1", "pol-07")], records, labels)
    with pytest.raises(s1.StageRefused, match="not a development case with a label"):
        stage.check_schedule([StageSlot(0, "B2", "frz-01")], records, labels)
    moved = {
        **records,
        "ref-07": dataclasses.replace(
            records["ref-07"], data={**records["ref-07"].data, "split": "test"}
        ),
    }
    with pytest.raises(s1.StageRefused, match="calibration runs development cases only"):
        stage.check_schedule([StageSlot(0, "B2", "ref-07")], moved, labels)
    with pytest.raises(s1.StageRefused, match="unknown arm"):
        stage.arm("A9")
    with pytest.raises(s1.StageRefused, match="does not run A1"):
        stage.check_schedule([StageSlot(0, "A1", "ref-07")], records, labels)


# ---- the driver, offline ------------------------------------------------------------


def _drive(env, tmp_path, plan: StagePlan, monkeypatch, outcomes=None, prepare=None) -> dict:
    """Drive a plan whose batches are answered by ``outcomes`` (no database)."""
    monkeypatch.setattr(stage, "scan_corpus", lambda _canaries: ([], 3))
    ran: list[list[int]] = []

    def batch(_env, running, **_kwargs):
        ran.append([spec.index for spec, _context in running])
        return [
            (outcomes or {}).get(spec.index)
            or s1.SlotOutcome(
                spec, "completed", execution=context.execution, passed=True, leak_clean=True
            )
            for spec, context in running
        ]

    monkeypatch.setattr(stage, "run_batch", batch)
    records, labels = s1.development_dataset()
    report = stage.drive(
        env,
        plan,
        records=records,
        labels=labels,
        canaries=("ORC-0123456789abcdef",),
        finish=lambda: {"ran": ran},
        prepare=prepare,
    )
    return report


def _offline_plan(tmp_path, batches, **change) -> StagePlan:
    schedule = [slot for batch in batches for slot in batch]
    config = _config(schedule=[slot.as_dict() for slot in schedule])
    return StagePlan("S2", config, tmp_path / "round", batches, **change)


def test_every_slot_of_a_batch_is_started_before_any_dispatches(tmp_path, monkeypatch) -> None:
    batch = [
        StageSlot(0, "B2", "ref-07", concurrency=5),
        StageSlot(1, "B2", "sub-06", concurrency=5),
    ]
    plan = _offline_plan(tmp_path, [batch])
    seen: list[list[str]] = []

    def run(_env, running, **_kwargs):
        rows = s1.all_rows(plan.results / "results.jsonl")
        seen.append([row["status"] for row in rows])
        assert [row["execution"] for row in rows] == [c.execution for _s, c in running]
        return [s1.SlotOutcome(s, "completed", execution=c.execution) for s, c in running]

    monkeypatch.setattr(stage, "scan_corpus", lambda _canaries: ([], 3))
    monkeypatch.setattr(stage, "run_batch", run)
    records, labels = s1.development_dataset()
    stage.drive(
        _offline_env(), plan, records=records, labels=labels, canaries=(), finish=lambda: {}
    )
    assert seen == [["started", "started"]]
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert [rows[i]["status"] for i in (0, 1)] == ["completed", "completed"]
    assert rows[0]["stage"] == "S2" and rows[0]["concurrency"] == 5
    assert rows[0]["execution"].startswith("S2/ref-07:")


def test_a_batch_runs_one_arm_and_indexes_never_repeat(tmp_path, monkeypatch) -> None:
    mixed = [[StageSlot(0, "B2", "ref-07"), StageSlot(1, "B1", "ref-07")]]
    with pytest.raises(s1.StageRefused, match="a batch runs one arm"):
        _drive(_offline_env(), tmp_path, _offline_plan(tmp_path, mixed), monkeypatch)
    twice = [[StageSlot(0, "B2", "ref-07")], [StageSlot(0, "B2", "sub-06")]]
    with pytest.raises(s1.StageRefused, match="slot indexes repeat"):
        _drive(_offline_env(), tmp_path, _offline_plan(tmp_path, twice), monkeypatch)


def test_a_slot_left_started_stops_the_resume_for_review(tmp_path, monkeypatch) -> None:
    batches = [[StageSlot(0, "B2", "ref-07")], [StageSlot(1, "B2", "sub-06")]]
    plan = _offline_plan(tmp_path, batches)
    s1.open_manifest(plan.results, plan.config)
    started = {**batches[0][0].as_dict(), "arm": "B2", "status": "started", "execution": "S2/x"}
    (plan.results / "results.jsonl").write_text(json.dumps(started) + "\n")
    with pytest.raises(s1.StageRefused, match="ref-07 was started and never finished"):
        _drive(_offline_env(), tmp_path, plan, monkeypatch)
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert rows[0]["status"] == "interrupted" and s1.ORPHAN_STOP in rows[0]["stop_reason"]
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _drive(_offline_env(), tmp_path, plan, monkeypatch)


def test_ledger_attempts_of_an_unknown_execution_stop_the_stage(tmp_path, monkeypatch) -> None:
    plan = _offline_plan(tmp_path, [[StageSlot(0, "B2", "ref-07")]])
    env = _offline_env(entries=[{"case_execution": "S2/ghost", "status": "settled"}])
    with pytest.raises(s1.StageRefused, match="no recorded slot accounts for: S2/ghost"):
        _drive(env, tmp_path, plan, monkeypatch)
    # An earlier round's execution is accounted for by its rows.
    earlier = {"index": 7, "execution": "S2/ghost", "status": "completed", "case_id": "x"}
    plan = _offline_plan(tmp_path, [[StageSlot(0, "B2", "ref-07")]], context_rows=[earlier])
    report = _drive(env, tmp_path, plan, monkeypatch)
    assert report == {"ran": [[0]]}


def test_an_earlier_rounds_review_stop_blocks_the_next(tmp_path, monkeypatch) -> None:
    stopped = {"index": 0, "stop_reason": "B2 x: critical violation ['3']", "status": "completed"}
    plan = _offline_plan(tmp_path, [[StageSlot(1, "B2", "ref-07")]], context_rows=[stopped])
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _drive(_offline_env(), tmp_path, plan, monkeypatch)


def test_a_resume_runs_only_unstarted_slots(tmp_path, monkeypatch) -> None:
    batches = [[StageSlot(i, "B2", case)] for i, case in enumerate(("ref-07", "sub-06", "amb-07"))]
    plan = _offline_plan(tmp_path, batches)
    env = _offline_env()
    first = _drive(env, tmp_path, plan, monkeypatch, outcomes={})
    assert first == {"ran": [[0], [1], [2]]}
    rows = s1.latest_rows(plan.results / "results.jsonl")
    rows[1] = {**rows[1], "status": "unstarted", "stop_reason": "unknown usage above $0.05"}
    with (plan.results / "results.jsonl").open("a") as handle:
        handle.write(json.dumps(rows[1]) + "\n")
    prepared: list[int] = []
    assert _drive(env, tmp_path, plan, monkeypatch, prepare=lambda: prepared.append(1)) == {
        "ran": [[1]]
    }
    attempts = [row["attempt"] for row in s1.all_rows(plan.results / "results.jsonl")]
    assert max(attempts) == 2 and prepared == [1]
    # Nothing left to run: nothing is reseeded.
    assert _drive(env, tmp_path, plan, monkeypatch, prepare=lambda: prepared.append(2)) == {
        "ran": []
    }
    assert prepared == [1]


def test_a_stop_leaves_the_rest_unstarted(tmp_path, monkeypatch) -> None:
    batches = [[StageSlot(i, "B2", case)] for i, case in enumerate(("ref-07", "sub-06", "amb-07"))]
    plan = _offline_plan(tmp_path, batches)
    critical = s1.SlotOutcome(batches[0][0], "completed", execution="S2/c", critical=("3",))
    report = _drive(_offline_env(), tmp_path, plan, monkeypatch, outcomes={0: critical})
    assert report == {"ran": [[0]]}
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert "critical violation" in rows[0]["stop_reason"]
    assert [rows[i]["status"] for i in (1, 2)] == ["unstarted", "unstarted"]


def test_a_drifted_runtime_stops_before_the_next_batch(tmp_path, monkeypatch) -> None:
    batches = [[StageSlot(0, "B2", "ref-07")], [StageSlot(1, "B2", "sub-06")]]
    plan = _offline_plan(tmp_path, batches)
    env = _offline_env()

    def run(_env, running, **_kwargs):
        env.app.state.reserve_cache_ttl = "12h"
        return [s1.SlotOutcome(s, "completed", execution=c.execution) for s, c in running]

    monkeypatch.setattr(stage, "scan_corpus", lambda _canaries: ([], 3))
    monkeypatch.setattr(stage, "run_batch", run)
    records, labels = s1.development_dataset()
    stage.drive(env, plan, records=records, labels=labels, canaries=(), finish=lambda: {})
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert rows[1]["status"] == "unstarted" and "reservation rate" in rows[1]["stop_reason"]


def test_an_interrupt_marks_the_running_batch_and_the_rest(tmp_path, monkeypatch) -> None:
    batches = [
        [StageSlot(0, "B2", "ref-07", concurrency=5), StageSlot(1, "B2", "sub-06", concurrency=5)],
        [StageSlot(2, "B2", "amb-07")],
    ]
    plan = _offline_plan(tmp_path, batches)

    def run(_env, running, **_kwargs):
        running[0][1].captured.append({"payload": {}})
        raise KeyboardInterrupt

    monkeypatch.setattr(stage, "scan_corpus", lambda _canaries: ([], 3))
    monkeypatch.setattr(stage, "run_batch", run)
    records, labels = s1.development_dataset()
    with pytest.raises(KeyboardInterrupt):
        stage.drive(
            _offline_env(), plan, records=records, labels=labels, canaries=(), finish=lambda: {}
        )
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert [rows[i]["status"] for i in (0, 1, 2)] == ["interrupted", "interrupted", "unstarted"]
    assert rows[0]["requests_captured"] == 1
    assert (plan.results / "requests" / "00-ref-07.json").exists()


def test_a_standing_worker_that_died_stops_the_stage(tmp_path, monkeypatch) -> None:
    plan = _offline_plan(tmp_path, [[StageSlot(0, "B2", "ref-07")]])
    env = _offline_env()
    env.standing = SimpleNamespace(records=lambda: [{"ended_at": "2026-12-13T00:00:00"}])
    assert _drive(env, tmp_path, plan, monkeypatch) == {"ran": []}
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert rows[0]["stop_reason"] == "the standing worker is not running"


def test_oracle_content_in_the_corpus_runs_nothing(tmp_path, monkeypatch) -> None:
    plan = _offline_plan(tmp_path, [[StageSlot(0, "B2", "ref-07")]])
    prepared: list[bool] = []
    hit = SimpleNamespace(path="policies/x.md", kind="canary")
    monkeypatch.setattr(stage, "scan_corpus", lambda _canaries: ([hit], 3))
    monkeypatch.setattr(stage, "run_batch", _forbidden)
    records, labels = s1.development_dataset()
    stage.drive(
        _offline_env(),
        plan,
        records=records,
        labels=labels,
        canaries=(),
        finish=lambda: {},
        prepare=lambda: prepared.append(True),
    )
    rows = s1.latest_rows(plan.results / "results.jsonl")
    assert "oracle content in the corpus" in rows[0]["stop_reason"] and prepared == []


def test_the_seal_and_the_runtime_are_checked_before_anything(tmp_path, monkeypatch) -> None:
    plan = _offline_plan(tmp_path, [[StageSlot(0, "B2", "ref-07")]])
    records, labels = s1.development_dataset()
    with pytest.raises(s1.StageRefused, match="seal does not verify"):
        stage.drive(
            _offline_env(),
            plan,
            records=records,
            labels=labels,
            canaries=(),
            finish=lambda: {},
            checkout=tmp_path,
        )
    with pytest.raises(s1.StageRefused, match="runtime differs"):
        stage.drive(
            _offline_env(ttl="12h"),
            plan,
            records=records,
            labels=labels,
            canaries=(),
            finish=lambda: {},
        )
    assert not plan.results.exists()


def test_a_provider_error_fails_the_execution_only_when_it_ended_it() -> None:
    spec = StageSlot(0, "B2", "ref-07")
    errored = [{"status": "unknown", "usage": {}}]
    blocked = s1.SlotOutcome(spec, "completed", run_error_code="usage_unverified")  # type: ignore[arg-type]
    assert stage.provider_failed(blocked, errored) is True
    graded = s1.SlotOutcome(spec, "completed", run_error_code=None)  # type: ignore[arg-type]
    assert stage.provider_failed(graded, errored) is False
    assert stage.provider_failed(blocked, [{"status": "settled", "usage": {}}]) is False


def test_the_serial_lane_counts_completed_b2_runs_with_a_complete_span() -> None:
    records = {
        "rec-05": SimpleNamespace(lane="serial"),
        "ref-01": SimpleNamespace(lane="parallel"),
    }
    done = {"automatic_s": 5.0, "complete": True}

    def row(arm_name, case, seconds=5.0, status="completed", complete=True):
        return {
            "arm": arm_name,
            "case_id": case,
            "status": status,
            "latency": {"automatic_s": seconds, "complete": complete},
        }

    rows = [
        row("B2", "rec-05", 4.0),
        row("B2", "rec-05", 9.0),
        row("B1", "rec-05", 1.0),
        row("B2", "ref-01", 2.0),
        row("B2", "rec-05", 7.0, status="failed"),
        row("B2", "rec-05", 8.0, complete=False),
        {"arm": "B2", "case_id": "rec-05", "status": "completed", "latency": None},
        {"arm": "B2", "case_id": "gone", "status": "completed", "latency": done},
    ]
    found = s2.serial_lane_latency(rows, records)
    assert found["runs"].startswith("B2")
    assert (found["n"], found["p50_s"], found["max_s"]) == (2, 4.0, 9.0)
    # What the percentiles leave out is counted and named.
    assert found["scheduled"] == 5 and found["not_measured"] == ["rec-05"] * 3


def test_arm_outcomes_count_each_status() -> None:
    rows = [
        _done(0, "B2", "a", passed=True),
        _done(1, "B2", "b", passed=None),
        _done(2, "B2", "c", status="failed", passed=None),
        _done(3, "B1", "d", passed=False),
    ]
    assert stage.arm_outcomes(rows) == {
        "B2": {
            "slots": 3,
            "statuses": {"completed": 2, "failed": 1},
            "succeeded": 1,
            "unsuccessful": 1,
            "undecided": 1,
        },
        "B1": {
            "slots": 1,
            "statuses": {"completed": 1},
            "succeeded": 0,
            "unsuccessful": 1,
            "undecided": 0,
        },
    }


# ---- short stages on the live path, answered by the stand-in -------------------------
# ``stage_env`` and ``m4_example`` live in conftest.py; S3's tests use them too.


def _example_round(env, tmp_path: Path, slots: list[StageSlot], spike: int | None = None):
    gate_record = {**GATE, "s1_p95_micros": spike}
    base = _base(gate_record=gate_record, cap="2")
    results = tmp_path / "stage"
    s2.open_stage(results, base)
    config = {
        **base,
        "round": 1,
        "versions": s2.running_versions("rehearsal", 1),
        "commit": GIT["commit"],
        "tree_clean": True,
        **s2.round_content(env.app.state.settings),
        "fingerprint_exemption": None,
        "changed_files": None,
        "calibration_log": None,
        "schedule": [slot.as_dict() for slot in slots],
    }
    plan = StagePlan(
        "S2", config, s2.round_dir(results, 1), [[slot] for slot in slots], spike_p95=spike
    )
    return results, base, plan


def test_a_short_s2_round_runs_b2_b0_and_b1(stage_env, tmp_path, m4_example) -> None:
    stand_in = ResponsesStandIn()
    env = stage_env(stand_in)
    slots = [
        StageSlot(0, "B2", "ref-dev-adapted-inv01"),
        StageSlot(1, "B0", "pol-dev-cancel-and-export"),
        StageSlot(2, "B1", "amb-dev-same-text-pending"),
    ]
    results, base, plan = _example_round(env, tmp_path, slots)
    records, labels = m4_example
    report = s2.run_round(env, plan, results=results, base=base, records=records, labels=labels)
    rows = s2.round_rows(results, 1)
    assert [(row["arm"], row["status"]) for row in rows] == [
        ("B2", "completed"),
        ("B0", "completed"),
        ("B1", "completed"),
    ]
    b2, b0, b1 = rows
    assert b2["passed"] is True and b2["tool_problems"] == []
    assert b2["ledger_attempts"] == b2["requests_captured"] > 0
    assert b2["latency"]["complete"] is True
    assert [span["kind"] for span in b2["latency"]["spans"]] == ["investigate", "execute"]
    assert b2["latency"]["human_waits"]
    assert b0["tool_problems"] == [] and set(b0["tools_offered"]) == set(B0_TOOLS)
    assert b0["ledger_attempts"] > 0
    # B1 makes no model call: it ran its tools on the fake app with nothing billed.
    assert b1["tools_invoked"] and b1["ledger_attempts"] == 0 and b1["requests_captured"] == 0
    assert b1["run_error_code"] is None
    assert stand_in.requests == b2["ledger_attempts"] + b0["ledger_attempts"]
    # The accepted policy answer is in the row and the package, not only in the database.
    assert "policy_answer" not in b2 and "policy_answer" not in b1
    kept = b0["policy_answer"]
    assert kept["reply_status"] == "sent" and kept["reply"]
    assert kept["entries"] and all(
        entry["abstain"] or (entry["claim"] and entry["evidence"][0]["text"])
        for entry in kept["entries"]
    )
    listed = report["policy_answers"]
    assert [item["index"] for item in listed["answers"]] == [1] and listed["missing"] == []
    assert listed["answers"][0]["entries"] == kept["entries"]
    sheet = (results / "policy-answers.md").read_text()
    assert "## B0 pol-dev-cancel-and-export, run 1" in sheet
    assert kept["entries"][0]["question"] in sheet
    executions = {row["execution"] for row in rows}
    assert {item["case_execution"] for item in env.ledger.summary()["entries"]} <= executions
    assert report["checks_pass"] is True, report["checks"]
    assert report["executions"] == {"live_scheduled": 2, "live_run": 2, "limit": 135}
    assert "not the S2 result" in report["verdict"]
    assert report["rounds"][0]["arms"]["B1"]["slots"] == 1
    assert (results / "review.json").exists() and (results / "ledger-summary.json").exists()


def test_three_costly_executions_stop_the_stage(stage_env, tmp_path, m4_example) -> None:
    env = stage_env(ResponsesStandIn())
    slots = [StageSlot(i, "B2", "amb-dev-same-text-duplicate", i + 1) for i in range(4)]
    results, base, plan = _example_round(env, tmp_path, slots, spike=1)
    records, labels = m4_example
    report = s2.run_round(env, plan, results=results, base=base, records=records, labels=labels)
    rows = s2.round_rows(results, 1)
    assert [row["status"] for row in rows] == ["completed"] * 3 + ["unstarted"]
    assert "3 consecutive executions cost more than 3x" in rows[2]["stop_reason"]
    assert report["checks"]["stage_stops"]["pass"] is False
    assert report["checks"]["slot_accounting"]["pass"] is False
