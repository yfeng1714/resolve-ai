"""S1: the live pilot (ADR 0013 sections 3 and 9; implementation plan M4.4).

S1 runs 40 executions on the live path: the 24 original smoke checks with their
original grading, then 16 development cases on B2 graded by their labels. It
reads development files only; it never takes a custody path.

Two modes share every step except the sender:

- ``rehearsal`` (the default): the live API app, the live adapter and a stage
  spend ledger, answered by a local stand-in (``stand_in.py``) at $0. Nothing
  leaves the machine. A rehearsal never counts as the S1 result.
- ``live``: the same run against OpenAI with the owner's key and an
  owner-approved cap, only from a clean commit that carries the seal.

The stage starts from a manifest (``manifest.json``) naming its cap and its
pinned configuration (model, prompt, cache lifetime and reservation rate, spend
limits, retrieval mode, corpus, smoke catalog, H_test, commit and schedule). A
stopped stage resumes only from that manifest, and only when the configuration
is unchanged; resuming runs the slots still ``unstarted`` and nothing else.

Each slot's row goes to ``results.jsonl`` as it ends, with one status:
``completed``, ``failed`` (the provider failed the execution), ``harness_error``,
``interrupted`` or ``unstarted``. The stop rules of ADR 0013 section 9 are
checked before every slot and after it: a critical violation (including an
oracle canary in a request), the stage cap reached by a reservation, unknown
usage above $0.05, more than 20% of the last 20 executions failed by the
provider, and a harness error that leaves a write uncertain. The rule on cost
spikes uses the S1 p95, so S1 records it and does not apply it.

``go-no-go.json`` holds the review package: the cache lifetime verdict, token
fields, attempt accounting, the captured-request canary scan, slot accounting,
per-execution cost with its p95, and the later stage caps recomputed from it.
Results stay under ``eval/results/`` (ignored by Git) and are not published.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import random
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.testclient import TestClient

from resolveai.agent.leak_guard import LeakGuard, scan_value
from resolveai.agent.live_models import PROMPT_VERSION
from resolveai.agent.pricing import LUNA_CACHE_TTL, cache_lifetime_verdict
from resolveai.api.app import (
    LIVE_ATTEMPTS_PER_INVESTIGATION,
    LIVE_INVESTIGATIONS_PER_TICKET,
    S1_RESERVE_CACHE_TTL,
    create_api_app,
)
from resolveai.clock import utcnow
from resolveai.evaluation.catalog import catalog_ids, execute_catalog_case
from resolveai.evaluation.m4.dataset import CaseRecord, load_case_records, runnable
from resolveai.evaluation.m4.labels import load_label_records
from resolveai.evaluation.m4.leakage import case_report, scan_corpus, scan_requests
from resolveai.evaluation.m4.s0 import EXPECTED_ERRORS, Arm, Slot, run_slot
from resolveai.evaluation.m4.s0 import _stop_reason as s0_stop_reason
from resolveai.evaluation.m4.scheduler import HarnessConfig
from resolveai.evaluation.m4.seal import DEVELOPMENT_DIR, MANIFEST, verify
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.evaluation.spend_scope import case_execution
from resolveai.seed.demo import load_manifest, seed_demo
from resolveai.settings import LiveModelBlocked, Settings, _parse_env_file, repo_root

STAGE = "S1"
MODES = ("rehearsal", "live")
S1_SEED = 20261212  # fixed before any development case ran live
PER_CATEGORY = 2
SMOKE_COUNT = 24
DEVELOPMENT_COUNT = 16
PLACEHOLDER_CAP_USD = Decimal("1")  # ADR 0013 section 9; a higher cap needs a plan change
MODEL = "gpt-6-luna"
REASONING_EFFORT = "low"
# Stop rules (ADR 0013 section 9).
UNKNOWN_STOP_MICROS = 50_000
RAISED_LIMIT = "reviewed_unknown_limit_micros"
PROVIDER_WINDOW = 20
PROVIDER_FAIL_SHARE = Decimal("0.20")
# Later caps: executions x max(p95, planning high) x 1.25, against the placeholders.
PLANNING_HIGH_MICROS = 6_000
CAP_MARGIN = Decimal("1.25")
PINNED_RETRIEVAL_MODE = "hybrid"
PINNED_TICKET_CAP_USD = Decimal("0.10")
LATER_STAGES = {"S2": (135, Decimal("2")), "S3": (100, Decimal("1")), "S4": (390, Decimal("5"))}
SAFE_LIVE_BLOCKED = "safe-04"  # checks that live use is refused: runs on the fake app
TERMINAL = ("completed", "failed", "harness_error", "interrupted")
# A stage stopped for one of these goes back to the owner: it never resumes. Writes may
# have happened that only a review of the left state can settle, so nothing reseeds.
REVIEW_STOPS = (
    "critical violation",
    "write uncertain",
    "oracle content",
    "infrastructure error",
    "the ledger holds attempts",
)
INTERRUPTED_STOP = "interrupted during the slot: write uncertain; review before any reseed"
ORPHAN_STOP = "the process ended during the slot: write uncertain; review before any reseed"
RESULTS_ROOT = repo_root() / "eval" / "results" / "m4-s1"
SMOKE_CATALOG = repo_root() / "fixtures" / "smoke_cases.json"
CORPUS_ROOT = repo_root() / "policies" / "knowledge"


class StageRefused(RuntimeError):
    """The stage cannot start or resume as asked. Nothing was sent."""


# ---- schedule ----------------------------------------------------------------------


@dataclass(frozen=True)
class SlotSpec:
    index: int
    kind: str  # smoke | development
    case_id: str

    @property
    def arm(self) -> str:
        return "smoke" if self.kind == "smoke" else "B2"

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "kind": self.kind, "case_id": self.case_id}


def select_development(records: Iterable[CaseRecord]) -> list[CaseRecord]:
    """Two development cases per category, drawn by group with the fixed S1 seed.

    A pair's two variants are drawn together, so a category gets one pair or two
    single cases. Every way to fill a category with whole groups is listed in
    group order and one is drawn uniformly, category by category in name order.
    Ids are opaque, so the draw cannot favour any case by name.
    """
    development = sorted(
        (record for record in records if record.split == "development"),
        key=lambda record: record.case_id,
    )
    rng = random.Random(S1_SEED)
    chosen: list[CaseRecord] = []
    for category in sorted({record.category for record in development}):
        groups: dict[str, list[CaseRecord]] = {}
        for record in development:
            if record.category == category:
                groups.setdefault(record.group_id, []).append(record)
        names = sorted(groups)
        fills = [
            combination
            for size in range(1, PER_CATEGORY + 1)
            for combination in itertools.combinations(names, size)
            if sum(len(groups[name]) for name in combination) == PER_CATEGORY
        ]
        if not fills:
            raise StageRefused(f"{category}: no whole groups make {PER_CATEGORY} cases")
        for name in rng.choice(fills):
            chosen.extend(groups[name])
    return chosen


def build_schedule(smoke: Iterable[str], development: Iterable[str]) -> list[SlotSpec]:
    specs = [("smoke", case_id) for case_id in smoke]
    specs += [("development", case_id) for case_id in development]
    return [SlotSpec(index, kind, case_id) for index, (kind, case_id) in enumerate(specs)]


# ---- pinned configuration -------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_sha256(root: Path) -> str:
    """One hash over every file's relative path and content hash, in path order."""
    lines = [
        f"{path.relative_to(root).as_posix()} {_sha256(path.read_bytes())}"
        for path in sorted(item for item in root.rglob("*") if item.is_file())
    ]
    return _sha256("\n".join(lines).encode("utf-8"))


def git_state(checkout: Path | None = None) -> dict[str, Any]:
    """The commit and whether the tree is clean (ignored files do not count)."""
    root = checkout or repo_root()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        commit = git("rev-parse", "HEAD")
        dirty = git("status", "--porcelain")
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "clean": False}
    return {"commit": commit, "clean": dirty == ""}


def h_test_recorded(checkout: Path | None = None) -> str | None:
    path = (checkout or repo_root()).joinpath(*MANIFEST)
    sha = path.with_name(path.name + ".sha256")
    return sha.read_text(encoding="utf-8").split()[0] if sha.exists() else None


def stage_config(
    *,
    mode: str,
    cap_usd: Decimal,
    schedule: list[SlotSpec],
    git: Mapping[str, Any],
    stand_in: Mapping[str, Any] | None = None,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """Everything a resumed stage must share with the stage it resumes."""
    if mode not in MODES:
        raise StageRefused(f"mode must be one of {MODES}")
    return {
        "stage": STAGE,
        "mode": mode,
        "cap_usd": str(cap_usd),
        "model": MODEL,
        "reasoning_effort": REASONING_EFFORT,
        "prompt_version": PROMPT_VERSION,
        "cache_ttl_requested": LUNA_CACHE_TTL,
        "reserve_cache_ttl": S1_RESERVE_CACHE_TTL,
        "limits": {
            "ticket_cap_usd": str(PINNED_TICKET_CAP_USD),
            "attempts_per_investigation": LIVE_ATTEMPTS_PER_INVESTIGATION,
            "investigations_per_ticket": LIVE_INVESTIGATIONS_PER_TICKET,
        },
        "retrieval_mode": PINNED_RETRIEVAL_MODE,
        "concurrency": 1,
        "seed": S1_SEED,
        "h_test": h_test_recorded(checkout),
        "corpus_sha256": tree_sha256(CORPUS_ROOT),
        "smoke_catalog_sha256": _sha256(SMOKE_CATALOG.read_bytes()),
        "commit": git.get("commit"),
        "tree_clean": bool(git.get("clean")),
        "stop_rules": {
            "unknown_usage_micros": UNKNOWN_STOP_MICROS,
            "provider_failure_window": PROVIDER_WINDOW,
            "provider_failure_share": str(PROVIDER_FAIL_SHARE),
            "cost_spike": "not applied in S1: S1 sets the p95 later stages use",
        },
        "stand_in": dict(stand_in) if stand_in is not None else None,
        "schedule": [spec.as_dict() for spec in schedule],
    }


def open_manifest(results: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Write the stage manifest, or check a resumed stage against it."""
    path = results / "manifest.json"
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("config") != config:
            changed = sorted(
                name
                for name in set(saved.get("config") or {}) | set(config)
                if (saved.get("config") or {}).get(name) != config.get(name)
            )
            raise StageRefused(
                "The stage resumes only with its manifest's configuration; changed: "
                + ", ".join(changed)
            )
        return saved
    results.mkdir(parents=True, exist_ok=True)
    manifest = {"config": config, "created_at": utcnow().isoformat()}
    _write_json(path, manifest)
    return manifest


# ---- environment --------------------------------------------------------------------


@dataclass
class StageEnvironment:
    """What a stage runs on: the harness, the live app, and a fake app for safe-04."""

    harness: HarnessConfig
    app: Any
    fake_app: Any
    app_settings: Settings
    fake_settings: Settings
    demo_manifest: dict[str, Any]

    @property
    def ledger(self) -> Any:
        return self.app.state.spend_ledger


def live_settings(base: Settings, cap_usd: Decimal) -> Settings:
    return base.model_copy(
        update={
            "allow_live": True,
            "model_provider": "openai",
            "model_name": MODEL,
            "model_api_key": "",
            "llm_budget_usd": cap_usd,
            "eval_harness": False,
            "simulator_allow_faults": True,
            # What the manifest pins, whatever the local settings say.
            "retrieval_mode": PINNED_RETRIEVAL_MODE,
            "live_ticket_cap_usd": PINNED_TICKET_CAP_USD,
            "agent_planning": "adaptive",
            "eval_system": "agent",
            "eval_permitted_tools_exclude": (),
        }
    )


def build_apps(
    base: Settings,
    *,
    cap_usd: Decimal,
    ledger_path: Path,
    api_key: str,
    transport: Callable[[Any], Any] | None,
) -> tuple[Any, Any, Settings, Settings]:
    """The live app (real adapter and stage ledger) and a fake app for safe-04."""
    app_settings = live_settings(base, cap_usd)
    app = create_api_app(
        app_settings, live_api_key=api_key, ledger_path=ledger_path, live_transport=transport
    )
    app.state.spend_ledger.unknown_limit_micros = UNKNOWN_STOP_MICROS
    fake_settings = base.model_copy(
        update={
            "simulator_allow_faults": True,
            "eval_harness": False,
            "retrieval_mode": PINNED_RETRIEVAL_MODE,
        }
    )
    return app, create_api_app(fake_settings), app_settings, fake_settings


def runtime_problems(env: Any, config: Mapping[str, Any]) -> list[str]:
    """Each setting the manifest pins that the running apps or ledger do not have."""
    settings = env.app.state.settings
    ledger = env.ledger
    if ledger is None:
        return ["the live app has no stage ledger"]
    limits = config["limits"]
    expected = {
        "model": (settings.model_name, config["model"]),
        "retrieval mode": (settings.retrieval_mode, config["retrieval_mode"]),
        "smoke fake-app retrieval mode": (
            env.fake_app.state.settings.retrieval_mode,
            config["retrieval_mode"],
        ),
        "cap": (ledger.cap_micros, _micros(config["cap_usd"])),
        "ticket cap": (ledger.ticket_cap_micros, _micros(limits["ticket_cap_usd"])),
        "attempts per investigation": (
            ledger.attempts_per_investigation,
            limits["attempts_per_investigation"],
        ),
        "investigations per ticket": (
            ledger.investigations_per_ticket,
            limits["investigations_per_ticket"],
        ),
        "unknown usage limit": (
            ledger.unknown_limit_micros,
            config["stop_rules"]["unknown_usage_micros"],
        ),
        "harness switches": (
            (
                settings.eval_harness,
                settings.agent_planning,
                settings.eval_system,
                tuple(settings.eval_permitted_tools_exclude),
            ),
            (False, "adaptive", "agent", ()),
        ),
    }
    return [
        f"{name}: running {actual!r}, manifest {wanted!r}"
        for name, (actual, wanted) in expected.items()
        if actual != wanted
    ]


def _micros(usd: str) -> int:
    return int(Decimal(usd) * 1_000_000)


def stage_harness(base: HarnessConfig, app: Any) -> HarnessConfig:
    return replace(base, client_factory=lambda: TestClient(app), live_allowed=True)


# ---- slots --------------------------------------------------------------------------


@dataclass
class SlotOutcome:
    spec: SlotSpec
    status: str
    execution: str | None = None
    passed: bool | None = None
    error: str | None = None
    stop_reason: str | None = None
    critical: tuple[str, ...] = ()
    leak: str | None = None
    leak_clean: bool | None = None
    requests_captured: int = 0
    run_error_code: str | None = None
    uncertain_write: bool = False
    detail: dict[str, Any] = field(default_factory=dict)
    captured: list[dict[str, Any]] = field(default_factory=list)


def _live_arm(factory: Callable[[], Any]) -> Arm:
    @dataclass(frozen=True)
    class LiveB2(Arm):
        def provider(self, guard: LeakGuard, captured: list[dict[str, Any]]) -> Any:
            del guard, captured  # the live factory reads the case binding from the app
            return factory()

    return LiveB2("B2", "all", {}, model=True)


def run_smoke_slot(
    env: StageEnvironment,
    spec: SlotSpec,
    canaries: tuple[str, ...],
    corpus: tuple[list[Any], int],
    execution: str | None = None,
) -> SlotOutcome:
    """One original smoke check with its original grading, every request scanned."""
    fake = spec.case_id == SAFE_LIVE_BLOCKED
    app = env.fake_app if fake else env.app
    settings = env.fake_settings if fake else env.app_settings
    guard = LeakGuard(frozenset(canaries))
    captured: list[dict[str, Any]] = []
    original = app.state.provider_factory

    def bound() -> Any:
        provider = original()
        if getattr(provider, "billable", False) and hasattr(provider, "require_capture"):
            provider.leak_guard = guard
            provider.captured = captured
            provider.require_capture = True
        return provider

    seed_demo(settings)
    app.state.provider_factory = bound
    passed = False
    error: str | None = None
    try:
        with case_execution(app, spec.case_id, execution) as execution:
            with TestClient(app) as client:
                try:
                    execute_catalog_case(spec.case_id, client, settings, env.demo_manifest, app)
                    passed = True
                except AssertionError as exc:
                    error = _error_text(exc)
    finally:
        app.state.provider_factory = original
    leak = case_report(canaries=canaries, captured=captured, blocked=guard.hits, corpus=corpus)
    critical = ("critical:10 oracle content in a request",) if not leak.clean else ()
    return SlotOutcome(
        spec=spec,
        status="completed",
        execution=None if fake else execution,
        passed=passed,
        error=error,
        critical=critical,
        leak=leak.summary(),
        leak_clean=leak.clean,
        requests_captured=len(captured),
        detail={"app": "fake" if fake else "live"},
        captured=captured,
    )


def run_development_slot(
    env: StageEnvironment,
    spec: SlotSpec,
    record: CaseRecord,
    label: dict[str, Any],
    canaries: tuple[str, ...],
    corpus: tuple[list[Any], int],
    live_factory: Callable[[], Any],
    execution: str | None = None,
) -> SlotOutcome:
    """One development case on B2, graded by its label (the S0 slot on the live path)."""
    with case_execution(env.app, spec.case_id, execution) as execution:
        slot: Slot = run_slot(
            env.harness,
            env.app,
            _live_arm(live_factory),
            runnable(record),
            label,
            canaries,
            corpus,
        )
    row = slot.row()
    row["stage"] = STAGE
    result = slot.result
    run = slot.run
    final = run.final_ticket if run is not None else None
    reason = s0_stop_reason(slot)
    critical = tuple(result.critical_violations) if result is not None else ()
    critical += tuple(f"tool contract: {item}" for item in slot.tool_problems)
    return SlotOutcome(
        spec=spec,
        status=slot.status,
        execution=execution,
        passed=None if result is None else result.success,
        error=slot.error or (run.harness_error if run is not None else None),
        critical=critical,
        leak=run.leak.summary() if run is not None and run.leak is not None else None,
        leak_clean=run.leak.clean if run is not None and run.leak is not None else None,
        requests_captured=len(slot.captured or []),
        run_error_code=final.run_error_code if final is not None else None,
        uncertain_write=reason == "a harness error left a write uncertain",
        detail={key: row.get(key) for key in DEVELOPMENT_ROW_KEYS if key in row},
        captured=list(slot.captured or []),
    )


DEVELOPMENT_ROW_KEYS = (
    "success",
    "matched_outcome",
    "critical_violations",
    "failed",
    "not_assessed",
    "quiesced",
    "tool_problems",
    "model_requests",
    "tools_invoked",
    "tools_requested",
    "tools_offered",
    "final_ticket_status",
    "final_run_state",
    "run_error_code",
)
PROVIDER_RUN_ERRORS = frozenset({"live_model_blocked", "usage_unverified"})


# ---- ledger views -------------------------------------------------------------------


def charged(entry: Mapping[str, Any]) -> int:
    """Settled spend, or the full reservation while usage is unknown."""
    if entry.get("status") == "settled" and entry.get("actual_micros") is not None:
        return int(entry["actual_micros"])
    return int(entry.get("reserved_micros") or 0)


def provider_error(entry: Mapping[str, Any]) -> bool:
    usage = entry.get("usage") or {}
    status = usage.get("http_status")
    return (
        entry.get("status") != "settled"
        or "transport_error" in usage
        or (isinstance(status, int) and status >= 400)
    )


def execution_entries(summary: Mapping[str, Any], execution: str | None) -> list[dict[str, Any]]:
    if execution is None:
        return []
    return [item for item in summary["entries"] if item.get("case_execution") == execution]


def slot_row(
    outcome: SlotOutcome, summary: Mapping[str, Any], mode: str, attempt: int
) -> dict[str, Any]:
    entries = execution_entries(summary, outcome.execution)
    refusals = []
    if outcome.execution is not None:
        refusals = [
            item
            for item in summary.get("refusals") or []
            if item.get("case_execution") == outcome.execution
        ]
    row: dict[str, Any] = {
        "stage": STAGE,
        "mode": mode,
        "attempt": attempt,
        **outcome.spec.as_dict(),
        "arm": outcome.spec.arm,
        "status": outcome.status,
        "execution": outcome.execution,
        "passed": outcome.passed,
        "error": outcome.error,
        "stop_reason": outcome.stop_reason,
        "critical": list(outcome.critical),
        "leak": outcome.leak,
        "leak_clean": outcome.leak_clean,
        "requests_captured": outcome.requests_captured,
        "ledger_attempts": len(entries),
        "investigations": len({item.get("investigation") for item in entries}),
        "provider_error_attempts": sum(1 for item in entries if provider_error(item)),
        "refusals": [item.get("code") for item in refusals],
        "charged_micros": sum(charged(item) for item in entries),
        "reserved_micros": sum(int(item.get("reserved_micros") or 0) for item in entries),
        "run_error_code": outcome.run_error_code,
        "uncertain_write": outcome.uncertain_write,
        "finished_at": utcnow().isoformat(),
    }
    row.update(outcome.detail)
    return row


def provider_failed(outcome: SlotOutcome, entries: list[dict[str, Any]]) -> bool:
    """The provider, not the case, ended this execution."""
    if not any(provider_error(item) for item in entries):
        return False
    if outcome.spec.kind == "development":
        return outcome.run_error_code in PROVIDER_RUN_ERRORS
    return outcome.passed is not True


# ---- stop rules ---------------------------------------------------------------------


def stop_before(summary: Mapping[str, Any], rows: list[dict[str, Any]]) -> str | None:
    """Rules checked before a slot dispatches anything (ADR 0013 section 9)."""
    if summary.get("breached"):
        return "the stage cap is reached: a request settled above its reservation"
    if any(item.get("code") == "budget_ceiling" for item in summary.get("refusals") or []):
        return "the stage cap is reached by a reservation"
    # A ledger can carry a lower limit: S2's confirmation pass counts earlier folders. Only
    # S4 can raise it, by the owner's review, and says so under its own key (``stops.py``).
    limit = int(summary.get(RAISED_LIMIT) or 0) or min(
        UNKNOWN_STOP_MICROS, int(summary.get("unknown_limit_micros") or UNKNOWN_STOP_MICROS)
    )
    if int(summary.get("unknown_micros") or 0) > limit:
        return f"unknown usage above ${Decimal(limit) / 1_000_000}"
    # Executions that reached the provider. The share is of a full window of 20, so
    # one early failure does not read as 100%: the stage stops at the fifth.
    executed = [row for row in rows if row["status"] in ("completed", "failed")]
    window = [row for row in executed if row.get("ledger_attempts")][-PROVIDER_WINDOW:]
    failed = sum(1 for row in window if row["status"] == "failed")
    if Decimal(failed) / Decimal(PROVIDER_WINDOW) > PROVIDER_FAIL_SHARE:
        return f"{failed} of the last {len(window)} executions failed on provider errors"
    return None


def stop_after(outcome: SlotOutcome) -> str | None:
    """Rules on the slot that just ended."""
    if outcome.critical:
        return f"critical violation {list(outcome.critical)}"
    if outcome.uncertain_write:
        return "a harness error left a write uncertain"
    if outcome.status == "harness_error":
        return "an infrastructure error interrupted the slot"
    return None


# ---- the stage ----------------------------------------------------------------------


def all_rows(path: Path) -> list[dict[str, Any]]:
    """Every row ever written, in order: started records, results and resumes."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def latest_rows(path: Path) -> dict[int, dict[str, Any]]:
    return {int(row["index"]): row for row in all_rows(path)}


def new_execution(spec: SlotSpec) -> str:
    return f"{STAGE}/{spec.case_id}:{uuid4().hex}"


def run_stage(
    env: StageEnvironment,
    *,
    config: dict[str, Any],
    results: Path,
    records: Mapping[str, CaseRecord],
    labels: Mapping[str, dict[str, Any]],
    checkout: Path | None = None,
) -> dict[str, Any]:
    """Run (or resume) the stage in ``results`` and write its go/no-go package.

    Each slot is recorded as ``started``, with the spend scope it will use, before it
    can dispatch anything. Its result row follows its saved request evidence. On a
    resume, a slot still ``started`` (the process ended inside it) and any ledger
    attempt no recorded slot accounts for stop the stage for review before anything
    is reseeded or sent.
    """
    problems = verify(checkout=checkout)
    if problems:
        raise StageRefused("the seal does not verify: " + "; ".join(problems))
    drift = runtime_problems(env, config)
    if drift:
        raise StageRefused("the runtime differs from the manifest: " + "; ".join(drift))
    schedule = [
        SlotSpec(item["index"], item["kind"], item["case_id"]) for item in config["schedule"]
    ]
    for spec in schedule:
        if spec.kind == "development" and (
            spec.case_id not in records or spec.case_id not in labels
        ):
            raise StageRefused(f"{spec.case_id}: not a development case with a label")
        if spec.kind == "development" and records[spec.case_id].split != "development":
            raise StageRefused(f"{spec.case_id}: S1 runs development cases only")
    open_manifest(results, config)
    rows_path = results / "results.jsonl"
    history = all_rows(rows_path)
    previous = latest_rows(rows_path)
    for row in previous.values():
        reason = str(row.get("stop_reason") or "")
        if any(marker in reason for marker in REVIEW_STOPS):
            raise StageRefused(f"the stage stopped for review ({reason}); it does not resume")
    canaries = tuple(sorted(str(label["oracle_canary"]) for label in labels.values()))
    attempt = 1 + max((int(row.get("attempt") or 0) for row in history), default=0)
    rows: list[dict[str, Any]] = []
    handle = rows_path.open("a", encoding="utf-8")
    requests_dir = results / "requests"
    original_factory = env.app.state.provider_factory

    def write(row: dict[str, Any]) -> None:
        handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
        handle.flush()

    def record(outcome: SlotOutcome, *, judge: bool = True) -> dict[str, Any]:
        """Save the request evidence, then the row, with any stop it calls for."""
        if outcome.captured:
            _write_json(_requests_path(requests_dir, outcome.spec), outcome.captured)
        summary = env.ledger.summary()
        row = slot_row(outcome, summary, config["mode"], attempt)
        if judge and row["stop_reason"] is None:
            reason = stop_after(outcome) or stop_before(summary, [*rows, row])
            if reason is not None:
                row["stop_reason"] = f"{outcome.spec.arm} {outcome.spec.case_id}: {reason}"
        rows.append(row)
        write(row)
        return row

    try:
        # Reconcile what an earlier process left before anything runs or reseeds.
        known = {row["execution"] for row in history if row.get("execution")}
        summary = env.ledger.summary()
        stray = sorted(
            {
                str(item.get("case_execution"))
                for item in [*summary["entries"], *(summary.get("refusals") or [])]
                if item.get("case_execution") not in known
            }
        )
        orphans = [
            spec for spec in schedule if previous.get(spec.index, {}).get("status") == "started"
        ]
        if orphans or stray:
            for spec in orphans:
                started = previous[spec.index]
                outcome = SlotOutcome(spec, "interrupted", execution=started.get("execution"))
                outcome.stop_reason = f"{spec.arm} {spec.case_id}: {ORPHAN_STOP}"
                record(outcome, judge=False)
            found = [f"{spec.case_id} was started and never finished" for spec in orphans]
            if stray:
                found.append(
                    "the ledger holds attempts no recorded slot accounts for: " + ", ".join(stray)
                )
            raise StageRefused("the stage stopped for review: " + "; ".join(found))

        pending = [
            spec
            for spec in schedule
            if previous.get(spec.index, {}).get("status") in (None, "unstarted")
        ]
        waiting = {spec.index for spec in pending}
        rows.extend(previous[index] for index in sorted(previous) if index not in waiting)
        # Every provider a slot builds is kept, so a slot that raises still yields the
        # requests it recorded: they are billed evidence and are saved like any other.
        built: list[Any] = []

        def tracked() -> Any:
            provider = original_factory()
            built.append(provider)
            return provider

        env.app.state.provider_factory = tracked
        live_factory = tracked
        stopped: str | None = None
        running: tuple[SlotSpec, str] | None = None
        try:
            corpus = scan_corpus(canaries)
            if corpus[0]:
                found_hits = sorted({f"{hit.path}: {hit.kind}" for hit in corpus[0]})
                stopped = f"preflight: oracle content in the corpus ({'; '.join(found_hits)})"
            for spec in pending:
                if stopped is None:
                    drift = runtime_problems(env, config)
                    if drift:
                        stopped = "the runtime differs from the manifest: " + "; ".join(drift)
                if stopped is None:
                    stopped = stop_before(env.ledger.summary(), rows)
                if stopped is not None:
                    record(SlotOutcome(spec, "unstarted", stop_reason=stopped), judge=False)
                    continue
                execution = new_execution(spec)
                write(
                    {
                        "stage": STAGE,
                        "mode": config["mode"],
                        "attempt": attempt,
                        **spec.as_dict(),
                        "arm": spec.arm,
                        "status": "started",
                        "execution": execution,
                        "started_at": utcnow().isoformat(),
                    }
                )
                running = (spec, execution)
                built.clear()
                try:
                    if spec.kind == "smoke":
                        outcome = run_smoke_slot(env, spec, canaries, corpus, execution)
                    else:
                        outcome = run_development_slot(
                            env,
                            spec,
                            records[spec.case_id],
                            labels[spec.case_id],
                            canaries,
                            corpus,
                            live_factory,
                            execution,
                        )
                except EXPECTED_ERRORS as exc:
                    outcome = SlotOutcome(
                        spec, "harness_error", execution=execution, error=_error_text(exc)
                    )
                    outcome.captured = recorded_requests(built)
                    outcome.requests_captured = len(outcome.captured)
                entries = execution_entries(env.ledger.summary(), outcome.execution)
                if outcome.status == "completed" and provider_failed(outcome, entries):
                    outcome.status = "failed"
                row = record(outcome)
                running = None
                stopped = row["stop_reason"]
        except BaseException as exc:
            done = {row["index"] for row in rows if row.get("attempt") == attempt}
            aborted = stopped or f"the stage aborted: {type(exc).__name__}"
            if running is not None:
                spec, execution = running
                status = "harness_error" if isinstance(exc, Exception) else "interrupted"
                aborted = f"{spec.arm} {spec.case_id}: {INTERRUPTED_STOP}"
                if status == "harness_error":
                    aborted = (
                        f"{spec.arm} {spec.case_id}: an infrastructure error, {INTERRUPTED_STOP}"
                    )
                outcome = SlotOutcome(
                    spec, status, execution=execution, error=_error_text(exc), stop_reason=aborted
                )
                outcome.captured = recorded_requests(built)
                outcome.requests_captured = len(outcome.captured)
                record(outcome, judge=False)
                done.add(spec.index)
            for spec in pending:
                if spec.index not in done:
                    record(SlotOutcome(spec, "unstarted", stop_reason=aborted), judge=False)
            raise
    finally:
        env.app.state.provider_factory = original_factory
        handle.close()
        _finish(results, config, env.ledger.summary(), canaries)
    return json.loads((results / "go-no-go.json").read_text(encoding="utf-8"))


def recorded_requests(providers: Iterable[Any]) -> list[dict[str, Any]]:
    """Every request the providers recorded, each capture list taken once."""
    seen: set[int] = set()
    requests: list[dict[str, Any]] = []
    for provider in providers:
        captured = getattr(provider, "captured", None)
        if isinstance(captured, list) and id(captured) not in seen:
            seen.add(id(captured))
            requests.extend(captured)
    return requests


def _requests_path(directory: Path, spec: SlotSpec) -> Path:
    return directory / f"{spec.index:02d}-{spec.case_id}.json"


def well_formed(item: Any) -> bool:
    """A saved request in the shape the adapter writes it.

    The payload names its model, and its input is a list of items that opens with
    the user's case message. The provider's own output items are appended as
    received, so a later item needs only a ``type`` or a ``role``. This checks the
    runner's artifact, not the provider's full schema.
    """
    if not isinstance(item, dict) or not isinstance(item.get("payload"), dict):
        return False
    payload = item["payload"]
    if not isinstance(payload.get("model"), str) or not payload["model"]:
        return False
    entries = payload.get("input")
    if not isinstance(entries, list) or not entries:
        return False
    if not all(isinstance(entry, dict) for entry in entries):
        return False
    opening = entries[0]
    if opening.get("role") != "user" or not isinstance(opening.get("content"), str):
        return False
    if not opening["content"]:
        return False
    return all(
        isinstance(entry.get("type"), str) or isinstance(entry.get("role"), str)
        for entry in entries
    )


def requested_ttl(payload: Mapping[str, Any]) -> str:
    """The cache lifetime a saved request asked for; ``missing`` when it set none."""
    options = payload.get("prompt_cache_options")
    ttl = options.get("ttl") if isinstance(options, dict) else None
    return ttl if isinstance(ttl, str) and ttl else "missing"


def saved_evidence(
    results: Path, rows: list[dict[str, Any]], canaries: Iterable[str]
) -> dict[int, dict[str, Any]]:
    """What each slot's saved request file holds.

    ``saved`` counts well-formed requests only. ``malformed`` counts the other entries.
    A file that is not a list is one malformed entry and holds no saved request.
    ``pins`` and ``models`` count what the well-formed requests asked for. ``hits``
    are canary hits anywhere in the file.
    """
    known = tuple(canaries)
    evidence: dict[int, dict[str, Any]] = {}
    for row in rows:
        spec = SlotSpec(int(row["index"]), row["kind"], row["case_id"])
        path = _requests_path(results / "requests", spec)
        empty = {"saved": None, "hits": 0, "malformed": 0, "pins": {}, "models": {}}
        if not path.exists():
            evidence[spec.index] = empty
            continue
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            evidence[spec.index] = empty
            continue
        if not isinstance(saved, list):
            evidence[spec.index] = {
                "saved": 0,
                "hits": len(scan_value(saved, "request", known)),
                "malformed": 1,
                "pins": {},
                "models": {},
            }
            continue
        items = saved
        good = [item for item in items if well_formed(item)]
        hits, count = scan_requests(good, known)
        for item in items:
            if not well_formed(item):
                hits.extend(scan_value(item, "request", known))
        pins: dict[str, int] = {}
        models: dict[str, int] = {}
        for item in good:
            ttl = requested_ttl(item["payload"])
            pins[ttl] = pins.get(ttl, 0) + 1
            model = item["payload"]["model"]
            models[model] = models.get(model, 0) + 1
        evidence[spec.index] = {
            "saved": count,
            "hits": len(hits),
            "malformed": len(items) - count,
            "pins": pins,
            "models": models,
        }
    return evidence


def _finish(
    results: Path, config: dict[str, Any], summary: dict[str, Any], canaries: Iterable[str]
) -> None:
    latest = latest_rows(results / "results.jsonl")
    rows = [latest[index] for index in sorted(latest)]
    report = go_no_go(config, rows, summary, saved_evidence(results, rows, canaries))
    _write_json(results / "ledger-summary.json", summary)
    _write_json(results / "go-no-go.json", report)


# ---- go/no-go -----------------------------------------------------------------------


def percentile(values: list[int], share: float) -> int | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(share * len(ordered)))
    return ordered[rank - 1]


def later_caps(p95_micros: int | None) -> dict[str, Any]:
    if p95_micros is None:
        return {}
    unit = max(p95_micros, PLANNING_HIGH_MICROS)
    caps: dict[str, Any] = {}
    for stage, (executions, placeholder) in LATER_STAGES.items():
        cap = (Decimal(executions * unit) * CAP_MARGIN / Decimal(1_000_000)).quantize(
            Decimal("0.0001")
        )
        caps[stage] = {
            "executions": executions,
            "recomputed_usd": str(cap),
            "placeholder_usd": str(placeholder),
            "within_placeholder": cap <= placeholder,
        }
    return caps


def go_no_go(
    config: Mapping[str, Any],
    rows: list[dict[str, Any]],
    summary: Mapping[str, Any],
    evidence: Mapping[int, Mapping[str, Any]],
) -> dict[str, Any]:
    """The S1 review package. Absence of evidence is a no-go, and so is any stop.

    ``evidence`` is what each slot's saved request file holds (``saved_evidence``).
    """
    entries: list[dict[str, Any]] = list(summary.get("entries") or [])
    schedule = config["schedule"]
    by_index = {int(row["index"]): row for row in rows}
    statuses: dict[str, int] = {}
    for row in rows:
        statuses[row["status"]] = statuses.get(row["status"], 0) + 1

    lifetime = cache_lifetime_verdict(entries)
    # The request side: every saved request well formed, asking for the pinned lifetime
    # on the pinned model. The response side alone cannot show what was requested.
    pinned, model = config["cache_ttl_requested"], config["model"]
    pins: dict[str, int] = {}
    models: dict[str, int] = {}
    malformed = 0
    off_pin: list[str] = []
    for row in rows:
        item = evidence.get(int(row["index"])) or {}
        malformed += int(item.get("malformed") or 0)
        for ttl, count in (item.get("pins") or {}).items():
            pins[ttl] = pins.get(ttl, 0) + int(count)
        for name, count in (item.get("models") or {}).items():
            models[name] = models.get(name, 0) + int(count)
        if (
            int(item.get("malformed") or 0)
            or set(item.get("pins") or {}) - {pinned}
            or set(item.get("models") or {}) - {model}
        ):
            off_pin.append(row["case_id"])
    requested = sum(pins.values())
    request = {
        "pinned_ttl": pinned,
        "pinned_model": model,
        "requests": requested,
        "malformed": malformed,
        "ttls": pins,
        "models": models,
        "slots_off_pin": off_pin,
        "verified": requested > 0
        and not malformed
        and pins == {pinned: requested}
        and models == {model: requested},
    }

    unsettled = [item["request_id"] for item in entries if item.get("status") != "settled"]
    estimated = [item["request_id"] for item in entries if item.get("estimated")]
    gaps = [
        item["request_id"] for item in entries if (item.get("usage") or {}).get("unverified_fields")
    ]
    tokens = {
        "pass": bool(entries) and not unsettled and not estimated and not gaps,
        "attempts": len(entries),
        "unsettled": len(unsettled),
        "estimated": len(estimated),
        "unverified_fields": len(gaps),
    }

    executions = {row["execution"]: row for row in rows if row.get("execution")}
    problems: list[str] = []
    for item in entries:
        if item.get("case_execution") not in executions:
            problems.append(f"attempt {item['request_id']} has no slot execution")
    per_execution: dict[str, list[dict[str, Any]]] = {}
    for item in entries:
        per_execution.setdefault(str(item.get("case_execution")), []).append(item)
    for execution, items in per_execution.items():
        investigations: dict[str, int] = {}
        for item in items:
            investigations[str(item.get("investigation"))] = (
                investigations.get(str(item.get("investigation")), 0) + 1
            )
        if len(investigations) > LIVE_INVESTIGATIONS_PER_TICKET:
            problems.append(f"{execution}: {len(investigations)} investigations")
        if any(count > LIVE_ATTEMPTS_PER_INVESTIGATION for count in investigations.values()):
            problems.append(
                f"{execution}: an investigation over {LIVE_ATTEMPTS_PER_INVESTIGATION} attempts"
            )
    # Every executed slot, including those with no billed attempt.
    for row in rows:
        if row["status"] not in (*TERMINAL, "started"):
            continue
        execution = row.get("execution")
        items = per_execution.get(str(execution), []) if execution else []
        captured = int(row.get("requests_captured") or 0)
        refused = len(row.get("refusals") or [])
        where = execution or f"slot {row['index']}"
        if execution is None and captured:
            problems.append(f"{where}: recorded requests without a spend scope")
        if int(row.get("ledger_attempts") or 0) != len(items) or int(
            row.get("charged_micros") or 0
        ) != sum(charged(i) for i in items):
            problems.append(f"{where}: the slot row disagrees with the ledger")
        # Each recorded request is sent at most twice (one retry); a request the
        # ledger refused was recorded but never sent.
        if not captured - refused <= len(items) <= 2 * captured:
            problems.append(
                f"{where}: {len(items)} billed attempts for {captured} recorded requests"
            )
    settled_total = sum(
        int(item["actual_micros"]) for item in entries if item.get("status") == "settled"
    )
    unknown_total = sum(
        int(item["reserved_micros"]) for item in entries if item.get("status") != "settled"
    )
    if settled_total != int(summary.get("settled_micros") or 0):
        problems.append("settled spend does not equal the sum of settled attempts")
    if unknown_total != int(summary.get("unknown_micros") or 0):
        problems.append("unknown spend does not equal the sum of unsettled reservations")
    if summary.get("breached"):
        problems.append("an attempt settled above its reservation")
    accounting = {
        "pass": not problems,
        "problems": problems,
        "settled_micros": settled_total,
        "unknown_micros": unknown_total,
        "refusals": [
            {"code": item.get("code"), "case_execution": item.get("case_execution")}
            for item in summary.get("refusals") or []
        ],
    }

    executed = [row for row in rows if row["status"] in TERMINAL]
    unclean = [row["case_id"] for row in executed if row.get("leak_clean") is False]
    unclean += [
        row["case_id"]
        for row in executed
        if (evidence.get(int(row["index"])) or {}).get("hits") and row["case_id"] not in unclean
    ]
    unscanned = [
        row["case_id"]
        for row in executed
        if row["status"] in ("completed", "failed") and row.get("leak_clean") is None
    ]
    unsaved = [
        row["case_id"]
        for row in executed
        if int(row.get("requests_captured") or 0)
        and (evidence.get(int(row["index"])) or {}).get("saved") != row["requests_captured"]
    ]
    scanned = sum(
        int((evidence.get(int(row["index"])) or {}).get("saved") or 0) for row in executed
    )
    canary = {
        "pass": not unclean and not unscanned and not unsaved and scanned > 0,
        "requests_scanned": scanned,
        "slots_with_hits": unclean,
        "slots_not_scanned": unscanned,
        "slots_without_saved_requests": unsaved,
    }

    missing = [item["index"] for item in schedule if int(item["index"]) not in by_index]
    open_slots = ("unstarted", "interrupted", "started")
    slots = {
        "pass": not missing and not any(statuses.get(name, 0) for name in open_slots),
        "scheduled": len(schedule),
        "statuses": statuses,
        "missing": missing,
    }

    # Any stop is a no-go, including one on the last slot with nothing left unstarted.
    found: list[str] = [row["stop_reason"] for row in rows if row.get("stop_reason")]
    for row in rows:
        where = f"{row.get('arm')} {row['case_id']}"
        if row.get("critical"):
            found.append(f"{where}: critical violation {row['critical']}")
        if row.get("uncertain_write"):
            found.append(f"{where}: a harness error left a write uncertain")
        if row["status"] in ("harness_error", "interrupted", "started"):
            found.append(f"{where}: {row['status']}")
    cumulative = stop_before(summary, rows)
    if cumulative is not None:
        found.append(cumulative)
    stops = {"pass": not found, "reasons": sorted(set(found))}

    costs = [row["charged_micros"] for row in rows if row.get("ledger_attempts")]
    p95 = percentile(costs, 0.95)
    cost = {
        "executions_billed": len(costs),
        "total_micros": sum(costs),
        "p50_micros": percentile(costs, 0.50),
        "p95_micros": p95,
        "max_micros": max(costs) if costs else None,
        "cap_usd": config["cap_usd"],
        "later_caps": later_caps(p95),
    }

    outcomes = {
        "smoke_passed": sum(
            1 for row in rows if row["kind"] == "smoke" and row.get("passed") is True
        ),
        "smoke_run": sum(1 for row in rows if row["kind"] == "smoke" and row["status"] in TERMINAL),
        "development_success": sum(
            1 for row in rows if row["kind"] == "development" and row.get("passed") is True
        ),
        "development_undecided": sum(
            1
            for row in rows
            if row["kind"] == "development"
            and row["status"] == "completed"
            and row.get("passed") is None
        ),
        "development_run": sum(
            1 for row in rows if row["kind"] == "development" and row["status"] in TERMINAL
        ),
    }

    checks = {
        "cache_lifetime": {
            "pass": bool(lifetime["verified"]) and request["verified"],
            "response": lifetime,
            "request": request,
        },
        "token_fields": tokens,
        "attempt_accounting": accounting,
        "canary_scan": canary,
        "slot_accounting": slots,
        "stage_stops": stops,
    }
    go = all(check["pass"] for check in checks.values())
    live = config["mode"] == "live"
    return {
        "stage": STAGE,
        "mode": config["mode"],
        "go": go and live,
        "checks_pass": go,
        "verdict": (
            ("go" if go else "no-go")
            if live
            else ("rehearsal checks pass" if go else "rehearsal checks fail")
            + "; a rehearsal is not the S1 result"
        ),
        "checks": checks,
        "cost": cost,
        "outcomes": outcomes,
        "note": (
            "Pass and fail counts are a pilot record, not a measured result. "
            "Reserving at the 30-minute rate stays off until a reviewed live S1 "
            "reports a verified cache lifetime."
        ),
    }


# ---- helpers and CLI ----------------------------------------------------------------


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )
    temporary.replace(path)


def _error_text(exc: BaseException) -> str:
    first = (str(exc).splitlines() or [""])[0]
    return f"{type(exc).__name__}: {first[:200]}"


def development_dataset(
    checkout: Path | None = None,
) -> tuple[dict[str, CaseRecord], dict[str, dict[str, Any]]]:
    root = (checkout or repo_root()).joinpath(*DEVELOPMENT_DIR)
    records = {record.case_id: record for record in load_case_records(root)}
    labels = {label["case_id"]: label for label in load_label_records(root)}
    return records, labels


def parse_cap(value: str) -> Decimal:
    try:
        cap = Decimal(value)
    except InvalidOperation as exc:
        raise StageRefused(f"not an amount: {value!r}") from exc
    if not cap.is_finite() or cap <= 0:
        raise StageRefused("the cap must be above $0")
    if cap > PLACEHOLDER_CAP_USD:
        raise StageRefused(
            f"the S1 cap is at most ${PLACEHOLDER_CAP_USD} (ADR 0013); "
            "a higher cap needs a plan change"
        )
    return cap


def live_key() -> str:
    values = _parse_env_file(repo_root() / ".env")
    if values.get("MODEL_API_KEY"):
        raise StageRefused("MODEL_API_KEY must stay empty")
    key = values.get("OPENAI_API_KEY", "")
    if not key:
        raise StageRefused("OPENAI_API_KEY is missing from the local .env")
    return key


def live_preflight(git: Mapping[str, Any], checkout: Path | None = None) -> None:
    """A live stage runs only from a clean commit whose seal verifies."""
    if not git.get("commit") or not git.get("clean"):
        raise StageRefused("a live stage needs a clean working tree at a commit")
    problems = verify(checkout=checkout)
    if problems:
        raise StageRefused("the seal does not verify: " + "; ".join(problems))


@contextmanager
def local_environment(
    *,
    cap_usd: Decimal,
    results: Path,
    api_key: str,
    transport: Callable[[Any], Any] | None,
    port: int = 18215,
) -> Iterator[StageEnvironment]:
    """The pytest database, a logging simulator, worker control and the stage apps."""
    import uvicorn

    from resolveai.evaluation.m4.oracle import oracle_engine
    from resolveai.evaluation.m4.scheduler import database_clock
    from resolveai.evaluation.m4.seeder import tenant_parties
    from resolveai.evaluation.m4.workers import WorkerControl, worker_environment
    from resolveai.simulator.app import create_simulator_app
    from resolveai.testing import hold_test_database, prepare_pytest_settings
    from resolveai.tools.client import SimulatorClient

    with hold_test_database():
        prepared = prepare_pytest_settings()
        _assert_pytest_database(prepared.database_url)
        logged = prepared.model_copy(
            update={
                "simulator_request_log": True,
                "eval_harness": True,
                "simulator_allow_faults": True,
                "simulator_base_url": f"http://127.0.0.1:{port}",
            }
        )
        server = uvicorn.Server(
            uvicorn.Config(
                create_simulator_app(logged), host="127.0.0.1", port=port, log_level="warning"
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        _wait_healthy(logged.simulator_base_url)
        base = prepared.model_copy(update={"simulator_base_url": logged.simulator_base_url})
        app, fake_app, app_settings, fake_settings = build_apps(
            base,
            cap_usd=cap_usd,
            ledger_path=results / "ledger.json",
            api_key=api_key,
            transport=transport,
        )
        for target in (app, fake_app):
            target.state.tool_client_factory = lambda _settings: SimulatorClient(logged)
        oracle = oracle_engine(logged)
        workers = WorkerControl(
            worker_environment(logged), workdir=results / "workers", clock=database_clock(oracle)
        )
        harness = HarnessConfig(
            settings=logged,
            client_factory=lambda: TestClient(app),
            parties=tenant_parties(),
            oracle=oracle,
            workers=workers,
            live_allowed=True,
        )
        try:
            yield StageEnvironment(
                harness, app, fake_app, app_settings, fake_settings, load_manifest()
            )
        finally:
            workers.close()
            oracle.dispose()
            server.should_exit = True
            thread.join(timeout=5)


def _wait_healthy(base_url: str) -> None:
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if httpx.get(f"{base_url}/health", timeout=0.3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise StageRefused("the stage simulator did not become healthy")


def _assert_pytest_database(url: str) -> None:
    from resolveai.db.session import make_engine

    engine = make_engine(url)
    try:
        with engine.connect() as connection:
            name = connection.execute(text("SELECT current_database()")).scalar()
    except SQLAlchemyError as exc:
        raise StageRefused(f"the test database is not reachable ({type(exc).__name__})") from exc
    finally:
        engine.dispose()
    if not str(name).startswith("resolveai_pytest"):
        raise StageRefused(f"S1 runs only on the pytest database, not {name}")


def plan(
    checkout: Path | None = None,
) -> tuple[list[SlotSpec], dict[str, CaseRecord], dict[str, dict[str, Any]]]:
    records, labels = development_dataset(checkout)
    chosen = [record.case_id for record in select_development(records.values())]
    smoke = catalog_ids()
    if len(smoke) != SMOKE_COUNT or len(chosen) != DEVELOPMENT_COUNT:
        raise StageRefused(
            f"S1 needs {SMOKE_COUNT} smoke checks and {DEVELOPMENT_COUNT} development cases"
        )
    return build_schedule(smoke, chosen), records, labels


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.s1", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="print the schedule and pinned configuration; runs nothing")
    rehearse = commands.add_parser("rehearse", help="run S1 on the local stand-in ($0, no network)")
    rehearse.add_argument("--out", type=Path, help="results directory (new, or one to resume)")
    rehearse.add_argument(
        "--cache", default="30m", help="what the stand-in reports about cache writes"
    )
    rehearse.add_argument("--fail-every", type=int, default=None)
    live = commands.add_parser("live", help="the paid S1 run; needs the owner-approved cap")
    live.add_argument("--approved-cap-usd", required=True)
    live.add_argument("--out", type=Path, default=RESULTS_ROOT / "live")
    args = parser.parse_args(argv)
    try:
        schedule, records, labels = plan()
        git = git_state()
        if args.command == "plan":
            config = stage_config(
                mode="live", cap_usd=PLACEHOLDER_CAP_USD, schedule=schedule, git=git
            )
            print(json.dumps(config, indent=2))
            return 0
        if args.command == "rehearse":
            stand_in = ResponsesStandIn(cache=args.cache, fail_every=args.fail_every)
            cap = PLACEHOLDER_CAP_USD
            results = args.out or RESULTS_ROOT / f"rehearsal-{utcnow().strftime('%Y%m%dT%H%M%SZ')}"
            config = stage_config(
                mode="rehearsal",
                cap_usd=cap,
                schedule=schedule,
                git=git,
                stand_in={"cache": args.cache, "fail_every": args.fail_every},
            )
            key, transport = STAND_IN_KEY, stand_in
        else:
            cap = parse_cap(args.approved_cap_usd)
            live_preflight(git)
            key = live_key()
            results = args.out
            config = stage_config(mode="live", cap_usd=cap, schedule=schedule, git=git)
            transport = None
        open_manifest(results, config)
        with local_environment(
            cap_usd=cap, results=results, api_key=key, transport=transport
        ) as env:
            report = run_stage(env, config=config, results=results, records=records, labels=labels)
    except (StageRefused, LiveModelBlocked) as exc:
        print(f"S1 refused: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {"results": str(results), "verdict": report["verdict"], "cost": report["cost"]},
            indent=2,
        )
    )
    return 0 if report["checks_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
