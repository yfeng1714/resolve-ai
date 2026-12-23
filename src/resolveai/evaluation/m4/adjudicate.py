"""Results under adjudicated labels, beside the original ones (ADR 0013 section 6).

``docs/evaluation/m4/adjudications.jsonl`` is the append-only log: one owner decision per
line, with the change, the evidence and the reason. The sealed labels are never edited. The
adjudicated dataset version is the sealed set plus this log, and each entry holds the hash
of the label before and after its change.

Nothing is rerun. The re-grade starts from the mismatches the frozen grader saved in each
trace and supports one kind of change: an action's ``proposal_count``, which only the
``outcome`` criterion reads. Any other change is refused. Before it applies the log, it
must reproduce the saved original analysis from the saved rows. The original rows and
``analysis.json`` stay as they are; the output goes to ``adjudicated/`` beside them.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from resolveai.evaluation.m4 import freeze, frozen, s1, s4, scoring
from resolveai.settings import repo_root

LOG = ("docs", "evaluation", "m4", "adjudications.jsonl")
FIELD = "proposal_count"


def read_log(path: Path) -> list[dict[str, Any]]:
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    cases = [entry["case_id"] for entry in entries]
    if not entries or len(set(cases)) != len(cases):
        raise s1.StageRefused("the log needs exactly one entry per adjudicated case")
    return entries


def adjudicated_label(label: Mapping[str, Any], entry: Mapping[str, Any]) -> dict[str, Any]:
    """The label with the logged change, checked against both logged hashes."""
    case = entry["case_id"]
    if freeze.digest(label) != entry["original_label_sha256"]:
        raise s1.StageRefused(f"{case}: the sealed label is not the one that was adjudicated")
    change = entry["change"]
    if change["field"] != FIELD or label.get("policy_slots") or len(label["allowed_outcomes"]) != 1:
        raise s1.StageRefused(f"{case}: only {FIELD} on a single allowed outcome is supported")
    changed = copy.deepcopy(dict(label))
    found = [
        action
        for action in changed["allowed_outcomes"][0]["actions"]
        if (action["type"], action["target"]) == (change["type"], change["target"])
    ]
    if len(found) != 1 or found[0][FIELD] != change["from"]:
        raise s1.StageRefused(f"{case}: the logged change does not fit the label")
    found[0][FIELD] = change["to"]
    if freeze.digest(changed) != entry["adjudicated_label_sha256"]:
        raise s1.StageRefused(f"{case}: the changed label does not match the logged hash")
    return changed


def regrade(
    row: Mapping[str, Any], criteria: list[Mapping[str, Any]], change: Mapping[str, Any]
) -> dict[str, Any]:
    """The row under the changed count. Every other mismatch and criterion stays."""
    statuses = {item["name"]: item["status"] for item in criteria}
    if row["failed"] != [name for name, status in statuses.items() if status == "fail"]:
        raise s1.StageRefused(f"slot {row['index']}: the row and its trace disagree")
    if statuses.get("outcome") not in ("pass", "fail"):
        return dict(row)
    detail = next(item["detail"] for item in criteria if item["name"] == "outcome")
    prefix = f"{change['type']} {change['target']}: "
    count = re.compile(rf"{re.escape(prefix)}(\d+) live proposals")
    seen, problems = change["from"], []
    for problem in detail.split("; ") if detail else []:
        match = count.fullmatch(problem)
        if match:
            seen = int(match.group(1))
        else:
            problems.append(problem)
    if seen != change["to"]:
        problems.append(f"{prefix}{seen} live proposals")
    statuses["outcome"] = "fail" if problems else "pass"
    failed = [name for name, status in statuses.items() if status == "fail"]
    unassessed = [name for name, status in statuses.items() if status == "not_assessed"]
    held = row["quiesced"] is not True or any(name.startswith("citations:") for name in unassessed)
    passed = False if failed else None if held else True
    return {
        **row,
        "failed": failed,
        "matched_outcome": None if problems else 0,
        "passed": passed,
        "success": passed,
        "oracle_pass": not failed and not unassessed,
    }


def adjudicate(
    results: Path, frozen_directory: Path, *, log: Path | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The analysis under the adjudicated labels, and each slot whose result moved."""
    entries = {item["case_id"]: item for item in read_log(log or repo_root().joinpath(*LOG))}
    config, cases, rows, record, _complete = s4._finished_stage(results, final=False, checkout=None)
    sealed = frozen.load(frozen_directory, frozen.committed_manifest())
    if sealed.h_test != config["h_test"]:
        raise s1.StageRefused("this stage did not run on these labels")
    for case, entry in entries.items():
        adjudicated_label(sealed.labels[case], entry)
        if entry["dataset_version"]["from"] != sealed.dataset_version:
            raise s1.StageRefused(f"{case}: the log starts from another dataset version")
    policy, rated = s4._policy(results, rows)

    def analyse(found: list[dict[str, Any]]) -> dict[str, Any]:
        return scoring.analyse(
            cases,
            found,
            scoring.Rules(**record["prereg"]["rules"]),
            drawn=config["ablation"],
            sample=config["b1_replay_sample"],
            ratings=rated,
        )

    saved = json.loads((results / "analysis.json").read_text(encoding="utf-8"))
    original = json.loads(json.dumps(analyse(rows)))
    if any(saved.get(name) != value for name, value in original.items()):
        raise s1.StageRefused("the saved original analysis could not be reproduced")
    moved, changes = [], []
    for row in rows:
        entry = entries.get(row["case_id"])
        if entry is None or row["status"] != "completed" or row.get("exclusion"):
            moved.append(row)
            continue
        trace = results / "traces" / f"{row['index']:03d}-{row['case_id']}.json"
        criteria = json.loads(trace.read_text(encoding="utf-8"))["criteria"]
        new = regrade(row, criteria, entry["change"])
        moved.append(new)
        changes.append(
            {
                **{name: row[name] for name in ("index", "case_id", "arm", "repetition")},
                "original": row["passed"],
                "adjudicated": new["passed"],
                "still_failed": new["failed"],
            }
        )
    versions = {entry["dataset_version"]["to"] for entry in entries.values()}
    if len(versions) != 1:
        raise s1.StageRefused("the log must end at one dataset version")
    report = {
        "stage": config["stage"],
        "labels": "adjudicated",
        "dataset_version": versions.pop(),
        "adjudicated_cases": sorted(entries),
        **{name: config[name] for name in ("h_test", "h_config", "h_prereg")},
        **analyse(moved),
        "policy": policy,
    }
    return report, changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True, help="the sealed frozen directory")
    args = parser.parse_args(argv)
    try:
        report, changes = adjudicate(args.results, args.frozen)
    except s1.StageRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    target = args.results / "adjudicated"
    target.mkdir(exist_ok=True)
    s1._write_json(target / "analysis.json", report)
    s1._write_json(target / "changes.json", changes)
    print(json.dumps({"results": str(target), "changes": changes}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
