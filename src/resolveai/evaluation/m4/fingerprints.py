"""What each calibration version label covers, as hashes (ADR 0013 section 3).

A version label is only a name. S2 records these fingerprints in every round's
manifest and compares them between rounds, so content cannot change under an
unchanged label, and a label cannot be bumped when nothing it covers changed:

- ``b2_prompt`` and ``b0_prompt``: the instructions, the tool schemas and the case
  message the live adapter builds for the arm, taken from its own request for a
  fixed synthetic ticket;
- ``b1_workflow``: the code of ``baseline.py`` and of the ``provider.py`` branches it
  calls, without comments, docstrings and the version string itself;
- ``corpus``: the policy corpus;
- ``configuration``: the rest of the request (model, effort, output limit, cache pin),
  the run limits, which come from the environment and so do not show in a commit, and
  the retrieval settings.

Other code can still change what an arm does. The S2 package lists the files that
changed between two rounds' commits for that reason.
"""

from __future__ import annotations

import ast
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from resolveai.agent import baseline, provider
from resolveai.agent.live_models import OpenAILunaProvider
from resolveai.agent.pricing import INPUT_TOKEN_LIMIT
from resolveai.agent.provider import RunSnapshot, phase_tools
from resolveai.retrieval import corpus as retrieval
from resolveai.settings import Settings

PARTS = ("b2_prompt", "b0_prompt", "b1_workflow", "corpus", "configuration")
RUN_LIMITS = (
    "run_max_model_calls",
    "run_max_tool_calls",
    "run_max_replans",
    "run_max_read_retries",
)
_PROMPT_FIELDS = ("instructions", "tools", "input")


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _request(system: str) -> dict[str, Any]:
    """The arm's first request for a fixed synthetic ticket; nothing is sent."""
    adapter = OpenAILunaProvider(ledger=None, api_key="", system=system)  # type: ignore[arg-type]
    snapshot = RunSnapshot(
        observations=[],
        messages=[{"author_kind": "customer", "body": "A synthetic message."}],
        account_id="account",
        ticket_id="ticket",
        permitted_tools=phase_tools("adaptive", False, (), system),
    )
    adapter._tools = snapshot.permitted_tools
    adapter.start_conversation(snapshot)
    return adapter.request_payload()


def prompt(system: str) -> str:
    request = _request(system)
    return _sha({name: request[name] for name in _PROMPT_FIELDS})


def _code(node: ast.AST) -> str:
    """A definition as normalized code: no comments, formatting or docstrings."""
    for item in ast.walk(node):
        body = getattr(item, "body", None)
        if (
            isinstance(item, ast.Module | ast.ClassDef | ast.FunctionDef)
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            item.body = body[1:] or [ast.Pass()]
    return ast.unparse(node)


def b1_workflow(baseline_source: str | None = None, provider_source: str | None = None) -> str:
    """B1's code: its module, and the ``provider.py`` functions and constants it reaches.

    Classes there are the step contract every arm shares, not B1's logic, so they are
    left out: a new tool for B2 is not a B1 change.
    """

    def source(module: Any) -> str:
        return Path(module.__file__).read_text(encoding="utf-8")

    own = ast.parse(baseline_source if baseline_source is not None else source(baseline))
    shared = ast.parse(provider_source if provider_source is not None else source(provider))
    for item in ast.walk(own):
        if isinstance(item, ast.ClassDef):
            item.body = [
                line
                for line in item.body
                if not (
                    isinstance(line, ast.Assign)
                    and any(getattr(name, "id", None) == "prompt_version" for name in line.targets)
                )
            ]
    known: dict[str, ast.AST] = {}
    for line in shared.body:
        if isinstance(line, ast.FunctionDef):
            known[line.name] = line
        elif isinstance(line, ast.Assign):
            known.update({name.id: line for name in line.targets if isinstance(name, ast.Name)})
    queue = [
        alias.name
        for item in ast.walk(own)
        if isinstance(item, ast.ImportFrom) and item.module == provider.__name__
        for alias in item.names
    ]
    reached: dict[str, str] = {}
    while queue:
        name = queue.pop()
        if name in reached or name not in known:
            continue
        node = known[name]
        queue += [item.id for item in ast.walk(node) if isinstance(item, ast.Name)]
        reached[name] = _code(node)
    return _sha({"baseline": _code(own), "provider": reached})


def configuration(settings: Settings, limits: Mapping[str, Any]) -> dict[str, Any]:
    """The configuration a round runs, readable in its manifest."""
    request = _request("agent")
    return {
        "request": {name: value for name, value in request.items() if name not in _PROMPT_FIELDS},
        "input_token_limit": INPUT_TOKEN_LIMIT,
        "limits": dict(limits),
        "run_limits": {name: getattr(settings, name) for name in RUN_LIMITS},
        "retrieval": {
            "embedding_provider": settings.embedding_provider,
            "embedding_model": settings.embedding_model,
            "rrf_k": retrieval.RRF_K,
            "candidate_limit": retrieval.CANDIDATE_LIMIT,
        },
    }


def current(configured: Mapping[str, Any], corpus_sha256: str) -> dict[str, str]:
    return {
        "b2_prompt": prompt("agent"),
        "b0_prompt": prompt("b0"),
        "b1_workflow": b1_workflow(),
        "corpus": corpus_sha256,
        "configuration": _sha(configured),
    }


def changed(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    return [name for name in PARTS if before.get(name) != after.get(name)]
