"""S2: development calibration (ADR 0013 sections 3 and 9; implementation plan M4.5).

S2 runs the development cases only, on the live path, in rounds that share one
stage ledger and one owner-approved cap:

| Round | B2 (live) | B0 (live) | B1 (free) |
| --- | --- | --- | --- |
| 1, first pass | all 40 development cases | 5 policy cases x 3 | 35 non-policy cases |
| 2 and 3, reruns | failed cases the logged change names | none | failed cases a B1 change names |
| confirmation (``confirm.py``) | all 40 again | 5 x 3 again | 35 again |

The confirmation pass takes the place of the last rerun round, runs once, and ends
calibration: no round of this runner starts once the log authorizes it.

At most 135 live executions (40 + 2 x 40 + 15), all at concurrency 1. A rerun
round refuses to start without its entry in the calibration change log
(``calibration.py``): the development case behind the change, the diff or
summary, the version bump, and which failed cases rerun. Only the log is the
owner's review surface.

The stage reserves at the 30-minute cache-write rate, which needs the gate
(``gate.py``): the reviewed live S1 package and the owner's committed sign-off.
There is no 12-hour fallback. A rehearsal runs on the local stand-in at $0 and
records that it was not gated.

Layout of a stage folder: ``manifest.json`` (what every round shares: cap,
model, reservation rate and gate, limits, stop rules, H_test), ``ledger.json``
(the one stage ledger), ``round-<n>/`` (each round's manifest with its commit,
versions, content fingerprints, log entry and schedule; ``results.jsonl``; saved requests; worker
logs) and ``review.json``, the package over every round so far. Slot indexes
run on across rounds, so each slot is one row in the package.

Stop rules are S1's, and the cost-spike rule now applies: three consecutive
executions above three times the S1 p95 stop the stage.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from resolveai.agent.baseline import BaselineWorkflow
from resolveai.agent.live_models import PROMPT_VERSION
from resolveai.agent.pricing import LUNA_CACHE_TTL
from resolveai.clock import utcnow
from resolveai.evaluation.m4 import answers, calibration, fingerprints, gate, s1, stage
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.latency import percentiles
from resolveai.evaluation.m4.stage import StagePlan, StageSlot
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.settings import LiveModelBlocked, Settings, load_settings, repo_root

STAGE = "S2"
PLACEHOLDER_CAP_USD = Decimal("2")  # ADR 0013 section 9
MAX_LIVE_EXECUTIONS = 135
MAX_RERUN_ROUNDS = 2
ROUND_B2_LIMIT = 40
B0_REPETITIONS = 3
DEVELOPMENT_CASES = 40
REHEARSAL_P95_MICROS = s1.PLANNING_HIGH_MICROS  # the cost spike on the stand-in
RESULTS_ROOT = repo_root() / "eval" / "results" / "m4-s2"
PORT = 18216
OPEN = ("unstarted", "started", "interrupted")


# ---- versions -----------------------------------------------------------------------


def running_versions(mode: str, round_number: int) -> dict[str, str]:
    """The B2 (and B0) prompt version and the B1 workflow version a round runs.

    A live round runs the code's versions. A rehearsal cannot change the prompt, so
    its rerun rounds carry a rehearsal label instead; the prompt itself is unchanged.
    """
    b2 = PROMPT_VERSION
    if mode == "rehearsal" and round_number > 1:
        b2 = f"{PROMPT_VERSION}+rehearsal-r{round_number}"
    return {"b2": b2, "b1": BaselineWorkflow.prompt_version}


def rehearsal_exemption(mode: str, round_number: int) -> dict[str, Any] | None:
    """What a rehearsal rerun round is let off, recorded in its manifest.

    Its entry bumps a label over an unchanged prompt. Everything else is still
    checked, and a live round has no exemption: only the stage's mode grants it.
    """
    if mode != "rehearsal" or round_number < 2:
        return None
    return {
        "kinds": ["prompt"],
        "reason": "rehearsal rerun: the version label changes and the prompt does not",
    }


def round_content(settings: Settings) -> dict[str, Any]:
    """The configuration a round runs and the fingerprint of each part it covers."""
    corpus = s1.tree_sha256(s1.CORPUS_ROOT)
    configured = fingerprints.configuration(settings, stage.pinned_limits())
    return {
        "corpus_sha256": corpus,
        "configuration": configured,
        "fingerprints": fingerprints.current(configured, corpus),
    }


def changed_files(before: str | None, after: str | None, checkout: Path | None = None) -> list[str]:
    """Files that differ between two rounds' commits."""
    if before and before == after:
        return []
    if not before or not after:
        raise s1.StageRefused("a round has no recorded commit, so its changed files are unknown")
    try:
        found = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", before, after, "--"],
            cwd=checkout or repo_root(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise s1.StageRefused(
            f"the files changed between {before[:12]} and {after[:12]} cannot be listed"
        ) from exc
    return found.splitlines()


# ---- schedule -----------------------------------------------------------------------


def first_pass(
    records: Mapping[str, CaseRecord], start: int = 0, round_number: int = 1
) -> list[StageSlot]:
    """B2 over every development case, B0 over the policy cases three times, then B1."""
    development = sorted(
        (record for record in records.values() if record.split == "development"),
        key=lambda record: record.case_id,
    )
    if len(development) != DEVELOPMENT_CASES:
        raise s1.StageRefused(f"S2 needs the {DEVELOPMENT_CASES} development cases")
    policy = [record.case_id for record in development if record.category == "policy"]
    other = [record.case_id for record in development if record.category != "policy"]
    planned = [("B2", record.case_id, 1) for record in development]
    planned += [("B0", case, rep) for case in policy for rep in range(1, B0_REPETITIONS + 1)]
    planned += [("B1", case, 1) for case in other]
    return [
        StageSlot(start + offset, arm, case, repetition, round=round_number)
        for offset, (arm, case, repetition) in enumerate(planned)
    ]


def rerun_round(
    entry: Mapping[str, Any], round_number: int, start: int, done: list[dict[str, Any]]
) -> list[StageSlot]:
    """The logged entry's failed cases: B2 first, then B1, each in case order."""
    slots: list[StageSlot] = []
    for arm_name in ("B2", "B1"):
        for case in sorted(entry["rerun"].get(arm_name) or ()):
            repetition = 1 + sum(
                1 for row in done if row["arm"] == arm_name and row["case_id"] == case
            )
            slots.append(StageSlot(start + len(slots), arm_name, case, repetition, round_number))
    return slots


def rerunnable(rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Per arm, cases whose latest result failed: ungraded-unsuccessful or a provider failure.

    A policy answer awaiting its human rating (``passed`` is None) is not failed. B0 is
    descriptive and is not rerun.
    """
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in sorted(rows, key=lambda item: int(item["index"])):
        latest[(row["arm"], row["case_id"])] = row
    found: dict[str, list[str]] = {"B2": [], "B1": []}
    for (arm_name, case), row in sorted(latest.items()):
        if arm_name not in found:
            continue
        if row["status"] == "failed" or (row["status"] == "completed" and row["passed"] is False):
            found[arm_name].append(case)
    return found


def failed_cases(rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Per arm, the cases with any failed execution, B0 included."""
    found: dict[str, set[str]] = {}
    for row in rows:
        failed = row["status"] == "failed" or (
            row["status"] == "completed" and row["passed"] is False
        )
        if failed:
            found.setdefault(row["arm"], set()).add(row["case_id"])
    return {arm: sorted(cases) for arm, cases in sorted(found.items())}


# ---- stage folder -------------------------------------------------------------------


def stage_config(
    *,
    mode: str,
    cap_usd: Decimal,
    gate_record: Mapping[str, Any],
    stand_in: Mapping[str, Any] | None = None,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """What every round of the stage shares; a round never changes it."""
    if mode not in s1.MODES:
        raise s1.StageRefused(f"mode must be one of {s1.MODES}")
    spike = gate_record.get("s1_p95_micros")
    return {
        "stage": STAGE,
        "mode": mode,
        "cap_usd": str(cap_usd),
        "model": s1.MODEL,
        "reasoning_effort": s1.REASONING_EFFORT,
        "cache_ttl_requested": LUNA_CACHE_TTL,
        "reserve_cache_ttl": gate_record["reserve_cache_ttl"],
        "gate": dict(gate_record),
        "limits": stage.pinned_limits(),
        "retrieval_mode": s1.PINNED_RETRIEVAL_MODE,
        "concurrency": 1,
        "max_live_executions": MAX_LIVE_EXECUTIONS,
        "max_rerun_rounds": MAX_RERUN_ROUNDS,
        "b0_repetitions": B0_REPETITIONS,
        "h_test": s1.h_test_recorded(checkout),
        "stop_rules": stage.stop_rules(spike if isinstance(spike, int) else None),
        "stand_in": dict(stand_in) if stand_in is not None else None,
    }


def live_stages(root: Path) -> dict[str, dict[str, Any]]:
    """Folder name -> stage configuration of every live S2 stage under ``root``.

    A folder that holds a ledger or a round but no readable manifest is refused: what
    it spent and ran cannot be told, so nothing may be counted without it.
    """
    found: dict[str, dict[str, Any]] = {}
    for folder in sorted(path for path in root.glob("*") if path.is_dir()):
        manifest = folder / "manifest.json"
        if not manifest.exists():
            if (folder / "ledger.json").exists() or any(folder.glob("round-*")):
                raise s1.StageRefused(f"{folder.name} holds S2 results and no manifest.json")
            continue
        try:
            config = json.loads(manifest.read_text(encoding="utf-8"))["config"]
            mode = config["mode"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise s1.StageRefused(f"{folder.name} has no readable manifest.json") from exc
        if mode not in s1.MODES or config.get("stage") != STAGE:
            raise s1.StageRefused(f"{folder.name} is not an S2 stage folder")
        if mode == "live":
            found[folder.name] = config
    return found


def refuse_after_confirmation(log: Path, root: Path) -> None:
    """No ordinary live round starts or resumes once the confirmation pass is logged."""
    entry = next(
        (item for item in calibration.load_log(log) if calibration.is_confirmation(item)), None
    )
    ran = [name for name, config in live_stages(root).items() if config.get("confirmation")]
    if entry is not None or ran:
        why = f"{entry['id']} logs it" if entry is not None else f"{', '.join(ran)} holds it"
        raise s1.StageRefused(
            f"the confirmation pass is S2's last round ({why}); no other live round runs"
        )


def round_dir(results: Path, number: int) -> Path:
    return results / f"round-{number}"


def rounds_present(results: Path) -> list[int]:
    found = []
    for path in results.glob("round-*"):
        suffix = path.name.removeprefix("round-")
        if path.is_dir() and suffix.isdigit() and (path / "manifest.json").exists():
            found.append(int(suffix))
    return sorted(found)


def round_manifest(results: Path, number: int) -> dict[str, Any]:
    return json.loads((round_dir(results, number) / "manifest.json").read_text(encoding="utf-8"))


def round_rows(results: Path, number: int) -> list[dict[str, Any]]:
    latest = s1.latest_rows(round_dir(results, number) / "results.jsonl")
    return [latest[index] for index in sorted(latest)]


def stage_rows(results: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for number in rounds_present(results):
        rows.extend(round_rows(results, number))
    return sorted(rows, key=lambda row: int(row["index"]))


def round_complete(results: Path, number: int) -> bool:
    config = round_manifest(results, number)["config"]
    rows = {int(row["index"]): row for row in round_rows(results, number)}
    return all(
        int(item["index"]) in rows and rows[int(item["index"])]["status"] not in OPEN
        for item in config["schedule"]
    )


def live_scheduled(results: Path) -> int:
    total = 0
    for number in rounds_present(results):
        schedule = round_manifest(results, number)["config"]["schedule"]
        total += sum(1 for item in schedule if item["kind"] in stage.LIVE_ARMS)
    return total


def plan_round(
    *,
    results: Path,
    base: dict[str, Any],
    records: Mapping[str, CaseRecord],
    log: Path,
    git: Mapping[str, Any],
    round_number: int | None = None,
    settings: Settings | None = None,
) -> StagePlan:
    """The round this invocation runs: the unfinished one, or the next one.

    A rerun round needs the previous round complete, its logged change matching what
    changed since that round, and room within the rerun rounds and the live-execution
    limit. No round starts or resumes once an entry an earlier round ran under changed.
    """
    present = rounds_present(results)
    latest = present[-1] if present else 0
    if round_number is None:
        round_number = latest if latest and not round_complete(results, latest) else latest + 1
    if round_number < 1 or round_number > latest + 1:
        raise s1.StageRefused(f"round {round_number} cannot run; the stage has {latest} round(s)")
    earlier = [row for row in stage_rows(results) if int(row.get("round", 1)) < round_number]
    versions = running_versions(base["mode"], round_number)
    content = round_content(settings or load_settings())
    exemption = rehearsal_exemption(base["mode"], round_number)
    log_record: dict[str, Any] | None = None
    changes: list[str] | None = None
    manifests = {number: round_manifest(results, number)["config"] for number in present}
    for number, config in manifests.items():
        if config.get("mode") != base["mode"]:
            raise s1.StageRefused(f"round {number} is a {config.get('mode')} round")
    if any(config.get("confirmation") for config in manifests.values()):
        raise s1.StageRefused("no round follows the confirmation pass")
    used = [
        config["calibration_log"]["entry"]
        for config in manifests.values()
        if config.get("calibration_log") is not None
    ]
    if used:
        try:
            edited = calibration.rewritten(calibration.load_log(log), used)
        except calibration.LogError as exc:
            raise s1.StageRefused(str(exc)) from exc
        if edited:
            raise s1.StageRefused(
                f"the logged change {', '.join(edited)} changed after its round began"
            )
    if round_number in present:
        saved = manifests[round_number]
        schedule = [stage.slot_from(item) for item in saved["schedule"]]
        log_record = saved.get("calibration_log")
        changes = saved.get("changed_files")
    elif round_number == 1:
        schedule = first_pass(records)
    else:
        if round_number - 1 > MAX_RERUN_ROUNDS:
            raise s1.StageRefused(f"S2 has at most {MAX_RERUN_ROUNDS} rerun rounds")
        if not round_complete(results, round_number - 1):
            raise s1.StageRefused(f"round {round_number - 1} is not complete")
        previous = manifests[round_number - 1]
        try:
            entries = calibration.load_log(log)
            entry = calibration.authorizing_entry(
                entries,
                round_number,
                development=[
                    case for case, record in records.items() if record.split == "development"
                ],
                ran={row["case_id"] for row in earlier},
                failed=rerunnable(earlier),
                previous_versions=previous["versions"],
                versions=versions,
            )
        except calibration.LogError as exc:
            raise s1.StageRefused(str(exc)) from exc
        problems = calibration.content_problems(
            entry,
            earlier=[manifests[number] for number in sorted(manifests)],
            versions=versions,
            fingerprints=content["fingerprints"],
            exempt_kinds=() if exemption is None else exemption["kinds"],
        )
        if problems:
            raise s1.StageRefused(
                f"{entry['id']} does not match what changed since round {round_number - 1}: "
                + "; ".join(problems)
            )
        changes = changed_files(previous.get("commit"), git.get("commit"))
        start = 1 + max((int(row["index"]) for row in earlier), default=-1)
        schedule = rerun_round(entry, round_number, start, earlier)
        b2 = sum(1 for slot in schedule if slot.arm == "B2")
        if b2 > ROUND_B2_LIMIT:
            raise s1.StageRefused(f"a rerun round runs at most {ROUND_B2_LIMIT} B2 cases")
        live = sum(1 for slot in schedule if slot.live)
        if live_scheduled(results) + live > MAX_LIVE_EXECUTIONS:
            raise s1.StageRefused(
                f"S2 runs at most {MAX_LIVE_EXECUTIONS} live executions; "
                f"{live_scheduled(results)} are scheduled and this round adds {live}"
            )
        log_record = {"sha256": calibration.log_sha256(log), "entry": entry}
    config = {
        **base,
        "round": round_number,
        "versions": versions,
        "commit": git.get("commit"),
        "tree_clean": bool(git.get("clean")),
        **content,
        "fingerprint_exemption": exemption,
        "changed_files": changes,
        "calibration_log": log_record,
        "schedule": [slot.as_dict() for slot in schedule],
    }
    spike = base["stop_rules"]["cost_spike"]["s1_p95_micros"]
    return StagePlan(
        stage=STAGE,
        config=config,
        results=round_dir(results, round_number),
        batches=[[slot] for slot in schedule],
        context_rows=earlier,
        spike_p95=spike,
    )


# ---- the package --------------------------------------------------------------------


def serial_lane_latency(
    rows: list[dict[str, Any]], records: Mapping[str, CaseRecord]
) -> dict[str, Any]:
    """The automatic span on serial-lane cases, which S3 reports beside its own.

    Only completed B2 executions with a complete span count, as in S3. The other cases
    are named: a case whose action never reaches a verified outcome has no end to time.
    """
    mine = [
        row
        for row in rows
        if row["arm"] == "B2"
        and row["case_id"] in records
        and records[row["case_id"]].lane == "serial"
    ]
    measured = [
        row
        for row in mine
        if row["status"] == "completed"
        and isinstance(row.get("latency"), dict)
        and row["latency"].get("complete")
    ]
    return {
        "runs": "B2, completed, with a complete span",
        "scheduled": len(mine),
        "not_measured": sorted(row["case_id"] for row in mine if row not in measured),
        **percentiles(row["latency"]["automatic_s"] for row in measured),
    }


def review(
    results: Path,
    base: Mapping[str, Any],
    summary: Mapping[str, Any],
    records: Mapping[str, CaseRecord],
    canaries: tuple[str, ...],
) -> dict[str, Any]:
    """The S2 package over every round so far, or over the confirmation pass alone."""
    confirmation = base.get("confirmation")
    rows = stage_rows(results)
    schedule: list[dict[str, Any]] = []
    evidence: dict[int, dict[str, Any]] = {}
    rounds: list[dict[str, Any]] = []
    before: Mapping[str, str] | None = (
        None if confirmation is None else confirmation["previous"]["fingerprints"]
    )
    for number in rounds_present(results):
        config = round_manifest(results, number)["config"]
        content = config["fingerprints"]
        schedule.extend(config["schedule"])
        mine = round_rows(results, number)
        evidence.update(s1.saved_evidence(round_dir(results, number), mine, canaries))
        log_record = config.get("calibration_log")
        rounds.append(
            {
                "round": number,
                "versions": config["versions"],
                "commit": config["commit"],
                "tree_clean": config["tree_clean"],
                "fingerprints": content,
                "changed_content": None
                if before is None
                else fingerprints.changed(before, content),
                "changed_files": config["changed_files"],
                "fingerprint_exemption": config["fingerprint_exemption"],
                "calibration_entry": None if log_record is None else log_record["entry"]["id"],
                "complete": round_complete(results, number),
                "live_scheduled": sum(1 for item in config["schedule"] if item["kind"] != "B1"),
                "arms": stage.arm_outcomes(mine),
            }
        )
        before = content
    view = {**base, "schedule": schedule}
    spike = base["stop_rules"]["cost_spike"]["s1_p95_micros"]
    package = stage.stage_checks(view, rows, summary, evidence, spike)
    live = base["mode"] == "live"
    passing = package["checks_pass"]
    latest = rounds[-1] if rounds else None
    if not live:
        verdict = (
            "rehearsal checks pass" if passing else "rehearsal checks fail"
        ) + "; a rehearsal is not the S2 result"
    elif not passing:
        verdict = "stopped or incomplete: review the failing checks"
    elif confirmation is not None:
        verdict = "confirmation pass complete; checks pass; calibration has ended"
    else:
        verdict = f"round {latest['round']} complete; checks pass" if latest else "nothing ran"
    live_run = sum(1 for row in rows if row["arm"] != "B1" and row["status"] != "unstarted")
    executions = {
        "live_scheduled": sum(1 for item in schedule if item["kind"] != "B1"),
        "live_run": live_run,
        "limit": MAX_LIVE_EXECUTIONS,
    }
    totals: dict[str, Any] = {}
    if confirmation is not None:
        earlier = confirmation["earlier"]
        executions["live_run_in_s2"] = earlier["live_runs"] + live_run
        totals = {
            "s2_total": {
                "live_runs": executions["live_run_in_s2"],
                "charged_micros": earlier["charged_micros"] + package["cost"]["total_micros"],
                "cap_usd": confirmation["s2_cap_usd"],
                "earlier": earlier,
            },
            "failed": failed_cases(rows),
        }
    return {
        "stage": STAGE,
        "mode": base["mode"],
        "verdict": verdict,
        "checks_pass": passing,
        "checks": package["checks"],
        "cost": package["cost"],
        "executions": executions,
        **totals,
        "rounds": rounds,
        # Nothing follows the confirmation pass; its failures are listed under ``failed``.
        "rerunnable": rerunnable(rows) if confirmation is None else {"B2": [], "B1": []},
        "undecided": sorted(
            {
                f"{row['arm']} {row['case_id']}"
                for row in rows
                if row["status"] == "completed" and row.get("passed") is None
            }
        ),
        "policy_answers": answers.collect(
            rows, [case for case, record in records.items() if record.category == "policy"]
        ),
        "serial_lane_latency": serial_lane_latency(rows, records),
        "gate": dict(base["gate"]),
        "note": (
            "Pass and fail counts are a calibration record on development cases, not a "
            "measured result. Every change behind a rerun is in the calibration log."
        ),
    }


def run_round(
    env: stage.StageEnv,
    plan: StagePlan,
    *,
    results: Path,
    base: dict[str, Any],
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    checkout: Path | None = None,
) -> dict[str, Any]:
    canaries = tuple(sorted(str(label["oracle_canary"]) for label in labels.values()))
    # The plan read the settings; the app that runs the round must have the same ones.
    running = round_content(env.app.state.settings)
    differs = [name for name, value in running.items() if plan.config.get(name) != value]
    if differs:
        raise s1.StageRefused(
            f"the running app differs from the round's manifest: {', '.join(differs)}"
        )

    def finish() -> dict[str, Any]:
        summary = env.ledger.summary()
        s1._write_json(results / "ledger-summary.json", summary)
        report = review(results, base, summary, records, canaries)
        s1._write_json(results / "review.json", report)
        (results / "policy-answers.md").write_text(
            answers.render(
                report["policy_answers"], labels, heading="S2 policy answers for the owner to rate"
            ),
            encoding="utf-8",
        )
        return report

    return stage.drive(
        env,
        plan,
        records=records,
        labels=labels,
        canaries=canaries,
        finish=finish,
        prepare=lambda: stage.seed_baseline(env),
        checkout=checkout,
    )


# ---- commands -----------------------------------------------------------------------


def parse_cap(value: str, s1_p95_micros: int | None) -> Decimal:
    """The owner-approved cap: positive, within the placeholder and the recomputed cap."""
    try:
        cap = Decimal(value)
    except InvalidOperation as exc:
        raise s1.StageRefused(f"not an amount: {value!r}") from exc
    if not cap.is_finite() or cap <= 0:
        raise s1.StageRefused("the cap must be above $0")
    if cap > PLACEHOLDER_CAP_USD:
        raise s1.StageRefused(f"the S2 cap is at most ${PLACEHOLDER_CAP_USD} (ADR 0013)")
    recomputed = s1.later_caps(s1_p95_micros).get(STAGE)
    if recomputed is None:
        raise s1.StageRefused("the S2 cap is recomputed from the S1 p95; none is recorded")
    if cap > Decimal(recomputed["recomputed_usd"]):
        raise s1.StageRefused(
            f"the S2 cap is at most the recomputed ${recomputed['recomputed_usd']} "
            "(executions x max(S1 p95, $0.006) x 1.25)"
        )
    return cap


def open_stage(results: Path, base: dict[str, Any]) -> dict[str, Any]:
    return s1.open_manifest(results, base)


def rehearsal_entry(
    number: int, failed: Mapping[str, list[str]], previous: Mapping[str, str]
) -> dict[str, Any]:
    """A synthetic log entry for a rehearsal rerun round; the prompt does not change."""
    after = running_versions("rehearsal", number + 1)
    return {
        "id": f"c-{number:02d}",
        "date": utcnow().date().isoformat(),
        "kinds": ["prompt"],
        "motivated_by": [failed["B2"][0]],
        "summary": "Rehearsal entry: no prompt changed; this exercises the rerun path.",
        "diff": "none (rehearsal label only)",
        "versions": {"b2": {"from": previous["b2"], "to": after["b2"]}},
        "rerun": {"B2": list(failed["B2"])},
    }


def rehearse(
    env_factory: Callable[[Path], Any],
    *,
    results: Path,
    base: dict[str, Any],
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    git: Mapping[str, Any],
    rounds: int,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """Every round on the stand-in: the first pass, a refused rerun without a logged
    change, then reruns of the failed B2 cases under synthetic entries."""
    log = results / "calibration-log.json"
    if not log.exists():
        s1._write_json(log, {"entries": []})
    open_stage(results, base)
    notes: list[str] = []
    report: dict[str, Any] = {}
    with env_factory(results) as env:
        for number in range(1, rounds + 1):
            if number > 1:
                failed = rerunnable(stage_rows(results))
                if not failed["B2"]:
                    notes.append(f"round {number}: no failed B2 case is left to rerun")
                    break
                entries = calibration.load_log(log)
                if len(entries) < number - 1:
                    try:
                        plan_round(
                            results=results,
                            base=base,
                            records=records,
                            log=log,
                            git=git,
                            round_number=number,
                        )
                    except s1.StageRefused as exc:
                        notes.append(f"round {number} without a logged change refused: {exc}")
                    else:  # pragma: no cover - the refusal is the point
                        raise s1.StageRefused("a rerun round started without a logged change")
                    previous = round_manifest(results, number - 1)["config"]["versions"]
                    raw = json.loads(log.read_text(encoding="utf-8"))
                    raw["entries"].append(rehearsal_entry(number - 1, failed, previous))
                    s1._write_json(log, raw)
            plan = plan_round(
                results=results,
                base=base,
                records=records,
                log=log,
                git=git,
                round_number=number,
            )
            report = run_round(
                env,
                plan,
                results=results,
                base=base,
                records=records,
                labels=labels,
                checkout=checkout,
            )
            if not round_complete(results, number):
                notes.append(
                    f"round {number} stopped: {report['checks']['stage_stops']['reasons']}"
                )
                break
        try:
            plan_round(results=results, base=base, records=records, log=log, git=git)
        except s1.StageRefused as exc:
            notes.append(f"a further round refused: {exc}")
    report["rehearsal_notes"] = notes
    s1._write_json(results / "review.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.s2", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="print the shared configuration and round 1; runs nothing")
    commands.add_parser("log", help="check and print the calibration change log")
    rehearse_cmd = commands.add_parser("rehearse", help="every round on the stand-in ($0)")
    rehearse_cmd.add_argument("--out", type=Path)
    rehearse_cmd.add_argument("--cache", default="30m")
    rehearse_cmd.add_argument("--fail-every", type=int, default=None)
    rehearse_cmd.add_argument("--rounds", type=int, default=1 + MAX_RERUN_ROUNDS)
    rehearse_cmd.add_argument(
        "--s1-p95-micros",
        type=int,
        default=REHEARSAL_P95_MICROS,
        help="the p95 the cost-spike rule uses on the stand-in",
    )
    rehearse_cmd.add_argument(
        "--s1-package", type=Path, help="check the 30-minute gate as a live stage would"
    )
    live = commands.add_parser("live", help="one paid round; needs the owner-approved cap")
    live.add_argument("--approved-cap-usd", required=True)
    live.add_argument("--s1-package", type=Path, required=True)
    live.add_argument("--round", type=int, default=None)
    live.add_argument("--out", type=Path, default=RESULTS_ROOT / "live")
    args = parser.parse_args(argv)
    try:
        records, labels = s1.development_dataset()
        canaries = sorted(str(label["oracle_canary"]) for label in labels.values())
        git = s1.git_state()
        if args.command == "log":
            print(calibration.render(calibration.load_log(calibration.log_path())))
            return 0
        if args.command == "plan":
            base = stage_config(
                mode="live",
                cap_usd=PLACEHOLDER_CAP_USD,
                gate_record={"reserve_cache_ttl": "30m", "basis": "plan only: not checked"},
            )
            print(
                json.dumps(
                    {**base, "round_1": [s.as_dict() for s in first_pass(records)]}, indent=2
                )
            )
            return 0
        if args.command == "rehearse":
            if args.s1_package is not None:
                gate.check(args.s1_package, canaries)
            results = args.out or RESULTS_ROOT / f"rehearsal-{utcnow().strftime('%Y%m%dT%H%M%SZ')}"
            base = stage_config(
                mode="rehearsal",
                cap_usd=PLACEHOLDER_CAP_USD,
                gate_record=gate.rehearsal_gate(args.s1_p95_micros),
                stand_in={"cache": args.cache, "fail_every": args.fail_every},
            )
            stand_in = ResponsesStandIn(cache=args.cache, fail_every=args.fail_every)
            report = rehearse(
                lambda out: stage.local_environment(
                    cap_usd=PLACEHOLDER_CAP_USD,
                    results=out,
                    ledger_path=out / "ledger.json",
                    api_key=STAND_IN_KEY,
                    transport=stand_in,
                    reserve_cache_ttl=base["reserve_cache_ttl"],
                    port=PORT,
                ),
                results=results,
                base=base,
                records=records,
                labels=labels,
                git=git,
                rounds=args.rounds,
            )
        else:
            evidence = gate.check(args.s1_package, canaries)
            cap = parse_cap(args.approved_cap_usd, evidence.s1_p95_micros)
            s1.live_preflight(git)
            refuse_after_confirmation(calibration.log_path(), RESULTS_ROOT)
            key = s1.live_key()
            results = args.out
            base = stage_config(mode="live", cap_usd=cap, gate_record=evidence.as_dict())
            open_stage(results, base)
            plan = plan_round(
                results=results,
                base=base,
                records=records,
                log=calibration.log_path(),
                git=git,
                round_number=args.round,
            )
            with stage.local_environment(
                cap_usd=cap,
                results=plan.results,
                ledger_path=results / "ledger.json",
                api_key=key,
                transport=None,
                reserve_cache_ttl=evidence.reserve_cache_ttl,
                port=PORT,
            ) as env:
                report = run_round(
                    env, plan, results=results, base=base, records=records, labels=labels
                )
    except (s1.StageRefused, LiveModelBlocked, calibration.LogError) as exc:
        print(f"S2 refused: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "results": str(results),
                "verdict": report["verdict"],
                "executions": report["executions"],
                "cost": report["cost"],
                "rerunnable": report["rerunnable"],
                "notes": report.get("rehearsal_notes"),
            },
            indent=2,
        )
    )
    return 0 if report["checks_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
