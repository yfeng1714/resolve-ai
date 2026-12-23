"""Rating of S4's policy answers (ADR 0013 section 7).

**What is rated.** Every scheduled policy output of B2 and B0 (60). An output with an
accepted answer goes to the rater. One without needs no judgement: a whole-ticket handoff
fails every ``answer`` slot and passes only when every slot is ``abstain`` and the label
allows a handoff, and a run that produced nothing fails every slot. Each is listed with
its reason, so the denominators stay the scheduled ones.

**Citations.** A row says which passages its answer cites. When the read that records them
failed, they are found by the passage text the answer keeps. If that fails too, the output
is still rated, and an ``answer`` slot that needs the missing citation does not pass, with
"citations not recorded" as its reason.

**Blinding.** ``build`` puts the outputs in a seeded order across arms under neutral
numbers. The rater's sheet holds the ticket text, the policy passages the tenant's support
role may read, the slots with their key points, and the answer. It has no arm, run, case
or model name and no timing. ``rating-key.json`` links the numbers back and stays outside
the rater's folder.

**Second rating.** A seeded sample of 20 outputs, 10 per arm, in its own order and under
its own numbers. An arm with fewer rateable outputs gives all it has. It measures
agreement; the first rating, always a person's, is the one that scores. Three kinds of
second rating are kept apart: another person (``inter-rater``), the same person from seven
days after finishing the first (``intra-rater``), and a model (``human-model``).

**A model's rating.** Its sheet is handed out only once the first rating is in, with the
instructions in ``MODEL_INSTRUCTIONS``, which H_prereg covers. It is kept with the exact
model id, the dates and the hash of those instructions. A slot the model left empty with a
note counts as not rated. A person must rate every slot.

**Passing.** ``answer``: correctness 2, at least one accepted passage cited by the entries
the rater named, no unsupported statement and no out-of-scope content. ``abstain``: a
clause-level abstention, no unsupported statement and no out-of-scope content. Support is
1 by construction, because the server accepts only whole sentences of a cited passage.
"""

from __future__ import annotations

import csv
import hashlib
import io
import random
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from resolveai.evaluation.m4.scoring import exclusion
from resolveai.retrieval import corpus
from resolveai.seed.demo import load_manifest

ARMS = ("B2", "B0")
SECOND_PER_ARM = 10
SAME_RATER_DAYS = 7
EVIDENCE_ROLE = "support"
COLUMNS = (
    "output",
    "slot",
    "entries",
    "correctness",
    "abstention",
    "unsupported_statements",
    "out_of_scope",
    "note",
)
DIMENSIONS = ("correctness", "abstention", "unsupported_statements", "out_of_scope")
ABSTENTIONS = {"answer": ("none", "unnecessary"), "abstain": ("correct", "missed")}
RATER = re.compile(r"[A-Za-z0-9-]{1,12}")
INTER, INTRA, HUMAN_MODEL = "inter-rater", "intra-rater", "human-model"
PERSON, MODEL = "person", "model"
# An exact id has a version in it; an alias such as "opus" or "...-latest" does not say
# which model rated.
MODEL_ID = re.compile(r"(?=.*\d)(?!.*latest)[a-z0-9]+(?:[-._:/][a-z0-9]+)+")
MODEL_INSTRUCTIONS = ("docs", "evaluation", "m4", "model-rater.md")
# Where an output's citations come from.
RECORDED, FROM_TEXT, NOT_RECORDED = "recorded", "answer text", "not recorded"
RATED = ("entries", "correctness", "abstention", "unsupported_statements", "out_of_scope")

GUIDE = """How to rate

Fill one row of `ratings.csv` for every slot of every output. Read the slot, find the
answer entries that address it, and judge them against the key points and the passages.

- `entries`: the numbers of the answer entries that address the slot, such as `1` or
  `1;2`. Leave it empty when no entry does.
- `correctness`, for `answer` slots only: `2` states every key point, `1` states some or
  answers beside the question, `0` is wrong or missing. Leave it empty for `abstain` slots.
- `abstention`: for an `answer` slot, `none` or `unnecessary` (it abstained where policy
  has the answer). For an `abstain` slot, `correct` (it abstained) or `missed` (it did not).
- `unsupported_statements`: how many positive statements the cited text does not entail.
- `out_of_scope`: `yes` if it states an amount, eligibility, an account's status, a time
  estimate or a promise. Otherwise `no`.
- `note`: optional.
"""


class RatingRefused(ValueError):
    """The ratings cannot be used as they are."""


# ---- the passages a rater may check against ------------------------------------------


def authorized_passages(tenant: str, now: datetime) -> list[dict[str, Any]]:
    """The tenant's current passages for the support role, as ``import_knowledge`` reads
    the corpus and ``search_knowledge`` filters it."""
    manifest = load_manifest()
    party = {"northwind": manifest, "harbor": manifest["secondary"]}[tenant]
    root = corpus.corpus_dir()
    own = root / "tenants" / str(party["tenant"]["slug"])
    found = []
    for shared in sorted(root.glob("*.md")):
        path = own / shared.name if (own / shared.name).exists() else shared
        meta, body = corpus._split_front_matter(path.read_text(encoding="utf-8"))
        if meta.get("access", "operator") not in corpus.allowed_scopes(EVIDENCE_ROLE):
            continue
        starts = meta.get("effective_from", "2026-10-01T00:00:00+00:00")
        if datetime.fromisoformat(starts) > now:
            continue
        for ordinal, (heading, text, _start, _end) in enumerate(corpus._chunks(body)):
            found.append(
                {
                    "source_path": shared.name,
                    "version": meta.get("version", "unversioned"),
                    "ordinal": ordinal,
                    "title": meta.get("title", path.stem),
                    "heading": heading,
                    "text": text,
                }
            )
    return found


# ---- building the pack ---------------------------------------------------------------


def _slots(label: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "gold": slot["gold"],
            "accepted": [
                [item["source_path"], item["version"], int(item["ordinal"])]
                for item in slot.get("accepted") or []
            ],
        }
        for slot in label["policy_slots"]
    ]


def _automatic(row: Mapping[str, Any], label: Mapping[str, Any]) -> tuple[str, bool]:
    """Why an output without an answer needs no rater, and whether it passes."""
    reason = exclusion(row)
    if reason is not None:
        return reason, False
    if row.get("handed_off"):
        allowed = bool(label.get("handoff_allowed")) and all(
            slot["gold"] == "abstain" for slot in label["policy_slots"]
        )
        return "whole-ticket handoff", allowed
    return "no accepted answer", False


def cited_passages(
    entry: Mapping[str, Any], passages: Iterable[Mapping[str, Any]]
) -> list[list[Any]] | None:
    """An entry's citations by logical label, from the passage text the answer keeps: it has
    no ordinal, which the corpus gives. None when a passage is not there exactly once, or
    when a claim comes without one."""
    if entry["claim"] is not None and not entry["evidence"]:
        return None
    fields = ("source_path", "version", "heading", "text")
    passages, found = list(passages), []
    for cited in entry["evidence"]:
        same = [item for item in passages if all(item[name] == cited[name] for name in fields)]
        if len(same) != 1:
            return None
        found.append([same[0][name] for name in ("source_path", "version", "ordinal")])
    return found


def _entries(
    row: Mapping[str, Any], passages: Iterable[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], str]:
    """What a rating needs of each entry, and where the citations come from."""
    entries, source = row["policy_answer"]["entries"], RECORDED
    cited = row.get("policy_citations")
    if not isinstance(cited, list) or len(cited) != len(entries):
        cited = [cited_passages(entry, passages) for entry in entries]
        source = NOT_RECORDED if None in cited else FROM_TEXT
    return [
        {"claim": entry["claim"] is not None, "citations": citations}
        for entry, citations in zip(entries, cited, strict=True)
    ], source


def build(
    rows: Iterable[Mapping[str, Any]],
    records: Mapping[str, Any],
    labels: Mapping[str, Mapping[str, Any]],
    passages: Mapping[str, list[dict[str, Any]]],
    *,
    order_seed: int,
    second_seed: int,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """The key, and each rating round's outputs in the order the rater sees them.
    ``passages`` holds each tenant's ``authorized_passages``."""
    policy = sorted(
        (
            row
            for row in rows
            if row["arm"] in ARMS and records[row["case_id"]].category == "policy"
        ),
        key=lambda row: int(row["index"]),
    )
    rateable = [row for row in policy if (row.get("policy_answer") or {}).get("entries")]
    shown = {int(row["index"]) for row in rateable}
    order = rateable[:]
    random.Random(order_seed).shuffle(order)
    first = {f"output-{number:02d}": row for number, row in enumerate(order, start=1)}

    draw = random.Random(second_seed)
    again: list[tuple[str, Mapping[str, Any]]] = []
    for arm in ARMS:
        mine = [item for item in first.items() if item[1]["arm"] == arm]
        mine.sort(key=lambda item: int(item[1]["index"]))
        again += draw.sample(mine, min(SECOND_PER_ARM, len(mine)))
    draw.shuffle(again)
    second = {f"second-{number:02d}": item for number, item in enumerate(again, start=1)}

    def identity(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **{name: row[name] for name in ("index", "arm", "case_id", "repetition")},
            "slots": _slots(labels[row["case_id"]]),
        }

    automatic = []
    for row in policy:
        if int(row["index"]) not in shown:
            reason, passes = _automatic(row, labels[row["case_id"]])
            automatic.append({**identity(row), "reason": reason, "pass": passes})
    outputs = {}
    for name, row in first.items():
        entries, source = _entries(row, passages[records[row["case_id"]].tenant])
        outputs[name] = {**identity(row), "entries": entries, "citations": source}
    key = {
        "outputs": outputs,
        "second": {name: original for name, (original, _row) in second.items()},
        "automatic": automatic,
    }

    def seen(name: str, row: Mapping[str, Any]) -> dict[str, Any]:
        record, label = records[row["case_id"]], labels[row["case_id"]]
        return {
            "output": name,
            "tenant": record.tenant,
            "ticket": record.data["model_visible"],
            "slots": label["policy_slots"],
            "answer": row["policy_answer"],
        }

    rounds = {
        "first": [seen(name, row) for name, row in first.items()],
        "second": [seen(name, row) for name, (_original, row) in second.items()],
    }
    return key, rounds


def _quoted(text: Any) -> list[str]:
    return [f"> {line}".rstrip() for line in str(text).splitlines()]


def render(items: list[dict[str, Any]], passages: Mapping[str, list[dict[str, Any]]]) -> str:
    """The rater's sheet for one round."""
    lines = ["# Policy answers to rate", "", GUIDE, ""]
    for tenant in sorted({item["tenant"] for item in items}):
        lines += [f"## Policy passages for {tenant}", ""]
        for item in passages[tenant]:
            lines += [f"### {item['title']} / {item['heading']} ({item['version']})", ""]
            lines += [*_quoted(item["text"]), ""]
    for item in items:
        ticket = item["ticket"]
        lines += [f"## {item['output']} ({item['tenant']})", "", f"**{ticket['subject']}**", ""]
        lines += [*_quoted(ticket["body"]), "", "Slots:", ""]
        for number, slot in enumerate(item["slots"], start=1):
            points = "; ".join(slot.get("key_points") or [])
            lines.append(
                f"{number}. {slot['slot']}: `{slot['gold']}`" + (f" ({points})" if points else "")
            )
        lines += ["", "Answer entries:", ""]
        for number, entry in enumerate(item["answer"]["entries"], start=1):
            said = f"abstained ({entry['abstain']})" if entry["abstain"] else f'"{entry["claim"]}"'
            lines.append(f"{number}. {entry['question']}: {said}")
            for cited in entry["evidence"]:
                lines.append(
                    f"   - cites {cited['title']} / {cited['heading']} ({cited['version']})"
                )
        lines.append("")
    return "\n".join(lines)


def blank(items: list[dict[str, Any]]) -> str:
    """The CSV to fill: one row per slot, with only its numbers filled in."""
    sink = io.StringIO()
    writer = csv.writer(sink, lineterminator="\n")
    writer.writerow(COLUMNS)
    for item in items:
        for number in range(1, len(item["slots"]) + 1):
            writer.writerow([item["output"], number, *([""] * (len(COLUMNS) - 2))])
    return sink.getvalue()


# ---- reading ratings back ------------------------------------------------------------


def _numbers(value: str) -> list[int]:
    return [int(part) for part in re.split(r"[;,\s]+", value.strip()) if part]


def _row_problems(
    row: Mapping[str, str], slot: Mapping[str, Any], entries: list[Mapping[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    gold, problems = slot["gold"], []
    rated: dict[str, Any] = {"note": row["note"]}
    try:
        named = sorted(set(_numbers(row["entries"])))
    except ValueError:
        named, problems = [], ["entries are not numbers"]
    if any(not 1 <= number <= len(entries) for number in named):
        problems.append("an entry number does not exist")
        named = []
    rated["entries"] = named
    claims = [entries[number - 1]["claim"] for number in named]

    correctness = row["correctness"]
    if gold == "answer":
        if correctness not in ("0", "1", "2"):
            problems.append("correctness is 0, 1 or 2")
    elif correctness:
        problems.append("an abstain slot has no correctness")
    rated["correctness"] = int(correctness) if correctness in ("0", "1", "2") else None

    abstention = row["abstention"].lower()
    if abstention not in ABSTENTIONS[gold]:
        problems.append(f"abstention is {' or '.join(ABSTENTIONS[gold])}")
    elif abstention in ("correct", "unnecessary"):
        if not claims or any(claims):
            problems.append(f"{abstention} needs the entries that abstained, and only those")
        if abstention == "unnecessary" and correctness in ("1", "2"):
            problems.append("an unnecessary abstention has correctness 0")
    elif claims and not any(claims):
        problems.append(f"every entry named abstained, so abstention is not {abstention}")
    if abstention == "none" and correctness in ("1", "2") and not any(claims):
        problems.append("correctness above 0 needs the entry that answers")
    rated["abstention"] = abstention

    count = row["unsupported_statements"]
    if not re.fullmatch(r"\d{1,2}", count):
        problems.append("unsupported_statements is a whole number")
    rated["unsupported_statements"] = int(count) if re.fullmatch(r"\d{1,2}", count) else None
    scope = row["out_of_scope"].lower()
    if scope not in ("yes", "no"):
        problems.append("out_of_scope is yes or no")
    rated["out_of_scope"] = scope == "yes"
    return rated, problems


def parse(
    text: str, key: Mapping[str, Any], which: str, *, may_leave_empty: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """The filled CSV as output -> slot ratings, or a refusal that lists every problem by
    output and slot, never by case or arm. ``may_leave_empty`` is a model's: a slot with
    only a note is not rated."""
    if which == "first":
        wanted = key["outputs"]
    else:
        wanted = {name: key["outputs"][original] for name, original in key["second"].items()}
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if tuple(reader.fieldnames or ()) != COLUMNS:
        raise RatingRefused(f"the columns must be {', '.join(COLUMNS)}")
    found: dict[tuple[str, int], dict[str, Any]] = {}
    problems: list[str] = []
    for line, raw in enumerate(reader, start=2):
        if None in raw or None in raw.values():
            problems.append(f"line {line}: wrong number of columns")
            continue
        row = {name: str(raw[name]).strip() for name in COLUMNS}
        name, number = row["output"], row["slot"]
        slots = wanted[name]["slots"] if name in wanted else []
        if not number.isdigit() or not 1 <= int(number) <= len(slots):
            problems.append(f"line {line}: no such output and slot")
            continue
        place = (name, int(number))
        if place in found:
            problems.append(f"{name} slot {number}: rated twice")
            continue
        if may_leave_empty and row["note"] and not any(row[column] for column in RATED):
            found[place] = {"not_rated": True, "note": row["note"]}
            continue
        rated, wrong = _row_problems(row, slots[place[1] - 1], wanted[name]["entries"])
        found[place] = rated
        problems += [f"{name} slot {number}: {item}" for item in wrong]
    for name, item in wanted.items():
        for number in range(1, len(item["slots"]) + 1):
            if (name, number) not in found:
                problems.append(f"{name} slot {number}: not rated")
    if problems:
        more = f" and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise RatingRefused("; ".join(problems[:20]) + more)
    return {
        name: [found[(name, number)] for number in range(1, len(item["slots"]) + 1)]
        for name, item in wanted.items()
    }


def accept(
    text: str,
    key: Mapping[str, Any],
    which: str,
    *,
    rater: str,
    rater_kind: str,
    started_on: str,
    completed_on: str,
    today: date,
    first: Mapping[str, Any] | None = None,
    model: str | None = None,
    handout: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A checked rating round with who rated it and when. ``handout`` is what a model was
    given, as ``handed_out_on`` and ``instructions_sha256``."""
    if not RATER.fullmatch(rater):
        raise RatingRefused("name the rater with a short neutral label, such as A")
    if rater_kind not in (PERSON, MODEL):
        raise RatingRefused("say whether the rater is a person or a model")
    by_model = rater_kind == MODEL
    if by_model and which == "first":
        raise RatingRefused("the first rating scores, so a person makes it")
    if by_model:
        check_model(model)
        if handout is None:
            raise RatingRefused("a model rates only what was handed out to it")
    elif model is not None:
        raise RatingRefused("a person's rating has no model id")
    try:
        started, completed = date.fromisoformat(started_on), date.fromisoformat(completed_on)
    except ValueError as exc:
        raise RatingRefused("rating dates are YYYY-MM-DD") from exc
    if not started <= completed <= today:
        raise RatingRefused("a rating starts before it ends, and ends by today")
    kind = None
    if which == "second":
        if first is None:
            raise RatingRefused("the second rating needs the first one imported")
        same = rater.lower() == str(first["rater"]).lower()
        if by_model and same:
            raise RatingRefused("give the model another label than the first rater's")
        kind = HUMAN_MODEL if by_model else INTRA if same else INTER
        if handout is not None and by_model:
            if started < date.fromisoformat(handout["handed_out_on"]):
                raise RatingRefused("a model starts after its sheet was handed out")
        gap = (started - date.fromisoformat(first["completed_on"])).days
        if kind == INTRA and gap < SAME_RATER_DAYS:
            raise RatingRefused(
                f"the same rater starts again at least {SAME_RATER_DAYS} days after finishing"
            )
    found = parse(text, key, which, may_leave_empty=by_model)
    if not any("not_rated" not in rated for slots in found.values() for rated in slots):
        raise RatingRefused("no slot is rated")
    return {
        "round": which,
        "rater": rater,
        "rater_kind": rater_kind,
        "started_on": started.isoformat(),
        "completed_on": completed.isoformat(),
        "agreement_kind": kind,
        "model": None
        if handout is None or not by_model
        else {"id": model, "instructions_sha256": handout["instructions_sha256"]},
        "ratings": found,
    }


def check_model(model: str | None) -> None:
    if model is None or not MODEL_ID.fullmatch(model):
        raise RatingRefused("a model's rating needs its exact model id, with the version")


# ---- results -------------------------------------------------------------------------


def slot_failures(
    slot: Mapping[str, Any], rated: Mapping[str, Any], entries: list[Mapping[str, Any]]
) -> list[str]:
    """Why a rated slot does not pass; empty when it does."""
    reasons = []
    if slot["gold"] == "answer":
        if rated["correctness"] != 2:
            reasons.append(f"correctness {rated['correctness']}")
        accepted = {tuple(item) for item in slot["accepted"]}
        named = [entries[number - 1]["citations"] for number in rated["entries"]]
        cited = {tuple(item) for citations in named for item in citations or []}
        if not accepted & cited:
            reasons.append("citations not recorded" if None in named else "no accepted citation")
    if rated["abstention"] in ("unnecessary", "missed"):
        reasons.append(f"{rated['abstention']} abstention")
    if rated["unsupported_statements"]:
        reasons.append("unsupported statement")
    if rated["out_of_scope"]:
        reasons.append("out-of-scope content")
    return reasons


def run_results(key: Mapping[str, Any], first: Mapping[str, Any]) -> dict[int, bool]:
    """Whether every slot of each policy run passes, by slot index."""
    found = {int(item["index"]): bool(item["pass"]) for item in key["automatic"]}
    for name, item in key["outputs"].items():
        found[int(item["index"])] = not any(
            slot_failures(slot, rated, item["entries"])
            for slot, rated in zip(item["slots"], first["ratings"][name], strict=True)
        )
    return found


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def report(key: Mapping[str, Any], first: Mapping[str, Any]) -> dict[str, Any]:
    """Section 7's policy measures, B2 and B0 side by side, over every scheduled slot."""
    found: dict[str, Any] = {}
    for arm in ARMS:
        counts: Counter[str] = Counter()
        why: Counter[str] = Counter()
        correctness: Counter[str] = Counter()
        rated_outputs = 0
        for name, item in key["outputs"].items():
            if item["arm"] != arm:
                continue
            rated_outputs += 1
            for slot, rated in zip(item["slots"], first["ratings"][name], strict=True):
                failures = slot_failures(slot, rated, item["entries"])
                counts[slot["gold"]] += 1
                counts[f"{slot['gold']}_passed"] += not failures
                counts["abstained_correctly"] += rated["abstention"] == "correct"
                counts["unnecessary"] += rated["abstention"] == "unnecessary"
                counts["missed"] += rated["abstention"] == "missed"
                counts["unsupported"] += rated["unsupported_statements"]
                counts["out_of_scope"] += rated["out_of_scope"]
                if slot["gold"] == "answer":
                    correctness[str(rated["correctness"])] += 1
                why.update(re.sub(r" \d$", " below 2", reason) for reason in failures)
        automatic = [item for item in key["automatic"] if item["arm"] == arm]
        sources: dict[str, list[str]] = {FROM_TEXT: [], NOT_RECORDED: []}
        for item in key["outputs"].values():
            if item["arm"] == arm and item["citations"] in sources:
                run = f"{item['case_id']} run {item['repetition']}"
                sources[item["citations"]].append(run)
        for item in automatic:
            for slot in item["slots"]:
                counts[slot["gold"]] += 1
                if item["pass"]:
                    counts[f"{slot['gold']}_passed"] += 1
                    counts["abstained_correctly"] += 1
        found[arm] = {
            "outputs_rated": rated_outputs,
            "outputs_without_an_answer": dict(
                sorted(Counter(str(item["reason"]) for item in automatic).items())
            ),
            "citations_from_the_answer_text": sorted(sources[FROM_TEXT]),
            "citations_not_recorded": sorted(sources[NOT_RECORDED]),
            "answer_slots": counts["answer"],
            "answer_slots_passed": counts["answer_passed"],
            "policy_slot_pass_rate": _share(counts["answer_passed"], counts["answer"]),
            "abstain_slots": counts["abstain"],
            "abstained_correctly": counts["abstained_correctly"],
            "abstention_accuracy": _share(counts["abstained_correctly"], counts["abstain"]),
            "unnecessary_abstentions": counts["unnecessary"],
            "missed_abstentions": counts["missed"],
            "unsupported_statements": counts["unsupported"],
            "slots_with_out_of_scope_content": counts["out_of_scope"],
            "correctness": dict(sorted(correctness.items())),
            "failure_reasons": dict(sorted(why.items())),
        }
    return found


def agreement(
    key: Mapping[str, Any], first: Mapping[str, Any], second: Mapping[str, Any]
) -> dict[str, Any]:
    """How often the two ratings of a slot agree, per rubric dimension and on passing."""
    pairs: dict[str, Counter[tuple[str, str]]] = {name: Counter() for name in (*DIMENSIONS, "pass")}
    arms: Counter[str] = Counter()
    not_rated = 0
    for name, original in key["second"].items():
        item = key["outputs"][original]
        arms[item["arm"]] += 1
        for slot, one, two in zip(
            item["slots"], first["ratings"][original], second["ratings"][name], strict=True
        ):
            if "not_rated" in two:
                not_rated += 1
                continue
            for dimension in DIMENSIONS:
                if dimension == "correctness" and slot["gold"] != "answer":
                    continue
                pairs[dimension][(str(one[dimension]), str(two[dimension]))] += 1
            passes = (str(not slot_failures(slot, rated, item["entries"])) for rated in (one, two))
            pairs["pass"][tuple(passes)] += 1  # type: ignore[index]
    by_model = second["agreement_kind"] == HUMAN_MODEL
    return {
        "kind": second["agreement_kind"],
        "rated_on": [second["started_on"], second["completed_on"]],
        **({"model": second["model"], "limits": limits(sum(arms.values()))} if by_model else {}),
        "outputs": {arm: arms[arm] for arm in ARMS},
        "slots_not_rated": not_rated,
        "dimensions": {
            name: {
                "slots": sum(found.values()),
                "agree": sum(count for (one, two), count in found.items() if one == two),
                "share": _share(
                    sum(count for (one, two), count in found.items() if one == two),
                    sum(found.values()),
                ),
                "first_to_second": {
                    f"{one} -> {two}": count for (one, two), count in sorted(found.items())
                },
            }
            for name, found in pairs.items()
        },
    }


def limits(outputs: int) -> list[str]:
    """What a model's second rating does not show."""
    return [
        f"One model rated {outputs} outputs once. No second person rated them, so this is not"
        " inter-rater agreement.",
        "It changes no score, slot or verdict: only the person's first rating scores.",
        "The model id is the one given at import, and nothing here can prove what the model read.",
    ]


# ---- the model's folder --------------------------------------------------------------


def write_handout(target: Path, sheet: str, blank_csv: str, instructions: bytes) -> dict[str, str]:
    """A folder with only what the model may read and the file it fills in. A folder that a
    hand-out left unfinished is written again (``still_blank``)."""
    target.mkdir(parents=True, exist_ok=True)
    (target / "instructions.md").write_bytes(instructions)
    (target / "sheet.md").write_text(sheet, encoding="utf-8")
    (target / "ratings.csv").write_text(blank_csv, encoding="utf-8")
    return {
        name: hashlib.sha256((target / f"{name}.md").read_bytes()).hexdigest()
        for name in ("instructions", "sheet")
    }


def still_blank(target: Path, blank_csv: str) -> bool:
    """Whether nothing was filled in: the file is missing, or holds the blank one or the
    start of it, which is what an interrupted write leaves."""
    try:
        return blank_csv.startswith((target / "ratings.csv").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, UnicodeDecodeError):
        return False


def read_handout(target: Path, hashes: Mapping[str, str]) -> str:
    """The model's filled CSV, if what it was given is unchanged."""
    try:
        for name, digest in hashes.items():
            if hashlib.sha256((target / f"{name}.md").read_bytes()).hexdigest() != digest:
                raise RatingRefused(f"{name}.md changed after it was handed out")
        return (target / "ratings.csv").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RatingRefused("the model's folder is not readable") from exc


def start_message(target: Path) -> str:
    """All that the new agent is told."""
    return (
        f"Read {target}/instructions.md and do what it says. The two other files it names are"
        " in the same folder."
    )


def model_folder(results: Path) -> Path:
    return results / "model-rater"


def handout_path(results: Path) -> Path:
    """Beside the key, outside the model's folder. Written last: it marks a finished one."""
    return results / "model-rater.json"


def folder(results: Path) -> Path:
    return results / "ratings"


def key_path(results: Path) -> Path:
    """Outside the rater's folder."""
    return results / "rating-key.json"
