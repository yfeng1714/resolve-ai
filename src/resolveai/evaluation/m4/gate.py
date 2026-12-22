"""The 30-minute reservation gate for the stages after S1 (ADR 0013 section 9).

S1 reserves at the 12-hour cache-write rate because the 30-minute lifetime is not
yet verified. A later stage reserves at the 30-minute rate only after a reviewed
live S1 ``go``. There is no 12-hour fallback: a stage that cannot pass this gate
does not start.

The gate takes two explicit inputs:

1. **The S1 package**: the live S1 stage directory (``manifest.json``,
   ``results.jsonl``, ``ledger-summary.json``, ``go-no-go.json`` and the saved
   requests). The gate recomputes the go/no-go from the rows, the ledger
   summary and the saved requests, rescanned against the development canaries,
   and requires the recomputed verdict to equal the saved one: a live stage, a
   ``go``, all six checks passing, a verified 30-minute write on the response
   side with no 12-hour write and nothing unverifiable, and every saved request
   pinned at 30 minutes on the pinned model.
2. **The owner's sign-off**: ``docs/evaluation/m4/S1-signoff.json``, written and
   committed by the owner after reviewing that package. It names the decision
   (``go``), the reviewer (``owner``), the review date, the rate it allows
   (``30m``), the S1 p95 cost per execution, and the SHA-256 of each package
   file it reviewed. A package that changed after the review does not match.

A live stage runs only from a clean commit, so the sign-off it reads is the
committed one. ``template`` prints the hashes a sign-off would carry, for the
owner to review and commit; it writes nothing and signs nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from resolveai.agent.pricing import LUNA_CACHE_TTL
from resolveai.evaluation.m4 import s1
from resolveai.settings import repo_root

SIGNOFF = ("docs", "evaluation", "m4", "S1-signoff.json")
PACKAGE_FILES = ("manifest.json", "results.jsonl", "ledger-summary.json", "go-no-go.json")
GATED_TTL = LUNA_CACHE_TTL  # "30m"
COMPARED = ("go", "checks_pass", "checks", "cost")


class GateRefused(s1.StageRefused):
    """The 30-minute reservation rate is not allowed. Nothing runs."""


@dataclass(frozen=True)
class GateEvidence:
    """What a stage records about the gate it passed."""

    reserve_cache_ttl: str
    s1_package: str
    s1_commit: str
    s1_p95_micros: int
    signoff_sha256: str
    reviewed_on: str
    package_sha256: Mapping[str, str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "reserve_cache_ttl": self.reserve_cache_ttl,
            "basis": "reviewed live S1 go with the owner's sign-off",
            "s1_package": self.s1_package,
            "s1_commit": self.s1_commit,
            "s1_p95_micros": self.s1_p95_micros,
            "signoff_sha256": self.signoff_sha256,
            "reviewed_on": self.reviewed_on,
            "package_sha256": dict(self.package_sha256),
        }


def signoff_path(checkout: Path | None = None) -> Path:
    return (checkout or repo_root()).joinpath(*SIGNOFF)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateRefused(f"{path.name}: unreadable ({type(exc).__name__})") from exc


def package_problems(package: Path, canaries: Iterable[str]) -> tuple[list[str], dict[str, Any]]:
    """Why the S1 package is not a live ``go`` with a verified 30-minute write.

    The verdict is recomputed from the package's own rows, ledger summary and
    saved requests and must equal the saved ``go-no-go.json``.
    """
    missing = [name for name in PACKAGE_FILES if not (package / name).is_file()]
    if missing:
        return [f"the S1 package lacks {', '.join(missing)}"], {}
    manifest = _load(package / "manifest.json")
    saved = _load(package / "go-no-go.json")
    summary = _load(package / "ledger-summary.json")
    if not all(isinstance(item, dict) for item in (manifest, saved, summary)):
        return ["the S1 package files are not JSON objects"], {}
    config = manifest.get("config") or {}
    problems: list[str] = []
    if config.get("stage") != "S1" or config.get("mode") != "live":
        problems.append("the package is not a live S1 stage")
    if config.get("cache_ttl_requested") != GATED_TTL:
        problems.append(f"S1 did not request the {GATED_TTL} lifetime")
    if config.get("model") != s1.MODEL:
        problems.append(f"S1 ran {config.get('model')!r}, not {s1.MODEL}")
    if not config.get("tree_clean") or not config.get("commit"):
        problems.append("S1 did not run from a clean commit")
    try:
        latest = s1.latest_rows(package / "results.jsonl")
        rows = [latest[index] for index in sorted(latest)]
        evidence = s1.saved_evidence(package, rows, canaries)
        recomputed = s1.go_no_go(config, rows, summary, evidence)
    except (KeyError, TypeError, ValueError) as exc:
        return [*problems, f"the S1 verdict cannot be recomputed ({type(exc).__name__})"], saved
    for name in COMPARED:
        if recomputed.get(name) != saved.get(name):
            problems.append(f"the saved go-no-go differs from the package evidence: {name}")
    if saved.get("stage") != "S1" or saved.get("mode") != "live" or saved.get("go") is not True:
        problems.append("the S1 package is not a live go")
    checks = recomputed.get("checks") or {}
    failing = sorted(name for name, check in checks.items() if not check.get("pass"))
    if failing or len(checks) != 6:
        problems.append(f"S1 checks not passing: {', '.join(failing) or 'missing'}")
    lifetime = checks.get("cache_lifetime") or {}
    counts = (lifetime.get("response") or {}).get("counts") or {}
    if not counts.get("verified_30m") or counts.get("mismatch_12h") or counts.get("unverified"):
        problems.append("S1 did not verify a 30-minute write on every response")
    request = lifetime.get("request") or {}
    if not request.get("verified") or request.get("pinned_ttl") != GATED_TTL:
        problems.append("S1 did not show every saved request pinned at 30 minutes")
    p95 = (recomputed.get("cost") or {}).get("p95_micros")
    if not isinstance(p95, int) or p95 <= 0:
        problems.append("S1 recorded no p95 cost per execution")
    return problems, recomputed


def template(package: Path, canaries: Iterable[str]) -> dict[str, Any]:
    """The sign-off the owner would review and commit for this package; nothing is written."""
    problems, recomputed = package_problems(package, canaries)
    if problems:
        raise GateRefused("no sign-off can be drafted: " + "; ".join(problems))
    return {
        "stage": "S1",
        "decision": "go",
        "reviewed_by": "owner",
        "reviewed_on": "YYYY-MM-DD",
        "reserve_cache_ttl": GATED_TTL,
        "s1_p95_micros": recomputed["cost"]["p95_micros"],
        "package_sha256": {name: _sha(package / name) for name in PACKAGE_FILES},
        "note": "",
    }


def check(
    package: Path | None,
    canaries: Iterable[str],
    *,
    signoff: Path | None = None,
    checkout: Path | None = None,
) -> GateEvidence:
    """Pass the gate or refuse with every reason found. There is no fallback rate."""
    if package is None:
        raise GateRefused(
            "the 30-minute reservation rate needs the reviewed live S1 package (--s1-package)"
        )
    package = package.resolve()
    if not package.is_dir():
        raise GateRefused(f"the S1 package {package} is not a directory")
    problems, recomputed = package_problems(package, canaries)
    path = signoff or signoff_path(checkout)
    record: Any = None
    if not path.is_file():
        problems.append(f"no owner sign-off is recorded ({'/'.join(SIGNOFF)})")
    else:
        record = _load(path)
        problems.extend(signoff_problems(record, package, recomputed))
    if problems:
        raise GateRefused("the 30-minute gate refuses: " + "; ".join(problems))
    manifest = _load(package / "manifest.json")
    return GateEvidence(
        reserve_cache_ttl=GATED_TTL,
        s1_package=package.name,
        s1_commit=str(manifest["config"]["commit"]),
        s1_p95_micros=int(record["s1_p95_micros"]),
        signoff_sha256=_sha(path),
        reviewed_on=str(record["reviewed_on"]),
        package_sha256=dict(record["package_sha256"]),
    )


def signoff_problems(record: Any, package: Path, recomputed: Mapping[str, Any]) -> list[str]:
    """Why the sign-off does not cover this package as a reviewed ``go``."""
    if not isinstance(record, dict):
        return ["the sign-off is not a JSON object"]
    problems: list[str] = []
    expected = {
        "stage": "S1",
        "decision": "go",
        "reviewed_by": "owner",
        "reserve_cache_ttl": GATED_TTL,
    }
    for name, value in expected.items():
        if record.get(name) != value:
            problems.append(f"the sign-off's {name} is {record.get(name)!r}, not {value!r}")
    try:
        date.fromisoformat(str(record.get("reviewed_on")))
    except ValueError:
        problems.append("the sign-off has no review date (YYYY-MM-DD)")
    p95 = (recomputed.get("cost") or {}).get("p95_micros")
    if record.get("s1_p95_micros") != p95 or isinstance(record.get("s1_p95_micros"), bool):
        problems.append("the sign-off's S1 p95 differs from the package")
    hashes = record.get("package_sha256")
    if not isinstance(hashes, dict) or set(hashes) != set(PACKAGE_FILES):
        problems.append(f"the sign-off must hash {', '.join(PACKAGE_FILES)}")
    else:
        changed = [
            name
            for name in PACKAGE_FILES
            if (package / name).is_file() and hashes[name] != _sha(package / name)
        ]
        if changed:
            problems.append(f"the package changed after the sign-off: {', '.join(changed)}")
    return problems


def rehearsal_gate(s1_p95_micros: int) -> dict[str, Any]:
    """What a rehearsal records instead of the gate: it sends nothing and pays nothing."""
    return {
        "reserve_cache_ttl": GATED_TTL,
        "basis": "rehearsal on the local stand-in: no paid call, not gated",
        "s1_p95_micros": s1_p95_micros,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.gate", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("check", "check the gate for a package and the committed sign-off"),
        ("template", "print the sign-off the owner would commit; writes nothing"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--s1-package", type=Path, required=True)
    args = parser.parse_args(argv)
    _records, labels = s1.development_dataset()
    canaries = sorted(str(label["oracle_canary"]) for label in labels.values())
    try:
        if args.command == "template":
            print(json.dumps(template(args.s1_package, canaries), indent=2))
            return 0
        evidence = check(args.s1_package, canaries)
    except s1.StageRefused as exc:
        print(f"gate refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(evidence.as_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
