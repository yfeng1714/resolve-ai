"""A trial of the model rater on development answers, before the freeze (ADR 0013 section 7).

``build`` puts the 20 policy answers of S2's confirmation pass into the folder a model rater
gets in S4: the same instructions, the same rubric and sheet, neutral numbers, no arm or
case. ``check`` reads the filled sheet with S4's rules and compares it, slot by slot, with
the ratings the owner accepted for the same answers.

That comparison is weak evidence. Claude suggested the ratings the owner accepted, so
agreement may only show one model agreeing with another. The trial shows whether the
instructions can be followed and the file imported. It decides nothing in S4.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from resolveai.clock import utcnow
from resolveai.evaluation.m4 import freeze, ratings, s1, s4
from resolveai.settings import repo_root

KIND = "human-model trial on development answers"
LIMITS = (
    "The owner accepted ratings that Claude had suggested for these answers, so agreement here"
    " is weak evidence.",
    "Development answers, one model, one trial. It is a calibration record, not a result.",
)


def key_path(target: Path) -> Path:
    """Beside the model's folder, never in it."""
    return target.with_name(f"{target.name}-key.json")


def build(confirmation: Path, target: Path, checkout: Path | None = None) -> dict[str, Any]:
    """The model's folder, and the key that stays outside it."""
    try:
        package = json.loads((confirmation / "review.json").read_text(encoding="utf-8"))
        answers = package["policy_answers"]["answers"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise s1.StageRefused(f"{confirmation.name} has no policy answers") from exc
    if target.exists() or key_path(target).exists():
        raise s1.StageRefused(f"{target.name} exists; a trial gets a new folder")
    s4.ignored_folder(target, checkout)
    records, labels = s1.development_dataset(checkout)
    tenants = {records[item["case_id"]].tenant for item in answers}
    passages = {tenant: ratings.authorized_passages(tenant, utcnow()) for tenant in tenants}
    rows = [
        {
            **{name: item[name] for name in ("index", "arm", "case_id", "repetition")},
            "status": "completed",
            "policy_answer": {"entries": item["entries"]},  # S2 kept no citation labels
        }
        for item in answers
    ]
    key, rounds = ratings.build(
        rows,
        records,
        labels,
        passages,
        order_seed=freeze.RATING_ORDER_SEED,
        second_seed=freeze.RERATING_SEED,
    )
    for item in key["outputs"].values():
        if item["citations"] == ratings.NOT_RECORDED:
            raise ratings.RatingRefused("an answer cites a passage the corpus no longer has")
        names = [slot["slot"] for slot in labels[item["case_id"]]["policy_slots"]]
        item["slot_names"] = names
    sheet = ratings.render(rounds["first"], passages)
    if any(str(labels[item["case_id"]]["oracle_canary"]) in sheet for item in answers):
        raise s1.StageRefused("the trial sheet would show oracle content")
    instructions = (checkout or repo_root()).joinpath(*ratings.MODEL_INSTRUCTIONS).read_bytes()
    hashes = ratings.write_handout(target, sheet, ratings.blank(rounds["first"]), instructions)
    s1._write_json(
        key_path(target),
        {"handed_out_on": date.today().isoformat(), "sha256": hashes, "outputs": key["outputs"]},
    )
    return {
        "folder": str(target),
        "outputs": len(rounds["first"]),
        "slots": sum(len(item["slots"]) for item in rounds["first"]),
        "message": ratings.start_message(target.resolve()),
    }


def _owner(path: Path) -> dict[tuple[str, str, int, str], bool]:
    """The owner's pass or fail for each slot of the confirmation pass."""
    try:
        rated = json.loads(path.read_text(encoding="utf-8"))["rated"]
        return {
            (item["arm"], item["case_id"], int(item["repetition"]), slot["slot"]): (
                {"pass": True, "fail": False}[slot["rating"]]
            )
            for item in rated
            if item["from"] == "confirmation"
            for slot in item["slots"]
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise s1.StageRefused(f"{path.name} does not hold the owner's ratings") from exc


def check(target: Path, owner: Path, *, model: str) -> dict[str, Any]:
    """The model's pass or fail against the owner's, slot by slot."""
    ratings.check_model(model)
    try:
        key = json.loads(key_path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise s1.StageRefused(f"{target.name} is not a trial folder") from exc
    text = ratings.read_handout(target, key["sha256"])
    found = ratings.parse(text, key, "first", may_leave_empty=True)
    accepted = _owner(owner)
    same, not_rated, differ = 0, [], []
    for name, item in key["outputs"].items():
        for number, (slot, rated) in enumerate(
            zip(item["slots"], found[name], strict=True), start=1
        ):
            place = (item["arm"], item["case_id"], item["repetition"])
            wanted = accepted.get((*place, item["slot_names"][number - 1]))
            if wanted is None:
                raise s1.StageRefused("the owner's ratings do not cover these answers")
            if "not_rated" in rated:
                not_rated.append(f"{name} slot {number}")
                continue
            reasons = ratings.slot_failures(slot, rated, item["entries"])
            if (not reasons) == wanted:
                same += 1
            else:
                differ.append(
                    {
                        "slot": f"{name} slot {number}",
                        "owner": "pass" if wanted else "fail",
                        "model": "fail" if reasons else "pass",
                        "model_reasons": reasons,
                        "note": rated["note"],
                    }
                )
    report = {
        "kind": KIND,
        "model": model,
        "checked_on": date.today().isoformat(),
        "instructions_sha256": key["sha256"]["instructions"],
        "slots_compared": same + len(differ),
        "slots_agreeing": same,
        "slots_not_rated": not_rated,
        "disagreements": differ,
        "limits": list(LIMITS),
    }
    s1._write_json(target.with_name(f"{target.name}-result.json"), report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.rater_trial", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    made = commands.add_parser("build", help="write the trial folder for a model rater")
    made.add_argument("--confirmation", type=Path, required=True, help="S2's confirmation folder")
    made.add_argument("--out", type=Path, required=True)
    checked = commands.add_parser("check", help="compare a filled trial with the owner's ratings")
    checked.add_argument("--out", type=Path, required=True)
    checked.add_argument("--owner-ratings", type=Path, required=True)
    checked.add_argument("--model", required=True, help="the exact id of the model that rated")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            report = build(args.confirmation, args.out)
        else:
            report = check(args.out, args.owner_ratings, model=args.model)
    except (s1.StageRefused, ratings.RatingRefused) as exc:
        print(f"trial refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
