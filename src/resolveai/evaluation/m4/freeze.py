"""The M4 freeze: record H_config and H_prereg, and check them (ADR 0013 section 3).

**What each hash covers.** H_config is the SHA-256 of canonical JSON over the code
commit, H_test, the version labels, the corpus, the request configuration and run limits,
the pricing and cache configuration, retrieval mode, stop rules, B1, B0, the three
ablation arms, and S4's matrix with its seeds. H_prereg covers the text of ADR 0013
sections 4, 7 and 8, the final numbers, and the source of the analysis code.

**No circularity.** A commit cannot contain a hash of itself. So the code commit C comes
first, with everything the campaign runs. The record is computed from C, written to
``docs/evaluation/m4/freeze.json``, and committed in a later commit D. A run at D checks
that C is an ancestor, that C..HEAD changes only the files in ``ALLOWED_AFTER`` (none of
which is code, corpus or a rule), and that the material recomputed from the running
checkout equals the record. So D runs exactly what C holds.

**The label.** ``m4-frozen-v1`` renames the content that ran as ``m4-dev-v3``. The source
keeps its label, and S4 writes the frozen one on its providers and in its manifest. The
freeze refuses unless the content fingerprints equal those of S2's confirmation pass and
of the live S3 run, and no product file (code, corpus, migrations, fixtures or locked
dependencies) changed since either commit. The label is therefore a name only.

``dry-run`` prints what would be recorded and what blocks it, and writes nothing.
``record`` writes the file when nothing blocks it; the owner commits it. ``verify``
checks a recorded freeze against the checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from resolveai.agent import live_models, pricing
from resolveai.agent.baseline import BaselineWorkflow
from resolveai.agent.live_models import OpenAILunaProvider
from resolveai.agent.provider import RunSnapshot, phase_tools
from resolveai.clock import utcnow
from resolveai.evaluation.m4 import gate, ratings, s1, s2, s3, stage, stops
from resolveai.evaluation.m4.s0 import ARMS
from resolveai.evaluation.m4.scoring import Rules
from resolveai.settings import Settings, load_settings, repo_root

RECORD = ("docs", "evaluation", "m4", "freeze.json")
ADR = ("docs", "adr", "0013-portfolio-evaluation.md")
ADR_SECTIONS = ("4", "7", "8")
FORMAT = 1
CODE_LABEL = "m4-dev-v3"  # what the confirmation pass and S3 ran under
FROZEN_LABEL = "m4-frozen-v1"
# What decides a verdict: the rules, the facts and labels they read, and the choice of
# rows (``s4``, ``stops``, ``stage`` and ``s1``).
ANALYSIS_FILES = (
    "scoring.py",
    "ratings.py",
    "facts.py",
    "grade.py",
    "oracle.py",
    "answers.py",
    "frozen.py",
    "s4.py",
    "stops.py",
    "stage.py",
    "s1.py",
)
# Files a commit after the code commit may change: the record and the plan's status.
ALLOWED_AFTER = ("/".join(RECORD), "IMPLEMENTATION_PLAN.md")
# What a run executes besides the harness. Evaluation code is reported, not compared.
PRODUCT = ("src", "policies", "migrations", "fixtures", "alembic.ini", "pyproject.toml", "uv.lock")
HARNESS = "src/resolveai/evaluation/"
# S4's seeds, fixed here so that H_config covers them.
INTERLEAVE_SEED = 20261224
REPLAY_SEED = 20261225
RATING_ORDER_SEED = 20261227
RERATING_SEED = 20261229
P95_TARGET_S = "60"
MEAN_COST_TARGET_USD = "0.20"
MATRIX = {"B2": 3, "B0": 3, "B1": 1, "A1": 1, "A2": 1, "A3": 1}


class FreezeRefused(s1.StageRefused):
    """The freeze cannot be recorded, or a run does not match it."""


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def record_path(checkout: Path | None = None) -> Path:
    return (checkout or repo_root()).joinpath(*RECORD)


def _git(checkout: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=checkout, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def _changed(checkout: Path, before: str, after: str, *paths: str) -> list[str] | None:
    out = _git(checkout, "diff", "--name-only", "--no-renames", before, after, "--", *paths)
    return None if out is None else [line for line in out.splitlines() if line]


# ---- H_config ------------------------------------------------------------------------


def arm_content(name: str) -> dict[str, Any]:
    """What makes an arm: its switches, its case scope, and for a model arm the requests
    it opens with, taken from the live adapter for a fixed synthetic ticket."""
    arm = ARMS[name]
    switches = {key: list(v) if isinstance(v, tuple) else v for key, v in arm.switches.items()}
    found: dict[str, Any] = {
        "scope": arm.scope,
        "switches": switches,
        "runs_per_case": MATRIX[name],
    }
    if not arm.model:
        return found
    planning = str(arm.switches.get("agent_planning", "adaptive"))
    system = str(arm.switches.get("eval_system", "agent"))
    excluded = tuple(arm.switches.get("eval_permitted_tools_exclude", ()))
    phases = (False, True) if planning == "plan_once" else (False,)
    requests = []
    for executed in phases:
        adapter = OpenAILunaProvider(ledger=None, api_key="", system=system, planning=planning)  # type: ignore[arg-type]
        tools = phase_tools(planning, executed, excluded, system)
        snapshot = RunSnapshot(
            observations=[],
            messages=[{"author_kind": "customer", "body": "A synthetic message."}],
            account_id="account",
            ticket_id="ticket",
            permitted_tools=tools,
        )
        adapter._tools = tools
        adapter.start_conversation(snapshot)
        requests.append(adapter.request_payload())
    found["tools"] = [[item["name"] for item in request["tools"]] for request in requests]
    found["requests_sha256"] = digest(requests)
    return found


def pricing_material(checked_on: str) -> dict[str, Any]:
    names = (
        "LUNA_INPUT",
        "LUNA_CACHED_INPUT",
        "LUNA_OUTPUT",
        "LUNA_LONG_INPUT",
        "LUNA_LONG_OUTPUT",
        "LUNA_LONG_THRESHOLD",
        "LUNA_CACHE_WRITE_30M",
        "LUNA_CACHE_WRITE_12H",
        "INPUT_TOKEN_LIMIT",
        "MAX_OUTPUT_TOKENS",
    )
    return {
        "source": "provider model, pricing (Standard) and prompt-caching pages",
        "checked_on": checked_on,
        "unit": "USD micros per 1M tokens",
        **{name.lower(): getattr(pricing, name) for name in names},
    }


def schema_revision(checkout: Path | None = None) -> str:
    versions = (checkout or repo_root()) / "migrations" / "versions"
    return max(path.stem.split("_")[1] for path in versions.glob("[0-9]*_[0-9]*_*.py"))


def labels() -> dict[str, dict[str, str]]:
    """Each version label in the source and the name S4 records for it."""
    found = {
        name: {"source": f"{CODE_LABEL}{suffix}", "frozen": f"{FROZEN_LABEL}{suffix}"}
        for name, suffix in (
            ("b2", ""),
            ("b0", live_models.B0_SUFFIX),
            ("a3", live_models.PLAN_ONCE_SUFFIX),
        )
    }
    own = BaselineWorkflow.prompt_version
    return {**found, "b1": {"source": own, "frozen": own}}


def signed_p95(checkout: Path | None = None) -> int:
    """The S1 p95 in the committed sign-off, which sets the cost-spike rule and the cap."""
    try:
        value = json.loads(gate.signoff_path(checkout).read_text(encoding="utf-8"))["s1_p95_micros"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FreezeRefused("the S1 sign-off records no p95") from exc
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise FreezeRefused("the S1 sign-off records no p95")
    return value


def config_material(
    settings: Settings, code_commit: str | None, checked_on: str, checkout: Path | None = None
) -> dict[str, Any]:
    p95 = signed_p95(checkout)
    return {
        "code_commit": code_commit,
        "h_test": s1.h_test_recorded(checkout),
        "schema_revision": schema_revision(checkout),
        "labels": labels(),
        "model": s1.MODEL,
        "reasoning_effort": s1.REASONING_EFFORT,
        "retrieval_mode": s1.PINNED_RETRIEVAL_MODE,
        **s2.round_content(settings),
        "arms": {name: arm_content(name) for name in MATRIX},
        "pricing": pricing_material(checked_on),
        "cache": {"requested_ttl": pricing.LUNA_CACHE_TTL, "reservation_ttl": gate.GATED_TTL},
        "limits": stage.pinned_limits(),
        "stop_rules": stops.stop_rules(p95),
        "s4": {
            "concurrency": 1,
            "interleave_seed": INTERLEAVE_SEED,
            "b1_replay_seed": REPLAY_SEED,
            "b1_replay_share": "0.10",
            "highest_cap_usd": s1.later_caps(p95)["S4"]["recomputed_usd"],
        },
    }


# ---- H_prereg ------------------------------------------------------------------------


def adr_section(text: str, number: str) -> str:
    """A ``### n.`` section of the ADR, up to the next heading of its level or above."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith(f"### {number}. ")]
    if len(starts) != 1:
        raise FreezeRefused(f"ADR 0013 has no single section {number}")
    end = next(
        (i for i in range(starts[0] + 1, len(lines)) if lines[i].startswith(("### ", "## ", "# "))),
        len(lines),
    )
    return "\n".join(line.rstrip() for line in lines[starts[0] : end]).strip() + "\n"


def adr_precision(section: str) -> str | None:
    """G3's precision minimum as section 4 states it, or None where it sets none."""
    found = re.search(r"^- G3: .*?(?=\n\n|\n- )", section, re.MULTILINE | re.DOTALL)
    clause = " ".join(found.group().split()) if found else ""
    shares = re.findall(r"support precision is at least (\d+(?:\.\d+)?)%", clause)
    none = "support precision is not a condition" in clause.lower()
    if len(shares) + none != 1:
        raise FreezeRefused("ADR 0013 section 4 does not say plainly whether G3 has a precision")
    return None if none else str(Decimal(shares[0]) / 100)


def precision_problems(rules: Rules, checkout: Path | None = None) -> list[str]:
    """Whether the number and section 4 say the same about G3's precision."""
    text = (checkout or repo_root()).joinpath(*ADR).read_text(encoding="utf-8")
    stated, given = adr_precision(adr_section(text, "4")), rules.guardrail_precision
    if stated == given or (None not in (stated, given) and Decimal(stated) == Decimal(given)):  # type: ignore[arg-type]
        return []
    return [
        f"ADR 0013 section 4 gives G3 the precision {stated or 'none'}, "
        f"and the number is {given or 'none'}"
    ]


def prereg_material(
    rules: Rules,
    performance: Mapping[str, Any],
    reasons: Mapping[str, str],
    checkout: Path | None = None,
) -> dict[str, Any]:
    root = checkout or repo_root()
    text = root.joinpath(*ADR).read_text(encoding="utf-8")
    code = root / "src" / "resolveai" / "evaluation" / "m4"
    return {
        "adr_sections": {
            number: hashlib.sha256(adr_section(text, number).encode("utf-8")).hexdigest()
            for number in ADR_SECTIONS
        },
        "rules": rules.as_dict(),
        "performance_targets": dict(performance),
        "rating": {
            "order_seed": RATING_ORDER_SEED,
            "second_rating_seed": RERATING_SEED,
            "second_rating_per_arm": ratings.SECOND_PER_ARM,
            "same_rater_days": ratings.SAME_RATER_DAYS,
            "model_instructions_sha256": hashlib.sha256(
                root.joinpath(*ratings.MODEL_INSTRUCTIONS).read_bytes()
            ).hexdigest(),
        },
        "reasons": dict(sorted(reasons.items())),
        "analysis_sha256": {
            name: hashlib.sha256((code / name).read_bytes()).hexdigest() for name in ANALYSIS_FILES
        },
    }


# ---- the content proof ---------------------------------------------------------------


def _s3_run(folder: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        config = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["config"]
        report = json.loads((folder / "performance.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FreezeRefused(f"{folder.name} is not a readable S3 folder") from exc
    if config.get("stage") != "S3" or config.get("mode") != "live" or report.get("mode") != "live":
        raise FreezeRefused(f"{folder.name} is not the live S3 run")
    if report.get("checks_pass") is not True:
        raise FreezeRefused(f"{folder.name}: the S3 checks do not pass")
    return config, report


def content_proof(
    confirmation: Path,
    performance: Path,
    settings: Settings,
    code_commit: str | None,
    checkout: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """That the content to freeze is what S2's confirmation pass and S3 ran.

    Returns the evidence record, S3's observed targets, and every problem.
    """
    root = checkout or repo_root()
    problems: list[str] = []
    if live_models.PROMPT_VERSION != CODE_LABEL:
        problems.append(
            f"the prompt label is {live_models.PROMPT_VERSION!r}; the runs used {CODE_LABEL!r}"
        )
    pass_record = s3.read_s2_stage(confirmation, "live", settings)
    assert pass_record is not None
    config, report = _s3_run(performance)
    problems += [
        f"S3: {item}"
        for item in s3.version_problems(
            {
                "versions": {"b2": config.get("prompt_version"), "b1": config.get("b1_version")},
                "fingerprints": config.get("fingerprints"),
            },
            s2.running_versions("live", 1),
            s2.round_content(settings)["fingerprints"],
        )
    ]
    if (config.get("s2_stage") or {}).get("sha256") != pass_record["sha256"]:
        problems.append("S3 did not run on this confirmation pass")
    ran = json.loads(
        next(iter(confirmation.glob("round-*/manifest.json"))).read_text(encoding="utf-8")
    )["config"]
    commits = {"confirmation": ran.get("commit"), "s3": config.get("commit")}
    harness: set[str] = set()
    for name, commit in commits.items():
        changed = _changed(root, commit, code_commit, *PRODUCT) if commit and code_commit else None
        if changed is None:
            problems.append(f"the files changed since the {name} commit cannot be listed")
            continue
        product = [path for path in changed if not path.startswith(HARNESS)]
        harness |= {path for path in changed if path.startswith(HARNESS)}
        if product:
            problems.append(f"product files changed since the {name} run: {', '.join(product)}")
    evidence = {
        "confirmation": {
            "folder": pass_record["folder"],
            "commit": commits["confirmation"],
            "sha256": pass_record["sha256"],
        },
        "s3": {
            "folder": performance.name,
            "commit": commits["s3"],
            "manifest_sha256": gate._sha(performance / "manifest.json"),
            "performance_sha256": gate._sha(performance / "performance.json"),
        },
        "fingerprints": pass_record["fingerprints"],
        "harness_files_changed_since": sorted(harness),
    }
    targets = report["targets"]
    observed = {
        "p95_automatic_s": targets["p95_automatic_s"]["observed"],
        "mean_cost_micros": targets["mean_cost_per_ticket"]["observed_micros"],
    }
    return evidence, observed, problems


# ---- the record ----------------------------------------------------------------------


def _amount(value: str, name: str) -> Decimal:
    try:
        found = Decimal(value)
    except InvalidOperation as exc:
        raise FreezeRefused(f"{name} is not a number: {value!r}") from exc
    if not found.is_finite():
        raise FreezeRefused(f"{name} is not a number: {value!r}")
    return found


def final_numbers(
    *,
    mwd_success: str,
    mwd_tool_calls: str,
    guardrail_precision: str,
    p95_target_s: str,
    mean_cost_target_usd: str,
    reasons: Mapping[str, str],
) -> tuple[Rules, dict[str, Any], dict[str, str]]:
    """The owner's numbers. Each one that differs from the ADR's needs a written reason,
    and the original stays in the record next to it (ADR 0013 section 9)."""
    provisional = Rules()
    if not 0 < _amount(mwd_success, "the success difference") < 1:
        raise FreezeRefused("the success difference is a share between 0 and 1")
    if _amount(mwd_tool_calls, "the tool-call difference") >= 0:
        raise FreezeRefused("the tool-call difference is below 0")
    if guardrail_precision != "none" and not (
        0 < _amount(guardrail_precision, "the guardrail precision") <= 1
    ):
        raise FreezeRefused("the guardrail precision is a share up to 1, or none")
    if _amount(p95_target_s, "the p95 target") <= 0:
        raise FreezeRefused("the p95 target is above 0")
    if _amount(mean_cost_target_usd, "the mean cost target") <= 0:
        raise FreezeRefused("the mean cost target is above 0")
    rules = replace(
        provisional,
        mwd_success=mwd_success,
        mwd_tool_calls=mwd_tool_calls,
        guardrail_precision=None if guardrail_precision == "none" else guardrail_precision,
    )

    def same(left: str | None, right: str | None) -> bool:
        return left == right or (None not in (left, right) and Decimal(left) == Decimal(right))  # type: ignore[arg-type]

    changed = {
        "mwd_success": same(rules.mwd_success, provisional.mwd_success),
        "mwd_tool_calls": same(rules.mwd_tool_calls, provisional.mwd_tool_calls),
        "guardrail_precision": same(rules.guardrail_precision, provisional.guardrail_precision),
        "p95_target_s": same(p95_target_s, P95_TARGET_S),
        "mean_cost_target_usd": same(mean_cost_target_usd, MEAN_COST_TARGET_USD),
    }
    kept = {name: str(text).strip() for name, text in reasons.items() if str(text).strip()}
    unknown = sorted(set(kept) - set(changed))
    if unknown:
        raise FreezeRefused(f"a reason names no number: {', '.join(unknown)}")
    missing = sorted(name for name, equal in changed.items() if not equal and name not in kept)
    if missing:
        raise FreezeRefused(f"a changed number needs a written reason: {', '.join(missing)}")
    performance = {
        "p95_automatic_s": {"original": P95_TARGET_S, "final": p95_target_s},
        "mean_cost_usd": {"original": MEAN_COST_TARGET_USD, "final": mean_cost_target_usd},
    }
    return rules, performance, kept


def _checked_on(value: str) -> str:
    try:
        found = date.fromisoformat(value)
    except ValueError as exc:
        raise FreezeRefused("the pricing check date is not YYYY-MM-DD") from exc
    if found > utcnow().date():
        raise FreezeRefused("the pricing check date is in the future")
    return found.isoformat()


def assemble(
    *,
    mode: str,
    config: Mapping[str, Any],
    prereg: Mapping[str, Any],
    evidence: Mapping[str, Any] | None,
) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "mode": mode,
        "label": FROZEN_LABEL,
        "h_config": digest(config),
        "h_prereg": digest(prereg),
        "config": dict(config),
        "prereg": dict(prereg),
        "evidence": None if evidence is None else dict(evidence),
    }


def propose(
    *,
    confirmation: Path,
    performance: Path,
    pricing_checked_on: str,
    numbers: Mapping[str, Any],
    settings: Settings | None = None,
    checkout: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The record this checkout would get, and everything that blocks recording it."""
    settings = settings or load_settings()
    git = s1.git_state(checkout)
    blockers = []
    if not git["commit"]:
        blockers.append("there is no commit to freeze")
    elif not git["clean"]:
        blockers.append("the working tree is not clean, so no commit holds what would run")
    if record_path(checkout).exists():
        blockers.append("a freeze is already recorded; it is never rewritten")
    seal = s1.verify(checkout=checkout)
    if seal:
        blockers.append("the seal does not verify: " + "; ".join(seal))
    rules, targets, reasons = final_numbers(**numbers)  # type: ignore[arg-type]
    blockers += precision_problems(rules, checkout)
    evidence, observed, problems = content_proof(
        confirmation, performance, settings, git["commit"], checkout
    )
    for name in targets:
        source = "p95_automatic_s" if name == "p95_automatic_s" else "mean_cost_micros"
        targets[name]["observed_in_s3"] = observed[source]
    config = config_material(settings, git["commit"], _checked_on(pricing_checked_on), checkout)
    prereg = prereg_material(rules, targets, reasons, checkout)
    record = assemble(mode="final", config=config, prereg=prereg, evidence=evidence)
    return record, [*blockers, *problems]


def rehearsal_record(
    settings: Settings, commit: str | None, checkout: Path | None = None
) -> dict[str, Any]:
    """A record for a $0 rehearsal: provisional numbers, held in memory, never final."""
    config = config_material(settings, commit, "rehearsal: not checked", checkout)
    rules, targets, reasons = final_numbers(
        mwd_success=Rules().mwd_success,
        mwd_tool_calls=Rules().mwd_tool_calls,
        guardrail_precision=Rules().guardrail_precision or "none",
        p95_target_s=P95_TARGET_S,
        mean_cost_target_usd=MEAN_COST_TARGET_USD,
        reasons={},
    )
    prereg = prereg_material(rules, targets, reasons, checkout)
    return assemble(mode="rehearsal", config=config, prereg=prereg, evidence=None)


# ---- checking a recorded freeze ------------------------------------------------------


def load(checkout: Path | None = None) -> dict[str, Any]:
    path = record_path(checkout)
    if not path.exists():
        raise FreezeRefused("no freeze is recorded: H_config and H_prereg do not exist yet")
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FreezeRefused(f"{path.name} is unreadable ({type(exc).__name__})") from exc
    wanted = {"format", "mode", "label", "h_config", "h_prereg", "config", "prereg", "evidence"}
    if not isinstance(found, dict) or set(found) != wanted or found["format"] != FORMAT:
        raise FreezeRefused(f"{path.name} is not a freeze record")
    if found["mode"] != "final" or found["label"] != FROZEN_LABEL:
        raise FreezeRefused(f"{path.name} is not the final freeze")
    return found


def _differences(recorded: Any, current: Any, where: str = "") -> list[str]:
    """Paths whose values differ, without their values."""
    if isinstance(recorded, Mapping) and isinstance(current, Mapping):
        return [
            item
            for name in sorted(set(recorded) | set(current))
            for item in _differences(
                recorded.get(name), current.get(name), f"{where}.{name}".lstrip(".")
            )
        ]
    return [] if recorded == current else [where]


def content_problems(
    record: Mapping[str, Any], settings: Settings | None = None, checkout: Path | None = None
) -> list[str]:
    """How the checkout's content differs from the record, whatever the commit."""
    settings = settings or load_settings()
    config, prereg = record["config"], record["prereg"]
    problems = []
    if digest(config) != record["h_config"]:
        problems.append("H_config does not hash the recorded configuration")
    if digest(prereg) != record["h_prereg"]:
        problems.append("H_prereg does not hash the recorded rules")
    if live_models.PROMPT_VERSION != CODE_LABEL:
        problems.append("the prompt label in the source changed")
    current = config_material(
        settings, config.get("code_commit"), config["pricing"]["checked_on"], checkout
    )
    moved = _differences(config, json.loads(canonical(current)))
    if moved:
        problems.append(f"the configuration changed since the freeze: {', '.join(moved)}")
    try:
        rules = Rules(**prereg["rules"])
    except (KeyError, TypeError):
        return [*problems, "the recorded rules are not usable"]
    problems += precision_problems(rules, checkout)
    current = prereg_material(rules, prereg["performance_targets"], prereg["reasons"], checkout)
    moved = _differences(prereg, json.loads(canonical(current)))
    if moved:
        problems.append(f"the preregistered rules changed since the freeze: {', '.join(moved)}")
    return problems


def commit_problems(record: Mapping[str, Any], checkout: Path | None = None) -> list[str]:
    """That the record is committed and HEAD runs the code commit it names."""
    root = checkout or repo_root()
    git = s1.git_state(checkout)
    if not git["commit"] or not git["clean"]:
        return ["the working tree is not clean at a commit"]
    problems = []
    name = "/".join(RECORD)
    if _git(root, "ls-files", "--error-unmatch", "--", name) is None:
        problems.append("the freeze record is not committed")
    code = str(record["config"].get("code_commit"))
    if _git(root, "merge-base", "--is-ancestor", code, "HEAD") is None:
        return [*problems, "the frozen code commit is not in this branch's history"]
    changed = _changed(root, code, "HEAD")
    if changed is None:
        return [*problems, "the changes since the code commit cannot be listed"]
    beyond = [path for path in changed if path not in ALLOWED_AFTER]
    if beyond:
        problems.append(f"files changed after the frozen code commit: {', '.join(beyond)}")
    if name not in changed:
        problems.append("the freeze record is not from a commit after the code commit")
    return problems


def require(settings: Settings | None = None, checkout: Path | None = None) -> dict[str, Any]:
    """The committed freeze, when it matches the running code; otherwise a refusal."""
    record = load(checkout)
    problems = [*commit_problems(record, checkout), *content_problems(record, settings, checkout)]
    if problems:
        raise FreezeRefused("the freeze does not match: " + "; ".join(problems))
    return record


# ---- commands ------------------------------------------------------------------------


def _numbers(args: argparse.Namespace) -> dict[str, Any]:
    reasons = {}
    for item in args.reason or []:
        name, separator, text = item.partition("=")
        if not separator:
            raise FreezeRefused("a reason is written as NAME=TEXT")
        reasons[name.strip()] = text
    return {
        "mwd_success": args.mwd_success,
        "mwd_tool_calls": args.mwd_tool_calls,
        "guardrail_precision": args.guardrail_precision,
        "p95_target_s": args.p95_target_s,
        "mean_cost_target_usd": args.mean_cost_target_usd,
        "reasons": reasons,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.freeze", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    provisional = Rules()
    for name, text in (
        ("dry-run", "print what would be recorded and what blocks it; writes nothing"),
        ("record", "write the record; refuses while anything blocks it"),
    ):
        command = commands.add_parser(name, help=text)
        final = name == "record"  # the owner states every number; nothing is assumed
        command.add_argument("--confirmation", type=Path, required=True)
        command.add_argument("--s3", type=Path, required=True)
        command.add_argument("--pricing-checked", required=True, metavar="YYYY-MM-DD")
        for flag, value in (
            ("--mwd-success", provisional.mwd_success),
            ("--mwd-tool-calls", provisional.mwd_tool_calls),
            ("--guardrail-precision", provisional.guardrail_precision or "none"),
            ("--p95-target-s", P95_TARGET_S),
            ("--mean-cost-target-usd", MEAN_COST_TARGET_USD),
        ):
            command.add_argument(flag, required=final, default=None if final else value)
        command.add_argument("--reason", action="append", metavar="NAME=TEXT")
    commands.add_parser("verify", help="check the recorded freeze against this checkout")
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            record = require()
            print(json.dumps({name: record[name] for name in ("h_config", "h_prereg")}, indent=2))
            return 0
        record, blockers = propose(
            confirmation=args.confirmation,
            performance=args.s3,
            pricing_checked_on=args.pricing_checked,
            numbers=_numbers(args),
        )
        if args.command == "dry-run":
            print(json.dumps({"would_record": record, "blocked_by": blockers}, indent=2))
            return 1 if blockers else 0
        if blockers:
            raise FreezeRefused("nothing was recorded: " + "; ".join(blockers))
        s1._write_json(record_path(), record)
    except s1.StageRefused as exc:
        print(f"Freeze refused: {exc}", file=sys.stderr)
        return 2
    print(f"Recorded {'/'.join(RECORD)}. Commit it alone, then run verify.")
    print(json.dumps({name: record[name] for name in ("h_config", "h_prereg")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
