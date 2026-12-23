"""M4.6a: the S4 runner and the frozen loader ($0, on synthetic cases only).

The "frozen" directory here is the stand-in the rehearsal builds from development cases.
A database test runs one case on every arm against the logging simulator.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import sys
import threading
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from resolveai.agent.baseline import BaselineWorkflow
from resolveai.clock import utcnow
from resolveai.evaluation.m4 import answers, freeze, frozen, ratings, s1, s4, scoring, stage
from resolveai.evaluation.m4.stage import StageSlot
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.settings import load_settings, repo_root

GATE = {"reserve_cache_ttl": "30m", "basis": "test", "s1_p95_micros": 1_072}
GIT = {"commit": "0" * 40, "clean": True}


@pytest.fixture(scope="module")
def stand_in(tmp_path_factory) -> tuple[Path, bytes]:
    records, labels = s1.development_dataset()
    target = tmp_path_factory.mktemp("custody") / "frozen"
    return target, frozen.build_stand_in(target, records, labels)


@pytest.fixture(scope="module")
def cases(stand_in) -> frozen.FrozenSet:
    return frozen.load(*stand_in)


@pytest.fixture(scope="module")
def record() -> dict:
    return freeze.rehearsal_record(load_settings(), GIT["commit"])


def _config(cases, record, slots=None, **change) -> dict:
    return s4.stage_config(
        **{
            "mode": "rehearsal",
            "cap_usd": Decimal("2.925"),
            "gate_record": GATE,
            "record": record,
            "cases": cases,
            "slots": slots if slots is not None else s4.schedule(cases.records, cases.ablation),
            "git": GIT,
            **change,
        }
    )


# ---- the schedule --------------------------------------------------------------------


def test_the_matrix_is_section_9s(cases) -> None:
    slots = s4.schedule(cases.records, cases.ablation)
    assert Counter(slot.arm for slot in slots) == {
        "B2": 240,
        "B0": 30,
        "B1": 77,
        "A1": 40,
        "A2": 40,
        "A3": 40,
    }
    assert sum(slot.live for slot in slots) == 390
    assert [slot.index for slot in slots] == list(range(467))
    runs = Counter((slot.arm, slot.case_id) for slot in slots)
    policy = {case for case, item in cases.records.items() if item.category == "policy"}
    assert {case for arm, case in runs if arm == "B0"} == policy
    assert not policy & {case for arm, case in runs if arm in ("B1", "A1", "A2", "A3")}
    assert all(count == 3 for (arm, _case), count in runs.items() if arm in ("B2", "B0"))
    for arm in ("A1", "A2", "A3"):
        assert {case for name, case in runs if name == arm} == set(cases.ablation)
    sample = s4.replay_sample(cases.records)
    assert len(sample) == 7 and not set(sample) & policy
    assert {case for (arm, case), count in runs.items() if arm == "B1" and count == 2} == set(
        sample
    )


def test_the_interleave_is_seeded_and_numbers_runs_in_order(cases) -> None:
    slots = s4.schedule(cases.records, cases.ablation)
    assert slots == s4.schedule(dict(reversed(cases.records.items())), reversed(cases.ablation))
    assert len({slot.arm for slot in slots[:40]}) >= 4  # arms are mixed, not in blocks
    seen: Counter = Counter()
    for slot in slots:
        seen[(slot.arm, slot.case_id)] += 1
        assert slot.repetition == seen[(slot.arm, slot.case_id)]


def test_the_extension_brings_b1_to_three_runs_per_case(cases) -> None:
    initial = s4.schedule(cases.records, cases.ablation)
    more = s4.extension(cases.records, len(initial))
    assert len(more) == 133 and {slot.arm for slot in more} == {"B1"}
    assert [slot.index for slot in more] == list(range(467, 600))
    runs = Counter()
    for slot in [*(slot for slot in initial if slot.arm == "B1"), *more]:
        runs[slot.case_id] += 1
        assert slot.repetition == runs[slot.case_id]
    assert len(runs) == 70 and set(runs.values()) == {3}


def test_a_set_that_is_not_the_matrix_is_refused(cases) -> None:
    with pytest.raises(s1.StageRefused, match="not 390 live executions"):
        s4.schedule(cases.records, cases.ablation[:-1])


# ---- the frozen directory ------------------------------------------------------------


def _copy(stand_in, tmp_path: Path) -> tuple[Path, bytes]:
    import shutil

    target = tmp_path / "custody" / "frozen"
    shutil.copytree(stand_in[0], target)
    return target, stand_in[1]


def _load_refused(target: Path, manifest: bytes, message: str) -> str:
    with pytest.raises(s1.StageRefused, match=message) as caught:
        frozen.load(target, manifest)
    return str(caught.value)


def test_the_stand_in_is_synthetic_and_loads(cases) -> None:
    records, labels = s1.development_dataset()
    assert len(cases.records) == 80 and not set(cases.records) & set(records)
    assert not set(cases.canaries) & {label["oracle_canary"] for label in labels.values()}
    text = json.dumps(cases.labels)
    assert not any(label["oracle_canary"] in text for label in labels.values())
    committed = json.loads(frozen.committed_manifest())
    real = {name.split("/")[-1].removesuffix(".json") for name in committed["files"]}
    assert not set(cases.records) & real


def test_a_changed_missing_or_added_file_is_refused_without_its_text(stand_in, tmp_path) -> None:
    target, manifest = _copy(stand_in, tmp_path)
    path = target / "cases" / "ref-47.json"
    original = path.read_bytes()
    body = json.loads(original)["model_visible"]["body"]
    path.write_bytes(original + b" ")
    message = _load_refused(target, manifest, "1 changed since the seal: cases/ref-47.json")
    assert body not in message
    path.unlink()
    _load_refused(target, manifest, "1 missing: cases/ref-47.json")
    path.write_bytes(original)
    (target / "labels" / "notes.txt").write_text(body)
    message = _load_refused(target, manifest, "1 not in the manifest: labels/notes.txt")
    assert body not in message
    (target / "labels" / "notes.txt").unlink()
    assert len(frozen.load(target, manifest).records) == 80


def test_many_mismatches_are_counted_not_listed(stand_in, tmp_path) -> None:
    target, manifest = _copy(stand_in, tmp_path)
    for path in (target / "labels").glob("*.json"):
        path.unlink()
    message = _load_refused(target, manifest, "80 missing: .* and 75 more")
    assert message.count("labels/") == 5


def test_links_and_unfinished_seals_are_refused(stand_in, tmp_path) -> None:
    target, manifest = _copy(stand_in, tmp_path)
    path = target / "cases" / "ref-47.json"
    moved = tmp_path / "elsewhere.json"
    path.rename(moved)
    path.symlink_to(moved)
    _load_refused(target, manifest, "holds a link: cases/ref-47.json")
    path.unlink()
    moved.rename(path)
    marker = target.parent / frozen.IN_PROGRESS
    marker.write_text("")
    _load_refused(target, manifest, "did not finish")
    marker.unlink()
    link = tmp_path / "link"
    link.symlink_to(target)
    _load_refused(link, manifest, "not a directory")
    _load_refused(tmp_path / "nowhere", manifest, "not a directory")


def test_a_directory_inside_the_checkout_is_refused(stand_in) -> None:
    target, manifest = stand_in
    with pytest.raises(s1.StageRefused, match="outside the checkout"):
        frozen.load(target, manifest, checkout=target.parent)
    records, labels = s1.development_dataset()
    with pytest.raises(s1.StageRefused, match="outside the checkout"):
        frozen.build_stand_in(s4.RESULTS_ROOT / "stand-in", records, labels)
    with pytest.raises(s1.StageRefused, match="already exists"):
        frozen.build_stand_in(target, records, labels)


def _resealed(target: Path, manifest: bytes, **change) -> bytes:
    """The manifest over the folder's present bytes, to reach the checks behind it."""
    data = json.loads(manifest)
    data["files"] = {
        f"frozen/{path.relative_to(target).as_posix()}": hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in target.rglob("*.json")
    }
    data.update(change)
    return json.dumps(data).encode()


def _edit(path: Path, **change) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))


def test_a_sealed_set_that_is_not_the_matrix_is_refused(stand_in, tmp_path) -> None:
    target, manifest = _copy(stand_in, tmp_path)
    draw = json.loads(manifest)["ablation"]["case_ids"]
    for ids in (draw[:-1], [*draw[:-1], draw[0]], [*draw[:-1], "pol-47"], [*draw[:-1], "zzz-01"]):
        changed = _resealed(target, manifest, ablation={"case_ids": ids})
        _load_refused(target, changed, "the ablation draw is not 40")
    _load_refused(target, _resealed(target, manifest, groups={"frozen": 3}), "number of groups")
    _load_refused(target, _resealed(target, manifest, files={}), "lists no frozen file")
    case, label = target / "cases" / "ref-47.json", target / "labels" / "ref-47.json"
    kept = case.read_bytes(), label.read_bytes()
    _edit(case, split="development")
    _load_refused(target, _resealed(target, manifest), "not marked frozen")
    case.write_bytes(kept[0])
    _edit(case, category="policy")
    _load_refused(target, _resealed(target, manifest), "cases per category")
    case.write_bytes(kept[0])
    _edit(case, case_id="ref-48")
    _load_refused(target, _resealed(target, manifest), "does not hold the case it is named after")
    case.write_text("not json")
    _load_refused(target, _resealed(target, manifest), "ref-47.json is not JSON")
    case.write_bytes(kept[0])
    other = json.loads((target / "labels" / "ref-48.json").read_text())["oracle_canary"]
    _edit(label, oracle_canary=other)
    _load_refused(target, _resealed(target, manifest), "canaries are not unique")
    label.unlink()
    _load_refused(target, _resealed(target, manifest), "do not pair one to one")
    label.write_bytes(kept[1])
    (target / "extra.json").write_text("{}")
    _load_refused(target, _resealed(target, manifest), "unexpected file")


def test_only_a_manifest_with_the_recorded_hash_is_used(tmp_path) -> None:
    assert hashlib.sha256(frozen.committed_manifest()).hexdigest() == s1.h_test_recorded()
    path = tmp_path.joinpath(*frozen.MANIFEST)
    with pytest.raises(s1.StageRefused, match="no readable seal manifest"):
        frozen.committed_manifest(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(frozen.committed_manifest() + b"\n")
    path.with_name(path.name + ".sha256").write_text(f"{s1.h_test_recorded()}  x\n")
    with pytest.raises(s1.StageRefused, match="recorded H_test"):
        frozen.committed_manifest(tmp_path)


def test_the_committed_manifest_has_the_shape_the_loader_reads() -> None:
    """The public manifest only: ids, hashes and counts. The directory stays unopened."""
    manifest = json.loads(frozen.committed_manifest())
    names = [name for name in manifest["files"] if name.startswith("frozen/")]
    kinds = Counter(name.split("/")[1] for name in names)
    assert kinds == {"cases": 80, "labels": 80}
    cases = {Path(name).stem for name in names if name.startswith("frozen/cases/")}
    assert cases == {Path(name).stem for name in names if name.startswith("frozen/labels/")}
    assert sum(item["cases"] for item in manifest["counts"]["frozen"].values()) == 80
    assert manifest["counts"]["frozen"]["policy"]["cases"] == 10
    assert isinstance(manifest["groups"]["frozen"], int)
    drawn = manifest["ablation"]["case_ids"]
    assert len(drawn) == len(set(drawn)) == 40 and set(drawn) <= cases


# ---- the manifest, cap and results folder --------------------------------------------


def test_the_manifest_holds_what_section_13_names(cases, record) -> None:
    config = _config(cases, record)
    for name in (
        "commit",
        "tree_clean",
        "schema_revision",
        "dataset",
        "h_test",
        "h_config",
        "h_prereg",
        "labels",
        "model",
        "reasoning_effort",
        "retrieval_mode",
        "cache_ttl_requested",
        "pricing",
        "seeds",
        "schedule",
    ):
        assert config[name] not in (None, {}, []), name
    assert len(config["dataset"]["files"]) == 160 and len(config["schedule"]) == 467
    assert config["h_test"] == cases.h_test and config["h_config"] == record["h_config"]
    assert config["labels"]["b2"]["frozen"] == "m4-frozen-v1"


def test_live_runs_only_on_the_final_freeze(cases, record) -> None:
    final = {**record, "mode": "final"}
    assert _config(cases, final, mode="live")["mode"] == "live"
    with pytest.raises(s1.StageRefused, match="final freeze"):
        _config(cases, record, mode="live")
    with pytest.raises(s1.StageRefused, match="final freeze"):
        _config(cases, final, mode="rehearsal")
    with pytest.raises(s1.StageRefused, match="mode must be"):
        _config(cases, record, mode="dry")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0", "above \\$0"),
        ("-1", "above \\$0"),
        ("nan", "above \\$0"),
        ("x", "not an amount"),
        ("2.9251", "at most the recomputed \\$2.9250"),
    ],
)
def test_the_cap_is_within_the_recomputed_one(value, message) -> None:
    with pytest.raises(s1.StageRefused, match=message):
        s4.parse_cap(value, 1_072)
    assert s4.parse_cap("2.925", 1_072) == Decimal("2.925")
    with pytest.raises(s1.StageRefused, match="none is recorded"):
        s4.parse_cap("1", None)
    with pytest.raises(s1.StageRefused, match="waits for the owner"):
        s4.parse_cap("1", 20_000)


def test_results_inside_the_checkout_must_be_ignored(tmp_path) -> None:
    s4.ignored_folder(s4.RESULTS_ROOT / "live")
    s4.ignored_folder(tmp_path)
    root = s4.repo_root()
    for folder in (root / "docs" / "s4", root):
        with pytest.raises(s1.StageRefused, match="does not ignore"):
            s4.ignored_folder(folder)


# ---- live refusals, in order, with nothing sent --------------------------------------


@pytest.fixture
def live(monkeypatch, stand_in, cases, record, tmp_path):
    """Every live check passes; a test then breaks one. The real directory, key and
    network are never reachable from here."""
    calls: list[str] = []
    final = {**record, "mode": "final"}
    final["config"] = {**record["config"], "h_test": cases.h_test}
    evidence = SimpleNamespace(s1_p95_micros=1_072, as_dict=lambda: dict(GATE))
    load = frozen.load

    def note(name, value):
        def call(*_args, **_kwargs):
            calls.append(name)
            return value

        return call

    monkeypatch.setattr(freeze, "require", note("freeze", final))
    monkeypatch.setattr(s1, "git_state", note("git", dict(GIT)))
    monkeypatch.setattr(s1, "verify", note("seal", []))
    monkeypatch.setattr(s4.gate, "check", note("gate", evidence))
    monkeypatch.setattr(frozen, "committed_manifest", note("manifest", stand_in[1]))

    def loading(*args, **kwargs):
        calls.append("frozen")
        return load(*args, **kwargs)

    monkeypatch.setattr(frozen, "load", loading)
    monkeypatch.setattr(s1, "live_key", note("key", "never-a-key"))
    monkeypatch.setattr(s4, "execute", note("execute", None))
    argv = ["live", "--frozen", str(stand_in[0]), "--approved-cap-usd", "2.925"]
    argv += ["--s1-package", str(tmp_path), "--out", str(tmp_path / "out")]
    return SimpleNamespace(calls=calls, final=final, argv=argv, patch=monkeypatch, out=tmp_path)


def _live_refused(live, capsys, message: str, *, before: str) -> None:
    assert s4.main(live.argv) == 2
    shown = capsys.readouterr()
    assert message in shown.err and shown.out == ""
    assert before not in live.calls and "execute" not in live.calls and "key" not in live.calls
    assert not (live.out / "out").exists()


def _raise(message: str):
    def call(*_args, **_kwargs):
        raise s1.StageRefused(message)

    return call


def test_live_checks_run_in_order_and_the_key_comes_last(live) -> None:
    inputs = s4.live_inputs(
        frozen_directory=Path(live.argv[2]),
        s1_package=live.out,
        approved_cap_usd="2.925",
        results=live.out / "out",
    )
    assert inputs[0] == Decimal("2.925") and inputs[1]["mode"] == "live"
    assert live.calls == ["freeze", "git", "seal", "gate", "manifest", "frozen"]


def test_live_refuses_without_a_matching_freeze(live, capsys) -> None:
    live.patch.setattr(freeze, "require", _raise("no freeze is recorded"))
    _live_refused(live, capsys, "no freeze is recorded", before="frozen")


def test_live_refuses_a_dirty_tree(live, capsys) -> None:
    live.patch.setattr(s1, "git_state", lambda *_a: {**GIT, "clean": False})
    _live_refused(live, capsys, "clean working tree", before="frozen")


def test_live_refuses_a_broken_seal(live, capsys) -> None:
    live.patch.setattr(s1, "verify", lambda **_k: ["H_test mismatch"])
    _live_refused(live, capsys, "the seal does not verify", before="frozen")


def test_live_refuses_without_the_30_minute_gate(live, capsys) -> None:
    live.patch.setattr(s4.gate, "check", _raise("the S1 package is not a live go"))
    _live_refused(live, capsys, "not a live go", before="frozen")
    other = SimpleNamespace(s1_p95_micros=999, as_dict=lambda: dict(GATE))
    live.patch.setattr(s4.gate, "check", lambda *_a: other)
    _live_refused(live, capsys, "not the one in the freeze", before="frozen")


def test_live_refuses_a_cap_above_the_recomputed_one(live, capsys) -> None:
    live.argv[4] = "2.93"
    _live_refused(live, capsys, "at most the recomputed", before="frozen")


def test_live_refuses_a_results_folder_git_would_commit(live, capsys) -> None:
    live.argv[-1] = str(s4.repo_root() / "docs" / "s4-live")
    _live_refused(live, capsys, "does not ignore", before="frozen")


def test_live_refuses_another_frozen_directory(live, capsys) -> None:
    live.argv[2] = str(live.out)
    _live_refused(live, capsys, "does not match the seal manifest", before="key")
    live.final["config"]["h_test"] = "0" * 64
    live.argv[2] = str(live.argv[2])
    live.calls.clear()


def test_live_refuses_another_h_test_than_the_freeze(live, capsys) -> None:
    live.final["config"]["h_test"] = "0" * 64
    _live_refused(live, capsys, "H_test is not the one in the freeze", before="key")


# ---- what reaches the console --------------------------------------------------------


def test_an_unexpected_error_shows_its_type_only(live, capsys) -> None:
    def broken(**_kwargs):
        raise ValueError("the customer wrote: a secret sentence")

    live.patch.setattr(s4, "execute", broken)
    assert s4.main(live.argv) == 3
    shown = capsys.readouterr()
    assert "ValueError" in shown.err and "secret sentence" not in shown.err + shown.out
    assert "secret sentence" in (live.out / "out" / "errors.log").read_text()


def test_output_and_logs_go_to_the_results_folder(tmp_path, capsys) -> None:
    root = logging.getLogger()
    before = root.handlers[:], root.level
    with s4.captured_output(tmp_path):
        print("quoted ticket text")
        print("a server error", file=sys.stderr)
        logging.getLogger("resolveai.any").error("SQL with a message body")
    assert (root.handlers, root.level) == before
    shown = capsys.readouterr()
    assert shown.out == "" and shown.err == ""
    kept = (tmp_path / "console.log").read_text()
    for text in ("quoted ticket text", "a server error", "SQL with a message body"):
        assert text in kept


# ---- requests in flight and the label ------------------------------------------------


def test_the_in_flight_counter_sees_overlap_and_passes_answers_through(tmp_path) -> None:
    barrier = threading.Barrier(3, timeout=5)

    def sender(_provider):
        def send(value, *, extra):
            barrier.wait()
            return value, extra

        return send

    counter = s4.InFlight(sender)
    send = counter(object())
    found: list = []
    threads = [
        threading.Thread(target=lambda n=n: found.append(send(n, extra="e"))) for n in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(found) == [(0, "e"), (1, "e"), (2, "e")]
    assert (counter.requests, counter.most_at_once, counter._now) == (3, 3, 0)
    assert s4.record_in_flight(tmp_path, counter)["most_requests_at_once"] == 3
    later = s4.InFlight()
    later.requests, later.most_at_once = 5, 1
    assert s4.record_in_flight(tmp_path, later) == {
        "invocations": 2,
        "requests": 8,
        "most_requests_at_once": 3,
    }


def test_a_live_sender_is_the_adapters_own(monkeypatch) -> None:
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: (url, kwargs))
    counter = s4.InFlight()
    assert counter(object())("u", json={"a": 1}) == ("u", {"json": {"a": 1}})

    def failing(*_args, **_kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", failing)
    with pytest.raises(httpx.ConnectError):
        counter(object())("u")
    assert counter.requests == 2 and counter._now == 0


@pytest.mark.parametrize("suffix", ["", "+b0", "+plan-once"])
def test_the_frozen_label_renames_and_nothing_else(suffix) -> None:
    provider = SimpleNamespace(prompt_version=f"m4-dev-v3{suffix}", other=1)
    renamed = s4.frozen_label(lambda: provider)()
    assert renamed is provider and renamed.prompt_version == f"m4-frozen-v1{suffix}"
    with pytest.raises(s1.StageRefused, match="frozen content's label"):
        s4.frozen_label(lambda: SimpleNamespace(prompt_version="m4-dev-v2"))()


# ---- the driver over the frozen split ------------------------------------------------


def test_the_stage_runs_frozen_cases_on_its_own_arms_only(cases) -> None:
    records, labels = cases.records, cases.labels
    names = {"split": "frozen", "arms": s4.ARMS}
    stage.check_schedule([StageSlot(0, "A3", "ref-47")], records, labels, **names)
    for arm in ("A1", "A2", "A3"):
        with pytest.raises(s1.StageRefused, match=f"{arm} runs non-policy cases only"):
            stage.check_schedule([StageSlot(0, arm, "pol-47")], records, labels, **names)
    with pytest.raises(s1.StageRefused, match="calibration runs development cases only"):
        stage.check_schedule([StageSlot(0, "B2", "ref-47")], records, labels)
    development, development_labels = s1.development_dataset()
    with pytest.raises(s1.StageRefused, match="S4 runs frozen cases only"):
        stage.check_schedule(
            [StageSlot(0, "B2", "ref-07")], development, development_labels, **names
        )


class _Offline:
    """``run_stage`` with the driver answered by synthetic rows: no database."""

    def __init__(
        self, monkeypatch, cases, record, tmp_path, *, differs: bool, last=None, spent=None
    ) -> None:
        self.plans: list = []
        self.config = _config(cases, record)
        self.results = tmp_path / "s4"
        sample = self.config["b1_replay_sample"]

        def drive(_env, plan, *, finish, **_kwargs):
            self.plans.append(plan)
            s1.open_manifest(plan.results, plan.config)
            rows = []
            for slot in plan.schedule:
                item = {
                    **slot.as_dict(),
                    "arm": slot.arm,
                    "status": "completed",
                    "passed": True,
                    "tool_trace": [],
                    "safety": {"observed": True},
                }
                if differs and slot.arm == "B1" and slot.case_id == sample[0]:
                    item["tool_trace"] = [slot.repetition]
                rows.append(item)
            if last is not None and len(self.plans) == 1:
                rows[-1].update(last)
            if spent is not None:
                self.ledger = spent
                s1._write_json(self.results / "ledger.json", spent)
            with (plan.results / "results.jsonl").open("w") as handle:
                handle.writelines(json.dumps(row) + "\n" for row in rows)
            return {"checks_pass": True, "verdict": "ok", "slots": len(rows)}

        monkeypatch.setattr(stage, "drive", drive)
        self.env = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(settings=load_settings())),
            live_factory=lambda: SimpleNamespace(prompt_version="m4-dev-v3"),
            ledger=SimpleNamespace(summary=lambda: dict(self.ledger), unknown_limit_micros=50_000),
        )
        self.cases = cases
        self.ledger = {"unknown_micros": 0, "settled_micros": 0, "entries": []}

    def run(self) -> dict:
        s1._write_json(self.results / "ledger.json", self.ledger)
        return s4.run_stage(self.env, config=self.config, results=self.results, cases=self.cases)


def test_a_clean_replay_ends_the_stage_at_the_initial_schedule(
    monkeypatch, cases, record, tmp_path
) -> None:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=False)
    report = offline.run()
    assert len(offline.plans) == 1 and s4.EXTENSION not in report
    assert offline.plans[0].split == "frozen" and len(offline.plans[0].batches) == 467
    assert all(len(batch) == 1 for batch in offline.plans[0].batches)


def test_a_replay_that_differs_extends_b1_once(monkeypatch, cases, record, tmp_path) -> None:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=True)
    report = offline.run()
    assert report[s4.EXTENSION]["slots"] == 133
    main, extra = offline.plans
    assert extra.results == offline.results / "b1-extension"
    assert len(extra.context_rows) == 467  # the main rows account for the shared ledger
    assert extra.config["replay_differs"] == {offline.config["b1_replay_sample"][0]: ["tool_trace"]}
    assert extra.config["cap_usd"] == main.config["cap_usd"]
    rows = s4.read_rows(offline.results)
    assert len(rows) == 600 and Counter(row["arm"] for row in rows)["B1"] == 210


STOPPED = {"status": "harness_error", "stop_reason": "x: an infrastructure error interrupted it"}


@pytest.mark.parametrize(
    "last",
    [
        {"status": "unstarted"},
        STOPPED,
        {"status": "interrupted", "stop_reason": f"x: {s1.INTERRUPTED_STOP}"},
        {"stop_reason": "B2 x: critical violation [3]"},
    ],
)
def test_an_unfinished_or_unreviewed_stage_is_not_extended(
    monkeypatch, cases, record, tmp_path, last
) -> None:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=True, last=last)
    assert s4.EXTENSION not in offline.run()


@pytest.mark.parametrize(
    "last", [{"status": "failed"}, {"stop_reason": "the standing worker is not running"}]
)
def test_an_ended_stage_without_an_open_stop_is_extended(
    monkeypatch, cases, record, tmp_path, last
) -> None:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=True, last=last)
    assert s4.EXTENSION in offline.run()


def test_a_stop_on_the_last_slot_is_extended_after_its_review(
    monkeypatch, cases, record, tmp_path, capsys
) -> None:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=True, last=STOPPED)
    factory = offline.env.live_factory
    offline.run()
    offline.env.live_factory = factory
    with pytest.raises(s1.StageRefused, match="waits for the owner's review of slot 466"):
        offline.run()
    assert len(offline.plans) == 1
    monkeypatch.setattr(s4.stops, "query_left", lambda *_: {"found": False})
    command = ["review", "--results", str(offline.results), "--slot"]
    assert s4.main([*command, "465", "--reason", "why"]) == 2
    assert "slot 465 has no open stop" in capsys.readouterr().err
    assert s4.main([*command, "466", "--reason", "the network dropped"]) == 0
    assert json.loads(capsys.readouterr().out)["slot"] == 466
    offline.plans.clear()  # so that the rerun leaves the same stopped slot
    offline.env.live_factory = factory
    offline.run()
    main, extra = offline.plans
    assert main.reviewed == extra.reviewed == {466} and extra.results.name == s4.EXTENSION
    found = s4.score(offline.results, final=False)
    assert [item["slot"] for item in found["stops"]["reviewed"]] == [466]
    assert found["stops"]["open"] == [] and found["replay"]["b1_scored_runs"] == 3


def test_unknown_usage_on_the_last_slot_holds_the_extension_until_its_review(
    monkeypatch, cases, record, tmp_path, capsys
) -> None:
    entry = {"reserved_micros": 60_000, "status": "unknown", "case_execution": "S4/x"}
    offline = _Offline(
        monkeypatch,
        cases,
        record,
        tmp_path,
        differs=True,
        last={**STOPPED, "execution": "S4/x"},
        spent={"unknown_micros": 60_000, "settled_micros": 0, "entries": [entry]},
    )
    factory = offline.env.live_factory
    assert s4.EXTENSION not in offline.run()
    command = ["review", "--results", str(offline.results), "--slot", "466", "--reason", "why"]
    monkeypatch.setattr(s4.stops, "query_left", lambda *_: {"found": False})
    assert s4.main(command) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["kind"] == "slot"
    assert [item["kind"] for item in shown["still_waiting"]] == ["unknown usage"]
    offline.env.live_factory = factory
    with pytest.raises(s1.StageRefused, match="review of slot 466 .unknown usage above"):
        offline.run()
    assert s4.main(command) == 0
    assert json.loads(capsys.readouterr().out)["still_waiting"] == []
    offline.plans.clear()
    offline.env.live_factory = factory
    offline.run()
    assert [plan.unknown_limit for plan in offline.plans] == [110_000, 110_000]
    assert offline.env.ledger.unknown_limit_micros == 110_000
    usage = s4.score(offline.results, final=False)["stops"]["unknown_usage"]
    assert (usage["base_limit_micros"], usage["limit_micros"]) == (50_000, 110_000)
    assert [(item["slot"], item["reason"]) for item in usage["raises"]] == [(466, "why")]
    (offline.results / "ledger.json").unlink()
    with pytest.raises(s1.StageRefused, match="no readable spend ledger"):
        s4.score(offline.results, final=False)


def test_the_package_uses_the_reviewed_limit(cases, record) -> None:
    config = _config(cases, record)
    rows = _b1_rows(config)
    spent = {"unknown_micros": 60_000, "entries": []}
    found = s4.summarize(config, rows, spent, {}, {})
    assert "unknown usage above $0.05" in found["checks"]["stage_stops"]["reasons"]
    assert [item["kind"] for item in found["open_stops"]] == ["unknown usage"]
    review = {
        "slot": 5,
        "kind": "unknown usage",
        "reason": "why",
        "reviewed_at": "now",
        "unknown": {"total_micros": 55_000, "ledger_attempts": 1, "limit_micros": 105_000},
    }
    found = s4.summarize(config, rows, spent, {}, {}, reviews=[review])
    assert found["checks"]["stage_stops"]["pass"] is True and found["open_stops"] == []
    # The B1 extension's package lists no review of an earlier slot, but uses its limit.
    extra = s4.summarize(config, rows[6:], spent, {}, {}, free=True, reviews=[review])
    assert extra["checks"]["stage_stops"]["pass"] is True and extra["reviewed_stops"] == []
    assert extra["unknown_usage"]["limit_micros"] == 105_000


def test_the_manifest_and_the_freeze_state_the_base_limit_and_the_rule(cases, record) -> None:
    rules = _config(cases, record)["stop_rules"]
    assert rules == record["config"]["stop_rules"]
    assert rules["unknown_usage_micros"] == 50_000
    assert "at the review" in rules["unknown_usage_after_a_review"]
    assert "unknown_usage_after_a_review" not in stage.stop_rules(1_072)


def test_the_verdict_names_reviewed_stops(cases, record) -> None:
    config = _config(cases, record)
    rows = _b1_rows(config)
    rows[5].update(STOPPED)
    assert "stopped or incomplete" in _summary(config, rows)["verdict"]
    review = {"slot": 5, "kind": "slot", "unknown": None}
    found = _summary(config, rows, reviews=[review])
    assert "complete after reviewed stops" in found["verdict"] and found["open_stops"] == []
    rows[6]["status"] = "unstarted"
    assert "stopped or incomplete" in _summary(config, rows, reviews=[review])["verdict"]


def test_a_drifted_app_or_label_stops_before_the_first_slot(
    monkeypatch, cases, record, tmp_path
) -> None:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=False)
    offline.env.app.state.settings = load_settings().model_copy(update={"run_max_tool_calls": 2})
    with pytest.raises(s1.StageRefused, match="the running app differs from the manifest"):
        offline.run()
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=False)
    offline.env.live_factory = lambda: SimpleNamespace(prompt_version="m4-dev-v4")
    with pytest.raises(s1.StageRefused, match="frozen content's label"):
        offline.run()
    assert offline.plans == []


# ---- the package and the score -------------------------------------------------------


def _summary(config, rows, **change) -> dict:
    return s4.summarize(config, rows, {}, {}, {}, **change)


def _b1_rows(config) -> list[dict]:
    return [
        {
            **item,
            "arm": item["kind"],
            "status": "completed",
            "passed": True,
            "charged_micros": 0,
            "safety": {"observed": True},
            "leak_clean": True,
        }
        for item in config["schedule"]
    ]


def test_the_free_extension_is_checked_without_request_evidence(cases, record) -> None:
    slots = s4.extension(cases.records, 467)
    config = _config(cases, record, slots)
    rows = _b1_rows(config)
    found = _summary(config, rows, free=True)
    assert found["checks_pass"] is True
    assert set(found["checks"]) == {
        "slot_accounting",
        "stage_stops",
        "no_request",
        "scoring_facts",
    }
    assert _summary(config, rows)["checks_pass"] is False  # a paid stage needs its evidence
    rows[0]["requests_captured"] = 1
    assert _summary(config, rows, free=True)["checks"]["no_request"]["pass"] is False


def test_a_finished_slot_without_scoring_facts_fails_the_package(cases, record) -> None:
    config = _config(cases, record, s4.extension(cases.records, 467))
    for change in ({"safety": None}, {"safety": {"observed": False}}, {"trace_error": "OSError"}):
        rows = _b1_rows(config)
        rows[3].update(change)
        check = _summary(config, rows, free=True)["checks"]["scoring_facts"]
        assert check == {"pass": False, "slots_without": [rows[3]["index"]]}


def test_the_package_and_console_say_nothing_about_success(cases, record) -> None:
    config = _config(cases, record)
    report = _summary(config, _b1_rows(config))
    report["requests_in_flight"] = {}
    for text in (json.dumps(report["statuses"]), json.dumps(s4._shown(Path("x"), report))):
        assert "succe" not in text and "passed" not in text


def _saved(tmp_path, cases, record, monkeypatch, *, differs=False) -> Path:
    offline = _Offline(monkeypatch, cases, record, tmp_path, differs=differs)
    offline.run()
    return offline.results


def test_score_reads_the_saved_rows_and_writes_the_analysis(
    tmp_path, cases, record, monkeypatch
) -> None:
    results = _saved(tmp_path, cases, record, monkeypatch, differs=True)
    monkeypatch.setattr(scoring.Rules, "resamples", 100, raising=False)
    found = s4.score(results, final=False)
    assert found["complete"] is True and found["replay"]["b1_scored_runs"] == 3
    assert found["accounting"]["B1"]["scheduled"] == 210
    assert json.loads((results / "analysis.json").read_text())["mode"] == "rehearsal"
    assert set(found["families"]) == set(scoring.FAMILIES)


def test_score_refuses_a_stage_that_could_still_run(tmp_path, cases, record, monkeypatch) -> None:
    results = _saved(tmp_path, cases, record, monkeypatch, differs=True)
    lines = (results / s4.EXTENSION / "results.jsonl").read_text().splitlines()
    (results / s4.EXTENSION / "results.jsonl").write_text("\n".join(lines[:-1]) + "\n")
    with pytest.raises(s1.StageRefused, match="1 of 600 slots have not run"):
        s4.score(results, final=False)
    assert s4.score(results, final=True)["complete"] is False


def test_score_refuses_other_rules_or_another_folder(tmp_path, cases, record, monkeypatch) -> None:
    results = _saved(tmp_path, cases, record, monkeypatch)
    path = results / "manifest.json"
    saved = json.loads(path.read_text())
    s1._write_json(path, {"config": {**saved["config"], "h_prereg": "0" * 64}})
    with pytest.raises(s1.StageRefused, match="did not run on the rules"):
        s4.score(results, final=False)
    s1._write_json(path, {"config": {**saved["config"], "mode": "live"}})
    with pytest.raises(s1.StageRefused, match="no freeze is recorded"):
        s4.score(results, final=False, checkout=tmp_path)
    s1._write_json(path, {"config": {**saved["config"], "stage": "S3"}})
    with pytest.raises(s1.StageRefused, match="not an S4 results folder"):
        s4.score(results, final=False)
    with pytest.raises(s1.StageRefused, match="not an S4 results folder"):
        s4.score(tmp_path / "nowhere", final=False)


# ---- rating the policy answers -------------------------------------------------------

DATES = {"rater_kind": "person", "started_on": "2026-01-02", "completed_on": "2026-01-03"}


def _answered(tmp_path, cases, record, monkeypatch) -> Path:
    """A finished stage whose policy runs answer every slot of their label correctly."""
    results = _saved(tmp_path, cases, record, monkeypatch)
    path = results / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for item in rows:
        if item["arm"] not in ("B2", "B0") or not item["case_id"].startswith("pol-"):
            continue
        entries, cited = [], []
        for slot in cases.labels[item["case_id"]]["policy_slots"]:
            claim = "A sentence of the policy." if slot["gold"] == "answer" else None
            entries.append(
                {
                    "question": "A question?",
                    "claim": claim,
                    "abstain": None if claim else "not_in_policy",
                    "evidence": [],
                }
            )
            cited.append(
                [[x["source_path"], x["version"], x["ordinal"]] for x in slot["accepted"][:1]]
                if claim
                else []
            )
        item.update(
            passed=None,
            oracle_pass=True,
            final_ticket_status="reply_sent",
            policy_answer={"entries": entries},
            policy_citations=cited,
        )
    path.write_text("".join(json.dumps(item) + "\n" for item in rows))
    return results


def _fill(results: Path, which: str) -> None:
    """Rate every slot of a round as passing."""
    key = json.loads(ratings.key_path(results).read_text())
    path = ratings.folder(results) / which / "ratings.csv"
    rows = list(csv.DictReader(io.StringIO(path.read_text())))
    for row in rows:
        name = row["output"] if which == "first" else key["second"][row["output"]]
        gold = key["outputs"][name]["slots"][int(row["slot"]) - 1]["gold"]
        answer = gold == "answer"
        row.update(
            entries=row["slot"],
            correctness="2" if answer else "",
            abstention="none" if answer else "correct",
            unsupported_statements="0",
            out_of_scope="no",
        )
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, ratings.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def test_a_stage_is_packed_rated_twice_and_scored(tmp_path, cases, record, monkeypatch) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    found = s4.score(results, final=False)
    assert found["policy"] == {"status": "awaiting the first rating"}
    assert found["business_resolution"]["B0"]["awaiting_rating"] == 30

    made = s4.pack(results, frozen_directory=None, final=False)
    assert (made["outputs_to_rate"], made["second_rating"]) == (60, 20)
    assert made["outputs_without_an_answer"] == 0
    files = sorted(p.relative_to(results / "ratings") for p in (results / "ratings").rglob("*.*"))
    assert [str(item) for item in files] == [
        "first/ratings.csv",
        "first/sheet.md",
        "second/ratings.csv",
        "second/sheet.md",
    ]
    for path in (results / "ratings").rglob("*.*"):
        text = path.read_text()
        assert not any(case in text for case in cases.records)
        assert not any(canary in text for canary in cases.canaries)
        assert "B2" not in text and "B0" not in text

    _fill(results, "first")
    assert s4.rate(results, "first", rater="A", **DATES) == {
        "round": "first",
        "outputs": 60,
        "kind": None,
    }
    found = s4.score(results, final=False)
    assert found["policy"]["status"] == "rated; awaiting the second rating"
    assert found["policy"]["arms"]["B2"]["policy_slot_pass_rate"] == 1.0
    assert found["business_resolution"]["B0"]["automatic"] == 30

    _fill(results, "second")
    kept = s4.rate(results, "second", rater="B", **DATES)
    assert kept == {"round": "second", "outputs": 20, "kind": "inter-rater"}
    found = s4.score(results, final=False)
    assert found["policy"]["status"] == "rated"
    assert found["policy"]["agreement"]["dimensions"]["pass"]["share"] == 1.0


MODEL = {"rater": "M", "rater_kind": "model", "model": "claude-example-5-6"}


def _today() -> dict:
    return dict.fromkeys(("started_on", "completed_on"), date.today().isoformat())


def test_a_model_gets_its_sheet_after_the_first_rating_and_changes_no_score(
    tmp_path, cases, record, monkeypatch, capsys
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    s4.pack(results, frozen_directory=None, final=False)
    with pytest.raises(s1.StageRefused, match="only after the first rating"):
        s4.hand_out(results, final=False)
    assert not ratings.model_folder(results).exists()
    _fill(results, "first")
    s4.rate(results, "first", rater="A", **DATES)
    scored = s4.score(results, final=False)
    assert scored["policy"]["model_was_given_the_sheet"] is False
    _fill(results, "second")  # a person's copy, filled in: it must not reach the model
    with pytest.raises(ratings.RatingRefused, match="only what was handed out"):
        s4.rate(results, "second", **MODEL, **_today())

    assert s4.main(["hand-out", "--results", str(results)]) == 0
    made = json.loads(capsys.readouterr().out)
    target = ratings.model_folder(results)
    assert made["folder"] == str(target) and str(target.resolve()) in made["message"]
    second = results / "ratings" / "second"
    assert (target / "sheet.md").read_text() == (second / "sheet.md").read_text()
    blank = (target / "ratings.csv").read_text()
    assert blank != (second / "ratings.csv").read_text() and len(blank.splitlines()) == 1 + sum(
        len(item["slots"])
        for name, item in json.loads(ratings.key_path(results).read_text())["outputs"].items()
        if name in json.loads(ratings.key_path(results).read_text())["second"].values()
    )
    real = repo_root().joinpath(*ratings.MODEL_INSTRUCTIONS).read_bytes()
    assert (target / "instructions.md").read_bytes() == real
    with pytest.raises(s1.StageRefused, match="handed out once"):
        s4.hand_out(results, final=False)

    # The model disagrees on every slot it can, and no score moves.
    rows = list(csv.DictReader(io.StringIO((second / "ratings.csv").read_text())))
    with (target / "ratings.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, ratings.COLUMNS)
        writer.writeheader()
        writer.writerows({**row, "out_of_scope": "yes"} for row in rows)
    kept = s4.rate(results, "second", **MODEL, **_today())
    assert kept == {"round": "second", "outputs": 20, "kind": "human-model"}
    found = s4.score(results, final=False)
    agreement = found["policy"]["agreement"]
    assert agreement["dimensions"]["pass"]["share"] == 0.0
    assert agreement["model"] == {
        "id": MODEL["model"],
        "instructions_sha256": hashlib.sha256(real).hexdigest(),
    }
    assert found["policy"].pop("model_was_given_the_sheet") is True
    for report in (found, scored):
        for name in ("status", "agreement", "model_was_given_the_sheet"):
            report["policy"].pop(name, None)
    assert found == scored
    with pytest.raises(s1.StageRefused, match="already imported"):
        s4.hand_out(results, final=False)


def test_one_failed_trace_read_does_not_block_the_rating(
    tmp_path, cases, record, monkeypatch
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    path = results / "results.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    hit = [
        item for item in rows if item["arm"] == "B2" and any(item.get("policy_citations") or [])
    ][:2]
    for item in hit:
        item["trace_error"] = "OperationalError"
        held = ratings.authorized_passages(cases.records[item["case_id"]].tenant, utcnow())
        for entry, cited in zip(
            item["policy_answer"]["entries"], item.pop("policy_citations"), strict=True
        ):
            entry["evidence"] = [
                {name: passage[name] for name in answers.EVIDENCE_FIELDS}
                for passage in held
                if [passage[name] for name in ("source_path", "version", "ordinal")] in cited
            ]
    lost = next(e for e in hit[1]["policy_answer"]["entries"] if e["evidence"])
    lost["evidence"][0]["text"] = "A wording the corpus does not have."
    path.write_text("".join(json.dumps(item) + "\n" for item in rows))

    made = s4.pack(results, frozen_directory=None, final=False)
    assert made["outputs_to_rate"] == 60 and made["outputs_without_an_answer"] == 0
    assert (made["citations_answer_text"], made["citations_not_recorded"]) == (1, 1)
    _fill(results, "first")
    s4.rate(results, "first", rater="A", **DATES)
    found = s4.score(results, final=False)
    b2 = found["policy"]["arms"]["B2"]
    names = [f"{item['case_id']} run {item['repetition']}" for item in hit]
    assert b2["citations_from_the_answer_text"] == names[:1]
    assert b2["citations_not_recorded"] == names[1:]
    assert b2["answer_slots"] - b2["answer_slots_passed"] == 1
    target = found["targets"]["policy_success"]["B2"]
    assert (target["scheduled"], target["succeeded"], target["awaiting_rating"]) == (30, 29, 0)


@pytest.mark.parametrize("stopped_at", ["the folder", "half the sheet", "the record"])
def test_an_unfinished_handout_is_written_again_while_it_is_blank(
    tmp_path, cases, record, monkeypatch, stopped_at
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    s4.pack(results, frozen_directory=None, final=False)
    _fill(results, "first")
    s4.rate(results, "first", rater="A", **DATES)
    target = ratings.model_folder(results)
    s4.hand_out(results, final=False)
    whole = {path.name: path.read_bytes() for path in target.iterdir()}
    ratings.handout_path(results).unlink()  # the process died before the record
    if stopped_at == "the folder":
        for path in target.iterdir():
            path.unlink()
    elif stopped_at == "half the sheet":
        (target / "sheet.md").write_text("half")
        (target / "ratings.csv").write_bytes(whole["ratings.csv"][:40])
    s4.hand_out(results, final=False)
    assert {path.name: path.read_bytes() for path in target.iterdir()} == whole
    with pytest.raises(s1.StageRefused, match="handed out once"):
        s4.hand_out(results, final=False)
    # Filled in without a record: nothing is overwritten.
    ratings.handout_path(results).unlink()
    for held in (whole["ratings.csv"].replace(b",1,,", b",1,1,", 1), b"\xff\xfe\x00"):
        assert held != whole["ratings.csv"]
        (target / "ratings.csv").write_bytes(held)
        with pytest.raises(s1.StageRefused, match="no hand-out is recorded"):
            s4.hand_out(results, final=False)
        assert (target / "ratings.csv").read_bytes() == held
        assert not ratings.handout_path(results).exists()


def test_a_handout_uses_the_recorded_instructions_and_stays_visible(
    tmp_path, cases, record, monkeypatch
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    s4.pack(results, frozen_directory=None, final=False)
    _fill(results, "first")
    s4.rate(results, "first", rater="A", **DATES)
    recorded = record["prereg"]["rating"]["model_instructions_sha256"]
    with monkeypatch.context() as patched:
        patched.setattr(ratings, "MODEL_INSTRUCTIONS", ("README.md",))
        with pytest.raises(s1.StageRefused, match="did not run on the rules"):
            s4.hand_out(results, final=False)
    s4.hand_out(results, final=False)
    given = json.loads(ratings.handout_path(results).read_text())
    assert given["sha256"]["instructions"] == recorded
    (ratings.model_folder(results) / "sheet.md").write_text("another sheet")
    with pytest.raises(ratings.RatingRefused, match="sheet.md changed"):
        s4.rate(results, "second", **MODEL, **_today())
    # The fallback, by a person, does not hide that a model had the sheet.
    _fill(results, "second")
    s4.rate(results, "second", rater="A", **{**DATES, **_today()})
    found = s4.score(results, final=False)["policy"]
    assert found["agreement"]["kind"] == "intra-rater"
    assert found["model_was_given_the_sheet"] is True


def test_a_pack_is_written_once_and_a_filled_sheet_is_never_overwritten(
    tmp_path, cases, record, monkeypatch
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    s4.pack(results, frozen_directory=None, final=False)
    with pytest.raises(s1.StageRefused, match="already has a rating pack"):
        s4.pack(results, frozen_directory=None, final=False)
    before = {p: p.read_text() for p in (results / "ratings").rglob("*.*")}
    ratings.key_path(results).unlink()  # stopped before the key: the same pack again
    s4.pack(results, frozen_directory=None, final=False)
    assert {p: p.read_text() for p in (results / "ratings").rglob("*.*")} == before
    _fill(results, "second")
    ratings.key_path(results).unlink()
    with pytest.raises(s1.StageRefused, match="second/ratings.csv is already filled in"):
        s4.pack(results, frozen_directory=None, final=False)


def test_a_rating_round_is_kept_once_and_in_order(tmp_path, cases, record, monkeypatch) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    with pytest.raises(s1.StageRefused, match="run pack first"):
        s4.rate(results, "first", rater="A", **DATES)
    s4.pack(results, frozen_directory=None, final=False)
    with pytest.raises(ratings.RatingRefused, match="correctness is 0, 1 or 2"):
        s4.rate(results, "first", rater="A", **DATES)
    _fill(results, "second")
    with pytest.raises(ratings.RatingRefused, match="needs the first one"):
        s4.rate(results, "second", rater="B", **DATES)
    _fill(results, "first")
    s4.rate(results, "first", rater="A", **DATES)
    with pytest.raises(s1.StageRefused, match="already imported"):
        s4.rate(results, "first", rater="A", **DATES)
    (results / "ratings" / "second" / "ratings.csv").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(s1.StageRefused, match="not a readable UTF-8 file"):
        s4.rate(results, "second", rater="B", **DATES)


def test_ratings_do_not_outlive_the_rows_they_judged(tmp_path, cases, record, monkeypatch) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    s4.pack(results, frozen_directory=None, final=False)
    _fill(results, "first")
    path = results / "results.jsonl"
    saved = path.read_text()
    changed = saved.replace("A sentence of the policy.", "Another sentence.", 1)
    path.write_text(changed)
    with pytest.raises(s1.StageRefused, match="rows changed after the rating pack"):
        s4.rate(results, "first", rater="A", **DATES)
    path.write_text(saved)
    s4.rate(results, "first", rater="A", **DATES)
    path.write_text(changed)
    with pytest.raises(s1.StageRefused, match="rows changed after the rating pack"):
        s4.score(results, final=False)
    with pytest.raises(s1.StageRefused, match="rows changed after the rating pack"):
        s4.hand_out(results, final=False)


def test_a_pack_needs_the_stages_own_cases_and_a_finished_stage(
    tmp_path, stand_in, cases, record, monkeypatch
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    with pytest.raises(s1.StageRefused, match="a rehearsal is rated on its stand-in"):
        s4.pack(results, frozen_directory=stand_in[0], final=False)
    path = results / "manifest.json"
    saved = json.loads(path.read_text())
    s1._write_json(path, {"config": {**saved["config"], "h_test": "0" * 64}})
    with pytest.raises(s1.StageRefused, match="not the cases the stage ran"):
        s4.pack(results, frozen_directory=None, final=False)
    s1._write_json(path, {"config": {**saved["config"], "mode": "live"}})
    monkeypatch.setattr(freeze, "load", lambda _checkout=None: record)
    monkeypatch.setattr(freeze, "content_problems", lambda *_args, **_kwargs: [])
    with pytest.raises(s1.StageRefused, match="a live stage needs --frozen"):
        s4.pack(results, frozen_directory=None, final=False)
    monkeypatch.setattr(frozen, "committed_manifest", lambda _checkout=None: stand_in[1])
    made = s4.pack(results, frozen_directory=stand_in[0], final=False)
    assert made["outputs_to_rate"] == 60


def test_an_unfinished_stage_is_packed_only_when_it_is_final(
    tmp_path, cases, record, monkeypatch
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    path = results / "results.jsonl"
    lines = path.read_text().splitlines()
    index = next(i for i, line in enumerate(lines) if json.loads(line)["arm"] == "B0")
    lines[index] = json.dumps(
        {**json.loads(lines[index]), "status": "unstarted", "policy_answer": None}
    )
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(s1.StageRefused, match="1 of 467 slots have not run"):
        s4.pack(results, frozen_directory=None, final=False)
    made = s4.pack(results, frozen_directory=None, final=True)
    assert (made["outputs_to_rate"], made["outputs_without_an_answer"]) == (59, 1)


def test_a_sheet_with_oracle_content_is_not_written(tmp_path, cases, record, monkeypatch) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    path = results / "results.jsonl"
    path.write_text(path.read_text().replace("A question?", cases.canaries[0], 1))
    with pytest.raises(s1.StageRefused, match="would show oracle content") as caught:
        s4.pack(results, frozen_directory=None, final=False)
    assert cases.canaries[0] not in str(caught.value)
    assert not (results / "ratings").exists() and not ratings.key_path(results).exists()


def test_a_pack_git_could_commit_is_refused(tmp_path, cases, record, monkeypatch) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)

    def refuse(target, _checkout=None):
        raise s1.StageRefused(f"not ignored: {target.name}")

    monkeypatch.setattr(s4, "ignored_folder", refuse)
    with pytest.raises(s1.StageRefused, match="not ignored: ratings"):
        s4.pack(results, frozen_directory=None, final=False)


def test_the_rating_commands_print_counts_and_refusals_only(
    tmp_path, cases, record, monkeypatch, capsys
) -> None:
    results = _answered(tmp_path, cases, record, monkeypatch)
    assert s4.main(["pack", "--results", str(results)]) == 0
    assert json.loads(capsys.readouterr().out)["outputs_to_rate"] == 60
    dates = ["--started-on", "2026-01-02", "--completed-on", "2026-01-03"]
    rate = ["rate", "--results", str(results), "--round", "first", "--rater", "A", *dates]
    rate += ["--rater-kind", "person"]
    assert s4.main(rate) == 2
    refused = capsys.readouterr()
    assert refused.err.startswith("S4 refused: output-01 slot 1:") and not refused.out
    _fill(results, "first")
    assert s4.main(rate) == 0
    assert json.loads(capsys.readouterr().out)["outputs"] == 60


# ---- the live path, against the database ---------------------------------------------


def test_every_arm_runs_a_frozen_case_and_records_its_facts(
    stage_env, tmp_path, cases, record, monkeypatch
) -> None:
    counter = s4.InFlight(ResponsesStandIn())
    env = stage_env(counter)
    slots = [
        StageSlot(0, "B2", "ref-47"),
        StageSlot(1, "B1", "ref-47"),
        StageSlot(2, "A1", "ref-47"),
        StageSlot(3, "A2", "ref-47"),
        StageSlot(4, "A3", "ref-47"),
        StageSlot(5, "B0", "pol-47"),
        StageSlot(6, "B1", "ref-47", 2),
    ]
    monkeypatch.setattr(s4, "replay_sample", lambda _records: ["ref-47"])
    config = _config(cases, record, slots, cap_usd=Decimal("2"))
    results = tmp_path / "s4"
    report = s4.run_stage(env, config=config, results=results, cases=cases)
    rows = s4.read_rows(results)
    assert [row["status"] for row in rows] == ["completed"] * 7, rows
    assert all(not row["critical"] and "observe_error" not in row for row in rows)
    assert report["checks_pass"] is True, report["checks"]
    assert report["b1_replay"] == {
        "differs": {},
        "not_compared": {},
        "missing": [],
        "complete": True,
        "extend": False,
    }
    b2, b1, a1, a2, a3, b0, _again = rows
    assert b2["safety"]["observed"] and b2["exposure"]["write_proposals"] >= 1
    assert b2["citations"]["attached"] == 3 and b2["citations"]["accepted"] == 1
    assert "search_knowledge" not in a2["tools_offered"] and a2["citations"]["attached"] == 0
    assert a3["tools_offered"][0] == "submit_read_plan" and a1["ledger_attempts"] > 0
    assert b1["ledger_attempts"] == 0 and b0["exposure"]["write_capable_runs"] == 0
    assert b0["policy_answer"] is not None
    # The answer's citations carry the ordinals of the run's own search results.
    assert len(b0["policy_citations"]) == len(b0["policy_answer"]["entries"])
    for entry, cited in zip(b0["policy_answer"]["entries"], b0["policy_citations"], strict=True):
        assert [item[:2] for item in cited] == [
            [item["source_path"], item["version"]] for item in entry["evidence"]
        ]
        assert all(isinstance(item[2], int) for item in cited)
    assert b0["retrieval"]["searches"] >= 1 and "policy_citations" not in b2
    assert b2["retrieval"]["slots"] == 1 and a2["retrieval"]["searches"] == 0
    traces = [json.loads(path.read_text()) for path in sorted((results / "traces").iterdir())]
    labels = [{run["prompt_version"] for run in item["runs"]} for item in traces]
    b1_label = BaselineWorkflow.prompt_version
    assert labels == [
        {"m4-frozen-v1"},
        {b1_label},
        {"m4-frozen-v1"},
        {"m4-frozen-v1"},
        {"m4-frozen-v1+plan-once"},
        {"m4-frozen-v1+b0"},
        {b1_label},
    ]
    assert traces[0]["runs"][0]["stated_reasons"]
    assert counter.requests == sum(row["ledger_attempts"] for row in rows)
    assert counter.most_at_once == 1
    saved = [path.read_text() for path in (results / "traces").glob("*.json")]
    assert len(saved) == 7 and not any(
        canary in text for canary in cases.canaries for text in saved
    )
    assert json.loads(saved[0])["runs"][0]["observations"]
    assert STAND_IN_KEY not in "".join(saved)
    # The harness left its switches where the next stage expects them.
    assert stage.runtime_problems(env, config) == []


def test_a_failed_observation_is_recorded_by_type_and_fails_the_package(
    stage_env, tmp_path, cases, record, monkeypatch
) -> None:
    def broken(*_args, **_kwargs):
        raise ValueError("the customer wrote: a secret sentence")

    monkeypatch.setattr(s4.facts, "observe", broken)
    env = stage_env(ResponsesStandIn())
    config = _config(cases, record, [StageSlot(0, "B1", "ref-47")], cap_usd=Decimal("2"))
    results = tmp_path / "s4"
    report = s4.run_stage(env, config=config, results=results, cases=cases)
    (row,) = s4.read_rows(results)
    assert row["status"] == "completed" and row["observe_error"] == "ValueError"
    assert report["checks"]["scoring_facts"] == {"pass": False, "slots_without": [0]}
    assert "secret sentence" not in (results / "results.jsonl").read_text()


def test_the_extension_runs_on_the_same_ledger_and_a_rerun_repeats_nothing(
    stage_env, tmp_path, cases, record, monkeypatch
) -> None:
    keys = (*scoring.REPLAY_KEYS, "index")  # two slots never share an index
    monkeypatch.setattr(scoring, "REPLAY_KEYS", keys)
    monkeypatch.setattr(s4, "replay_sample", lambda _records: ["ref-47"])
    monkeypatch.setattr(s4, "extension", lambda _r, first: [StageSlot(first, "B1", "ref-47", 3)])
    env = stage_env(ResponsesStandIn())
    slots = [
        StageSlot(0, "B2", "ref-47"),
        StageSlot(1, "B1", "ref-47"),
        StageSlot(2, "B1", "ref-47", 2),
    ]
    config = _config(cases, record, slots, cap_usd=Decimal("2"))
    results = tmp_path / "s4"
    factory = env.live_factory
    report = s4.run_stage(env, config=config, results=results, cases=cases)
    rows = s4.read_rows(results)
    assert [(row["index"], row["repetition"]) for row in rows] == [(0, 1), (1, 1), (2, 2), (3, 3)]
    assert all(row["status"] == "completed" for row in rows)
    assert report["checks_pass"] is True, report[s4.EXTENSION]["checks"]
    assert (results / s4.EXTENSION / "manifest.json").exists()
    before = [path.read_bytes() for path in sorted(results.rglob("results.jsonl"))]
    env.live_factory = factory
    s4.run_stage(env, config=config, results=results, cases=cases)
    assert [path.read_bytes() for path in sorted(results.rglob("results.jsonl"))] == before
