"""M4.6b: the blinded policy rating (ADR 0013 section 7), on synthetic answers."""

from __future__ import annotations

import csv
import io
from collections import Counter
from datetime import date
from types import SimpleNamespace

import pytest

from resolveai.clock import utcnow
from resolveai.evaluation.m4 import ratings
from resolveai.evaluation.m4.ratings import RatingRefused
from resolveai.settings import repo_root

RULE = ["plan_terms.md", "v1", 1]
OTHER = ["plan_terms.md", "v1", 0]
TODAY = date(2027, 1, 31)
SEEDS = {"order_seed": 1, "second_seed": 2}
CITED = {
    "title": "Plan terms",
    "heading": "Data retention",
    "version": "v1",
    "source_path": "plan_terms.md",
    "text": "Kept for thirty days.",
}
PASSAGES = dict.fromkeys(
    ("harbor", "northwind"),
    [{**CITED, "ordinal": 0, "heading": "Plans", "text": "Two plans."}, {**CITED, "ordinal": 1}],
)


def _label(golds=("answer", "abstain"), **change) -> dict:
    slots = []
    for number, gold in enumerate(golds, start=1):
        slot = {"slot": f"q{number}: topic", "gold": gold}
        if gold == "answer":
            source, version, ordinal = RULE
            slot["key_points"] = ["thirty days"]
            slot["accepted"] = [{"source_path": source, "version": version, "ordinal": ordinal}]
        slots.append(slot)
    return {"policy_slots": slots, "oracle_canary": "ORC-0123456789abcdef", **change}


def _entry(claim: str | None) -> dict:
    return {
        "question": "How long?",
        "claim": claim,
        "abstain": None if claim else "not_in_policy",
        "evidence": [dict(CITED)] if claim else [],
    }


def _row(index: int, arm: str, case: str, repetition: int, **change) -> dict:
    return {
        "index": index,
        "arm": arm,
        "case_id": case,
        "repetition": repetition,
        "execution": f"S4/{case}:abc",
        "status": "completed",
        "passed": None,
        "policy_answer": {"entries": [_entry("Kept for thirty days."), _entry(None)]},
        "policy_citations": [[RULE], []],
        **change,
    }


def _campaign() -> tuple[list[dict], dict, dict]:
    cases = [f"pol-{number}" for number in range(41, 51)]
    rows, labels, records = [], {}, {}
    for number, case in enumerate(cases):
        labels[case] = _label()
        records[case] = SimpleNamespace(
            category="policy",
            tenant="harbor" if number % 3 == 0 else "northwind",
            data={"model_visible": {"subject": "Data", "body": "How long is data kept?\nAnd how?"}},
        )
        rows += [
            _row(len(rows) + offset, arm, case, repetition)
            for offset, (arm, repetition) in enumerate(
                (arm, repetition) for arm in ("B2", "B0") for repetition in (1, 2, 3)
            )
        ]
    records["ref-41"] = SimpleNamespace(category="refunds", tenant="harbor", data={})
    rows.append(_row(900, "B2", "ref-41", 1))
    return rows, records, labels


GOOD = (
    {
        "entries": "1",
        "correctness": "2",
        "abstention": "none",
        "unsupported_statements": "0",
        "out_of_scope": "no",
    },
    {
        "entries": "2",
        "correctness": "",
        "abstention": "correct",
        "unsupported_statements": "0",
        "out_of_scope": "no",
    },
)


def _filled(blank: str, change=None) -> str:
    """The CSV with every slot rated as passing, then ``change(output, slot, row)``."""
    rows = list(csv.DictReader(io.StringIO(blank)))
    for row in rows:
        row.update(GOOD[int(row["slot"]) - 1])
        if change is not None:
            row.update(change(row["output"], int(row["slot"])) or {})
    sink = io.StringIO()
    writer = csv.DictWriter(sink, ratings.COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return sink.getvalue()


def _first(key: dict, text: str, **change) -> dict:
    facts = {
        "rater": "A",
        "rater_kind": "person",
        "started_on": "2027-01-02",
        "completed_on": "2027-01-03",
    }
    return ratings.accept(text, key, "first", today=TODAY, **{**facts, **change})


# ---- the pack ------------------------------------------------------------------------


def test_every_policy_output_is_shown_once_in_a_seeded_order() -> None:
    rows, records, labels = _campaign()
    key, rounds = ratings.build(rows, records, labels, PASSAGES, **SEEDS)
    assert len(rounds["first"]) == 60 and key["automatic"] == []
    indexes = [key["outputs"][item["output"]]["index"] for item in rounds["first"]]
    assert sorted(indexes) == list(range(60)) and indexes != sorted(indexes)
    again = ratings.build(list(reversed(rows)), records, labels, PASSAGES, **SEEDS)
    assert again == (key, rounds)
    other, _ = ratings.build(rows, records, labels, PASSAGES, order_seed=9, second_seed=2)
    assert other["outputs"] != key["outputs"]


def test_the_second_round_is_ten_per_arm_under_new_numbers() -> None:
    rows, records, labels = _campaign()
    key, rounds = ratings.build(rows, records, labels, PASSAGES, **SEEDS)
    drawn = [key["outputs"][original] for original in key["second"].values()]
    assert Counter(item["arm"] for item in drawn) == {"B2": 10, "B0": 10}
    assert len({item["index"] for item in drawn}) == 20
    names = [item["output"] for item in rounds["second"]]
    assert names == [f"second-{number:02d}" for number in range(1, 21)]
    # The arms are mixed, so a place in the round says nothing about the arm.
    arms = [item["arm"] for item in drawn]
    assert arms != sorted(arms) and arms != sorted(arms, reverse=True)
    # An arm with fewer rateable outputs gives all it has, and the other gives no more.
    few = [row for row in rows if row["arm"] == "B2" or row["index"] < 6]
    key, _rounds = ratings.build(few, records, labels, PASSAGES, **SEEDS)
    drawn = Counter(key["outputs"][original]["arm"] for original in key["second"].values())
    assert drawn == {"B2": 10, "B0": 3}


def test_the_sheet_shows_no_arm_run_case_or_oracle_content() -> None:
    rows, records, labels = _campaign()
    _key, rounds = ratings.build(rows, records, labels, PASSAGES, **SEEDS)
    passages = {
        name: ratings.authorized_passages(name, utcnow()) for name in ("harbor", "northwind")
    }
    for items in rounds.values():
        sheet = ratings.render(items, passages) + ratings.blank(items)
        for hidden in (
            "B2",
            "B0",
            "pol-4",
            "pol-5",
            "S4/",
            "ORC-",
            "luna",
            "m4-",
            "repetition",
            "accepted",
        ):
            assert hidden not in sheet, hidden
        for shown in ("> How long is data kept?", "thirty days", "`abstain`", "abstained (not_in"):
            assert shown in sheet


def test_outputs_without_an_answer_are_settled_by_rule() -> None:
    rows, records, labels = _campaign()
    labels["pol-42"] = _label(("abstain", "abstain"), handoff_allowed=True)
    labels["pol-43"] = _label(("abstain", "abstain"))
    labels["pol-45"] = _label(("answer", "abstain"), handoff_allowed=True)
    empty = {"policy_answer": None, "policy_citations": None}
    for index, change in (
        (0, {"handed_off": True}),
        (6, {"handed_off": True}),
        (12, {"handed_off": True}),
        (18, {}),
        (19, {"status": "unstarted"}),
        (20, {"status": "harness_error"}),
        (24, {"handed_off": True}),
    ):
        rows[index].update(empty, **change)
    key, rounds = ratings.build(rows, records, labels, PASSAGES, **SEEDS)
    assert len(rounds["first"]) == 53
    assert {item["index"]: (item["reason"], item["pass"]) for item in key["automatic"]} == {
        0: ("whole-ticket handoff", False),
        6: ("whole-ticket handoff", True),
        12: ("whole-ticket handoff", False),
        18: ("no accepted answer", False),
        19: ("unstarted", False),
        20: ("harness_error", False),
        24: ("whole-ticket handoff", False),
    }


def _rated_key(rows, records, labels, passages=PASSAGES) -> tuple[dict, dict]:
    key, rounds = ratings.build(rows, records, labels, passages, **SEEDS)
    return key, _first(key, _filled(ratings.blank(rounds["first"])))


def _by_index(key: dict, index: int) -> dict:
    return next(item for item in key["outputs"].values() if item["index"] == index)


@pytest.mark.parametrize("recorded", [None, [], [[RULE]], "not a list"])
def test_missing_citations_are_found_by_the_passage_text(recorded) -> None:
    rows, records, labels = _campaign()
    whole = _rated_key(rows, records, labels)
    rows[4].update(policy_citations=recorded, trace_error="OperationalError")
    key, first = _rated_key(rows, records, labels)
    assert _by_index(key, 4)["citations"] == "answer text"
    assert _by_index(key, 4)["entries"] == _by_index(whole[0], 4)["entries"]
    assert ratings.run_results(key, first) == ratings.run_results(*whole)
    found = ratings.report(key, first)
    assert found["B0"]["citations_from_the_answer_text"] == ["pol-41 run 2"]
    assert found["B0"]["citations_not_recorded"] == []
    assert found["B2"]["citations_from_the_answer_text"] == []


@pytest.mark.parametrize("why", ["another text", "twice", "no evidence"])
def test_citations_nobody_can_find_fail_their_own_slot_only(why) -> None:
    rows, records, labels = _campaign()
    rows[4]["policy_citations"] = None
    passages = PASSAGES
    if why == "another text":
        rows[4]["policy_answer"]["entries"][0]["evidence"][0]["text"] = "An older wording."
    elif why == "twice":
        passages = {name: [*items, {**CITED, "ordinal": 2}] for name, items in PASSAGES.items()}
    else:
        rows[4]["policy_answer"]["entries"][0]["evidence"] = []
    key, first = _rated_key(rows, records, labels, passages)
    # The rater still gets all 60, and no slot leaves a denominator.
    assert len(key["outputs"]) == 60 and _by_index(key, 4)["citations"] == "not recorded"
    results = ratings.run_results(key, first)
    assert [index for index, passed in results.items() if not passed] == [4]
    found = ratings.report(key, first)["B0"]
    assert found["citations_not_recorded"] == ["pol-41 run 2"]
    assert (found["answer_slots"], found["answer_slots_passed"]) == (30, 29)
    assert found["failure_reasons"] == {"citations not recorded": 1}
    assert (found["abstain_slots"], found["abstained_correctly"]) == (30, 30)


def test_the_passages_are_the_tenants_own_and_leave_out_approver_text() -> None:
    now = utcnow()
    harbor = ratings.authorized_passages("harbor", now)
    northwind = ratings.authorized_passages("northwind", now)
    assert harbor != northwind  # Harbor has its own incident policy
    for found in (harbor, northwind):
        sources = {item["source_path"] for item in found}
        assert "plan_terms.md" in sources and "approver_review.md" not in sources
        versions = {(item["source_path"], item["version"]) for item in found}
        assert len(versions) == len(sources)  # one version each: nothing retired
    early = utcnow().replace(year=2020)
    assert ratings.authorized_passages("harbor", early) == []


def test_the_passages_equal_what_search_may_return(seeded, settings) -> None:
    from sqlalchemy import text

    from resolveai.evaluation.m4.seeder import tenant_parties

    del seeded
    from resolveai.evaluation.m4.oracle import oracle_engine

    engine = oracle_engine(settings)
    try:
        for name, party in tenant_parties().items():
            with engine.connect() as connection, connection.begin():
                connection.execute(
                    text("SELECT set_config('app.tenant_id', :tenant, true)"),
                    {"tenant": str(party.tenant_id)},
                )
                rows = connection.execute(
                    text(
                        "SELECT d.source_path, d.version, c.ordinal, c.body"
                        " FROM app.knowledge_chunk c"
                        " JOIN app.knowledge_document d ON d.id = c.document_id"
                        " WHERE d.tenant_id = :tenant AND d.is_current"
                        " AND d.access_scope = 'operator' AND d.effective_from <= now()"
                        " AND (d.effective_to IS NULL OR d.effective_to > now())"
                    ),
                    {"tenant": party.tenant_id},
                ).all()
            wanted = {(row.source_path, row.version, row.ordinal, row.body) for row in rows}
            found = {
                (item["source_path"], item["version"], item["ordinal"], item["text"])
                for item in ratings.authorized_passages(name, utcnow())
            }
            assert found == wanted and wanted
    finally:
        engine.dispose()


# ---- reading ratings back ------------------------------------------------------------


@pytest.fixture
def pack() -> tuple[dict, dict[str, str]]:
    rows, records, labels = _campaign()
    key, rounds = ratings.build(rows, records, labels, PASSAGES, **SEEDS)
    return key, {name: ratings.blank(items) for name, items in rounds.items()}


def test_a_filled_sheet_is_read_back(pack) -> None:
    key, blanks = pack
    text = "\ufeff" + _filled(blanks["first"]).replace("\n", "\r\n").replace("\r\r", "\r")
    found = _first(key, text)
    assert len(found["ratings"]) == 60 and found["agreement_kind"] is None
    assert found["ratings"]["output-01"][0] == {
        "note": "",
        "entries": [1],
        "correctness": 2,
        "abstention": "none",
        "unsupported_statements": 0,
        "out_of_scope": False,
    }


@pytest.mark.parametrize(
    ("slot", "change", "message"),
    [
        (1, {"correctness": ""}, "correctness is 0, 1 or 2"),
        (1, {"correctness": "3"}, "correctness is 0, 1 or 2"),
        (2, {"correctness": "2"}, "an abstain slot has no correctness"),
        (1, {"abstention": "correct"}, "abstention is none or unnecessary"),
        (2, {"abstention": "none"}, "abstention is correct or missed"),
        (1, {"abstention": ""}, "abstention is none or unnecessary"),
        (1, {"entries": "x"}, "entries are not numbers"),
        (1, {"entries": "3"}, "an entry number does not exist"),
        (1, {"entries": "0"}, "an entry number does not exist"),
        (1, {"entries": ""}, "correctness above 0 needs the entry that answers"),
        (1, {"entries": "2", "correctness": "0"}, "abstention is not none"),
        (2, {"entries": "1"}, "correct needs the entries that abstained"),
        (2, {"entries": ""}, "correct needs the entries that abstained"),
        (2, {"abstention": "missed"}, "abstention is not missed"),
        (1, {"entries": "2", "abstention": "unnecessary"}, "has correctness 0"),
        (1, {"unsupported_statements": ""}, "unsupported_statements is a whole number"),
        (1, {"unsupported_statements": "-1"}, "unsupported_statements is a whole number"),
        (1, {"out_of_scope": "maybe"}, "out_of_scope is yes or no"),
    ],
)
def test_a_wrong_cell_is_named_by_output_and_slot_only(pack, slot, change, message) -> None:
    key, blanks = pack

    def edit(output: str, number: int):
        return change if (output, number) == ("output-07", slot) else None

    with pytest.raises(RatingRefused, match=message) as caught:
        _first(key, _filled(blanks["first"], edit))
    assert f"output-07 slot {slot}" in str(caught.value) and "pol-" not in str(caught.value)


@pytest.mark.parametrize(
    "change",
    [
        {"entries": "1;2"},
        {"entries": "1, 2"},
        {"entries": "", "correctness": "0"},
        {"entries": "1", "correctness": "0"},
        {"entries": "2", "correctness": "0", "abstention": "Unnecessary"},
        {"out_of_scope": "YES"},
    ],
)
def test_other_consistent_ratings_are_accepted(pack, change) -> None:
    key, blanks = pack
    edit = lambda output, slot: change if (output, slot) == ("output-07", 1) else None  # noqa: E731
    _first(key, _filled(blanks["first"], edit))


def test_missing_repeated_unknown_and_malformed_rows_are_refused(pack) -> None:
    key, blanks = pack
    lines = _filled(blanks["first"]).splitlines()
    for text, message in (
        ("\n".join(lines[:-1]), "slot 2: not rated"),
        ("\n".join([*lines, lines[1]]), "slot 1: rated twice"),
        ("\n".join([*lines, lines[1].replace("output-01", "output-99")]), "no such output"),
        ("\n".join([*lines, lines[1].replace(",1,", ",3,", 1)]), "no such output and slot"),
        ("\n".join([*lines, "output-01,1"]), "wrong number of columns"),
        ("\n".join(lines[1:]), "the columns must be"),
    ):
        with pytest.raises(RatingRefused, match=message):
            _first(key, text)
    with pytest.raises(RatingRefused, match="and 100 more$"):
        _first(key, lines[0])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"rater": "someone@example.invalid"}, "neutral label"),
        ({"rater": ""}, "neutral label"),
        ({"started_on": "soon"}, "YYYY-MM-DD"),
        ({"started_on": "2027-01-04"}, "starts before it ends"),
        ({"completed_on": "2027-02-01"}, "ends by today"),
    ],
)
def test_who_and_when_are_checked(pack, change, message) -> None:
    key, blanks = pack
    with pytest.raises(RatingRefused, match=message):
        _first(key, _filled(blanks["first"]), **change)


def test_the_same_rater_waits_seven_days(pack) -> None:
    key, blanks = pack
    first = _first(key, _filled(blanks["first"]))
    text = _filled(blanks["second"])

    def second(rater: str, started: str, **change) -> dict:
        facts = {"started_on": started, "completed_on": "2027-01-20", "first": first, **change}
        return ratings.accept(
            text, key, "second", rater=rater, rater_kind="person", today=TODAY, **facts
        )

    assert second("B", "2027-01-03")["agreement_kind"] == "inter-rater"
    assert second("a", "2027-01-10")["agreement_kind"] == "intra-rater"
    with pytest.raises(RatingRefused, match="at least 7 days"):
        second("A", "2027-01-09")
    with pytest.raises(RatingRefused, match="needs the first"):
        second("B", "2027-01-10", first=None)


GIVEN = {"handed_out_on": "2027-01-04", "instructions_sha256": "ab" * 32}
MODEL = "claude-example-5-6"


def _by_model(key: dict, text: str, first: dict | None, **change) -> dict:
    facts = {
        "rater": "M",
        "rater_kind": "model",
        "model": MODEL,
        "handout": GIVEN,
        "started_on": "2027-01-04",  # the day after the first rating: no 7-day gap
        "completed_on": "2027-01-04",
        "first": first,
    }
    return ratings.accept(text, key, "second", today=TODAY, **{**facts, **change})


def test_a_models_rating_is_a_kind_of_its_own_with_its_id_and_limits(pack) -> None:
    key, blanks = pack
    first = _first(key, _filled(blanks["first"]))
    second = _by_model(key, _filled(blanks["second"]), first)
    assert second["agreement_kind"] == "human-model" and second["rater_kind"] == "model"
    assert second["model"] == {"id": MODEL, "instructions_sha256": "ab" * 32}
    found = ratings.agreement(key, first, second)
    assert found["kind"] == "human-model" and found["model"] == second["model"]
    assert found["rated_on"] == ["2027-01-04", "2027-01-04"]
    assert "One model rated 20 outputs once. No second person" in found["limits"][0]
    # A person's second rating carries neither.
    person = ratings.agreement(key, first, {**second, "agreement_kind": "inter-rater"})
    assert "limits" not in person and "model" not in person


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"model": None}, "exact model id"),
        ({"model": "opus"}, "exact model id"),
        ({"model": "claude-opus"}, "exact model id"),
        ({"model": "claude-5-latest"}, "exact model id"),
        ({"handout": None}, "only what was handed out"),
        ({"rater": "a"}, "another label"),
        ({"rater_kind": "agent"}, "a person or a model"),
        ({"rater_kind": "person"}, "a person's rating has no model id"),
        ({"started_on": "2027-01-03"}, "after its sheet was handed out"),
        ({"first": None}, "needs the first one"),
    ],
)
def test_a_models_rating_needs_its_facts(pack, change, message) -> None:
    key, blanks = pack
    first = _first(key, _filled(blanks["first"]))
    with pytest.raises(RatingRefused, match=message):
        _by_model(key, _filled(blanks["second"]), **{"first": first, **change})


def test_a_model_never_makes_the_rating_that_scores(pack) -> None:
    key, blanks = pack
    with pytest.raises(RatingRefused, match="a person makes it"):
        _first(key, _filled(blanks["first"]), rater_kind="model", model=MODEL, handout=GIVEN)


EMPTY = dict.fromkeys(ratings.RATED, "")


def test_a_slot_a_model_left_empty_is_not_rated_and_not_agreed(pack) -> None:
    key, blanks = pack
    first = _first(key, _filled(blanks["first"]))

    def skip(output: str, slot: int):
        return {**EMPTY, "note": "two readings"} if (output, slot) == ("second-03", 1) else None

    text = _filled(blanks["second"], skip)
    second = _by_model(key, text, first)
    assert second["ratings"]["second-03"][0] == {"not_rated": True, "note": "two readings"}
    found = ratings.agreement(key, first, second)
    assert found["slots_not_rated"] == 1
    assert (found["dimensions"]["pass"]["slots"], found["dimensions"]["pass"]["agree"]) == (39, 39)
    # Without a note, or half filled, it is a mistake. A person rates every slot.
    with pytest.raises(RatingRefused, match="second-03 slot 1: correctness is"):
        _by_model(key, text.replace("two readings", ""), first)
    with pytest.raises(RatingRefused, match="second-03 slot 1: correctness is"):
        _by_model(
            key,
            _filled(blanks["second"], lambda o, s: {**(skip(o, s) or {}), "out_of_scope": "no"}),
            first,
        )
    with pytest.raises(RatingRefused, match="second-03 slot 1: correctness is"):
        _by_model(key, text, first, rater_kind="person", model=None, rater="B")
    with pytest.raises(RatingRefused, match="no slot is rated"):
        _by_model(key, _filled(blanks["second"], lambda *_: {**EMPTY, "note": "x"}), first)


def test_a_changed_handout_is_not_read(tmp_path) -> None:
    target = tmp_path / "model"
    hashes = ratings.write_handout(target, "the sheet", "the,csv", b"the rules")
    assert sorted(item.name for item in target.iterdir()) == [
        "instructions.md",
        "ratings.csv",
        "sheet.md",
    ]
    assert ratings.read_handout(target, hashes) == "the,csv"
    for name in ("instructions", "sheet"):
        path = target / f"{name}.md"
        saved = path.read_text()
        path.write_text("other")
        with pytest.raises(RatingRefused, match=f"{name}.md changed"):
            ratings.read_handout(target, hashes)
        path.write_text(saved)
    (target / "ratings.csv").unlink()
    with pytest.raises(RatingRefused, match="not readable"):
        ratings.read_handout(target, hashes)


def test_the_instructions_name_the_files_the_columns_and_the_limits() -> None:
    text = " ".join(repo_root().joinpath(*ratings.MODEL_INSTRUCTIONS).read_text().split())
    for said in (
        "Read only these three files.",
        "Do not use the web",
        "do not guess",
        "not rated",
        *(f"`{name}`" for name in ratings.RATED),
    ):
        assert said in text
    assert not any(word in text for word in ("B2", "B0", "luna", "gpt"))


# ---- results -------------------------------------------------------------------------

ENTRIES = [
    {"claim": True, "citations": [RULE]},
    {"claim": True, "citations": [OTHER]},
    {"claim": False, "citations": []},
    {"claim": True, "citations": None},
]
ANSWER = {"gold": "answer", "accepted": [RULE]}
ABSTAIN = {"gold": "abstain", "accepted": []}


def _rated(**change) -> dict:
    base = {
        "entries": [1],
        "correctness": 2,
        "abstention": "none",
        "unsupported_statements": 0,
        "out_of_scope": False,
    }
    return {**base, **change}


@pytest.mark.parametrize(
    ("slot", "rated", "reasons"),
    [
        (ANSWER, _rated(), []),
        (ANSWER, _rated(entries=[1, 2]), []),
        (ANSWER, _rated(correctness=1), ["correctness 1"]),
        (ANSWER, _rated(entries=[2]), ["no accepted citation"]),
        (ANSWER, _rated(entries=[4]), ["citations not recorded"]),
        (ANSWER, _rated(entries=[1, 4]), []),
        (ANSWER, _rated(unsupported_statements=1), ["unsupported statement"]),
        (ANSWER, _rated(out_of_scope=True), ["out-of-scope content"]),
        (
            ANSWER,
            _rated(entries=[3], correctness=0, abstention="unnecessary"),
            ["correctness 0", "no accepted citation", "unnecessary abstention"],
        ),
        (ABSTAIN, _rated(entries=[3], correctness=None, abstention="correct"), []),
        (
            ABSTAIN,
            _rated(correctness=None, abstention="missed"),
            ["missed abstention"],
        ),
        (
            ABSTAIN,
            _rated(entries=[3], correctness=None, abstention="correct", out_of_scope=True),
            ["out-of-scope content"],
        ),
    ],
)
def test_when_a_slot_passes(slot, rated, reasons) -> None:
    assert ratings.slot_failures(slot, rated, ENTRIES) == reasons


def test_the_report_keeps_every_scheduled_slot() -> None:
    rows, records, labels = _campaign()
    labels["pol-42"] = _label(("abstain", "abstain"), handoff_allowed=True)
    rows[6].update(policy_answer=None, handed_off=True)  # B2: passes both abstain slots
    rows[0].update(policy_answer=None, status="unstarted")  # B2: fails both slots
    for row in rows[7:12]:  # the case's other runs abstain twice
        row["policy_answer"] = {"entries": [_entry(None), _entry(None)]}
        row["policy_citations"] = [[], []]
    key, rounds = ratings.build(rows, records, labels, PASSAGES, **SEEDS)
    wrong = next(name for name, item in key["outputs"].items() if item["index"] == 1)
    doubled = {name for name, item in key["outputs"].items() if item["case_id"] == "pol-42"}

    def edit(output: str, slot: int):
        if output in doubled:
            return {**GOOD[1], "entries": str(slot)}
        return {"correctness": "1"} if (output, slot) == (wrong, 1) else None

    first = _first(key, _filled(ratings.blank(rounds["first"]), edit))
    found = ratings.report(key, first)
    b2, b0 = found["B2"], found["B0"]
    assert (b2["answer_slots"], b2["answer_slots_passed"]) == (27, 25)
    assert (b2["abstain_slots"], b2["abstained_correctly"]) == (33, 32)
    assert b2["abstention_accuracy"] == pytest.approx(32 / 33)
    assert b2["outputs_without_an_answer"] == {"unstarted": 1, "whole-ticket handoff": 1}
    assert b2["correctness"] == {"1": 1, "2": 25}
    assert b2["failure_reasons"] == {"correctness below 2": 1}
    assert b0["policy_slot_pass_rate"] == 1.0 and b0["outputs_rated"] == 30
    results = ratings.run_results(key, first)
    assert len(results) == 60 and {index for index, passed in results.items() if not passed} == {
        0,
        1,
    }


def test_agreement_is_counted_per_dimension(pack) -> None:
    key, blanks = pack
    first = _first(key, _filled(blanks["first"]))

    def edit(output: str, slot: int):
        if (output, slot) == ("second-03", 1):
            return {"correctness": "1"}
        return {"out_of_scope": "yes"} if (output, slot) == ("second-04", 2) else None

    second = ratings.accept(
        _filled(blanks["second"], edit),
        key,
        "second",
        rater="B",
        rater_kind="person",
        started_on="2027-01-10",
        completed_on="2027-01-10",
        today=TODAY,
        first=first,
    )
    found = ratings.agreement(key, first, second)
    assert found["kind"] == "inter-rater" and found["outputs"] == {"B2": 10, "B0": 10}
    correctness = found["dimensions"]["correctness"]
    assert (correctness["slots"], correctness["agree"]) == (20, 19)
    assert correctness["first_to_second"] == {"2 -> 1": 1, "2 -> 2": 19}
    assert found["dimensions"]["out_of_scope"]["share"] == 39 / 40
    assert found["dimensions"]["abstention"]["share"] == 1.0
    assert found["dimensions"]["pass"]["agree"] == 38
