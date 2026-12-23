"""M4.6a: the freeze (ADR 0013 section 3 step 4), in temporary checkouts only.

Each checkout is a small Git repository with the files the freeze reads from disk: the
ADR, the seal, the sign-off, the migrations and the analysis code. The evidence folders
are synthetic and carry the running content's fingerprints. Nothing here writes to the
real repository, and the last tests check that.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from resolveai.agent import live_models
from resolveai.agent.baseline import BaselineWorkflow
from resolveai.evaluation.m4 import freeze, gate, s1, s2
from resolveai.evaluation.m4.freeze import FreezeRefused
from resolveai.evaluation.m4.scoring import Rules
from resolveai.settings import load_settings, repo_root

NUMBERS = {
    "mwd_success": "0.10",
    "mwd_tool_calls": "-1.0",
    "guardrail_precision": "none",
    "p95_target_s": "60",
    "mean_cost_target_usd": "0.20",
    "reasons": {},
}
PRODUCT_FILE = "src/resolveai/product.py"
HARNESS_FILE = "src/resolveai/evaluation/m4/extra.py"


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class Checkout:
    def __init__(self, path: Path) -> None:
        self.root = path / "checkout"
        real = repo_root()
        for name in ("docs/evaluation/m4", "migrations/versions"):
            shutil.copytree(
                real / name, self.root / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        (self.root / freeze.RECORD[-1]).unlink(missing_ok=True)
        freeze.record_path(self.root).unlink(missing_ok=True)
        code = self.root / "src" / "resolveai" / "evaluation" / "m4"
        code.mkdir(parents=True)
        for name in freeze.ANALYSIS_FILES:
            shutil.copy(real / "src" / "resolveai" / "evaluation" / "m4" / name, code / name)
        adr = self.root.joinpath(*freeze.ADR)
        adr.parent.mkdir(parents=True)
        shutil.copy(real.joinpath(*freeze.ADR), adr)
        (self.root / PRODUCT_FILE).write_text("ONE = 1\n")
        (self.root / "IMPLEMENTATION_PLAN.md").write_text("plan\n")
        git(self.root, "init", "-q", "-b", "main")
        self.ran = self.commit("what the runs used")
        (self.root / HARNESS_FILE).write_text("TOOL = 1\n")
        self.code = self.commit("the campaign's tooling")
        self.confirmation, self.s3 = path / "confirmation", path / "s3-live"
        self.evidence()

    def commit(self, message: str) -> str:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def evidence(self, **change) -> None:
        """S2's confirmation pass and the live S3, as the stage folders record them."""
        prints = {**s2.round_content(load_settings())["fingerprints"], **change.get("prints", {})}
        versions = {
            "b2": live_models.PROMPT_VERSION,
            "b1": BaselineWorkflow.prompt_version,
            **change.get("versions", {}),
        }
        latency = {"n": 1, "p50_s": 1.0, "p95_s": 1.0, "p99_s": 1.0, "max_s": 1.0}
        s1._write_json(
            self.confirmation / "manifest.json",
            {"config": {"stage": "S2", "mode": "live", "confirmation": {"round": 3}}},
        )
        s1._write_json(
            self.confirmation / "review.json",
            {
                "stage": "S2",
                "mode": "live",
                "checks_pass": True,
                "verdict": "complete",
                "serial_lane_latency": latency,
            },
        )
        s1._write_json(
            self.confirmation / "round-3" / "manifest.json",
            {"config": {"versions": versions, "fingerprints": prints, "commit": self.ran}},
        )
        from resolveai.evaluation.m4 import s3

        try:
            digest = s3.read_s2_stage(self.confirmation, "live", load_settings())["sha256"]
        except s1.StageRefused:
            digest = "unreadable"
        config = {
            "stage": "S3",
            "mode": "live",
            "commit": self.ran,
            "prompt_version": versions["b2"],
            "b1_version": versions["b1"],
            "fingerprints": prints,
            "s2_stage": {"sha256": digest},
            **change.get("s3", {}),
        }
        s1._write_json(self.s3 / "manifest.json", {"config": config})
        s1._write_json(
            self.s3 / "performance.json",
            {
                "mode": "live",
                "checks_pass": True,
                "targets": {
                    "p95_automatic_s": {"observed": {"c1": 11.2, "c5": 12.9}},
                    "mean_cost_per_ticket": {"observed_micros": 459},
                },
                **change.get("performance", {}),
            },
        )

    def propose(self, **numbers):
        return freeze.propose(
            confirmation=self.confirmation,
            performance=self.s3,
            pricing_checked_on="2026-12-23",
            numbers={**NUMBERS, **numbers},
            checkout=self.root,
        )

    def record(self, **numbers) -> dict:
        record, blockers = self.propose(**numbers)
        assert blockers == []
        s1._write_json(freeze.record_path(self.root), record)
        return record

    def frozen(self, **numbers) -> dict:
        record = self.record(**numbers)
        self.commit("record the freeze")
        return record


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    return Checkout(tmp_path)


# ---- what is recorded ----------------------------------------------------------------


def test_a_committed_freeze_matches_the_checkout(checkout) -> None:
    record = checkout.frozen()
    assert record["config"]["code_commit"] == checkout.code
    assert git(checkout.root, "rev-parse", "HEAD") != checkout.code
    assert freeze.require(checkout=checkout.root) == record
    assert record["h_config"] == freeze.digest(record["config"])
    assert record["h_prereg"] == freeze.digest(record["prereg"])
    assert record["evidence"]["harness_files_changed_since"] == [HARNESS_FILE]


def test_h_config_covers_everything_section_3_names(checkout) -> None:
    config = checkout.record()["config"]
    assert config["h_test"] == s1.h_test_recorded()
    assert config["labels"]["b2"] == {"source": "m4-dev-v3", "frozen": "m4-frozen-v1"}
    assert config["labels"]["b0"]["frozen"] == "m4-frozen-v1+b0"
    assert config["labels"]["a3"]["frozen"] == "m4-frozen-v1+plan-once"
    assert config["labels"]["b1"]["frozen"] == BaselineWorkflow.prompt_version
    assert set(config["fingerprints"]) == {
        "b2_prompt",
        "b0_prompt",
        "b1_workflow",
        "corpus",
        "configuration",
    }
    assert config["pricing"]["luna_cache_write_30m"] == 125_000
    assert config["pricing"]["checked_on"] == "2026-12-23"
    assert config["cache"] == {"requested_ttl": "30m", "reservation_ttl": gate.GATED_TTL}
    assert config["limits"]["ticket_cap_usd"] == "0.10"
    assert config["retrieval_mode"] == "hybrid" and config["schema_revision"] == "0015"
    assert config["stop_rules"]["cost_spike"]["s1_p95_micros"] == 1_072
    assert config["s4"]["highest_cap_usd"] == "2.9250"
    assert config["configuration"]["run_limits"]["run_max_model_calls"] == 12


def test_each_arm_has_its_own_content() -> None:
    arms = {name: freeze.arm_content(name) for name in freeze.MATRIX}
    assert arms["B1"] == {"scope": "non_policy", "switches": {}, "runs_per_case": 1}
    assert arms["A1"]["switches"] == {"retrieval_mode": "vector"}
    assert arms["A1"]["requests_sha256"] == arms["B2"]["requests_sha256"]
    assert "search_knowledge" not in arms["A2"]["tools"][0]
    plan, commit = arms["A3"]["tools"]
    assert len(plan) == 1 and "propose_refund" in commit and "list_payments" not in commit
    assert len({arms[name]["requests_sha256"] for name in ("B2", "B0", "A2", "A3")}) == 4


def test_the_plan_once_prompt_is_part_of_h_config(monkeypatch) -> None:
    before = freeze.arm_content("A3")
    monkeypatch.setattr(live_models, "PLAN_ONCE_INSTRUCTIONS", " Another plan instruction.")
    assert freeze.arm_content("A3") != before


def test_h_prereg_covers_the_three_sections_the_numbers_and_the_code(checkout) -> None:
    prereg = checkout.record(mwd_success="0.12", reasons={"mwd_success": "a stated reason"})[
        "prereg"
    ]
    assert set(prereg["adr_sections"]) == {"4", "7", "8"}
    assert prereg["rules"]["mwd_success"] == "0.12"
    assert prereg["reasons"] == {"mwd_success": "a stated reason"}
    assert set(prereg["analysis_sha256"]) == set(freeze.ANALYSIS_FILES)
    targets = prereg["performance_targets"]
    assert targets["p95_automatic_s"] == {
        "original": "60",
        "final": "60",
        "observed_in_s3": {"c1": 11.2, "c5": 12.9},
    }
    # S3 reports 459 micro-dollars; the record states dollars, exactly, like the targets.
    assert targets["mean_cost_usd"] == {
        "original": "0.20",
        "final": "0.20",
        "observed_in_s3": "0.000459",
    }


def test_a_section_ends_at_the_next_heading() -> None:
    text = "### 4. A\nfour\n#### inner\nmore\n### 5. B\nfive\n### 13. C\n## Cost\n"
    assert freeze.adr_section(text, "4") == "### 4. A\nfour\n#### inner\nmore\n"
    assert freeze.adr_section(text, "13") == "### 13. C\n"
    with pytest.raises(FreezeRefused, match="no single section 9"):
        freeze.adr_section(text, "9")
    with pytest.raises(FreezeRefused, match="no single section 4"):
        freeze.adr_section(text + text, "4")


# ---- the numbers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"mwd_success": "10"}, "share between 0 and 1"),
        ({"mwd_success": "0"}, "share between 0 and 1"),
        ({"mwd_success": "x"}, "not a number"),
        ({"mwd_success": "nan"}, "not a number"),
        ({"mwd_tool_calls": "1.0"}, "below 0"),
        ({"mwd_tool_calls": "0"}, "below 0"),
        ({"guardrail_precision": "1.1"}, "share up to 1, or none"),
        ({"p95_target_s": "0"}, "above 0"),
        ({"mean_cost_target_usd": "-1"}, "above 0"),
        ({"mwd_success": "0.15"}, "needs a written reason: mwd_success"),
        ({"mwd_tool_calls": "-2"}, "needs a written reason: mwd_tool_calls"),
        ({"guardrail_precision": "0.95"}, "needs a written reason: guardrail_precision"),
        ({"p95_target_s": "30"}, "needs a written reason: p95_target_s"),
        ({"mean_cost_target_usd": "0.01"}, "needs a written reason: mean_cost_target_usd"),
        ({"p95_target_s": "30", "reasons": {"p95_target_s": "  "}}, "needs a written reason"),
        ({"reasons": {"resamples": "why"}}, "names no number: resamples"),
    ],
)
def test_a_number_is_checked_and_a_changed_one_needs_a_reason(change, message) -> None:
    with pytest.raises(FreezeRefused, match=message):
        freeze.final_numbers(**{**NUMBERS, **change})


def test_equal_numbers_need_no_reason_and_the_precision_clause_stays_out() -> None:
    rules, _targets, reasons = freeze.final_numbers(**{**NUMBERS, "mwd_success": "0.1"})
    assert rules.mwd_success == "0.1" and reasons == {}
    assert rules.guardrail_precision is None
    assert Rules(**rules.as_dict()) == rules


NONE = "- G3: B2 has none. Support precision is\n  not a condition; it is reported.\n"
STATED = "- G3: B2 has none. Its support\n  precision is at least 95%. Coverage is near.\n"


def test_section_4_says_what_g3_asks_of_precision() -> None:
    after = "\n**Route S.** support precision is at least 50%\n"
    assert freeze.adr_precision(NONE + after) is None
    assert freeze.adr_precision(STATED + after) == "0.95"
    for unclear in (
        "- G3: B2 has none.\n" + after,
        NONE.rstrip() + " " + STATED[6:] + after,
        after,
    ):
        with pytest.raises(FreezeRefused, match="does not say plainly"):
            freeze.adr_precision(unclear)
    text = repo_root().joinpath(*freeze.ADR).read_text()
    assert freeze.adr_precision(freeze.adr_section(text, "4")) is None


def test_a_precision_that_section_4_does_not_state_is_refused(checkout) -> None:
    said = "gives G3 the precision none, and the number is 0.95"
    changed = {"guardrail_precision": "0.95", "reasons": {"guardrail_precision": "why"}}
    _record, blockers = checkout.propose(**changed)
    assert any(said in item for item in blockers)
    adr = checkout.root.joinpath(*freeze.ADR)
    text = adr.read_text()
    old = "Support precision is not a condition (revision 9);"
    assert text.count(old) == 1
    adr.write_text(text.replace(old, "Its support precision is at least 95%;"))
    assert freeze.precision_problems(Rules(guardrail_precision="0.950"), checkout.root) == []
    assert freeze.precision_problems(Rules(), checkout.root) == [
        "ADR 0013 section 4 gives G3 the precision 0.95, and the number is none"
    ]


def test_the_code_that_picks_the_rows_is_hashed() -> None:
    assert {"s4.py", "stops.py", "s1.py", "ratings.py", "scoring.py"} <= set(freeze.ANALYSIS_FILES)


@pytest.mark.parametrize("value", ["2026-13-01", "today", "2999-01-01"])
def test_the_pricing_check_has_a_real_past_date(value) -> None:
    with pytest.raises(FreezeRefused, match="pricing check date"):
        freeze._checked_on(value)


# ---- what blocks recording -----------------------------------------------------------


def _blocked(checkout: Checkout, message: str) -> None:
    _record, blockers = checkout.propose()
    assert any(message in item for item in blockers), blockers


def test_a_dirty_tree_blocks_the_freeze(checkout) -> None:
    checkout.write("notes.txt", "x")
    _blocked(checkout, "working tree is not clean")


def test_a_freeze_is_never_rewritten(checkout) -> None:
    checkout.frozen()
    _blocked(checkout, "already recorded")


def test_a_broken_seal_blocks_the_freeze(checkout) -> None:
    path = next((checkout.root / "docs/evaluation/m4/development/cases").glob("*.json"))
    path.write_text(path.read_text() + "\n")
    checkout.commit("edit a case")
    _blocked(checkout, "the seal does not verify")


@pytest.mark.parametrize("name", [PRODUCT_FILE, "policies/x.md", "uv.lock", "migrations/env.py"])
def test_a_product_file_changed_since_the_runs_blocks_the_freeze(checkout, name) -> None:
    checkout.write(name, "TWO = 2\n")
    checkout.commit("change the product")
    _record, blockers = checkout.propose()
    assert blockers == [
        f"product files changed since the confirmation run: {name}",
        f"product files changed since the s3 run: {name}",
    ]


def test_another_label_blocks_the_freeze(checkout, monkeypatch) -> None:
    monkeypatch.setattr(freeze, "CODE_LABEL", "m4-dev-v2")
    _blocked(checkout, "the prompt label is 'm4-dev-v3'")


def test_content_that_s2_did_not_run_is_refused(checkout) -> None:
    for name in ("b2_prompt", "b0_prompt", "b1_workflow", "corpus", "configuration"):
        checkout.evidence(prints={name: "0" * 64})
        with pytest.raises(s1.StageRefused, match=f"{name} changed since the confirmation pass"):
            checkout.propose()


def test_content_that_s3_did_not_run_blocks_the_freeze(checkout) -> None:
    prints = s2.round_content(load_settings())["fingerprints"]
    checkout.evidence(s3={"fingerprints": {**prints, "b2_prompt": "0" * 64}})
    _blocked(checkout, "S3: b2_prompt changed")
    checkout.evidence(s3={"prompt_version": "m4-dev-v2"})
    _blocked(checkout, "S3: the prompt version")
    checkout.evidence(s3={"s2_stage": {"sha256": "x"}})
    _blocked(checkout, "S3 did not run on this confirmation pass")
    checkout.evidence(s3={"commit": "f" * 40})
    _blocked(checkout, "files changed since the s3 commit cannot be listed")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"s3": {"mode": "rehearsal"}}, "not the live S3 run"),
        ({"s3": {"stage": "S2"}}, "not the live S3 run"),
        ({"performance": {"checks_pass": False}}, "checks do not pass"),
    ],
)
def test_only_a_passing_live_s3_is_evidence(checkout, change, message) -> None:
    checkout.evidence(**change)
    with pytest.raises(FreezeRefused, match=message):
        checkout.propose()
    (checkout.s3 / "manifest.json").unlink()
    with pytest.raises(FreezeRefused, match="not a readable S3 folder"):
        checkout.propose()


# ---- what a run refuses --------------------------------------------------------------


def _refused(checkout: Checkout, message: str) -> None:
    with pytest.raises(FreezeRefused, match=message):
        freeze.require(checkout=checkout.root)


def test_a_run_needs_a_recorded_and_committed_freeze(checkout) -> None:
    _refused(checkout, "no freeze is recorded")
    checkout.record()
    _refused(checkout, "working tree is not clean")
    git(checkout.root, "config", "core.excludesFile", str(checkout.root / ".git" / "skip"))
    (checkout.root / ".git" / "skip").write_text("freeze.json\n")
    _refused(checkout, "the freeze record is not committed")


def test_a_later_commit_may_change_only_the_plan(checkout) -> None:
    checkout.frozen()
    checkout.write("IMPLEMENTATION_PLAN.md", "frozen\n")
    checkout.commit("status")
    freeze.require(checkout=checkout.root)
    checkout.write(HARNESS_FILE, "TOOL = 2\n")
    checkout.commit("tooling after the freeze")
    _refused(checkout, f"files changed after the frozen code commit: {HARNESS_FILE}")


def test_the_code_commit_must_be_in_history(checkout) -> None:
    checkout.record()
    path = freeze.record_path(checkout.root)
    record = json.loads(path.read_text())
    record["config"]["code_commit"] = "f" * 40
    record["h_config"] = freeze.digest(record["config"])
    s1._write_json(path, record)
    checkout.commit("record another commit")
    _refused(checkout, "not in this branch's history")


def test_the_record_cannot_name_its_own_commit(checkout) -> None:
    """A record committed before the code it names covers nothing after itself."""
    record = checkout.frozen()
    head = git(checkout.root, "rev-parse", "HEAD")
    record["config"]["code_commit"] = head
    assert "not from a commit after" in " ".join(freeze.commit_problems(record, checkout.root))


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("config", "pricing", "luna_output"), 1, "H_config does not hash.*pricing.luna_output"),
        (("config", "arms", "A3", "requests_sha256"), "x", "arms.A3.requests_sha256"),
        (("prereg", "rules", "mwd_success"), "0.01", "H_prereg does not hash"),
        (("prereg", "adr_sections", "4"), "x", "H_prereg does not hash.*adr_sections.4"),
        (("h_config",), "x", "H_config does not hash"),
    ],
)
def test_an_edited_record_is_refused(checkout, path, value, message) -> None:
    checkout.record()
    file = freeze.record_path(checkout.root)
    record = json.loads(file.read_text())
    target = record
    for name in path[:-1]:
        target = target[name]
    target[path[-1]] = value
    s1._write_json(file, record)
    checkout.commit("edited record")
    _refused(checkout, message)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"mode": "rehearsal"}, "not the final freeze"),
        ({"label": "m4-dev-v3"}, "not the final freeze"),
        ({"format": 2}, "not a freeze record"),
        ({"extra": 1}, "not a freeze record"),
    ],
)
def test_only_a_final_record_loads(checkout, change, message) -> None:
    record = {**checkout.record(), **change}
    s1._write_json(freeze.record_path(checkout.root), record)
    with pytest.raises(FreezeRefused, match=message):
        freeze.load(checkout.root)
    freeze.record_path(checkout.root).write_text("{")
    with pytest.raises(FreezeRefused, match="unreadable"):
        freeze.load(checkout.root)


def test_a_rule_or_analysis_change_after_the_freeze_is_found(checkout) -> None:
    record = checkout.frozen()
    adr = checkout.root.joinpath(*freeze.ADR)
    original = adr.read_text()
    assert freeze.content_problems(record, checkout=checkout.root) == []
    for number, old in (("4", "10,000 seeded"), ("7", "20 of the 60"), ("8", "85% (204)")):
        assert original.count(old) >= 1
        adr.write_text(original.replace(old, "edited", 1))
        found = freeze.content_problems(record, checkout=checkout.root)
        assert found == [f"the preregistered rules changed since the freeze: adr_sections.{number}"]
    adr.write_text(original + "\nA later status line.\n")
    assert freeze.content_problems(record, checkout=checkout.root) == []
    code = checkout.root / "src/resolveai/evaluation/m4/scoring.py"
    code.write_text(code.read_text() + "\n# changed\n")
    assert (
        "analysis_sha256.scoring.py" in freeze.content_problems(record, checkout=checkout.root)[0]
    )


def test_changed_content_after_the_freeze_is_found(checkout, monkeypatch) -> None:
    record = checkout.frozen()
    from resolveai.agent import pricing

    with monkeypatch.context() as patch:
        patch.setattr(live_models, "INSTRUCTIONS", live_models.INSTRUCTIONS + " More.")
        found = freeze.content_problems(record, checkout=checkout.root)[0]
        assert "fingerprints.b2_prompt" in found and "arms.A1.requests_sha256" in found
    with monkeypatch.context() as patch:
        patch.setattr(pricing, "LUNA_OUTPUT", 1)
        assert "pricing.luna_output" in freeze.content_problems(record, checkout=checkout.root)[0]
    settings = load_settings().model_copy(update={"run_max_tool_calls": 3})
    found = freeze.content_problems(record, settings, checkout.root)[0]
    assert "configuration.run_limits.run_max_tool_calls" in found
    with monkeypatch.context() as patch:
        patch.setattr(live_models, "PROMPT_VERSION", "m4-dev-v4")
        assert "the prompt label in the source changed" in freeze.content_problems(
            record, checkout=checkout.root
        )


# ---- the commands --------------------------------------------------------------------


def _main(checkout: Checkout, monkeypatch, command: str, *extra: str) -> int:
    monkeypatch.setattr(freeze, "repo_root", lambda: checkout.root)
    monkeypatch.setattr(s1, "repo_root", lambda: checkout.root)
    monkeypatch.setattr(gate, "repo_root", lambda: checkout.root)
    folders = ["--confirmation", str(checkout.confirmation), "--s3", str(checkout.s3)]
    return freeze.main([command, *folders, "--pricing-checked", "2026-12-23", *extra])


ALL = (
    "--mwd-success=0.10",
    "--mwd-tool-calls=-1.0",
    "--guardrail-precision=none",
    "--p95-target-s=60",
    "--mean-cost-target-usd=0.20",
)


def test_a_dry_run_shows_the_record_and_writes_nothing(checkout, monkeypatch, capsys) -> None:
    before = git(checkout.root, "status", "--porcelain")
    assert _main(checkout, monkeypatch, "dry-run") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["blocked_by"] == [] and len(shown["would_record"]["h_config"]) == 64
    assert not freeze.record_path(checkout.root).exists()
    checkout.write("notes.txt", "x")
    assert _main(checkout, monkeypatch, "dry-run") == 1
    assert "not clean" in json.loads(capsys.readouterr().out)["blocked_by"][0]
    (checkout.root / "notes.txt").unlink()
    assert git(checkout.root, "status", "--porcelain") == before


def test_record_writes_only_when_nothing_blocks_it(checkout, monkeypatch, capsys) -> None:
    with pytest.raises(SystemExit):  # every number is stated by the owner
        _main(checkout, monkeypatch, "record", *ALL[1:])
    checkout.write("notes.txt", "x")
    assert _main(checkout, monkeypatch, "record", *ALL) == 2
    assert "nothing was recorded" in capsys.readouterr().err
    assert not freeze.record_path(checkout.root).exists()
    (checkout.root / "notes.txt").unlink()
    assert _main(checkout, monkeypatch, "record", *ALL) == 0
    checkout.commit("record the freeze")
    assert freeze.main(["verify"]) == 0
    assert _main(checkout, monkeypatch, "dry-run", "--reason", "no-separator") == 2


def test_a_rehearsal_record_is_never_final() -> None:
    record = freeze.rehearsal_record(load_settings(), "0" * 40)
    assert record["mode"] == "rehearsal" and record["evidence"] is None


# ---- the real repository -------------------------------------------------------------


def test_a_recorded_freeze_still_matches_this_checkout() -> None:
    """Fails when the frozen configuration or a preregistered rule changes after the
    freeze is recorded. Until then there is no record, and nothing to compare."""
    if not freeze.record_path().exists():
        with pytest.raises(FreezeRefused, match="no freeze is recorded"):
            freeze.load()
        return
    assert freeze.content_problems(freeze.load()) == []
