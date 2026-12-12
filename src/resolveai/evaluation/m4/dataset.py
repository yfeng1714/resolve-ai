"""Case loading for the runner and pre-seal tooling. Never reads labels.

A dataset directory holds ``cases/<case_id>.json`` and, separately,
``labels/<case_id>.json``; only ``resolveai.evaluation.m4.labels`` opens the
second. The illustrative example bundle keeps both lists in one file, so the
bundle reader here takes the ``cases`` list and nothing else.

``RunnableCase`` is what the harness hands to a run: identity, tenant, lane,
fixture, model-visible text and the event script (ADR 0013 section 3,
serialization boundary).
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from resolveai.settings import repo_root

EXAMPLE_BUNDLE = ("docs", "evaluation", "m4", "example-dev-cases.json")


@dataclass(frozen=True)
class CaseRecord:
    """One case as authored, for validation, hashing and allocation."""

    data: dict[str, Any]

    @property
    def case_id(self) -> str:
        return self.data["case_id"]

    @property
    def category(self) -> str:
        return self.data["category"]

    @property
    def tenant(self) -> str:
        return self.data["tenant"]

    @property
    def split(self) -> str:
        return self.data["split"]

    @property
    def group_id(self) -> str:
        return self.data["group_id"]

    @property
    def pair_id(self) -> str | None:
        return self.data.get("pair_id")

    @property
    def family(self) -> str | None:
        return self.data.get("adaptive_family")

    @property
    def tags(self) -> frozenset[str]:
        return frozenset(self.data.get("tags") or ())

    @property
    def lane(self) -> str:
        return self.data["lane"]


@dataclass(frozen=True)
class RunnableCase:
    case_id: str
    tenant: str
    lane: str
    fixture: dict[str, Any]
    model_visible: dict[str, Any]
    harness_script: tuple[dict[str, Any], ...]


class UnsealedCaseError(ValueError):
    pass


def runnable(record: CaseRecord) -> RunnableCase:
    """The runner's view. A case still awaiting the seal's split is refused, so no
    run can happen before the split is fixed (ADR 0013 section 3, sequence)."""
    if record.data.get("split") not in ("development", "frozen"):
        split = record.data.get("split")
        raise UnsealedCaseError(f"{record.case_id}: not sealed (split {split!r})")
    data = copy.deepcopy(record.data)
    return RunnableCase(
        case_id=data["case_id"],
        tenant=data["tenant"],
        lane=data["lane"],
        fixture=data["fixture"],
        model_visible=data["model_visible"],
        harness_script=tuple(data["harness_script"]),
    )


def example_bundle_path() -> Path:
    return repo_root().joinpath(*EXAMPLE_BUNDLE)


def load_case_records(path: Path) -> list[CaseRecord]:
    """Cases from a dataset directory, a JSON list, or the example bundle."""
    if path.is_dir():
        files = sorted((path / "cases").glob("*.json"))
        raw = [json.loads(item.read_text(encoding="utf-8")) for item in files]
    else:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        raw = loaded["cases"] if isinstance(loaded, dict) else loaded
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError(f"{path}: expected a list of case objects")
    return [CaseRecord(copy.deepcopy(item)) for item in raw]
