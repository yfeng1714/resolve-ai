"""S3: performance (ADR 0013 section 9; implementation plan M4.5).

100 measured B2 executions: 50 at concurrency 1, then 50 at concurrency 5. Both
lanes cycle through the parallel-lane development cases in one sequence drawn
with the fixed ``S3_SEED``: a seeded order of the cases, repeated, cut at 50, so
each case appears at most twice per concurrency and the two workloads match. At
concurrency 5 the sequence runs in batches of five submitted together. Every
execution, at both concurrencies, runs against one API app, one standing worker
and one simulator, and seeds its own customer, account and ticket.

The latency span is ADR 0013's (``latency.py``): the run request until the run
waits or ends, plus each execute from acceptance through the queue to the
verified outcome and the reply draft. Synthetic human waits are excluded and
reported separately. Per lane and concurrency the package gives p50, p95, p99,
the maximum and the failures, with environment metadata. Serial-lane cases are
not part of this comparison; their latency comes from S2's confirmation pass
(``confirm.py``) alone, because S2's earlier rounds ran other prompts. That folder is
read and checked before anything runs, and the manifest records it with its hash. S3
measures what S2 ended on: it refuses another prompt, B1 or configuration version, and
content that differs under the same version. A live S3 needs the pass's folder.

Targets checked before the freeze: p95 automatic processing at most 60 s, and a
mean cost of at most $0.20 per ticket, reported next to the budget stops and the
success rate. The percentiles cover completed runs; the p95 target also counts
failed runs, so a slow failure cannot help meet it (``latency_target``). A target
is a goal, and a rehearsal's numbers are synthetic.

The stage reserves at the 30-minute rate behind the same gate as S2
(``gate.py``), shares S1's stop rules with the cost-spike rule, and writes
``manifest.json``, ``results.jsonl``, ``ledger.json``, the saved requests and
``performance.json`` under ``eval/results/m4-s3/``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import subprocess
import sys
import time
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from resolveai.agent.baseline import BaselineWorkflow
from resolveai.agent.live_models import PROMPT_VERSION, RESPONSES_URL
from resolveai.agent.pricing import LUNA_CACHE_TTL
from resolveai.clock import utcnow
from resolveai.evaluation.m4 import fingerprints, gate, s1, s2, stage
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.latency import percentiles
from resolveai.evaluation.m4.stage import StagePlan, StageSlot
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.settings import LiveModelBlocked, Settings, load_settings, repo_root

STAGE = "S3"
S3_SEED = 20261213  # fixed before any S3 run
RUNS_PER_CONCURRENCY = 50
CONCURRENCIES = (1, 5)
MAX_PER_CASE = 2
PLACEHOLDER_CAP_USD = Decimal("1")  # ADR 0013 section 9
P95_TARGET_S = 60.0
MEAN_COST_TARGET_MICROS = 200_000  # $0.20 per ticket
WORKER_WARMUP_S = 2.0
REHEARSAL_P95_MICROS = s1.PLANNING_HIGH_MICROS
REHEARSAL_DELAY_MS = 50
RESULTS_ROOT = repo_root() / "eval" / "results" / "m4-s3"
PORT = 18217


# ---- schedule -----------------------------------------------------------------------


def sequence(records: Mapping[str, CaseRecord]) -> list[str]:
    """The parallel-lane development cases in one seeded order, cycled to 50 runs."""
    cases = sorted(
        record.case_id
        for record in records.values()
        if record.split == "development" and record.lane == "parallel"
    )
    if not cases:
        raise s1.StageRefused("S3 needs parallel-lane development cases")
    order = list(cases)
    random.Random(S3_SEED).shuffle(order)
    cycled = (order * (1 + RUNS_PER_CONCURRENCY // len(order)))[:RUNS_PER_CONCURRENCY]
    if max(cycled.count(case) for case in cases) > MAX_PER_CASE:
        raise s1.StageRefused(f"a case would run more than {MAX_PER_CASE} times per concurrency")
    return cycled


def schedule(records: Mapping[str, CaseRecord]) -> list[list[StageSlot]]:
    """Batches: 50 of one at concurrency 1, then 10 of five at concurrency 5."""
    order = sequence(records)
    batches: list[list[StageSlot]] = []
    index = 0
    for concurrency in CONCURRENCIES:
        seen: dict[str, int] = {}
        slots = []
        for case in order:
            seen[case] = seen.get(case, 0) + 1
            slots.append(StageSlot(index, "B2", case, seen[case], 1, concurrency))
            index += 1
        batches += [
            slots[start : start + concurrency] for start in range(0, len(slots), concurrency)
        ]
    return batches


def stage_config(
    *,
    mode: str,
    cap_usd: Decimal,
    gate_record: Mapping[str, Any],
    batches: list[list[StageSlot]],
    git: Mapping[str, Any],
    stand_in: Mapping[str, Any] | None = None,
    s2_stage: Mapping[str, Any] | None = None,
    checkout: Path | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    if mode not in s1.MODES:
        raise s1.StageRefused(f"mode must be one of {s1.MODES}")
    spike = gate_record.get("s1_p95_micros")
    return {
        "stage": STAGE,
        "mode": mode,
        "cap_usd": str(cap_usd),
        "model": s1.MODEL,
        "reasoning_effort": s1.REASONING_EFFORT,
        "prompt_version": PROMPT_VERSION,
        "b1_version": BaselineWorkflow.prompt_version,
        "cache_ttl_requested": LUNA_CACHE_TTL,
        "reserve_cache_ttl": gate_record["reserve_cache_ttl"],
        "gate": dict(gate_record),
        "limits": stage.pinned_limits(),
        "retrieval_mode": s1.PINNED_RETRIEVAL_MODE,
        "concurrencies": list(CONCURRENCIES),
        "topology": "one in-process API app, one standing worker, one simulator",
        "seed": S3_SEED,
        "h_test": s1.h_test_recorded(checkout),
        **s2.round_content(settings or load_settings()),
        "commit": git.get("commit"),
        "tree_clean": bool(git.get("clean")),
        "stop_rules": stage.stop_rules(spike if isinstance(spike, int) else None),
        "targets": {"p95_automatic_s": P95_TARGET_S, "mean_cost_micros": MEAN_COST_TARGET_MICROS},
        "stand_in": dict(stand_in) if stand_in is not None else None,
        "s2_stage": dict(s2_stage) if s2_stage is not None else None,
        "batches": [[slot.index for slot in batch] for batch in batches],
        "schedule": [slot.as_dict() for batch in batches for slot in batch],
    }


def plan(results: Path, config: dict[str, Any]) -> StagePlan:
    slots = {item["index"]: stage.slot_from(item) for item in config["schedule"]}
    batches = [[slots[index] for index in batch] for batch in config["batches"]]
    spike = config["stop_rules"]["cost_spike"]["s1_p95_micros"]
    return StagePlan(stage=STAGE, config=config, results=results, batches=batches, spike_p95=spike)


# ---- the package --------------------------------------------------------------------


def _succeeded(row: Mapping[str, Any]) -> bool:
    """Only a completed execution whose grade passed counts as a success."""
    return row["status"] == "completed" and row.get("passed") is True


def lane_report(rows: list[dict[str, Any]], concurrency: int) -> dict[str, Any]:
    """Latency, failures, success and cost for one concurrency."""
    mine = [row for row in rows if int(row.get("concurrency", 1)) == concurrency]
    ran = [row for row in mine if row["status"] in ("completed", "failed")]
    measured = [
        row
        for row in ran
        if row["status"] == "completed"
        and isinstance(row.get("latency"), dict)
        and row["latency"].get("complete")
    ]
    statuses: dict[str, int] = {}
    for row in mine:
        statuses[row["status"]] = statuses.get(row["status"], 0) + 1
    succeeded = sum(1 for row in mine if _succeeded(row))
    charged = sum(int(row.get("charged_micros") or 0) for row in ran)
    tickets = sorted(str(row.get("ticket_id")) for row in mine if row.get("ticket_id"))
    return {
        "scheduled": len(mine),
        "measured": len(measured),
        "percentiles_cover": "completed runs with a complete span",
        "automatic": percentiles(row["latency"]["automatic_s"] for row in measured),
        "human_waits": percentiles(row["latency"]["human_wait_s"] for row in measured),
        "failures": {
            "statuses": {key: value for key, value in statuses.items() if key != "completed"},
            "unsuccessful": sum(
                1 for row in mine if row["status"] == "completed" and row.get("passed") is False
            ),
            "undecided": sum(
                1 for row in mine if row["status"] == "completed" and row.get("passed") is None
            ),
            "latency_incomplete": len(ran) - len(measured),
            "budget_stops": sum(
                1 for row in mine if row.get("run_error_code") == "budget_exhausted"
            ),
        },
        "success_rate": round(succeeded / len(mine), 4) if mine else None,
        "cost": {
            "executions": len(ran),
            "total_micros": charged,
            "mean_micros_per_ticket": round(charged / len(ran)) if ran else None,
        },
        "disjoint_tickets": len(tickets) == len(set(tickets)),
    }


def latency_target(rows: list[dict[str, Any]], scheduled: int) -> dict[str, Any]:
    """The p95 target for one lane, over every scheduled run.

    A completed or failed run counts with its span when that is complete. An open span
    (an execute that never reached a verified outcome) counts as over the target. Any
    other run has no usable time: not started, interrupted, a harness error, or no
    span. The lane is then not assessed, because its p95 is unknown.
    """
    seconds: list[float] = []
    open_spans = failed = 0
    for row in rows:
        latency = row.get("latency")
        if row["status"] not in ("completed", "failed") or not isinstance(latency, dict):
            continue
        if latency.get("open_spans"):
            open_spans += 1
        elif latency.get("complete"):
            seconds.append(float(latency["automatic_s"]))
        else:
            continue
        failed += row["status"] == "failed"
    counted = len(seconds) + open_spans
    unmeasured = max(scheduled, len(rows)) - counted
    p95 = percentiles([*seconds, *[math.inf] * open_spans])["p95_s"]
    assessed = counted > 0 and unmeasured == 0
    return {
        "counted": counted,
        "failed_counted": failed,
        "open_spans": open_spans,
        "unmeasured": unmeasured,
        # JSON has no infinity: the p95 run itself never finished.
        "p95_s": None if p95 == math.inf else p95,
        "p95_is_open_span": p95 == math.inf,
        "met": p95 <= P95_TARGET_S if assessed else None,
    }


def _status(met: bool | None) -> str:
    return {True: "met", False: "missed", None: "not assessed"}[met]


def targets(rows: list[dict[str, Any]], scheduled: Mapping[int, int]) -> dict[str, Any]:
    """Each target's verdict over the runs ``scheduled`` per concurrency.

    ``met`` is None when a target is not assessed. A lane that missed settles the p95
    target even when the other lane is not assessed.
    """
    lanes = {
        f"c{level}": latency_target(
            [row for row in rows if int(row.get("concurrency", 1)) == level], count
        )
        for level, count in scheduled.items()
    }
    verdicts = [lane["met"] for lane in lanes.values()]
    p95_met = False if False in verdicts else None if None in verdicts or not verdicts else True
    ran = [row for row in rows if row["status"] in ("completed", "failed")]
    charged = sum(int(row.get("charged_micros") or 0) for row in ran)
    mean = round(charged / len(ran)) if ran else None
    succeeded = sum(1 for row in rows if _succeeded(row))
    total = sum(scheduled.values())
    cost_met = mean <= MEAN_COST_TARGET_MICROS if mean is not None and len(ran) >= total else None
    return {
        "p95_automatic_s": {
            "target": P95_TARGET_S,
            "covers": "completed and failed runs; an open span counts as over the target",
            "observed": {name: lane["p95_s"] for name, lane in lanes.items()},
            "lanes": {
                name: {**lane, "status": _status(lane["met"])} for name, lane in lanes.items()
            },
            "met": p95_met,
            "status": _status(p95_met),
        },
        "mean_cost_per_ticket": {
            "target_micros": MEAN_COST_TARGET_MICROS,
            "observed_micros": mean,
            "executions": len(ran),
            "met": cost_met,
            "status": _status(cost_met),
            "budget_stops": sum(
                1 for row in rows if row.get("run_error_code") == "budget_exhausted"
            ),
            "success_rate": round(succeeded / total, 4) if total else None,
            "note": (
                "The $0.10 ticket limit stops a ticket before it can exceed it, so this "
                "target is never evidence of efficiency on its own."
            ),
        },
    }


def version_problems(
    pinned: Mapping[str, Any], versions: Mapping[str, str], content: Mapping[str, str]
) -> list[str]:
    """How the code S3 would run differs from what the confirmation pass ran."""
    ran = pinned.get("versions") or {}
    problems = [
        f"{name} is {versions[key]!r}, S2 ended on {ran.get(key)!r}"
        for key, name in (("b2", "the prompt version"), ("b1", "the B1 version"))
        if ran.get(key) != versions[key]
    ]
    moved = fingerprints.changed(pinned.get("fingerprints") or {}, content)
    if moved:
        problems.append(f"{', '.join(moved)} changed since the confirmation pass")
    return problems


def read_s2_stage(
    folder: Path | None, mode: str, settings: Settings | None = None
) -> dict[str, Any] | None:
    """S2's confirmation pass, read and checked before S3 runs anything.

    It gives the serial-lane latency, and the versions and content S3 must share. The
    record goes into S3's manifest, so the package never reads the folder again and a
    resume refuses if it changed. The hash covers S2's manifests, rows and packages.
    """
    if folder is None:
        if mode == "live":
            raise s1.StageRefused(
                "a live S3 needs --s2-stage, the confirmation pass whose prompt it measures"
            )
        return None
    folder = folder.resolve()

    def load(name: str) -> dict[str, Any]:
        try:
            found = json.loads((folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise s1.StageRefused(
                f"the S2 stage folder {folder.name} has no readable {name}"
            ) from exc
        if not isinstance(found, dict):
            raise s1.StageRefused(f"the S2 stage folder's {name} is not a JSON object")
        return found

    report = load("review.json")
    config = load("manifest.json").get("config")
    pinned = config if isinstance(config, dict) else {}
    if report.get("stage") != "S2" or pinned.get("stage") != "S2":
        raise s1.StageRefused(f"{folder.name} is not an S2 stage folder")
    if report.get("mode") not in s1.MODES or report["mode"] != pinned.get("mode"):
        raise s1.StageRefused(f"{folder.name}: its review and manifest disagree on the mode")
    if mode == "live" and report["mode"] != "live":
        raise s1.StageRefused(f"a live S3 cannot take its serial lane from a {report['mode']} S2")
    confirmation = pinned.get("confirmation")
    if not isinstance(confirmation, dict):
        raise s1.StageRefused(
            f"{folder.name} is not S2's confirmation pass; its rounds may mix prompt versions"
        )
    if report.get("checks_pass") is not True:
        raise s1.StageRefused(
            f"{folder.name}: the confirmation pass is incomplete or its checks fail"
        )
    ran = load(f"round-{confirmation.get('round')}/manifest.json").get("config")
    ran = ran if isinstance(ran, dict) else {}
    problems = version_problems(
        ran,
        s2.running_versions("live", 1),
        s2.round_content(settings or load_settings())["fingerprints"],
    )
    if problems:
        raise s1.StageRefused("S3 runs only what S2 ended on: " + "; ".join(problems))
    latency = report.get("serial_lane_latency")
    names = ("p50_s", "p95_s", "p99_s", "max_s")

    def number(value: Any) -> bool:
        return isinstance(value, int | float) and not isinstance(value, bool)

    if (
        not isinstance(latency, dict)
        or not isinstance(latency.get("n"), int)
        or not all(number(latency.get(name)) if latency["n"] else name in latency for name in names)
    ):
        raise s1.StageRefused(f"{folder.name}: review.json has no serial-lane latency")
    files = [
        folder / "manifest.json",
        folder / "review.json",
        *folder.glob("ledger-summary.json"),
        *folder.glob("round-*/manifest.json"),
        *folder.glob("round-*/results.jsonl"),
    ]
    lines = [
        f"{path.relative_to(folder).as_posix()} {hashlib.sha256(path.read_bytes()).hexdigest()}"
        for path in sorted(files)
    ]
    return {
        "folder": folder.name,
        "mode": report["mode"],
        "verdict": report.get("verdict"),
        "files": len(files),
        "sha256": hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest(),
        "versions": ran["versions"],
        "fingerprints": ran["fingerprints"],
        "serial_lane_latency": latency,
    }


def serial_lane(s2_stage: Mapping[str, Any] | None) -> dict[str, Any]:
    """The package's serial lane, from the record in the manifest."""
    if s2_stage is None:
        return {"from": "not provided: pass the folder of S2's confirmation pass"}
    return {
        **s2_stage["serial_lane_latency"],
        "from": f"S2 {s2_stage['mode']} confirmation pass {s2_stage['folder']}",
        "versions": s2_stage["versions"],
        "s2_verdict": s2_stage["verdict"],
    }


def environment(env: Any, mode: str, commit: str | None) -> dict[str, Any]:
    """Machine and software versions; no host name or user name."""

    def run(*command: str) -> str | None:
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() or None

    memory = run("sysctl", "-n", "hw.memsize")
    database: dict[str, Any] = {"postgresql": None, "pgvector": None}
    try:
        with env.harness.oracle.connect() as connection:
            database["postgresql"] = connection.execute(text("SHOW server_version")).scalar()
            database["pgvector"] = connection.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            ).scalar()
    except SQLAlchemyError as exc:
        database["error"] = type(exc).__name__
    return {
        "machine": platform.machine(),
        "model": run("sysctl", "-n", "hw.model"),
        "os": platform.platform(),
        "cpu": run("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor() or None,
        "cpu_count": os.cpu_count(),
        "memory_bytes": int(memory) if memory and memory.isdigit() else None,
        "python": platform.python_version(),
        "node": run("node", "--version"),
        **database,
        "provider_endpoint": RESPONSES_URL if mode == "live" else "local stand-in (no network)",
        "date": utcnow().isoformat(),
        "commit": commit,
    }


def performance(
    config: Mapping[str, Any],
    rows: list[dict[str, Any]],
    summary: Mapping[str, Any],
    evidence: Mapping[int, Mapping[str, Any]],
    environment_record: Mapping[str, Any],
) -> dict[str, Any]:
    spike = config["stop_rules"]["cost_spike"]["s1_p95_micros"]
    package = stage.stage_checks(config, rows, summary, evidence, spike)
    lanes = {f"c{level}": lane_report(rows, level) for level in CONCURRENCIES}
    scheduled = dict.fromkeys(CONCURRENCIES, 0)
    for item in config["schedule"]:
        scheduled[item["concurrency"]] += 1
    live = config["mode"] == "live"
    passing = package["checks_pass"]
    if live:
        verdict = "complete; checks pass" if passing else "stopped or incomplete: review the checks"
    else:
        verdict = (
            "rehearsal checks pass" if passing else "rehearsal checks fail"
        ) + "; a rehearsal is not the S3 result"
    return {
        "stage": STAGE,
        "mode": config["mode"],
        "verdict": verdict,
        "checks_pass": passing,
        "checks": package["checks"],
        "cost": package["cost"],
        "lanes": {"parallel": lanes},
        "serial_lane": serial_lane(config["s2_stage"]),
        "targets": targets(rows, scheduled),
        "environment": dict(environment_record),
        "gate": dict(config["gate"]),
        "note": (
            "Targets are goals; observed values are reported with their gaps. "
            "Synthetic human waits are excluded from the automatic span."
        ),
    }


def run_stage(
    env: stage.StageEnv,
    *,
    config: dict[str, Any],
    results: Path,
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    checkout: Path | None = None,
) -> dict[str, Any]:
    canaries = tuple(sorted(str(label["oracle_canary"]) for label in labels.values()))
    stage_plan = plan(results, config)
    # The manifest read the local settings; the app that runs the stage must match them.
    running = s2.round_content(env.app.state.settings)
    differs = [name for name, value in running.items() if config.get(name) != value]
    if differs:
        raise s1.StageRefused(f"the running app differs from the manifest: {', '.join(differs)}")

    def prepare() -> None:
        stage.seed_baseline(env)
        env.standing.start()
        time.sleep(WORKER_WARMUP_S)

    def finish() -> dict[str, Any]:
        summary = env.ledger.summary()
        latest = s1.latest_rows(results / "results.jsonl")
        rows = [latest[index] for index in sorted(latest)]
        evidence = s1.saved_evidence(results, rows, canaries)
        report = performance(
            config,
            rows,
            summary,
            evidence,
            environment(env, config["mode"], config["commit"]),
        )
        s1._write_json(results / "ledger-summary.json", summary)
        s1._write_json(results / "performance.json", report)
        return report

    return stage.drive(
        env,
        stage_plan,
        records=records,
        labels=labels,
        canaries=canaries,
        finish=finish,
        prepare=prepare,
        checkout=checkout,
    )


# ---- commands -----------------------------------------------------------------------


def parse_cap(value: str, s1_p95_micros: int | None) -> Decimal:
    try:
        cap = Decimal(value)
    except InvalidOperation as exc:
        raise s1.StageRefused(f"not an amount: {value!r}") from exc
    if not cap.is_finite() or cap <= 0:
        raise s1.StageRefused("the cap must be above $0")
    if cap > PLACEHOLDER_CAP_USD:
        raise s1.StageRefused(f"the S3 cap is at most ${PLACEHOLDER_CAP_USD} (ADR 0013)")
    recomputed = s1.later_caps(s1_p95_micros).get(STAGE)
    if recomputed is None:
        raise s1.StageRefused("the S3 cap is recomputed from the S1 p95; none is recorded")
    if cap > Decimal(recomputed["recomputed_usd"]):
        raise s1.StageRefused(
            f"the S3 cap is at most the recomputed ${recomputed['recomputed_usd']} "
            "(executions x max(S1 p95, $0.006) x 1.25)"
        )
    return cap


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.s3", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="print the sequence and configuration; runs nothing")
    rehearse = commands.add_parser("rehearse", help="both concurrencies on the stand-in ($0)")
    rehearse.add_argument("--out", type=Path)
    rehearse.add_argument("--cache", default="30m")
    rehearse.add_argument("--fail-every", type=int, default=None)
    rehearse.add_argument("--s1-p95-micros", type=int, default=REHEARSAL_P95_MICROS)
    rehearse.add_argument("--s1-package", type=Path)
    rehearse.add_argument("--s2-stage", type=Path)
    rehearse.add_argument(
        "--delay-ms",
        type=int,
        default=REHEARSAL_DELAY_MS,
        help="how long the stand-in takes per request, so concurrent runs overlap in it",
    )
    live = commands.add_parser("live", help="the paid S3 run; needs the owner-approved cap")
    live.add_argument("--approved-cap-usd", required=True)
    live.add_argument("--s1-package", type=Path, required=True)
    live.add_argument("--s2-stage", type=Path, help="S2's confirmation pass; required")
    live.add_argument("--out", type=Path, default=RESULTS_ROOT / "live")
    args = parser.parse_args(argv)
    try:
        records, labels = s1.development_dataset()
        canaries = sorted(str(label["oracle_canary"]) for label in labels.values())
        batches = schedule(records)
        git = s1.git_state()
        if args.command == "plan":
            config = stage_config(
                mode="live",
                cap_usd=PLACEHOLDER_CAP_USD,
                gate_record={"reserve_cache_ttl": "30m", "basis": "plan only: not checked"},
                batches=batches,
                git=git,
            )
            print(json.dumps(config, indent=2))
            return 0
        if args.command == "rehearse":
            if args.s1_package is not None:
                gate.check(args.s1_package, canaries)
            results = args.out or RESULTS_ROOT / f"rehearsal-{utcnow().strftime('%Y%m%dT%H%M%SZ')}"
            cap = PLACEHOLDER_CAP_USD
            config = stage_config(
                mode="rehearsal",
                cap_usd=cap,
                gate_record=gate.rehearsal_gate(args.s1_p95_micros),
                batches=batches,
                git=git,
                stand_in={
                    "cache": args.cache,
                    "fail_every": args.fail_every,
                    "delay_ms": args.delay_ms,
                },
                s2_stage=read_s2_stage(args.s2_stage, "rehearsal"),
            )
            key = STAND_IN_KEY
            transport = ResponsesStandIn(
                cache=args.cache, fail_every=args.fail_every, delay_s=args.delay_ms / 1000
            )
        else:
            evidence = gate.check(args.s1_package, canaries)
            cap = parse_cap(args.approved_cap_usd, evidence.s1_p95_micros)
            s1.live_preflight(git)
            s2_stage = read_s2_stage(args.s2_stage, "live")
            key = s1.live_key()
            results = args.out
            config = stage_config(
                mode="live",
                cap_usd=cap,
                gate_record=evidence.as_dict(),
                batches=batches,
                git=git,
                s2_stage=s2_stage,
            )
            transport = None
        s1.open_manifest(results, config)
        with stage.local_environment(
            cap_usd=cap,
            results=results,
            ledger_path=results / "ledger.json",
            api_key=key,
            transport=transport,
            reserve_cache_ttl=config["reserve_cache_ttl"],
            port=PORT,
            standing_worker=True,
        ) as env:
            report = run_stage(
                env,
                config=config,
                results=results,
                records=records,
                labels=labels,
            )
        if transport is not None:
            report["stand_in"] = {
                **config["stand_in"],
                "most_requests_at_once": transport.most_at_once,
            }
            s1._write_json(results / "performance.json", report)
    except (s1.StageRefused, LiveModelBlocked) as exc:
        print(f"S3 refused: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "results": str(results),
                "verdict": report["verdict"],
                "lanes": report["lanes"],
                "targets": report["targets"],
                "cost": report["cost"],
            },
            indent=2,
        )
    )
    return 0 if report["checks_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
