"""The model rater's trial on development answers (ADR 0013 section 7): $0, no model."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from resolveai.clock import utcnow
from resolveai.evaluation.m4 import rater_trial, ratings, s1

MODEL = "claude-example-5-6"


def _answers() -> list[dict]:
    """One answer per development policy case and arm, citing what the label accepts."""
    records, labels = s1.development_dataset()
    found = []
    for case, record in sorted(records.items()):
        if record.category != "policy":
            continue
        passages = ratings.authorized_passages(record.tenant, utcnow())
        entries = []
        for slot in labels[case]["policy_slots"]:
            answer = slot["gold"] == "answer"
            wanted = slot["accepted"][0] if answer else None
            cited = [
                {
                    name: item[name]
                    for name in ("title", "heading", "version", "source_path", "text")
                }
                for item in passages
                if wanted
                and (item["source_path"], item["version"], item["ordinal"])
                == (wanted["source_path"], wanted["version"], wanted["ordinal"])
            ]
            entries.append(
                {
                    "question": "A question?",
                    "claim": "A sentence." if answer else None,
                    "abstain": None if answer else "not_in_policy",
                    "evidence": cited,
                }
            )
        for arm in ("B2", "B0"):
            place = {"index": len(found), "arm": arm, "case_id": case, "repetition": 1}
            found.append({**place, "entries": entries, "passed": None})
    return found


@pytest.fixture
def trial(tmp_path: Path) -> tuple[Path, Path, dict]:
    answers = _answers()
    source = tmp_path / "confirmation"
    s1._write_json(source / "review.json", {"policy_answers": {"answers": answers}})
    made = rater_trial.build(source, tmp_path / "trial")
    labels = s1.development_dataset()[1]
    rated = [
        {
            **{name: item[name] for name in ("arm", "case_id", "repetition")},
            "from": "confirmation",
            "slots": [
                {"slot": slot["slot"], "rating": "pass"}
                for slot in labels[item["case_id"]]["policy_slots"]
            ],
        }
        for item in answers
    ]
    s1._write_json(tmp_path / "owner.json", {"rated": rated})
    return tmp_path / "trial", tmp_path / "owner.json", made


def _fill(target: Path, change=None) -> None:
    key = json.loads(rater_trial.key_path(target).read_text())
    path = target / "ratings.csv"
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        gold = key["outputs"][row["output"]]["slots"][int(row["slot"]) - 1]["gold"]
        row.update(
            entries=row["slot"],
            correctness="2" if gold == "answer" else "",
            abstention="none" if gold == "answer" else "correct",
            unsupported_statements="0",
            out_of_scope="no",
        )
        row.update((change or (lambda *_: {}))(row["output"], int(row["slot"])))
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, ratings.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def test_the_model_gets_the_real_instructions_and_no_arm_or_case(trial) -> None:
    target, _owner, made = trial
    assert sorted(item.name for item in target.iterdir()) == [
        "instructions.md",
        "ratings.csv",
        "sheet.md",
    ]
    assert made["outputs"] == 10 and str(target.resolve()) in made["message"]
    text = "".join(item.read_text() for item in target.iterdir())
    records, labels = s1.development_dataset()
    assert not any(word in text for word in (*records, "B2", "B0", "ORC-"))
    sheet = (target / "sheet.md").read_text()
    assert sheet.startswith("# Policy answers to rate") and ratings.GUIDE in sheet


def test_a_trial_is_compared_with_the_owner_slot_by_slot(trial) -> None:
    target, owner, _made = trial
    empty = {**dict.fromkeys(ratings.RATED, ""), "note": "unclear"}

    def change(output: str, slot: int) -> dict:
        if (output, slot) == ("output-02", 1):
            return {"out_of_scope": "yes", "note": "a promise"}
        return empty if (output, slot) == ("output-03", 2) else {}

    _fill(target, change)
    found = rater_trial.check(target, owner, model=MODEL)
    assert found["kind"].startswith("human-model trial") and found["model"] == MODEL
    assert (found["slots_compared"], found["slots_agreeing"]) == (19, 18)
    assert found["slots_not_rated"] == ["output-03 slot 2"]
    (differ,) = found["disagreements"]
    assert (differ["slot"], differ["owner"], differ["model"]) == (
        "output-02 slot 1",
        "pass",
        "fail",
    )
    assert "Claude had suggested" in found["limits"][0]
    assert json.loads((target.parent / "trial-result.json").read_text()) == found


def test_a_trial_is_refused_when_it_does_not_fit(trial, tmp_path, capsys) -> None:
    target, owner, _made = trial
    with pytest.raises(s1.StageRefused, match="a trial gets a new folder"):
        rater_trial.build(tmp_path / "confirmation", target)
    with pytest.raises(ratings.RatingRefused, match="exact model id"):
        rater_trial.check(target, owner, model="opus")
    arguments = ["check", "--out", str(target), "--owner-ratings", str(owner), "--model", MODEL]
    assert rater_trial.main(arguments) == 2
    assert "output-01 slot 1: " in capsys.readouterr().err
    _fill(target)
    s1._write_json(tmp_path / "owner.json", {"rated": []})
    with pytest.raises(s1.StageRefused, match="do not cover these answers"):
        rater_trial.check(target, owner, model=MODEL)
    (target / "instructions.md").write_text("other")
    with pytest.raises(ratings.RatingRefused, match="instructions.md changed"):
        rater_trial.check(target, owner, model=MODEL)


def test_a_passage_the_corpus_no_longer_has_is_refused(tmp_path) -> None:
    answers = _answers()
    cited = next(e for item in answers for e in item["entries"] if e["evidence"])
    cited["evidence"][0]["text"] = "An older wording."
    s1._write_json(tmp_path / "c" / "review.json", {"policy_answers": {"answers": answers}})
    with pytest.raises(ratings.RatingRefused, match="the corpus no longer has"):
        rater_trial.build(tmp_path / "c", tmp_path / "trial")
    assert not (tmp_path / "trial").exists()
