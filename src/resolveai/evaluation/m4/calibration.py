"""The S2 calibration change log (ADR 0013 section 3, step 3).

Every prompt, B1-branch or configuration change made during calibration gets one
entry in ``docs/evaluation/m4/calibration-log.json``. The log is the owner's only
review surface for calibration: the owner does not edit prompts, B1 branches or
configuration, and reviews calibration through this file.

An entry records:

- ``id``: ``c-01``, ``c-02``, ... in order; entry *n* authorizes rerun round *n + 1*;
- ``date``: the day of the change (``YYYY-MM-DD``);
- ``kinds``: what changed, any of ``prompt``, ``b1``, ``config``;
- ``motivated_by``: the development case or cases behind the change, each one
  that ran in the stage;
- ``summary`` and ``diff``: what changed, in words and as a diff or a diff summary;
- ``versions``: the version bump, ``{"b2": {"from": ..., "to": ...}}`` for the B2
  and B0 prompt (``live_models.PROMPT_VERSION``) and ``{"b1": ...}`` for the B1
  workflow (``BaselineWorkflow.prompt_version``). A ``prompt`` or ``config``
  change bumps ``b2``; a ``b1`` change bumps ``b1``. Configuration is labelled by
  the prompt version, because H_config pins both;
- ``rerun``: the failed cases rerun after the change, per arm (``B2``, ``B1``). A B2
  rerun needs a ``prompt`` or ``config`` change and a B1 rerun a ``b1`` change: the
  same arm unchanged would only be a second try. ``{"B2": "all", "B0": "all", "B1":
  "all"}`` instead marks the confirmation pass (``confirm.py``): every development case
  once more on the final content. It is the last entry a log can hold.

A rerun round refuses to start without its entry, and checks the entry against
the stage: every case is a development case, the motivating cases ran, the rerun
cases are failed cases of their arm, the ``from`` versions are what the last round
ran and the ``to`` versions are what this round runs. Labels alone prove nothing, so
the entry is also checked against the content each round records
(``fingerprints.py``): whatever changed is logged under its kind, and every logged
kind changed something. An entry never changes once its round has begun. Frozen case
ids are unknown here, so a log that named one fails as naming a case outside the
development set.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

from resolveai.settings import repo_root

LOG = ("docs", "evaluation", "m4", "calibration-log.json")
KINDS = ("prompt", "b1", "config")
VERSION_KEYS = {"prompt": "b2", "config": "b2", "b1": "b1"}
RERUN_ARMS = ("B2", "B1")
# The rerun field of the entry that authorizes the one confirmation pass.
CONFIRMATION = {"B2": "all", "B0": "all", "B1": "all"}
# The fingerprints (``fingerprints.py``) each kind of change may move.
KIND_COVERS = {
    "prompt": ("b2_prompt", "b0_prompt"),
    "config": ("corpus", "configuration"),
    "b1": ("b1_workflow",),
}
LABEL_COVERS = {
    label: tuple(
        part for kind, key in VERSION_KEYS.items() if key == label for part in KIND_COVERS[kind]
    )
    for label in ("b2", "b1")
}
# What a B2 answer depends on; a change to B0's own prompt alone is not one of them.
B2_COVERS = ("b2_prompt", "corpus", "configuration")
ENTRY_ID = re.compile(r"^c-(\d{2})$")
ENTRY_KEYS = frozenset(
    {"id", "date", "kinds", "motivated_by", "summary", "diff", "versions", "rerun"}
)


class LogError(ValueError):
    """The calibration log is malformed or does not authorize the round."""


def is_confirmation(entry: Mapping[str, Any]) -> bool:
    return entry.get("rerun") == CONFIRMATION


def log_path(checkout: Path | None = None) -> Path:
    return (checkout or repo_root()).joinpath(*LOG)


def load_log(path: Path) -> list[dict[str, Any]]:
    """The entries, checked for shape and order (not yet against a stage)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LogError(f"{path.name}: unreadable ({type(exc).__name__})") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        raise LogError(f"{path.name}: expected an object with an entries list")
    problems: list[str] = []
    for position, entry in enumerate(raw["entries"], start=1):
        problems.extend(f"entry {position}: {item}" for item in shape_problems(entry, position))
    for entry in raw["entries"][:-1]:
        if isinstance(entry, dict) and is_confirmation(entry):
            problems.append(f"{entry.get('id')} is the confirmation pass; no change follows it")
    if problems:
        raise LogError("; ".join(problems))
    return list(raw["entries"])


def log_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def shape_problems(entry: Any, position: int) -> list[str]:
    if not isinstance(entry, dict):
        return ["not an object"]
    problems: list[str] = []
    extra = set(entry) - ENTRY_KEYS
    missing = ENTRY_KEYS - set(entry)
    if extra:
        problems.append(f"unknown fields {sorted(extra)}")
    if missing:
        problems.append(f"missing fields {sorted(missing)}")
        return problems
    if entry["id"] != f"c-{position:02d}":
        problems.append(f"id {entry['id']!r} is not c-{position:02d}")
    try:
        date.fromisoformat(str(entry["date"]))
    except ValueError:
        problems.append("date is not YYYY-MM-DD")
    kinds = entry["kinds"]
    if not _strings(kinds) or not kinds or set(kinds) - set(KINDS) or len(set(kinds)) != len(kinds):
        problems.append(f"kinds must be distinct values of {list(KINDS)}")
        kinds = []
    if not _strings(entry["motivated_by"]) or not entry["motivated_by"]:
        problems.append("motivated_by must name at least one development case")
    for name in ("summary", "diff"):
        if not isinstance(entry[name], str) or not entry[name].strip():
            problems.append(f"{name} is empty")
    versions = entry["versions"]
    needed = {VERSION_KEYS[kind] for kind in kinds}
    if not isinstance(versions, dict) or set(versions) != needed:
        problems.append(f"versions must bump exactly {sorted(needed)}")
    else:
        for key, bump in versions.items():
            if (
                not isinstance(bump, dict)
                or set(bump) != {"from", "to"}
                or not all(isinstance(bump[side], str) and bump[side] for side in ("from", "to"))
            ):
                problems.append(f"versions.{key} must be {{'from': ..., 'to': ...}}")
            elif bump["from"] == bump["to"]:
                problems.append(f"versions.{key} does not change the version")
    rerun = entry["rerun"]
    if is_confirmation(entry):
        return problems
    if (
        not isinstance(rerun, dict)
        or set(rerun) - set(RERUN_ARMS)
        or not all(_strings(cases) for cases in rerun.values())
    ):
        problems.append(f"rerun must map {list(RERUN_ARMS)} to case ids")
    elif not any(rerun.values()):
        problems.append("rerun names no failed case")
    else:
        for arm, cases in rerun.items():
            if len(set(cases)) != len(cases):
                problems.append(f"rerun.{arm} repeats a case")
        if rerun.get("B1") and "b1" not in kinds:
            problems.append("a B1 rerun needs a b1 change")
        if rerun.get("B2") and not {"prompt", "config"} & set(kinds):
            problems.append("a B2 rerun needs a prompt or config change")
    return problems


def authorizing_entry(
    entries: list[dict[str, Any]],
    round_number: int,
    *,
    development: Iterable[str],
    ran: Iterable[str],
    failed: Mapping[str, Iterable[str]],
    previous_versions: Mapping[str, str],
    versions: Mapping[str, str],
    confirmation: bool = False,
) -> dict[str, Any]:
    """The entry that authorizes rerun round ``round_number``, checked against the stage.

    ``failed`` maps an arm to its rerunnable cases; ``previous_versions`` and
    ``versions`` are the B2 and B1 versions of the last round and of this round.
    A rerun round and the ``confirmation`` pass never run under each other's entry.
    """
    if round_number < 2:
        raise LogError("round 1 is the first pass; it needs no entry")
    wanted = f"c-{round_number - 1:02d}"
    entry = next((item for item in entries if item.get("id") == wanted), None)
    if entry is None:
        raise LogError(f"rerun round {round_number} needs a logged change ({wanted}); none found")
    if is_confirmation(entry) != confirmation:
        raise LogError(
            f"{wanted} authorizes the confirmation pass, not a rerun round"
            if is_confirmation(entry)
            else f"{wanted} authorizes a rerun round, not the confirmation pass"
        )
    known = set(development)
    executed = set(ran)
    problems: list[str] = []
    for case in entry["motivated_by"]:
        if case not in known:
            problems.append(f"{case} is not a development case")
        elif case not in executed:
            problems.append(f"{case} has not run in this stage")
    reruns = {} if confirmation else entry["rerun"]
    for arm, cases in reruns.items():
        allowed = set(failed.get(arm) or ())
        for case in cases:
            if case not in known:
                problems.append(f"{case} is not a development case")
            elif case not in allowed:
                problems.append(f"{arm} {case} is not a failed case")
    changed = set(entry["versions"])
    for key in ("b2", "b1"):
        if key in changed:
            bump = entry["versions"][key]
            if bump["from"] != previous_versions.get(key):
                problems.append(
                    f"versions.{key}.from is {bump['from']!r}; the last round ran "
                    f"{previous_versions.get(key)!r}"
                )
            if bump["to"] != versions.get(key):
                problems.append(
                    f"versions.{key}.to is {bump['to']!r}; this round runs {versions.get(key)!r}"
                )
        elif previous_versions.get(key) != versions.get(key):
            problems.append(f"the {key} version changed without a logged bump")
    if problems:
        raise LogError(f"{wanted} does not authorize round {round_number}: " + "; ".join(problems))
    return entry


def content_problems(
    entry: Mapping[str, Any],
    *,
    earlier: list[Mapping[str, Any]],
    versions: Mapping[str, str],
    fingerprints: Mapping[str, str],
    exempt_kinds: Iterable[str] = (),
) -> list[str]:
    """Why the logged change is not the change this round's content shows.

    ``earlier`` holds each earlier round's ``round``, ``versions`` and
    ``fingerprints``, in order. ``exempt_kinds`` are kinds that may be logged with
    nothing changed: a rehearsal's label-only prompt entry, never a live round's.
    """
    previous = earlier[-1]
    for item in earlier:
        if set(item.get("fingerprints") or {}) != set(fingerprints):
            return [f"round {item.get('round')} recorded no comparable fingerprints"]
    moved = {
        part for part, value in fingerprints.items() if previous["fingerprints"][part] != value
    }
    exempt = set(exempt_kinds)
    problems: list[str] = []
    for kind, parts in KIND_COVERS.items():
        touched = [part for part in parts if part in moved]
        if touched and kind not in entry["kinds"]:
            problems.append(f"{', '.join(touched)} changed without a logged {kind} change")
        if kind in entry["kinds"] and not touched and kind not in exempt:
            problems.append(f"a {kind} change is logged but {' and '.join(parts)} did not change")
    b2_exempt = exempt & {"prompt", "config"} & set(entry["kinds"])
    if entry["rerun"].get("B2") and not moved & set(B2_COVERS) and not b2_exempt:
        problems.append("a B2 rerun is logged but nothing B2 runs on changed")
    # One label names one content, also when a change goes back to an older label.
    for item in earlier[:-1]:
        for label, parts in LABEL_COVERS.items():
            if item["versions"].get(label) != versions.get(label):
                continue
            differs = [part for part in parts if item["fingerprints"][part] != fingerprints[part]]
            if differs:
                problems.append(
                    f"{label} {versions.get(label)!r} already ran in round {item['round']} "
                    f"with a different {', '.join(differs)}"
                )
    return problems


def rewritten(entries: list[dict[str, Any]], used: Iterable[Mapping[str, Any]]) -> list[str]:
    """Ids of entries a round already ran under that the log no longer holds as they were."""
    logged = {entry["id"]: entry for entry in entries}
    return [str(entry["id"]) for entry in used if logged.get(entry["id"]) != entry]


def render(entries: list[dict[str, Any]]) -> str:
    """The log as the owner reads it."""
    if not entries:
        return "No calibration change is logged."
    lines: list[str] = []
    for entry in entries:
        bumps = ", ".join(
            f"{key} {bump['from']} -> {bump['to']}"
            for key, bump in sorted(entry["versions"].items())
        )
        rerun = "; ".join(f"{arm}: {', '.join(cases)}" for arm, cases in entry["rerun"].items())
        if is_confirmation(entry):
            rerun = "every development case, once (the confirmation pass; calibration ends)"
        lines += [
            f"{entry['id']} ({entry['date']}, {', '.join(entry['kinds'])})",
            f"  motivated by: {', '.join(entry['motivated_by'])}",
            f"  versions: {bumps}",
            f"  summary: {entry['summary']}",
            "  diff:",
            *(f"    {line}" for line in entry["diff"].splitlines()),
            f"  rerun: {rerun}",
        ]
    return "\n".join(lines)
