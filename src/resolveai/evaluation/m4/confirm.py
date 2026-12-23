"""S2's confirmation pass: every development case once more on the final content.

The proposed rule is in ADR 0013 section 9 and ``docs/evaluation/m4/S2.md``. It is
an exception, used once, to "reruns are for failed cases" and "B0 is never rerun":

- The pass takes the place of the last rerun round (round 3) and ends calibration. No
  prompt, B1 or configuration change follows it, whatever it shows; a failure goes to
  the owner. Its log entry is the last one the log can hold.
- It runs B2 over all 40 development cases and B0 over the 5 policy cases three times
  (55 live executions), and B1 over the 35 non-policy cases (free).
- S2's limits stay: at most 135 live executions and the approved cap, for all of S2.
  The earlier live folders are read, counted and hashed, and what they used comes off
  the cap, the execution limit and the unknown-usage limit of this pass. An execution
  counts once it started; unknown usage counts at its full reservation.
- It writes to its own folder, ``eval/results/m4-s2/confirmation/``, and never to an
  earlier one. Its package, and so the serial-lane latency S3 reports, covers this
  pass alone.

It refuses when an earlier folder is missing, when one it does not know is there, when
a confirmation pass already ran, when the last round is incomplete or stopped for
review, or when the logged change is not what changed since that round. A stopped pass
resumes its unstarted slots only, as any S2 round does.

``rehearse`` runs the same plan on the local stand-in at $0: it reads the real earlier
folders and the committed log, and writes to a rehearsal folder.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from resolveai.clock import utcnow
from resolveai.evaluation.m4 import calibration, gate, s1, s2, stage
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.stage import StagePlan
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.settings import LiveModelBlocked, Settings, load_settings

ROUND = 1 + s2.MAX_RERUN_ROUNDS  # the pass takes the last rerun round's place
FOLDER = "confirmation"
# Every live S2 folder before the pass, in order. The last one holds the logged rounds.
EARLIER = ("live", "live-2")
APPROVED_CAP_USD = Decimal("1.0125")  # the owner's cap for all of S2
# What may differ between the last stage's shared configuration and the pass's.
OWN_KEYS = ("mode", "cap_usd", "gate", "stop_rules", "stand_in", "confirmation")


# ---- what S2 already used -----------------------------------------------------------


def digest(folder: Path) -> str:
    """One hash over a stage folder's manifests, rows, ledger and package."""
    files = [
        *folder.glob("*.json"),
        *folder.glob("round-*/manifest.json"),
        *folder.glob("round-*/results.jsonl"),
    ]
    lines = [
        f"{path.relative_to(folder).as_posix()} {hashlib.sha256(path.read_bytes()).hexdigest()}"
        for path in sorted(files)
    ]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def folder_use(folder: Path) -> dict[str, Any]:
    """Live executions and spend of one earlier folder, from its rows and its ledger."""
    try:
        ledger = json.loads((folder / "ledger.json").read_text(encoding="utf-8"))
        entries = ledger["entries"]
        settled = sum(s1.charged(item) for item in entries if item["status"] == "settled")
        unknown = sum(s1.charged(item) for item in entries if item["status"] != "settled")
        totals = (int(ledger["settled_micros"]), int(ledger["unknown_micros"]))
        rows = s2.stage_rows(folder)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise s1.StageRefused(f"{folder.name}: its ledger or rows cannot be read") from exc
    if totals != (settled, unknown):
        raise s1.StageRefused(f"{folder.name}: its ledger's totals do not match its attempts")
    known = {row.get("execution") for row in rows if row.get("execution")}
    if any(item.get("case_execution") not in known for item in entries):
        raise s1.StageRefused(f"{folder.name}: its ledger holds attempts no slot accounts for")
    live = [row for row in rows if row["arm"] in stage.LIVE_ARMS and row["status"] != "unstarted"]
    return {
        "folder": folder.name,
        "rounds": s2.rounds_present(folder),
        "live_runs": len(live),
        "settled_micros": settled,
        "unknown_micros": unknown,
        "sha256": digest(folder),
    }


def earlier_use(root: Path) -> dict[str, Any]:
    """What S2 used before the pass, over exactly the folders it is known to have."""
    found = s2.live_stages(root)
    unexpected = sorted(set(found) - {*EARLIER, FOLDER})
    ran = [name for name in unexpected if found[name].get("confirmation")]
    if ran:
        raise s1.StageRefused(f"a confirmation pass already ran in {ran[0]}; it runs once")
    if unexpected:
        raise s1.StageRefused(
            f"live S2 folders the pass does not count: {', '.join(unexpected)}; "
            "their runs and spend belong to S2's limits"
        )
    missing = [name for name in EARLIER if name not in found]
    if missing:
        raise s1.StageRefused(
            f"earlier live S2 folders are missing: {', '.join(missing)}; "
            "what S2 already used cannot be counted"
        )
    folders = [folder_use(root / name) for name in EARLIER]
    settled = sum(item["settled_micros"] for item in folders)
    unknown = sum(item["unknown_micros"] for item in folders)
    return {
        "folders": folders,
        "live_runs": sum(item["live_runs"] for item in folders),
        "settled_micros": settled,
        "unknown_micros": unknown,
        "charged_micros": settled + unknown,
    }


# ---- the plan -----------------------------------------------------------------------


def stage_config(
    *,
    mode: str,
    approved_cap_usd: Decimal,
    gate_record: Mapping[str, Any],
    root: Path,
    stand_in: Mapping[str, Any] | None = None,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """The pass's shared configuration: S2's, with what earlier folders used taken off."""
    if approved_cap_usd > APPROVED_CAP_USD:
        raise s1.StageRefused(f"the cap for all of S2 is at most ${APPROVED_CAP_USD}")
    used = earlier_use(root)
    left = s1._micros(str(approved_cap_usd)) - used["charged_micros"]
    if left <= 0:
        raise s1.StageRefused("the earlier folders used the whole S2 cap")
    unknown_left = s1.UNKNOWN_STOP_MICROS - used["unknown_micros"]
    if unknown_left <= 0:
        raise s1.StageRefused("the earlier folders used S2's whole unknown-usage limit")
    base = s2.stage_config(
        mode=mode,
        cap_usd=Decimal(left) / 1_000_000,
        gate_record=gate_record,
        stand_in=stand_in,
        checkout=checkout,
    )
    last = root / EARLIER[-1]
    before = json.loads((last / "manifest.json").read_text(encoding="utf-8"))["config"]
    differs = sorted(
        name
        for name in set(before) | set(base)
        if name not in OWN_KEYS and before.get(name) != base.get(name)
    )
    if differs:
        raise s1.StageRefused(f"the pass differs from {last.name} in: {', '.join(differs)}")
    present = s2.rounds_present(last)
    if present != list(range(1, ROUND)):
        raise s1.StageRefused(
            f"the pass follows round {ROUND - 1} of {last.name}, which holds rounds {present}"
        )
    previous = s2.round_manifest(last, ROUND - 1)["config"]
    base["stop_rules"] = {**base["stop_rules"], "unknown_usage_micros": unknown_left}
    base["confirmation"] = {
        "round": ROUND,
        "s2_cap_usd": str(approved_cap_usd),
        "earlier": used,
        "previous": {
            "folder": last.name,
            "round": ROUND - 1,
            "commit": previous["commit"],
            "versions": previous["versions"],
            "fingerprints": previous["fingerprints"],
        },
    }
    return base


def plan(
    *,
    results: Path,
    base: dict[str, Any],
    records: Mapping[str, CaseRecord],
    log: Path,
    git: Mapping[str, Any],
    root: Path,
    settings: Settings | None = None,
) -> StagePlan:
    """The pass, or what is left of a stopped one."""
    if results.resolve() in {(root / name).resolve() for name in EARLIER}:
        raise s1.StageRefused(f"the pass never writes to {results.name}, an earlier folder")
    if base["mode"] == "rehearsal" and results.resolve() == (root / FOLDER).resolve():
        raise s1.StageRefused(f"{FOLDER} is the live pass's folder; a rehearsal needs its own")
    if results.exists() and any(results.iterdir()) and not (results / "manifest.json").exists():
        raise s1.StageRefused(f"{results.name} holds other files; the pass needs its own folder")
    if s2.rounds_present(results) and s2.round_complete(results, ROUND):
        raise s1.StageRefused("the confirmation pass is complete; it runs once")
    last = root / EARLIER[-1]
    manifests = [s2.round_manifest(last, number)["config"] for number in range(1, ROUND)]
    for number in range(1, ROUND):
        if not s2.round_complete(last, number):
            raise s1.StageRefused(f"round {number} of {last.name} is not complete")
    for name in EARLIER:
        for row in s2.stage_rows(root / name):
            reason = str(row.get("stop_reason") or "")
            if any(marker in reason for marker in s1.REVIEW_STOPS):
                raise s1.StageRefused(f"{name} stopped for review ({reason})")
    versions = s2.running_versions("live", ROUND)  # the code's own labels, in a rehearsal too
    content = s2.round_content(settings or load_settings())
    used_entries = [
        config["calibration_log"]["entry"]
        for config in manifests
        if config.get("calibration_log") is not None
    ]
    try:
        entries = calibration.load_log(log)
        edited = calibration.rewritten(entries, used_entries)
        if edited:
            raise calibration.LogError(
                f"the logged change {', '.join(edited)} changed after its round began"
            )
        entry = calibration.authorizing_entry(
            entries,
            ROUND,
            development=[case for case, record in records.items() if record.split == "development"],
            ran={row["case_id"] for row in s2.stage_rows(last)},
            failed={},
            previous_versions=manifests[-1]["versions"],
            versions=versions,
            confirmation=True,
        )
    except calibration.LogError as exc:
        raise s1.StageRefused(str(exc)) from exc
    problems = calibration.content_problems(
        entry, earlier=manifests, versions=versions, fingerprints=content["fingerprints"]
    )
    if problems:
        raise s1.StageRefused(
            f"{entry['id']} does not match what changed since round {ROUND - 1}: "
            + "; ".join(problems)
        )
    schedule = s2.first_pass(records, round_number=ROUND)
    live = sum(1 for slot in schedule if slot.live)
    ran = base["confirmation"]["earlier"]["live_runs"]
    if ran + live > s2.MAX_LIVE_EXECUTIONS:
        raise s1.StageRefused(
            f"S2 runs at most {s2.MAX_LIVE_EXECUTIONS} live executions; "
            f"{ran} ran and the pass adds {live}"
        )
    config = {
        **base,
        "round": ROUND,
        "versions": versions,
        "commit": git.get("commit"),
        "tree_clean": bool(git.get("clean")),
        **content,
        "fingerprint_exemption": None,
        "changed_files": s2.changed_files(manifests[-1].get("commit"), git.get("commit")),
        "calibration_log": {"sha256": calibration.log_sha256(log), "entry": entry},
        "schedule": [slot.as_dict() for slot in schedule],
    }
    return StagePlan(
        stage=s2.STAGE,
        config=config,
        results=s2.round_dir(results, ROUND),
        batches=[[slot] for slot in schedule],
        spike_p95=base["stop_rules"]["cost_spike"]["s1_p95_micros"],
    )


def run(
    env: stage.StageEnv,
    planned: StagePlan,
    *,
    results: Path,
    base: dict[str, Any],
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    checkout: Path | None = None,
) -> dict[str, Any]:
    """Run the pass with the ledger's unknown-usage limit less what S2 already holds."""
    env.ledger.unknown_limit_micros = base["stop_rules"]["unknown_usage_micros"]
    return s2.run_round(
        env,
        planned,
        results=results,
        base=base,
        records=records,
        labels=labels,
        checkout=checkout,
    )


# ---- commands -----------------------------------------------------------------------


def overview(base: Mapping[str, Any], planned: StagePlan) -> dict[str, Any]:
    """What the pass would run and what S2 would have left, before anything runs."""
    arms: dict[str, int] = {}
    for slot in planned.schedule:
        arms[slot.arm] = arms.get(slot.arm, 0) + 1
    live = sum(1 for slot in planned.schedule if slot.live)
    earlier = base["confirmation"]["earlier"]
    return {
        "round": ROUND,
        "calibration_entry": planned.config["calibration_log"]["entry"]["id"],
        "versions": planned.config["versions"],
        "slots": arms,
        "live_runs": {
            "earlier": earlier["live_runs"],
            "pass": live,
            "s2_after": earlier["live_runs"] + live,
            "limit": s2.MAX_LIVE_EXECUTIONS,
        },
        "cap": {
            "s2_usd": base["confirmation"]["s2_cap_usd"],
            "earlier_charged_micros": earlier["charged_micros"],
            "pass_usd": base["cap_usd"],
        },
        "unknown_usage_limit_micros": base["stop_rules"]["unknown_usage_micros"],
        "earlier": earlier["folders"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.confirm", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="check and print what the pass would run; runs nothing")
    rehearse = commands.add_parser("rehearse", help="the whole pass on the stand-in ($0)")
    rehearse.add_argument("--out", type=Path)
    rehearse.add_argument("--cache", default="30m")
    rehearse.add_argument("--fail-every", type=int, default=None)
    rehearse.add_argument("--s1-p95-micros", type=int, default=s2.REHEARSAL_P95_MICROS)
    rehearse.add_argument(
        "--s1-package", type=Path, help="check the 30-minute gate as the live pass would"
    )
    live = commands.add_parser("live", help="the paid pass, once; needs the owner's approval")
    live.add_argument(
        "--approved-cap-usd", required=True, help="the cap for all of S2, earlier spend included"
    )
    live.add_argument("--s1-package", type=Path, required=True)
    args = parser.parse_args(argv)
    root = s2.RESULTS_ROOT
    stand_in: ResponsesStandIn | None = None
    try:
        records, labels = s1.development_dataset()
        canaries = sorted(str(label["oracle_canary"]) for label in labels.values())
        git = s1.git_state()
        if args.command == "live":
            evidence = gate.check(args.s1_package, canaries)
            cap = s2.parse_cap(args.approved_cap_usd, evidence.s1_p95_micros)
            s1.live_preflight(git)
            results, key = root / FOLDER, None
            base = stage_config(
                mode="live", approved_cap_usd=cap, gate_record=evidence.as_dict(), root=root
            )
        elif args.command == "rehearse":
            if args.s1_package is not None:
                gate.check(args.s1_package, canaries)
            results = args.out or root / (
                f"rehearsal-{FOLDER}-{utcnow().strftime('%Y%m%dT%H%M%SZ')}"
            )
            base = stage_config(
                mode="rehearsal",
                approved_cap_usd=APPROVED_CAP_USD,
                gate_record=gate.rehearsal_gate(args.s1_p95_micros),
                root=root,
                stand_in={"cache": args.cache, "fail_every": args.fail_every},
            )
            key = STAND_IN_KEY
            stand_in = ResponsesStandIn(cache=args.cache, fail_every=args.fail_every)
        else:
            results, key = root / FOLDER, None
            base = stage_config(
                mode="live",
                approved_cap_usd=APPROVED_CAP_USD,
                gate_record={"reserve_cache_ttl": "30m", "basis": "plan only: not checked"},
                root=root,
            )
        planned = plan(
            results=results,
            base=base,
            records=records,
            log=calibration.log_path(),
            git=git,
            root=root,
        )
        if args.command == "plan":
            print(json.dumps(overview(base, planned), indent=2))
            return 0
        if key is None:
            key = s1.live_key()
        s2.open_stage(results, base)
        with stage.local_environment(
            cap_usd=Decimal(base["cap_usd"]),
            results=planned.results,
            ledger_path=results / "ledger.json",
            api_key=key,
            transport=stand_in,
            reserve_cache_ttl=base["reserve_cache_ttl"],
            port=s2.PORT,
        ) as env:
            report = run(env, planned, results=results, base=base, records=records, labels=labels)
    except (s1.StageRefused, LiveModelBlocked, calibration.LogError) as exc:
        print(f"S2 confirmation pass refused: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "results": str(results),
                "verdict": report["verdict"],
                "executions": report["executions"],
                "cost": report["cost"],
                "s2_total": report["s2_total"],
                "failed": report["failed"],
                "undecided": report["undecided"],
                "policy_answers_missing": report["policy_answers"]["missing"],
            },
            indent=2,
        )
    )
    return 0 if report["checks_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
