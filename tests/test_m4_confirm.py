"""S2's confirmation pass: the last round, once, inside the limits S2 already used ($0).

The earlier live folders here are synthetic: ``live`` stopped after five provider
errors, ``live-2`` holds rounds 1 and 2. Everything is offline; ``test_m4_s2.py``
runs the stage machinery against the database.
"""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from resolveai.agent import live_models
from resolveai.agent.baseline import BaselineWorkflow
from resolveai.evaluation.m4 import answers, calibration, confirm, fingerprints, s1, s2, stage

GIT = {"commit": "0" * 40, "clean": True}
GATE = {"reserve_cache_ttl": "30m", "basis": "test", "s1_p95_micros": 1_072}
B1 = BaselineWorkflow.prompt_version
PROMPT = live_models.INSTRUCTIONS
CAP = Decimal("1.0125")


def _entry(number: int, before: str, after: str, rerun=None) -> dict:
    return {
        "id": f"c-{number:02d}",
        "date": "2026-12-22",
        "kinds": ["prompt"],
        "motivated_by": ["pol-11"],
        "summary": "A change.",
        "diff": "a diff",
        "versions": {"b2": {"from": before, "to": after}},
        "rerun": dict(rerun or calibration.CONFIRMATION),
    }


ONE = _entry(1, "v1", "v2", {"B2": ["pol-11", "ref-07"]})
TWO = _entry(2, "v2", "v3")


def _attempt(row: dict, micros: int, status: str = "settled") -> dict:
    return {
        "request_id": f"r-{row['execution']}",
        "case_execution": row["execution"],
        "status": status,
        "reserved_micros": micros,
        "actual_micros": micros if status == "settled" else None,
    }


def _ledger(folder: Path, entries: list[dict]) -> None:
    settled = sum(item["reserved_micros"] for item in entries if item["status"] == "settled")
    unknown = sum(item["reserved_micros"] for item in entries if item["status"] != "settled")
    s1._write_json(
        folder / "ledger.json",
        {"settled_micros": settled, "unknown_micros": unknown, "entries": entries},
    )


def _rows(planned, failed=(), ran: int | None = None, latency: float = 1.0) -> list[dict]:
    rows = []
    for position, slot in enumerate(planned.schedule):
        done = ran is None or position < ran
        rows.append(
            {
                **slot.as_dict(),
                "arm": slot.arm,
                "status": "completed" if done else "unstarted",
                "passed": slot.case_id not in failed if done else None,
                "execution": f"{planned.results.parent.name}-{slot.index}" if done else None,
                "ledger_attempts": 0,
                "charged_micros": 0,
                "latency": {"automatic_s": latency, "complete": True},
            }
        )
    return rows


def _write(planned, rows: list[dict]) -> None:
    s1.open_manifest(planned.results, planned.config)
    with (planned.results / "results.jsonl").open("a") as handle:
        handle.writelines(json.dumps(row) + "\n" for row in rows)


class Root:
    """A results root after round 2, and the pass planned over it."""

    def __init__(self, path: Path, log: Path, monkeypatch) -> None:
        self.path, self.log, self.monkeypatch = path, log, monkeypatch
        self.records, self.labels = s1.development_dataset()
        self.results = path / confirm.FOLDER

    def code(self, version: str, text: str) -> None:
        self.monkeypatch.setattr(s2, "PROMPT_VERSION", version)
        self.monkeypatch.setattr(live_models, "INSTRUCTIONS", PROMPT + text)

    def write_log(self, *entries: dict) -> None:
        s1._write_json(self.log, {"entries": list(entries)})

    def round(self, name: str):
        base = s2.stage_config(mode="live", cap_usd=CAP, gate_record=GATE)
        s2.open_stage(self.path / name, base)
        return s2.plan_round(
            results=self.path / name, base=base, records=self.records, log=self.log, git=GIT
        )

    def base(self, mode: str = "live", cap: Decimal = CAP) -> dict:
        return confirm.stage_config(
            mode=mode, approved_cap_usd=cap, gate_record=GATE, root=self.path
        )

    def plan(self, base: dict | None = None, **change):
        return confirm.plan(
            **{
                "results": self.results,
                "base": base or self.base(),
                "records": self.records,
                "log": self.log,
                "git": GIT,
                "root": self.path,
                **change,
            }
        )


@pytest.fixture
def root(tmp_path, monkeypatch) -> Root:
    made = Root(tmp_path / "m4-s2", tmp_path / "log.json", monkeypatch)
    made.write_log()
    made.code("v1", " One.")
    first = made.round("live")
    rows = _rows(first, ran=5)
    for row in rows[:5]:
        row["status"], row["stop_reason"] = "failed", None
    _write(first, rows)
    _ledger(made.path / "live", [_attempt(row, 2_000, "unknown") for row in rows[:5]])
    first = made.round("live-2")
    one = _rows(first, failed={"pol-11", "ref-07"}, latency=90.0)
    _write(first, one)
    made.write_log(ONE)
    made.code("v2", " Two.")
    second = made.round("live-2")
    two = _rows(second, latency=70.0)
    _write(second, two)
    live = [row for row in [*one, *two] if row["arm"] != "B1"]
    _ledger(made.path / "live-2", [_attempt(row, 500) for row in live])
    made.write_log(ONE, TWO)
    made.code("v3", " Three.")
    return made


def _digests(root: Root) -> list[str]:
    return [confirm.digest(root.path / name) for name in confirm.EARLIER]


# ---- the plan -----------------------------------------------------------------------


def test_the_pass_runs_every_development_case_on_one_prompt(root) -> None:
    before = _digests(root)
    planned = root.plan()
    arms = [slot.arm for slot in planned.schedule]
    assert arms == ["B2"] * 40 + ["B0"] * 15 + ["B1"] * 35
    assert [slot.index for slot in planned.schedule] == list(range(90))
    assert {slot.round for slot in planned.schedule} == {confirm.ROUND} == {3}
    assert planned.results == root.results / "round-3" and planned.context_rows == []
    assert planned.config["versions"] == {"b2": "v3", "b1": B1}
    assert planned.config["calibration_log"]["entry"] == TWO
    assert planned.config["fingerprint_exemption"] is None
    # Planning writes nothing, and the earlier folders stay as they were.
    assert not root.results.exists() and _digests(root) == before


def test_what_s2_already_used_comes_off_every_limit(root) -> None:
    base = root.base()
    used = base["confirmation"]["earlier"]
    # 5 runs in live; 55 in round 1 and 2 in round 2 of live-2. B1 is free.
    assert used["live_runs"] == 5 + 55 + 2
    assert (used["settled_micros"], used["unknown_micros"]) == (57 * 500, 10_000)
    assert base["cap_usd"] == str((Decimal("1.0125") - Decimal("0.0385")).normalize())
    assert base["stop_rules"]["unknown_usage_micros"] == 40_000
    assert base["confirmation"]["s2_cap_usd"] == "1.0125"
    shown = confirm.overview(base, root.plan(base))
    assert shown["live_runs"] == {"earlier": 62, "pass": 55, "s2_after": 117, "limit": 135}


def test_the_live_execution_limit_covers_every_folder(root) -> None:
    base = root.base()
    base["confirmation"]["earlier"]["live_runs"] = 80
    assert root.plan(base).config["round"] == 3
    base["confirmation"]["earlier"]["live_runs"] = 81
    with pytest.raises(s1.StageRefused, match="at most 135 live executions; 81 ran .* adds 55"):
        root.plan(base)


def test_the_cap_is_for_all_of_s2(root) -> None:
    with pytest.raises(s1.StageRefused, match=r"all of S2 is at most \$1.0125"):
        root.base(cap=Decimal("1.0126"))
    assert root.base(cap=Decimal("0.0386"))["cap_usd"] == "0.0001"
    with pytest.raises(s1.StageRefused, match="used the whole S2 cap"):
        root.base(cap=Decimal("0.0385"))


def test_unknown_usage_of_the_earlier_folders_counts(root) -> None:
    rows = s2.stage_rows(root.path / "live")[:5]
    _ledger(root.path / "live", [_attempt(row, 10_000, "unknown") for row in rows])
    with pytest.raises(s1.StageRefused, match="whole unknown-usage limit"):
        root.base()
    # The ledger's own, lower limit is the one that stops the stage.
    summary = {"refusals": [], "unknown_micros": 40_001, "unknown_limit_micros": 40_000}
    assert s1.stop_before(summary, []) == "unknown usage above $0.04"
    assert s1.stop_before({**summary, "unknown_micros": 40_000}, []) is None
    assert s1.stop_before({**summary, "unknown_limit_micros": 60_000}, []) is None
    del summary["unknown_limit_micros"]
    assert s1.stop_before(summary, []) is None


def test_the_run_lowers_the_ledgers_unknown_limit(root, monkeypatch) -> None:
    base = root.base()
    env = SimpleNamespace(ledger=SimpleNamespace(unknown_limit_micros=50_000))
    seen = []
    monkeypatch.setattr(
        s2, "run_round", lambda env, *_args, **_kw: seen.append(env.ledger.unknown_limit_micros)
    )
    confirm.run(env, root.plan(base), results=root.results, base=base, records={}, labels={})
    assert seen == [40_000]


# ---- the earlier folders ------------------------------------------------------------


@pytest.mark.parametrize("name", confirm.EARLIER)
def test_a_missing_earlier_folder_is_refused(root, name) -> None:
    shutil.rmtree(root.path / name)
    with pytest.raises(s1.StageRefused, match=f"folders are missing: {name};"):
        root.base()


def test_a_live_folder_the_pass_does_not_know_is_refused(root) -> None:
    shutil.copytree(root.path / "live", root.path / "live-3")
    with pytest.raises(s1.StageRefused, match="does not count: live-3"):
        root.base()
    (root.path / "live-3" / "manifest.json").unlink()
    with pytest.raises(s1.StageRefused, match="live-3 holds S2 results and no manifest"):
        root.base()
    (root.path / "live-3" / "manifest.json").write_text("{")
    with pytest.raises(s1.StageRefused, match="live-3 has no readable manifest"):
        root.base()


def test_rehearsals_and_other_folders_are_not_counted(root) -> None:
    before = root.base()
    s1._write_json(
        root.path / "rehearsal-1" / "manifest.json",
        {"config": {"stage": "S2", "mode": "rehearsal"}},
    )
    (root.path / "live-2-round-2-answers").mkdir()
    (root.path / "live-2-round-2-answers" / "answers.md").write_text("x")
    assert root.base() == before


def test_a_ledger_that_does_not_add_up_is_refused(root) -> None:
    path = root.path / "live-2" / "ledger.json"
    ledger = json.loads(path.read_text())
    s1._write_json(path, {**ledger, "settled_micros": 1})
    with pytest.raises(s1.StageRefused, match="totals do not match"):
        root.base()
    ghost = {**ledger["entries"][0], "case_execution": "ghost"}
    s1._write_json(path, {**ledger, "entries": [ghost, *ledger["entries"][1:]]})
    with pytest.raises(s1.StageRefused, match="attempts no slot accounts for"):
        root.base()
    path.unlink()
    with pytest.raises(s1.StageRefused, match="cannot be read"):
        root.base()


def test_the_pass_follows_a_complete_round_2(root) -> None:
    rows = root.path / "live-2" / "round-2" / "results.jsonl"
    saved = rows.read_text()
    rows.write_text("\n".join(saved.splitlines()[:-1]) + "\n")
    base = root.base
    ledger = json.loads((root.path / "live-2" / "ledger.json").read_text())
    _ledger(root.path / "live-2", ledger["entries"][:-1])
    with pytest.raises(s1.StageRefused, match="round 2 of live-2 is not complete"):
        root.plan(base())
    shutil.copytree(root.path / "live-2" / "round-2", root.path / "live-2" / "round-3")
    with pytest.raises(s1.StageRefused, match=r"holds rounds \[1, 2, 3\]"):
        base()


def test_an_earlier_review_stop_blocks_the_pass(root) -> None:
    path = root.path / "live-2" / "round-2" / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["stop_reason"] = "B2 pol-11: critical violation ['3']"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(s1.StageRefused, match="live-2 stopped for review"):
        root.plan()


def test_the_pass_shares_the_last_stages_configuration(root, monkeypatch) -> None:
    monkeypatch.setattr(s2, "B0_REPETITIONS", 2)
    with pytest.raises(s1.StageRefused, match="differs from live-2 in: b0_repetitions"):
        root.base()


# ---- once, and last -----------------------------------------------------------------


def test_a_stopped_pass_resumes_and_a_complete_one_never_runs_again(root) -> None:
    base = root.base()
    s2.open_stage(root.results, base)
    planned = root.plan(base)
    rows = _rows(planned, ran=10)
    _write(planned, rows)
    assert root.base() == base  # its own folder is not an earlier one
    assert root.plan(base).config == planned.config
    _write(planned, _rows(planned)[10:])
    with pytest.raises(s1.StageRefused, match="is complete; it runs once"):
        root.plan(base)


def test_a_second_pass_in_another_folder_is_refused(root) -> None:
    s2.open_stage(root.path / "confirmation-2", root.base())
    with pytest.raises(s1.StageRefused, match="already ran in confirmation-2; it runs once"):
        root.base()


def test_earlier_results_changed_after_the_start_stop_the_resume(root) -> None:
    s2.open_stage(root.results, root.base())
    review = root.path / "live-2" / "review.json"
    review.write_text("{}")
    with pytest.raises(s1.StageRefused, match="changed: confirmation"):
        s2.open_stage(root.results, root.base())


def test_the_pass_writes_only_to_its_own_folder(root) -> None:
    for name in confirm.EARLIER:
        with pytest.raises(s1.StageRefused, match=f"never writes to {name}"):
            root.plan(results=root.path / name)
    with pytest.raises(s1.StageRefused, match="a rehearsal needs its own"):
        root.plan(root.base("rehearsal"))
    other = root.path / "live-2-round-2-answers"
    other.mkdir()
    (other / "answers.md").write_text("x")
    with pytest.raises(s1.StageRefused, match="holds other files"):
        root.plan(results=other)


def test_no_ordinary_round_runs_under_or_after_the_pass(root) -> None:
    with pytest.raises(s1.StageRefused, match="c-02 authorizes the confirmation pass, not a rerun"):
        root.round("live-2")
    with pytest.raises(s1.StageRefused, match=r"last round \(c-02 logs it\)"):
        s2.refuse_after_confirmation(root.log, root.path)
    # Without the entry, the folder of a pass that ran still blocks every live round.
    base = root.base()
    s2.open_stage(root.results, base)
    planned = root.plan(base)
    _write(planned, _rows(planned))
    root.write_log(ONE)
    with pytest.raises(s1.StageRefused, match=r"last round \(confirmation holds it\)"):
        s2.refuse_after_confirmation(root.log, root.path)
    with pytest.raises(s1.StageRefused, match="no round follows the confirmation pass"):
        s2.plan_round(results=root.results, base=base, records=root.records, log=root.log, git=GIT)
    shutil.rmtree(root.results)
    s2.refuse_after_confirmation(root.log, root.path)


# ---- the logged change --------------------------------------------------------------


def test_the_pass_needs_its_own_kind_of_entry(root) -> None:
    root.write_log(ONE)
    with pytest.raises(s1.StageRefused, match=r"needs a logged change \(c-02\)"):
        root.plan()
    root.write_log(ONE, _entry(2, "v2", "v3", {"B2": ["ref-07"]}))
    with pytest.raises(s1.StageRefused, match="c-02 authorizes a rerun round, not the confirm"):
        root.plan()
    root.write_log({**ONE, "summary": "Rewritten later."}, TWO)
    with pytest.raises(s1.StageRefused, match="c-01 changed after its round began"):
        root.plan()
    root.write_log(ONE, _entry(2, "v1", "v3"))
    with pytest.raises(s1.StageRefused, match="the last round ran 'v2'"):
        root.plan()
    root.write_log(ONE, TWO, _entry(3, "v3", "v4"))
    with pytest.raises(s1.StageRefused, match="c-02 is the confirmation pass; no change follows"):
        root.plan()


def test_the_pass_runs_only_what_its_entry_logs(root, monkeypatch) -> None:
    root.code("v3", " Two.")
    with pytest.raises(s1.StageRefused, match="a prompt change is logged but .* did not change"):
        root.plan()
    root.code("v4", " Three.")
    with pytest.raises(s1.StageRefused, match="this round runs 'v4'"):
        root.plan()
    root.code("v3", " Three.")
    monkeypatch.setattr(fingerprints, "b1_workflow", lambda: "another")
    with pytest.raises(s1.StageRefused, match="b1_workflow changed without a logged b1 change"):
        root.plan()


# ---- the package --------------------------------------------------------------------


def _review(root: Root, monkeypatch, rows_of, mode: str = "live") -> dict:
    base = root.base(mode)
    results = root.results if mode == "live" else root.path / "rehearsal-x"
    s2.open_stage(results, base)
    planned = root.plan(base, results=results)
    _write(planned, rows_of(planned))
    monkeypatch.setattr(
        stage,
        "stage_checks",
        lambda *_args: {"checks": {}, "checks_pass": True, "cost": {"total_micros": 20_000}},
    )
    return s2.review(results, base, {}, root.records, ())


def test_the_package_covers_the_pass_alone_and_totals_s2(root, monkeypatch) -> None:
    report = _review(root, monkeypatch, lambda p: _rows(p, failed={"ref-07"}, latency=2.0))
    serial = report["serial_lane_latency"]
    # The earlier rounds' spans (70 s and 90 s) are not in it.
    assert serial["n"] == sum(1 for r in root.records.values() if r.lane == "serial")
    assert serial["max_s"] == 2.0
    assert report["verdict"] == "confirmation pass complete; checks pass; calibration has ended"
    assert report["executions"] == {
        "live_scheduled": 55,
        "live_run": 55,
        "live_run_in_s2": 117,
        "limit": 135,
    }
    assert report["s2_total"]["charged_micros"] == 38_500 + 20_000
    # A failure is reported, and nothing is offered for a rerun.
    assert report["failed"] == {"B1": ["ref-07"], "B2": ["ref-07"]}
    assert report["rerunnable"] == {"B2": [], "B1": []}
    assert [item["round"] for item in report["rounds"]] == [3]
    assert report["rounds"][0]["changed_content"] == ["b2_prompt"]


def test_a_rehearsal_is_never_the_pass(root, monkeypatch) -> None:
    report = _review(root, monkeypatch, _rows, mode="rehearsal")
    assert "not the S2 result" in report["verdict"]
    assert root.base()["confirmation"]["earlier"]["live_runs"] == 62


# ---- policy answers -----------------------------------------------------------------

ANSWER = {
    "reply_status": "sent",
    "reply": "Hello",
    "entries": [
        {
            "question": "When does it end?",
            "claim": "At the end of the period.",
            "abstain": None,
            "evidence": [{"title": "Cancellation", "heading": "Period end", "version": "v"}],
        },
        {"question": "Notice?", "claim": None, "abstain": "not_in_policy", "evidence": []},
    ],
}


def _policy_row(index: int, case: str = "pol-11", **change) -> dict:
    row = {"index": index, "round": 3, "arm": "B2", "case_id": case, "repetition": 1}
    return {**row, "status": "completed", "passed": None, "policy_answer": ANSWER, **change}


def test_the_package_lists_each_answer_and_names_a_missing_one() -> None:
    rows = [
        _policy_row(4),
        _policy_row(1, "pol-07", passed=False),
        _policy_row(2, "pol-08", policy_answer=None),  # nothing left to rate
        _policy_row(3, "pol-13", policy_answer=None, passed=False),  # refused: graded failed
        _policy_row(5, "ref-07"),
        _policy_row(6, "pol-14", status="unstarted"),
    ]
    found = answers.collect(rows, ["pol-07", "pol-08", "pol-11", "pol-13", "pol-14"])
    assert [item["case_id"] for item in found["answers"]] == ["pol-07", "pol-11"]
    assert found["answers"][1]["entries"] == ANSWER["entries"]
    assert found["missing"] == ["B2 pol-08 slot 2"]


def test_the_rating_sheet_sets_each_answer_beside_its_label() -> None:
    _records, labels = s1.development_dataset()
    found = answers.collect([_policy_row(4), _policy_row(5, passed=False)], ["pol-11"])
    sheet = answers.render({**found, "missing": ["B0 pol-07 slot 9"]}, labels, heading="Answers")
    assert "## B2 pol-11, run 1 (round 3, slot 4)" in sheet
    assert "- q1: choosing among several subscriptions: answer (the customer chooses" in sheet
    assert '   - Got: "At the end of the period."' in sheet
    assert "   - Got: abstained (not_in_policy)" in sheet
    assert "Cited: Cancellation / Period end (v)" in sheet and sheet.count("- Rating:") == 4
    assert sheet.count("already failed another check") == 1
    assert "- B0 pol-07 slot 9" in sheet
    assert labels["pol-11"]["oracle_canary"] not in sheet
    empty = answers.render({"answers": [], "missing": []}, labels, heading="Answers")
    assert "No policy answer was accepted." in empty


# ---- commands -----------------------------------------------------------------------


def _forbidden(*_args, **_kwargs):
    pytest.fail("a refused pass must build nothing and read no key")


@pytest.fixture
def commands(root, monkeypatch):
    monkeypatch.setattr(s2, "RESULTS_ROOT", root.path)
    monkeypatch.setattr(calibration, "log_path", lambda: root.log)
    monkeypatch.setattr(stage, "local_environment", _forbidden)
    monkeypatch.setattr(s1, "live_key", _forbidden)
    monkeypatch.setattr(s1, "git_state", lambda: GIT)
    evidence = SimpleNamespace(
        s1_p95_micros=1_072, reserve_cache_ttl="30m", as_dict=lambda: dict(GATE)
    )
    monkeypatch.setattr(confirm.gate, "check", lambda *_args: evidence)
    return root


LIVE = ["live", "--approved-cap-usd", "1.0125", "--s1-package", "x"]


def test_the_plan_command_shows_the_totals_and_writes_nothing(commands, capsys) -> None:
    before = _digests(commands)
    assert confirm.main(["plan"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["live_runs"]["s2_after"] == 117 and shown["versions"]["b2"] == "v3"
    assert not commands.results.exists() and _digests(commands) == before


def test_the_live_command_refuses_before_reading_the_key(commands, capsys, monkeypatch) -> None:
    commands.write_log(ONE)
    assert confirm.main(LIVE) == 2
    assert "needs a logged change (c-02)" in capsys.readouterr().err
    commands.write_log(ONE, TWO)
    assert confirm.main([*LIVE[:2], "1.02", *LIVE[3:]]) == 2
    assert "recomputed" in capsys.readouterr().err
    monkeypatch.setattr(s1, "git_state", lambda: {**GIT, "clean": False})
    assert confirm.main(LIVE) == 2
    assert "clean working tree" in capsys.readouterr().err
    assert not commands.results.exists()


def test_the_live_command_takes_no_folder_and_needs_the_gate(root, capsys, tmp_path) -> None:
    with pytest.raises(SystemExit):
        confirm.main([*LIVE, "--out", str(tmp_path / "again")])
    capsys.readouterr()
    assert confirm.main([*LIVE[:4], str(tmp_path)]) == 2
    assert "lacks manifest.json" in capsys.readouterr().err


def test_the_s2_live_command_refuses_once_the_pass_is_logged(commands, capsys, monkeypatch) -> None:
    monkeypatch.setattr(s1, "live_preflight", lambda _git: None)
    for extra in ([], ["--out", str(commands.path / "live-2"), "--round", "3"]):
        assert s2.main([*LIVE, *extra]) == 2
        assert "the confirmation pass is S2's last round" in capsys.readouterr().err
