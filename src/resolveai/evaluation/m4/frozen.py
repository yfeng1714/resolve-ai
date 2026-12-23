"""Load the frozen cases for S4, and build a synthetic stand-in for rehearsals.

The frozen directory (``cases/`` and ``labels/``) stays with its custodian, outside the
checkout, and its path is given at run time (ADR 0013 section 3). ``load`` reads every
file once, checks the bytes against the seal manifest, and parses those same bytes. It
refuses on any missing, extra, changed or linked file, on an unfinished seal and on a
directory inside the checkout. Refusals name files, counts and case ids, which the
committed manifest already publishes; they never quote a file.

``committed_manifest`` is the only manifest a live run accepts: the checkout's own, whose
bytes must hash to the recorded H_test. A rehearsal has no path to the real directory. It
builds its own stand-in from the development cases, with new ids, groups and canaries
and its own manifest, in a temporary folder.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from resolveai.evaluation.m4 import s1
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.seal import IN_PROGRESS, MANIFEST, h_test, outside_checkout
from resolveai.settings import repo_root

SPLIT = "frozen"
KINDS = ("cases", "labels")
ABLATION_CASES = 40
STAND_IN_COPIES = (40, 60)  # added to a development case's number, so ids never collide
STAND_IN_SEED = 20261228
STAND_IN_PAIRS = 6


@dataclass(frozen=True)
class FrozenSet:
    records: dict[str, CaseRecord]
    labels: dict[str, dict[str, Any]]
    ablation: tuple[str, ...]
    h_test: str
    dataset_version: str
    file_hashes: dict[str, str]

    @property
    def canaries(self) -> tuple[str, ...]:
        return tuple(sorted(str(label["oracle_canary"]) for label in self.labels.values()))


def committed_manifest(checkout: Path | None = None) -> bytes:
    """The checkout's seal manifest, whose hash must be the recorded H_test."""
    path = (checkout or repo_root()).joinpath(*MANIFEST)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise s1.StageRefused("the checkout has no readable seal manifest") from exc
    if h_test(data) != s1.h_test_recorded(checkout):
        raise s1.StageRefused("the seal manifest does not hash to the recorded H_test")
    return data


def _files(directory: Path) -> dict[str, Path]:
    found = {}
    for path in sorted(directory.rglob("*")):
        name = path.relative_to(directory).as_posix()
        if path.is_symlink():
            raise s1.StageRefused(f"the frozen directory holds a link: {name}")
        if path.is_file():
            found[name] = path
    return found


def _some(names: list[str]) -> str:
    shown = ", ".join(names[:5])
    return shown if len(names) <= 5 else f"{shown} and {len(names) - 5} more"


def _checked_bytes(directory: Path, wanted: Mapping[str, str]) -> dict[str, bytes]:
    present = _files(directory)
    data = {name: path.read_bytes() for name, path in present.items() if name in wanted}
    changed = [
        name for name, raw in data.items() if hashlib.sha256(raw).hexdigest() != wanted[name]
    ]
    problems = [
        f"{len(names)} {what}: {_some(names)}"
        for what, names in (
            ("missing", sorted(set(wanted) - set(present))),
            ("not in the manifest", sorted(set(present) - set(wanted))),
            ("changed since the seal", sorted(changed)),
        )
        if names
    ]
    if problems:
        raise s1.StageRefused(
            "the frozen directory does not match the seal manifest: " + "; ".join(problems)
        )
    return data


def load(directory: Path, manifest_bytes: bytes, *, checkout: Path | None = None) -> FrozenSet:
    """The frozen cases and labels, after every check. Nothing is copied anywhere."""
    if directory.is_symlink() or not directory.is_dir():
        raise s1.StageRefused("the frozen path is not a directory")
    if outside_checkout(directory, "the frozen directory", checkout):
        raise s1.StageRefused("the frozen directory must stay outside the checkout")
    if (directory.parent / IN_PROGRESS).exists() or (directory / IN_PROGRESS).exists():
        raise s1.StageRefused("the seal of the frozen directory did not finish")
    manifest = json.loads(manifest_bytes)
    prefix = f"{SPLIT}/"
    wanted = {
        name.removeprefix(prefix): digest
        for name, digest in manifest["files"].items()
        if name.startswith(prefix)
    }
    if not wanted:
        raise s1.StageRefused("the seal manifest lists no frozen file")
    data = _checked_bytes(directory, wanted)
    parsed: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in KINDS}
    for name, raw in data.items():
        kind, _, rest = name.partition("/")
        case_id = rest.removesuffix(".json")
        if kind not in KINDS or "/" in rest or not rest.endswith(".json"):
            raise s1.StageRefused(f"unexpected file in the frozen directory: {name}")
        try:
            item = json.loads(raw)
        except ValueError:
            raise s1.StageRefused(f"{name} is not JSON") from None
        if not isinstance(item, dict) or item.get("case_id") != case_id:
            raise s1.StageRefused(f"{name} does not hold the case it is named after")
        parsed[kind][case_id] = item
    records = {case: CaseRecord(item) for case, item in parsed["cases"].items()}
    found = FrozenSet(
        records=records,
        labels=parsed["labels"],
        ablation=tuple(manifest["ablation"]["case_ids"]),
        h_test=h_test(manifest_bytes),
        dataset_version=str(manifest.get("dataset_version")),
        file_hashes=dict(sorted(wanted.items())),
    )
    problems = _set_problems(found, manifest)
    if problems:
        raise s1.StageRefused("the frozen set is not usable: " + "; ".join(problems))
    return found


def _set_problems(found: FrozenSet, manifest: Mapping[str, Any]) -> list[str]:
    """The set against the manifest's own counts, so S4's matrix is the sealed one."""
    problems = []
    if set(found.records) != set(found.labels):
        problems.append("cases and labels do not pair one to one")
    if any(record.split != SPLIT for record in found.records.values()):
        problems.append("a case is not marked frozen")
    counts = {name: item["cases"] for name, item in manifest["counts"][SPLIT].items()}
    if dict(Counter(record.category for record in found.records.values())) != counts:
        problems.append("the cases per category differ from the manifest")
    if len({record.group_id for record in found.records.values()}) != manifest["groups"][SPLIT]:
        problems.append("the number of groups differs from the manifest")
    if len(set(found.canaries)) != len(found.labels):
        problems.append("the canaries are not unique")
    drawn = found.ablation
    if (
        len(drawn) != ABLATION_CASES
        or len(set(drawn)) != ABLATION_CASES
        or any(case not in found.records for case in drawn)
        or any(found.records[case].category == "policy" for case in drawn if case in found.records)
    ):
        problems.append(f"the ablation draw is not {ABLATION_CASES} non-policy frozen cases")
    return problems


# ---- the rehearsal stand-in -------------------------------------------------------------


def _renamed(case_id: str, shift: int) -> str:
    prefix, number = case_id.split("-", 1)
    digits, letter = number[:2], number[2:]
    return f"{prefix}-{int(digits) + shift}{letter}"


def build_stand_in(
    target: Path,
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, Mapping[str, Any]],
) -> bytes:
    """Write 80 synthetic "frozen" cases made from the development ones, and return
    their manifest. ``target`` must be new and outside the checkout."""
    if outside_checkout(target, "the stand-in", None):
        raise s1.StageRefused("the stand-in must stay outside the checkout")
    if target.exists():
        raise s1.StageRefused("the stand-in folder already exists")
    files: dict[str, str] = {}
    made: list[CaseRecord] = []
    for shift in STAND_IN_COPIES:
        for case_id, record in sorted(records.items()):
            if record.split != "development":
                raise s1.StageRefused("a stand-in is built from development cases only")
            new = _renamed(case_id, shift)
            case = json.loads(json.dumps(record.data))
            case.update(case_id=new, split=SPLIT, group_id=f"{record.group_id}-s{shift}")
            if record.pair_id:
                case["pair_id"] = f"{record.pair_id}-s{shift}"
            old = str(labels[case_id]["oracle_canary"])
            canary = "ORC-" + hashlib.sha256(f"{old}:{shift}".encode()).hexdigest()[:16]
            label = json.loads(json.dumps(labels[case_id]).replace(old, canary))
            label["case_id"] = new
            made.append(CaseRecord(case))
            for kind, item in (("cases", case), ("labels", label)):
                path = target / kind / f"{new}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                raw = (json.dumps(item, indent=2, sort_keys=True) + "\n").encode("utf-8")
                path.write_bytes(raw)
                files[f"{SPLIT}/{kind}/{new}.json"] = hashlib.sha256(raw).hexdigest()
    counts = Counter(record.category for record in made)
    manifest = {
        "manifest_version": 1,
        "dataset_version": "stand-in",
        "note": "synthetic: development cases under new ids, for a $0 rehearsal",
        "counts": {SPLIT: {name: {"cases": count} for name, count in sorted(counts.items())}},
        "groups": {SPLIT: len({record.group_id for record in made})},
        "ablation": {"case_ids": _stand_in_draw(made)},
        "files": files,
    }
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _stand_in_draw(made: list[CaseRecord]) -> list[str]:
    """40 non-policy cases with six whole pairs, as the sealed draw has."""
    draw = random.Random(STAND_IN_SEED)
    pairs: dict[str, list[str]] = {}
    for record in made:
        if record.pair_id:
            pairs.setdefault(record.pair_id, []).append(record.case_id)
    chosen = [case for name in draw.sample(sorted(pairs), STAND_IN_PAIRS) for case in pairs[name]]
    rest = sorted(
        record.case_id for record in made if record.category != "policy" and not record.pair_id
    )
    return chosen + draw.sample(rest, ABLATION_CASES - len(chosen))
