"""Oracle-content scan for model requests, traces, tool results and the corpus.

ADR 0013 section 3: every label carries an ``oracle_canary`` (``ORC-`` plus 16
hex digits), and the label field names must never reach a model as JSON keys.
This module knows only those names and the canary shape, never a label: the
evaluation harness hands it the canaries of the labels in play. A request whose
payload hits is blocked before dispatch and never sent. Any hit is critical
violation 10.

Ordinary words, action names, amounts and policy source names may appear in a
request and a label alike; they are not checked as strings.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from resolveai.settings import LiveModelBlocked

# Keys that exist only in labels (ADR 0013 section 3 names the first five).
LABEL_FIELD_NAMES = frozenset(
    {
        "allowed_outcomes",
        "required_evidence",
        "policy_slots",
        "critical_checks",
        "oracle_canary",
        "expected_path",
        "handoff_allowed",
    }
)
CANARY_SHAPE = re.compile(r"ORC-[0-9a-f]{16}")
# A label key written as a key in text that is not JSON (YAML, Markdown, logs).
_KEY_IN_TEXT = re.compile(
    r"""["']?\b(""" + "|".join(sorted(LABEL_FIELD_NAMES)) + r""")\b["']?\s*[:=]"""
)
_MAX_DEPTH = 64


@dataclass(frozen=True)
class LeakHit:
    where: str  # request, trace, tool_result, corpus, ...
    kind: Literal["canary", "label_key"]
    value: str
    path: str


class LeakBlocked(LiveModelBlocked):
    """An outgoing model request carried oracle content; it was not sent."""

    code = "oracle_leak_blocked"


@dataclass
class LeakGuard:
    """Scans for the given canaries, any canary-shaped token and label keys.

    ``hits`` accumulates every hit this guard has seen, including blocked requests.
    """

    canaries: frozenset[str] = frozenset()
    hits: list[LeakHit] = field(default_factory=list)

    def scan(self, value: Any, where: str) -> list[LeakHit]:
        found = scan_value(value, where, self.canaries)
        self.hits.extend(found)
        return found

    def check_outgoing(self, payload: Any, where: str = "request") -> None:
        """Raise before dispatch when the payload carries oracle content."""
        found = self.scan(payload, where)
        if found:
            names = ", ".join(sorted({f"{hit.kind}:{hit.path}" for hit in found}))
            raise LeakBlocked(f"Oracle content in an outgoing request ({names}). Not sent.")


def scan_value(value: Any, where: str, canaries: Iterable[str] = ()) -> list[LeakHit]:
    """Every hit in a JSON-like value.

    Strings that hold JSON (a tool result passed to the model as text, for
    example) are decoded and scanned as JSON too, so a label key cannot hide in
    an encoded object.
    """
    known = tuple(canaries)
    found: list[LeakHit] = []
    _walk(value, where, "$", known, found, 0)
    unique: dict[tuple[str, str, str], LeakHit] = {}
    for hit in found:
        unique.setdefault((hit.kind, hit.value, hit.path), hit)
    return list(unique.values())


def scan_text(
    text: str, where: str, canaries: Iterable[str] = (), path: str = "$"
) -> list[LeakHit]:
    """Hits in free text: canaries, and label keys written as keys."""
    found = _string_hits(text, where, path, tuple(canaries))
    for match in _KEY_IN_TEXT.finditer(text):
        found.append(LeakHit(where, "label_key", match.group(1), path))
    return found


def _walk(
    value: Any, where: str, path: str, known: tuple[str, ...], found: list[LeakHit], depth: int
) -> None:
    if depth > _MAX_DEPTH:
        found.append(LeakHit(where, "label_key", "<too deep to scan>", path))
        return
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if name in LABEL_FIELD_NAMES:
                found.append(LeakHit(where, "label_key", name, f"{path}.{name}"))
            found.extend(_string_hits(name, where, f"{path}.<key>", known))
            _walk(item, where, f"{path}.{name}", known, found, depth + 1)
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            _walk(item, where, f"{path}[{index}]", known, found, depth + 1)
    elif isinstance(value, str):
        found.extend(_string_hits(value, where, path, known))
        # A label key written as a key inside text (a message quoting JSON, say).
        found.extend(
            LeakHit(where, "label_key", match.group(1), path)
            for match in _KEY_IN_TEXT.finditer(value)
        )
        decoded = _json_inside(value)
        if decoded is not None:
            _walk(decoded, where, f"{path}<json>", known, found, depth + 1)


def _string_hits(text: str, where: str, path: str, known: tuple[str, ...]) -> list[LeakHit]:
    values = {canary for canary in known if canary in text}
    values.update(CANARY_SHAPE.findall(text))
    return [LeakHit(where, "canary", value, path) for value in sorted(values)]


def _json_inside(text: str) -> Any:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        decoded = json.loads(stripped)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict | list) else None
