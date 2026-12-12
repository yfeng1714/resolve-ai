"""M4.3 staging checks, seal and verification (ADR 0013 section 3, custody and sequence).

The authoring session writes all 120 cases and labels into a **staging**
directory outside the checkout (``cases/<case_id>.json``,
``labels/<case_id>.json``), every case with ``split: "unassigned"``. Commands:

- ``check --staging DIR``: both validation layers, the staging rules below and
  a progress table. Usable at any point while authoring; once all 120 cases
  exist it also runs the complete-dataset checks and the allocation.
- ``seal --staging DIR --custody DIR [--dry-run]``: runs every pre-seal check,
  allocates with the fixed ``SEAL_SEED``, draws the 40 ablation cases, writes
  the frozen cases and labels to ``<custody>/frozen/``, the development cases
  and labels to ``docs/evaluation/m4/development/``, and the manifest of
  per-file hashes to ``docs/evaluation/m4/seal-manifest.json``. H_test is the
  SHA-256 of the manifest file's bytes, written next to it in ``shasum -c``
  form. ``--dry-run`` prints the allocation and writes nothing. The seal never
  overwrites: it refuses if any output already exists.
- ``verify [--custody DIR]``: rechecks H_test and every development file; with
  the custody directory, also every frozen file, and scans the checkout for a
  frozen canary, a frozen file or a frozen message body (quarantine check).

**Staging rules.** Every case is unassigned; case ids are opaque
(``ref-07``, ``amb-03a``: a category prefix and a number, with an optional
pair letter) because the frozen ids are committed in the manifest and must not
describe the case; each file is named after its case id; one dataset version;
120 cases. Neither the staging nor the custody directory may sit inside the
checkout.

**Seed.** ``SEAL_SEED`` is fixed here before authoring starts, so the split
cannot be chosen by trying seeds. The allocator's search is exhaustive, so
whether a feasible split exists does not depend on the seed; only which one
is taken does.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from resolveai.evaluation.m4.allocate import (
    CATEGORIES,
    FAMILIES,
    SECOND_TENANT,
    SPLITS,
    AblationDraw,
    Allocation,
    _family_counts,
    allocate,
    development_only,
    draw_ablation,
    groups_of,
    render_allocation,
)
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.labels import load_label_records
from resolveai.evaluation.m4.semantic import Problem, validate
from resolveai.settings import repo_root

SEAL_SEED = 20261210
UNASSIGNED = "unassigned"
DATASET_SIZE = 120
PREFIX = {
    "policy": "pol",
    "refunds": "ref",
    "subscriptions": "sub",
    "incidents": "inc",
    "ambiguity": "amb",
    "conflicts": "con",
    "security": "sec",
    "recovery": "rec",
}
CASE_ID = re.compile(r"^(?P<prefix>[a-z]{3})-\d{2}[ab]?$")
DEVELOPMENT_DIR = ("docs", "evaluation", "m4", "development")
MANIFEST = ("docs", "evaluation", "m4", "seal-manifest.json")
SCHEMA = ("docs", "evaluation", "m4", "case.schema.json")
MANIFEST_VERSION = 1
# Directories the quarantine scan skips: tool caches and installed packages.
SCAN_SKIP = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
SCAN_MAX_BYTES = 2_000_000
BODY_MIN_CHARS = 40


class SealError(RuntimeError):
    pass


@dataclass(frozen=True)
class Staged:
    records: list[CaseRecord]
    labels: list[dict[str, Any]]
    case_files: dict[str, str]  # case id -> file name
    label_files: dict[str, str]


# ---- loading and staging rules ---------------------------------------------------


def _inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or root in path.parents


def outside_checkout(path: Path, what: str, checkout: Path | None = None) -> list[Problem]:
    if _inside(path, checkout or repo_root()):
        return [Problem("inside_checkout", what, f"{path} is inside the repository checkout")]
    return []


def load_staging(root: Path) -> Staged:
    if not (root / "cases").is_dir():
        raise SealError(f"{root}: no cases/ directory")
    records: list[CaseRecord] = []
    case_files: dict[str, str] = {}
    for item in sorted((root / "cases").glob("*.json")):
        data = json.loads(item.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SealError(f"{item}: expected one case object")
        records.append(CaseRecord(data))
        case_files[str(data.get("case_id"))] = item.name
    labels = load_label_records(root)
    label_files = {
        str(json.loads(item.read_text(encoding="utf-8")).get("case_id")): item.name
        for item in sorted((root / "labels").glob("*.json"))
    }
    return Staged(records, labels, case_files, label_files)


def staging_problems(staged: Staged) -> list[Problem]:
    found: list[Problem] = []
    for record in staged.records:
        case_id = str(record.data.get("case_id"))
        if record.data.get("split") != UNASSIGNED:
            found.append(Problem("staged_split", case_id, f"split must be {UNASSIGNED!r}"))
        match = CASE_ID.match(case_id)
        if match is None or PREFIX.get(record.data.get("category")) != match["prefix"]:
            want = PREFIX.get(record.data.get("category"), "<prefix>")
            found.append(Problem("case_id_format", case_id, f"use {want}-NN or {want}-NNa/b"))
        if staged.case_files.get(case_id) != f"{case_id}.json":
            found.append(Problem("file_name", case_id, "case file must be <case_id>.json"))
    for label in staged.labels:
        case_id = str(label.get("case_id"))
        if staged.label_files.get(case_id) != f"{case_id}.json":
            found.append(Problem("file_name", case_id, "label file must be <case_id>.json"))
    versions = sorted({str(r.data.get("dataset_version")) for r in staged.records})
    if len(versions) > 1:
        found.append(Problem("dataset_version", "dataset", f"several versions {versions}"))
    return found


def check_problems(staged: Staged, *, complete: bool) -> list[Problem]:
    found = staging_problems(staged)
    found += validate(staged.records, staged.labels, complete=complete, seed=SEAL_SEED)
    if complete and len(staged.records) != DATASET_SIZE:
        found.append(
            Problem("dataset_size", "dataset", f"{len(staged.records)} cases, need {DATASET_SIZE}")
        )
    return found


def progress(records: list[CaseRecord]) -> str:
    """Per-category counts the quotas depend on, for authoring."""
    lines = [
        "| Category | Cases | harbor | F1 pairs | F2 pairs | requires_policy |"
        " retrieval_sensitive | development only |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for category in CATEGORIES:
        mine = [r for r in records if r.data.get("category") == category]
        pairs = {
            family: len({r.pair_id for r in mine if r.pair_id and r.family == family})
            for family in FAMILIES
        }
        lines.append(
            f"| {category} | {len(mine)}/15 |"
            f" {sum(r.data.get('tenant') == SECOND_TENANT for r in mine)}/6 |"
            f" {pairs[FAMILIES[0]]} | {pairs[FAMILIES[1]]} |"
            f" {sum('requires_policy' in r.tags for r in mine)} |"
            f" {sum('retrieval_sensitive' in r.tags for r in mine)} |"
            f" {sum(development_only(r) for r in mine)} |"
        )
    total = {f: len({r.pair_id for r in records if r.pair_id and r.family == f}) for f in FAMILIES}
    lines.append("")
    lines.append(
        f"{len(records)}/{DATASET_SIZE} cases. Pairs: "
        + ", ".join(f"{family} {count}" for family, count in total.items())
        + " (each family needs at least 6 frozen pairs in 5 groups)."
    )
    return "\n".join(lines) + "\n"


# ---- sealing ----------------------------------------------------------------------


def _file_bytes(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class SealPlan:
    allocation: Allocation
    draw: AblationDraw
    split_of: dict[str, str]  # case id -> split
    files: dict[str, bytes]  # "<split>/<cases|labels>/<id>.json" -> bytes
    manifest: bytes
    report: str


def plan_seal(staged: Staged, *, sealed_at: str) -> SealPlan:
    problems = check_problems(staged, complete=True)
    if problems:
        raise SealError(_describe(problems))
    records = staged.records
    allocation = allocate(groups_of(records), SEAL_SEED)
    if not allocation.feasible:
        raise SealError("no feasible assignment: " + "; ".join(allocation.unmet))
    draw = draw_ablation(records, allocation.splits, SEAL_SEED)
    split_of = {r.case_id: allocation.splits[r.group_id] for r in records}
    sealed = [CaseRecord({**r.data, "split": split_of[r.case_id]}) for r in records]
    # The split is now part of each case; the group rules see it for the first time.
    again = validate(sealed, staged.labels, complete=True, seed=SEAL_SEED)
    if again:
        raise SealError(_describe(again))
    labels = {label["case_id"]: label for label in staged.labels}
    files: dict[str, bytes] = {}
    for record in sealed:
        split = split_of[record.case_id]
        files[f"{split}/cases/{record.case_id}.json"] = _file_bytes(record.data)
        files[f"{split}/labels/{record.case_id}.json"] = _file_bytes(labels[record.case_id])
    # Development files go public: none may carry a frozen case's text or canary.
    material = _material_from_files(files)
    leaks = [
        problem
        for name, data in sorted(files.items())
        if name.startswith("development/")
        for problem in _file_problems(name, data, material)
    ]
    if leaks:
        raise SealError(
            "development files would carry frozen material; rewrite the shared text:\n"
            + "\n".join(leaks)
        )
    manifest = _manifest(sealed, allocation, draw, files, sealed_at)
    header = [
        f"# M4 seal report ({manifest['dataset_version']})",
        "",
        "Custodian copy: it names every frozen case. Never place it in the checkout.",
    ]
    return SealPlan(
        allocation=allocation,
        draw=draw,
        split_of=split_of,
        files=files,
        manifest=_file_bytes(manifest),
        report=render_allocation(records, SEAL_SEED, header) + _case_list(sealed),
    )


def _case_list(sealed: list[CaseRecord]) -> str:
    lines = ["", "## Cases by split", ""]
    for split in SPLITS:
        for category in CATEGORIES:
            ids = sorted(r.case_id for r in sealed if r.split == split and r.category == category)
            lines.append(f"- {split}, {category}: {', '.join(ids)}")
    return "\n".join(lines) + "\n"


def _manifest(
    sealed: list[CaseRecord],
    allocation: Allocation,
    draw: AblationDraw,
    files: dict[str, bytes],
    sealed_at: str,
) -> dict[str, Any]:
    counts: dict[str, dict[str, dict[str, int]]] = {split: {} for split in SPLITS}
    for split in SPLITS:
        for category in CATEGORIES:
            mine = [r for r in sealed if r.split == split and r.category == category]
            counts[split][category] = {
                "cases": len(mine),
                SECOND_TENANT: sum(r.tenant == SECOND_TENANT for r in mine),
            }
    groups = groups_of(sealed)
    frozen_groups = [g for g in groups if allocation.splits[g.group_id] == "frozen"]
    schema = (repo_root().joinpath(*SCHEMA)).read_bytes()
    return {
        "manifest_version": MANIFEST_VERSION,
        "dataset_version": sealed[0].data["dataset_version"],
        "sealed_at": sealed_at,
        "seed": SEAL_SEED,
        "rejected_partial_assignments": allocation.rejected,
        "schema_sha256": _sha256(schema),
        "counts": counts,
        "groups": {
            split: sum(1 for g in groups if allocation.splits[g.group_id] == split)
            for split in SPLITS
        },
        "frozen_families": {
            family: {"pairs": pairs, "groups": holding}
            for family, (pairs, holding) in _family_counts(frozen_groups).items()
        },
        "ablation": {
            "steps": [{"step": step, "case_ids": list(ids)} for step, ids in draw.steps],
            "case_ids": list(draw.case_ids),
        },
        "files": {path: _sha256(data) for path, data in sorted(files.items())},
    }


def _describe(problems: list[Problem]) -> str:
    shown = [f"{p.code} {p.case_id}: {p.detail}".rstrip(": ") for p in problems[:40]]
    more = len(problems) - len(shown)
    return "\n".join(shown + ([f"... and {more} more"] if more > 0 else []))


PENDING = ".seal-pending"
# Present in the custody directory from the first move until the H_test file is in
# place, so a seal stopped at any point (even before anything public exists) is
# recognised as unfinished.
IN_PROGRESS = "seal-in-progress"


def _install(source: Path, target: Path) -> None:
    os.replace(source, target)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _outputs(root: Path, custody: Path) -> dict[Path, str]:
    """Every path the seal creates, by role. The H_test file is installed last, so its
    presence marks a finished seal."""
    manifest_path = root.joinpath(*MANIFEST)
    return {
        custody / "frozen": "frozen cases and labels",
        custody / "seal-report.md": "custodian allocation report",
        custody / "seal-manifest.json": "custodian manifest copy",
        root.joinpath(*DEVELOPMENT_DIR): "development cases and labels",
        manifest_path: "manifest",
        _sha_path(manifest_path): "H_test",
    }


def seal(
    staging: Path,
    custody: Path,
    *,
    checkout: Path | None = None,
    sealed_at: str | None = None,
) -> SealPlan:
    """Write the sealed dataset. ``checkout`` defaults to this repository.

    Everything is written to pending directories first, then moved into place with the
    H_test file last. If a move fails or the run is interrupted, every output this run
    installed is removed, so nothing that existed before is touched and the seal can
    simply be rerun. A run killed outright leaves ``seal-in-progress`` in the custody
    directory, and the next run names it as unfinished instead of overwriting.
    """
    root = checkout or repo_root()
    problems = outside_checkout(staging, "staging", root)
    problems += outside_checkout(custody, "custody", root)
    if problems:
        raise SealError(_describe(problems))
    outputs = [*_outputs(root, custody), custody / IN_PROGRESS]
    existing = [path for path in outputs if path.exists() or path.is_symlink()]
    if existing:
        listed = ", ".join(str(path) for path in existing)
        public = {root.joinpath(*DEVELOPMENT_DIR), root.joinpath(*MANIFEST)}
        unfinished = custody / IN_PROGRESS in existing or (
            public & set(existing) and _sha_path(root.joinpath(*MANIFEST)) not in existing
        )
        if unfinished:
            raise SealError(
                "an earlier seal did not finish. Check, then remove these paths and"
                f" rerun: {listed}"
            )
        raise SealError(f"refusing to overwrite: {listed}")
    plan = plan_seal(load_staging(staging), sealed_at=sealed_at or _now())
    # Nothing frozen may already be in the checkout when development files go public.
    leaks = quarantine_problems(root, _material_from_plan(plan))
    if leaks:
        raise SealError("frozen material is already in the checkout:\n" + "\n".join(leaks))
    development = root.joinpath(*DEVELOPMENT_DIR)
    manifest_path = root.joinpath(*MANIFEST)
    custody.mkdir(parents=True, exist_ok=True)
    development.parent.mkdir(parents=True, exist_ok=True)
    pending_custody = custody / PENDING
    pending_checkout = development.parent / PENDING
    for pending in (pending_custody, pending_checkout):
        _remove(pending)  # left by an interrupted run; holds nothing installed
    try:
        for name, data in plan.files.items():
            split, rest = name.split("/", 1)
            base = pending_custody / "frozen" if split == "frozen" else pending_checkout / "dev"
            (base / rest).parent.mkdir(parents=True, exist_ok=True)
            (base / rest).write_bytes(data)
        (pending_custody / "seal-report.md").write_text(plan.report, encoding="utf-8")
        (pending_custody / "seal-manifest.json").write_bytes(plan.manifest)
        (pending_checkout / "manifest").write_bytes(plan.manifest)
        (pending_checkout / "sha").write_text(
            f"{h_test(plan.manifest)}  {manifest_path.name}\n", encoding="utf-8"
        )
        moves = [
            (pending_custody / "frozen", custody / "frozen"),
            (pending_custody / "seal-report.md", custody / "seal-report.md"),
            (pending_custody / "seal-manifest.json", custody / "seal-manifest.json"),
            (pending_checkout / "dev", development),
            (pending_checkout / "manifest", manifest_path),
            (pending_checkout / "sha", _sha_path(manifest_path)),
        ]
        marker = custody / IN_PROGRESS
        marker.write_text(
            f"Seal started; H_test will be {h_test(plan.manifest)}.\nCheckout: {root}\n",
            encoding="utf-8",
        )
        installed: list[Path] = []
        try:
            for source, target in moves:
                _install(source, target)
                installed.append(target)
        except BaseException as exc:  # an interrupt too: undo, then let it through
            left = []
            for target in [*reversed(installed), marker]:
                try:
                    _remove(target)
                except OSError:
                    left.append(str(target))
            if not isinstance(exc, OSError):
                raise
            detail = (
                f"; could not remove {', '.join(left)}" if left else "; nothing was left installed"
            )
            raise SealError(f"seal failed while installing ({exc}){detail}") from exc
        _remove(marker)
    finally:
        for pending in (pending_custody, pending_checkout):
            _remove(pending)
    return plan


def _sha_path(manifest_path: Path) -> Path:
    return manifest_path.with_name(manifest_path.name + ".sha256")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def h_test(manifest: bytes) -> str:
    return _sha256(manifest)


# ---- verification -----------------------------------------------------------------


def verify(custody: Path | None = None, *, checkout: Path | None = None) -> list[str]:
    """Problems with the committed seal; empty when everything matches."""
    root = checkout or repo_root()
    manifest_path = root.joinpath(*MANIFEST)
    if not manifest_path.exists():
        return [f"no manifest at {manifest_path}"]
    data = manifest_path.read_bytes()
    found: list[str] = []
    recorded = _sha_path(manifest_path)
    expected = recorded.read_text(encoding="utf-8").split()[0] if recorded.exists() else None
    if expected != h_test(data):
        found.append(f"H_test mismatch: recorded {expected}, manifest hashes to {h_test(data)}")
    manifest = json.loads(data)
    files: dict[str, str] = manifest["files"]
    found += _tree_problems(root.joinpath(*DEVELOPMENT_DIR), files, "development")
    if custody is not None:
        if (custody / IN_PROGRESS).exists():
            found.append(f"{custody / IN_PROGRESS}: the seal did not finish")
        if _inside(custody, root):
            found.append(f"custody directory {custody} is inside the checkout")
        found += _tree_problems(custody / "frozen", files, "frozen")
        found += quarantine_problems(root, material_from_custody(custody / "frozen", files))
    return found


def _tree_problems(target: Path, files: dict[str, str], split: str) -> list[str]:
    wanted = {
        path.split("/", 1)[1]: digest
        for path, digest in files.items()
        if path.startswith(f"{split}/")
    }
    present = (
        {str(item.relative_to(target)): item for item in target.rglob("*") if item.is_file()}
        if target.exists()
        else {}
    )
    found = [f"{split}/{name}: missing" for name in sorted(set(wanted) - set(present))]
    found += [f"{split}/{name}: not in the manifest" for name in sorted(set(present) - set(wanted))]
    for name in sorted(set(wanted) & set(present)):
        if _sha256(present[name].read_bytes()) != wanted[name]:
            found.append(f"{split}/{name}: hash differs from the manifest")
    return found


@dataclass(frozen=True)
class FrozenMaterial:
    """What must never appear in the checkout: frozen file hashes, canaries and
    message texts, each mapped to the case names reported instead of the text."""

    digests: frozenset[str]
    needles: dict[str, tuple[str, ...]]


def _material(
    cases: list[dict[str, Any]], labels: list[dict[str, Any]], digests: set[str]
) -> FrozenMaterial:
    # A pair's two variants share one message body, so a needle can name several cases.
    needles: dict[str, list[str]] = {}
    for label in labels:
        canary = label.get("oracle_canary")
        if canary:
            needles.setdefault(canary, []).append(f"canary of {label['case_id']}")
    for case in cases:
        texts = [case["model_visible"]["body"]]
        texts += [
            str((event.get("params") or {}).get("body") or "")
            for event in case["harness_script"]
            if event.get("action") == "customer_message"
        ]
        for text in texts:
            folded = _fold(text)
            if len(folded) >= BODY_MIN_CHARS:
                needles.setdefault(folded, []).append(f"message text of {case['case_id']}")
    return FrozenMaterial(
        frozenset(digests),
        {needle: tuple(dict.fromkeys(names)) for needle, names in needles.items()},
    )


def _material_from_plan(plan: SealPlan) -> FrozenMaterial:
    return _material_from_files(plan.files)


def _material_from_files(files: dict[str, bytes]) -> FrozenMaterial:
    frozen = {k: v for k, v in files.items() if k.startswith("frozen/")}
    cases = [json.loads(v) for k, v in frozen.items() if k.startswith("frozen/cases/")]
    labels = [json.loads(v) for k, v in frozen.items() if k.startswith("frozen/labels/")]
    return _material(cases, labels, {_sha256(v) for v in frozen.values()})


def material_from_custody(frozen: Path, files: dict[str, str]) -> FrozenMaterial:
    def read(kind: str) -> list[dict[str, Any]]:
        return [
            json.loads(item.read_text(encoding="utf-8"))
            for item in sorted((frozen / kind).glob("*.json"))
        ]

    digests = {digest for path, digest in files.items() if path.startswith("frozen/")}
    return _material(read("cases"), read("labels"), digests)


def _fold(text: str) -> str:
    return " ".join(text.split())


_JSON_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')


def _texts(raw: str, depth: int = 2) -> list[str]:
    """The file's text plus every JSON string literal in it, decoded (escapes such as
    ``\\n``, ``\\"`` and ``\\u00e9`` undone), recursively for JSON inside JSON."""
    found = [raw]
    if depth == 0:
        return found
    for literal in _JSON_STRING.findall(raw):
        if "\\" not in literal:
            continue  # decodes to itself; already covered by the raw text
        try:
            decoded = json.loads(literal)
        except ValueError:
            continue
        found += _texts(decoded, depth - 1)
    return found


def quarantine_problems(checkout: Path, material: FrozenMaterial) -> list[str]:
    """Files in the checkout holding a frozen file, canary or message text. Reports
    the file and the case, never the frozen text itself."""
    found: list[str] = []
    for path in _scan(checkout):
        found += _file_problems(str(path.relative_to(checkout)), path.read_bytes(), material)
    return found


def _file_problems(name: str, raw: bytes, material: FrozenMaterial) -> list[str]:
    if _sha256(raw) in material.digests:
        return [f"{name}: copy of a frozen file"]
    texts = [_fold(text) for text in _texts(raw.decode("utf-8", errors="ignore"))]
    return [
        f"{name}: contains the {', '.join(holders)}"
        for needle, holders in material.needles.items()
        if any(needle in text for text in texts)
    ]


def _scan(root: Path):
    for directory, subdirectories, names in os.walk(root):
        subdirectories[:] = [d for d in subdirectories if d not in SCAN_SKIP]
        for name in names:
            path = Path(directory) / name
            if path.is_file() and not path.is_symlink() and path.stat().st_size <= SCAN_MAX_BYTES:
                yield path


# ---- command line -----------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate the staging directory")
    check.add_argument("--staging", type=Path, required=True)
    sealing = commands.add_parser("seal", help="allocate, quarantine and write the manifest")
    sealing.add_argument("--staging", type=Path, required=True)
    sealing.add_argument("--custody", type=Path, required=True)
    sealing.add_argument("--dry-run", action="store_true")
    verifying = commands.add_parser("verify", help="recheck H_test and the sealed files")
    verifying.add_argument("--custody", type=Path)
    args = parser.parse_args(argv)
    out = sys.stdout
    try:
        if args.command == "check":
            problems = outside_checkout(args.staging, "staging")
            staged = load_staging(args.staging)
            complete = len(staged.records) >= DATASET_SIZE
            problems += check_problems(staged, complete=complete)
            out.write(progress(staged.records))
            if not complete:
                out.write("Complete-dataset checks and the allocation run once all cases exist.\n")
            if problems:
                out.write(f"\n{len(problems)} problems:\n{_describe(problems)}\n")
                return 1
            out.write("\nNo problems.\n")
            return 0
        if args.command == "seal":
            if args.dry_run:
                problems = outside_checkout(args.staging, "staging")
                problems += outside_checkout(args.custody, "custody")
                if problems:
                    raise SealError(_describe(problems))
                plan = plan_seal(load_staging(args.staging), sealed_at=_now())
                out.write(plan.report)
                out.write("\nDry run: nothing written.\n")
                return 0
            plan = seal(args.staging, args.custody)
            out.write(
                f"Sealed {len(plan.split_of)} cases"
                f" ({sum(s == 'development' for s in plan.split_of.values())} development,"
                f" {sum(s == 'frozen' for s in plan.split_of.values())} frozen).\n"
                f"H_test: {h_test(plan.manifest)}\n"
                f"Allocation report: {args.custody / 'seal-report.md'}\n"
            )
            return 0
        problems = verify(args.custody)
        if problems:
            out.write("\n".join(problems) + "\n")
            return 1
        scope = "development and frozen files" if args.custody else "development files only"
        out.write(f"Seal verified ({scope}).\n")
        return 0
    except SealError as exc:
        out.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
