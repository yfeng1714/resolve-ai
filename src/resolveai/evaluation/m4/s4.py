"""S4: the frozen campaign (ADR 0013 sections 1, 8, 9 and 13; implementation plan M4.6).

**Matrix.** B2 runs all 80 frozen cases three times, B0 the 10 policy cases three times,
and A1 to A3 the 40 drawn ablation cases once each: 390 live executions. B1 runs the 70
non-policy cases once, plus a seeded replay of 7. Every slot takes its place in one
seeded interleave, at concurrency 1. Repetitions are numbered in schedule order, so
repetition 1 is a case's first scheduled run: the full arm the ablations compare with.
If a replay differs from its initial run, B1 is extended to three scored runs per case
(133 more, free) in ``b1-extension/`` on the same ledger.

**Frozen cases.** The directory is a path given at run time (``frozen.py``). It is checked
against the committed seal manifest and H_test before the first slot. Rows, requests,
traces and worker files stay in the results folder, which Git must ignore. The console
gets counts, statuses, costs, checks and case ids, which the seal manifest already
publishes. While slots run, the process's own output and logs go to ``console.log``
there, and an unexpected error prints only its type.

**Before a live start** (nothing is sent, and the key is not read, until all hold): the
freeze is recorded, committed and matches the running code; the tree is clean and the
seal verifies; the 30-minute reservation gate passes; the cap is within the recomputed
one; the results folder is ignored; and the frozen directory matches the manifest.

The shared driver (``stage.py``) does the rest: rows before dispatch, spend scopes, stop
rules, and a resume that runs unstarted slots only. A stage that stopped for review waits
until the owner records one with ``review`` (``stops.py``). Afterwards ``pack`` writes the
blinded policy rating rounds, ``rate`` checks a filled one, and ``hand-out`` gives the
second one to a model rater (``ratings.py``). ``score``
applies the recorded rules (``scoring.py``) to the saved rows and ratings. ``pack`` and
``score`` refuse while slots could still run.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import random
import subprocess
import sys
import tempfile
import threading
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.exc import SQLAlchemyError

from resolveai.agent.pricing import LUNA_CACHE_TTL
from resolveai.clock import utcnow
from resolveai.evaluation.m4 import (
    facts,
    freeze,
    frozen,
    gate,
    ratings,
    s1,
    s2,
    s3,
    scoring,
    stage,
    stops,
)
from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.stage import StagePlan, StageSlot
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.settings import LiveModelBlocked, load_settings, repo_root

STAGE = "S4"
ARMS = ("B2", "B0", "B1", "A1", "A2", "A3")
LIVE_EXECUTIONS = 390
REPLAYED = 7
B1_SCORED_RUNS = 3
EXTENSION = "b1-extension"
RESULTS_ROOT = repo_root() / "eval" / "results" / "m4-s4"
REHEARSAL_P95_MICROS = s1.PLANNING_HIGH_MICROS
PORT = 18218


# ---- schedule ------------------------------------------------------------------------


def _split(records: Mapping[str, CaseRecord]) -> tuple[list[str], list[str]]:
    policy = sorted(case for case, item in records.items() if item.category == "policy")
    return policy, sorted(set(records) - set(policy))


def replay_sample(records: Mapping[str, CaseRecord]) -> list[str]:
    """The seeded 10% of the non-policy cases that B1 replays."""
    _policy, others = _split(records)
    return sorted(random.Random(freeze.REPLAY_SEED).sample(others, REPLAYED))


def _slots(runs: list[tuple[str, str]], first: int, seen: Counter[tuple[str, str]]) -> list:
    """Slots in the given order; a repetition is the run's place among its case's runs."""
    slots = []
    for offset, (arm, case) in enumerate(runs):
        seen[(arm, case)] += 1
        slots.append(StageSlot(first + offset, arm, case, seen[(arm, case)]))
    return slots


def schedule(records: Mapping[str, CaseRecord], ablation: Iterable[str]) -> list[StageSlot]:
    """Every initial slot of the matrix in one seeded interleave."""
    policy, others = _split(records)
    drawn = sorted(ablation)
    runs = [("B2", case) for case in sorted(records)] * freeze.MATRIX["B2"]
    runs += [("B0", case) for case in policy] * freeze.MATRIX["B0"]
    runs += [("B1", case) for case in [*others, *replay_sample(records)]]
    runs += [(arm, case) for arm in ("A1", "A2", "A3") for case in drawn]
    random.Random(freeze.INTERLEAVE_SEED).shuffle(runs)
    slots = _slots(runs, 0, Counter())
    if sum(1 for slot in slots if slot.live) != LIVE_EXECUTIONS:
        raise s1.StageRefused(f"the matrix is not {LIVE_EXECUTIONS} live executions")
    return slots


def extension(records: Mapping[str, CaseRecord], first: int) -> list[StageSlot]:
    """The B1 runs that bring every non-policy case to three scored repetitions."""
    _policy, others = _split(records)
    replayed = set(replay_sample(records))
    seen = Counter({("B1", case): 2 if case in replayed else 1 for case in others})
    runs = [("B1", case) for case in others for _ in range(B1_SCORED_RUNS - seen[("B1", case)])]
    random.Random(f"{freeze.INTERLEAVE_SEED}:extension").shuffle(runs)
    return _slots(runs, first, seen)


# ---- the manifest --------------------------------------------------------------------


def stage_config(
    *,
    mode: str,
    cap_usd: Decimal,
    gate_record: Mapping[str, Any],
    record: Mapping[str, Any],
    cases: frozen.FrozenSet,
    slots: list[StageSlot],
    git: Mapping[str, Any],
    stand_in: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The pinned manifest (section 13). Prompt, limits, pricing and seeds come from the
    freeze record, so the manifest cannot say something else."""
    if mode not in s1.MODES:
        raise s1.StageRefused(f"mode must be one of {s1.MODES}")
    if (record["mode"] == "final") != (mode == "live"):
        raise s1.StageRefused("a live S4 runs on the final freeze, and only a live S4 does")
    spike = gate_record.get("s1_p95_micros")
    config = record["config"]
    return {
        "stage": STAGE,
        "mode": mode,
        "cap_usd": str(cap_usd),
        "model": config["model"],
        "reasoning_effort": config["reasoning_effort"],
        "labels": config["labels"],
        "cache_ttl_requested": LUNA_CACHE_TTL,
        "reserve_cache_ttl": gate_record["reserve_cache_ttl"],
        "gate": dict(gate_record),
        "limits": stage.pinned_limits(),
        "retrieval_mode": config["retrieval_mode"],
        "pricing": config["pricing"],
        "schema_revision": config["schema_revision"],
        "concurrency": 1,
        "seeds": {
            "interleave": freeze.INTERLEAVE_SEED,
            "b1_replay": freeze.REPLAY_SEED,
        },
        "h_test": cases.h_test,
        "h_config": record["h_config"],
        "h_prereg": record["h_prereg"],
        "code_commit": config["code_commit"],
        "commit": git.get("commit"),
        "tree_clean": bool(git.get("clean")),
        "dataset": {"version": cases.dataset_version, "files": cases.file_hashes},
        "ablation": sorted(cases.ablation),
        "b1_replay_sample": replay_sample(cases.records),
        **{name: config[name] for name in ("corpus_sha256", "configuration", "fingerprints")},
        "stop_rules": stops.stop_rules(spike if isinstance(spike, int) else None),
        "stand_in": dict(stand_in) if stand_in is not None else None,
        "schedule": [slot.as_dict() for slot in slots],
    }


# ---- requests in flight --------------------------------------------------------------


class InFlight:
    """Wraps each provider's sender and records the most requests in flight at once.

    ``inner`` builds the sender (the stand-in in a rehearsal); None is the network, the
    same ``httpx.post`` the adapter would use. The request and its answer pass unchanged.
    """

    def __init__(self, inner: Callable[[Any], Callable[..., Any]] | None = None) -> None:
        self.inner = inner
        self.requests = 0
        self.most_at_once = 0
        self._now = 0
        self._lock = threading.Lock()

    def __call__(self, provider: Any) -> Callable[..., Any]:
        sender = None if self.inner is None else self.inner(provider)

        def send(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                self.requests += 1
                self._now += 1
                self.most_at_once = max(self.most_at_once, self._now)
            try:
                return (sender or httpx.post)(*args, **kwargs)
            finally:
                with self._lock:
                    self._now -= 1

        return send


def record_in_flight(results: Path, counter: InFlight) -> dict[str, int]:
    """Add this invocation's counts to ``in-flight.json`` and return the stage's totals."""
    path = results / "in-flight.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    saved.append({"requests": counter.requests, "most_at_once": counter.most_at_once})
    s1._write_json(path, saved)
    return {
        "invocations": len(saved),
        "requests": sum(item["requests"] for item in saved),
        "most_requests_at_once": max(item["most_at_once"] for item in saved),
    }


def frozen_label(factory: Callable[[], Any]) -> Callable[[], Any]:
    """The live factory under the frozen label. Only the name changes (``freeze.py``)."""

    def build() -> Any:
        provider = factory()
        label = str(provider.prompt_version)
        if not label.startswith(freeze.CODE_LABEL):
            raise s1.StageRefused("the live adapter does not carry the frozen content's label")
        provider.prompt_version = freeze.FROZEN_LABEL + label.removeprefix(freeze.CODE_LABEL)
        return provider

    return build


# ---- the package ---------------------------------------------------------------------


def _latest(results: Path) -> list[dict[str, Any]]:
    path = results / "results.jsonl"
    if not path.exists():
        return []
    latest = s1.latest_rows(path)
    return [latest[index] for index in sorted(latest)]


def read_rows(results: Path) -> list[dict[str, Any]]:
    """Each slot's latest row, the B1 extension's included."""
    return [*_latest(results), *_latest(results / EXTENSION)]


def summarize(
    config: Mapping[str, Any],
    rows: list[dict[str, Any]],
    summary: Mapping[str, Any],
    evidence: Mapping[int, Mapping[str, Any]],
    environment: Mapping[str, Any],
    *,
    free: bool = False,
    reviews: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Whether the stage ran as planned. Outcomes stay with ``score``: this package says
    nothing about how well an arm did, so a stopped stage resumes without that view.
    ``free`` is the B1 extension, which sends no request: S1's request checks do not
    apply to it, and any request or charge there is a problem. The unknown-usage limit is
    the reviewed one, as in the ledger and between slots."""
    reviews = list(reviews)
    spent = {**summary, s1.RAISED_LIMIT: stops.unknown_limit(reviews)}
    package = stage.stage_checks(config, rows, spent, evidence, _spike(config))
    checks = package["checks"]
    if free:
        paid = [
            row["index"]
            for row in rows
            if row.get("requests_captured") or row.get("ledger_attempts")
        ]
        checks = {name: checks[name] for name in ("slot_accounting", "stage_stops")}
        checks["no_request"] = {"pass": not paid, "slots": paid}
    unobserved = [
        row["index"]
        for row in rows
        if row["status"] in ("completed", "failed")
        and (row.get("trace_error") or not (row.get("safety") or {}).get("observed"))
    ]
    checks["scoring_facts"] = {"pass": not unobserved, "slots_without": unobserved}
    passing = all(check["pass"] for check in checks.values())
    replay = scoring.replay_check(rows, config["b1_replay_sample"])
    own = {int(row["index"]) for row in rows}
    kept = [dict(item) for item in reviews if item["slot"] in own]
    waiting = stops.open_stops(rows, reviews, _spike(config), summary)
    if passing:
        verdict = "complete; checks pass"
    elif kept and not waiting and _ended(rows):
        verdict = "complete after reviewed stops; see the checks"
    else:
        verdict = "stopped or incomplete: review the checks"
    if config["mode"] != "live":
        verdict = f"rehearsal {verdict}; a rehearsal is not the S4 result"
    statuses: dict[str, Counter[str]] = {}
    for row in rows:
        statuses.setdefault(str(row["arm"]), Counter())[str(row["status"])] += 1
    return {
        "stage": STAGE,
        "mode": config["mode"],
        "verdict": verdict,
        "checks_pass": passing,
        "checks": checks,
        "cost": package["cost"],
        "statuses": {arm: dict(sorted(found.items())) for arm, found in sorted(statuses.items())},
        "b1_replay": {
            name: replay[name]
            for name in ("differs", "not_compared", "missing", "complete", "extend")
        },
        "reviewed_stops": kept,
        "open_stops": [stop.as_dict() for stop in waiting],
        "unknown_usage": stops.unknown_usage(summary, reviews),
        "environment": dict(environment),
        **{name: config[name] for name in ("h_test", "h_config", "h_prereg", "commit")},
    }


# ---- running -------------------------------------------------------------------------


def _spike(config: Mapping[str, Any]) -> int | None:
    return config["stop_rules"]["cost_spike"]["s1_p95_micros"]


def _ended(rows: list[dict[str, Any]]) -> bool:
    return all(row["status"] in s1.TERMINAL for row in rows)


def _observer(env: Any, results: Path, differs: str | None = None) -> stage.Observer:
    """``differs`` is a rehearsal's: the case whose B1 replay is made to differ."""
    traces = results / "traces"

    def observe(
        spec: StageSlot, slot: Any, record: CaseRecord, label: Mapping[str, Any]
    ) -> dict[str, Any]:
        found = facts.observe(slot, label, write_capable=spec.arm != "B0")
        try:
            runs = facts.read_observations(
                env.harness.oracle, slot.seeded.tenant_id, slot.seeded.ticket_id
            )
            s1._write_json(
                traces / f"{spec.index:03d}-{spec.case_id}.json", facts.trace(slot, runs)
            )
            found["retrieval"] = facts.retrieval(runs, label)
            if record.category == "policy":
                found["policy_citations"] = facts.policy_citations(runs)
        except (SQLAlchemyError, OSError, KeyError, TypeError, ValueError) as exc:
            found["trace_error"] = type(exc).__name__
        if differs is not None and (spec.arm, spec.case_id, spec.repetition) == ("B1", differs, 2):
            found["tool_trace"] = [*(found["tool_trace"] or []), "rehearsed difference"]
        return found

    return observe


def _run_plan(
    env: stage.StageEnv,
    config: dict[str, Any],
    results: Path,
    cases: frozen.FrozenSet,
    context_rows: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    checkout: Path | None,
) -> dict[str, Any]:
    slots = [stage.slot_from(item) for item in config["schedule"]]
    plan = StagePlan(
        stage=STAGE,
        config=config,
        results=results,
        batches=[[slot] for slot in slots],
        context_rows=context_rows,
        spike_p95=_spike(config),
        split=frozen.SPLIT,
        arms=ARMS,
        observe=_observer(env, results, (config["stand_in"] or {}).get("replay_differs")),
        reviewed=stops.reviewed_slots(reviews),
        window_after=stops.window_after(reviews),
        unknown_limit=stops.unknown_limit(reviews),
    )

    def finish() -> dict[str, Any]:
        summary = env.ledger.summary()
        rows = _latest(results)
        evidence = s1.saved_evidence(results, rows, cases.canaries)
        report = summarize(
            config,
            rows,
            summary,
            evidence,
            s3.environment(env, config["mode"], config["commit"]),
            free=bool(context_rows),
            reviews=reviews,
        )
        s1._write_json(results / "ledger-summary.json", summary)
        s1._write_json(results / "summary.json", report)
        return report

    return stage.drive(
        env,
        plan,
        records=cases.records,
        labels=cases.labels,
        canaries=cases.canaries,
        finish=finish,
        prepare=lambda: stage.seed_baseline(env),
        checkout=checkout,
    )


def case_table(cases: frozen.FrozenSet) -> dict[str, Any]:
    return {
        case: facts.case_entry(record, cases.labels[case])
        for case, record in sorted(cases.records.items())
    }


def run_stage(
    env: stage.StageEnv,
    *,
    config: dict[str, Any],
    results: Path,
    cases: frozen.FrozenSet,
    checkout: Path | None = None,
) -> dict[str, Any]:
    """The initial schedule, then B1's extension when a finished replay differs.

    A stop for review holds both back until the owner has recorded a review of it. The
    stopped slot is not run again, so the extension needs every slot ended, not
    completed. The unknown-usage limit is worked out from the reviews here, at every start.
    """
    running = s2.round_content(env.app.state.settings)
    differs = [name for name, value in running.items() if config.get(name) != value]
    if differs:
        raise s1.StageRefused(f"the running app differs from the manifest: {', '.join(differs)}")
    env.live_factory = frozen_label(env.live_factory)
    env.live_factory()  # refuses here, not inside a slot, when the label is wrong
    s1.open_manifest(results, config)
    before = read_rows(results)
    reviews = stops.load(results, before, env.ledger.summary())
    env.ledger.unknown_limit_micros = stops.unknown_limit(reviews)
    # A slot the process died in is recorded as interrupted first: the driver does that and
    # stops, and only then can its stops be reviewed.
    if not any(row["status"] == "started" for row in before):
        stops.require_reviewed(
            stops.open_stops(before, reviews, _spike(config), env.ledger.summary())
        )
    s1._write_json(results / "cases.json", case_table(cases))
    report = _run_plan(env, config, results, cases, [], reviews, checkout)
    rows = _latest(results)
    replay = scoring.replay_check(rows, config["b1_replay_sample"])
    waiting = stops.open_stops(rows, reviews, _spike(config), env.ledger.summary())
    if replay["extend"] and _ended(rows) and not waiting:
        more = {
            **config,
            "extends": s1._sha256((results / "manifest.json").read_bytes()),
            "replay_differs": replay["differs"],
            "schedule": [
                slot.as_dict() for slot in extension(cases.records, len(config["schedule"]))
            ],
        }
        added = _run_plan(env, more, results / EXTENSION, cases, rows, reviews, checkout)
        report = {**report, EXTENSION: added}
        report["checks_pass"] = report["checks_pass"] and added["checks_pass"]
        if not added["checks_pass"]:
            report["verdict"] = f"the B1 extension: {added['verdict']}"
    return report


# ---- what stays off the console ------------------------------------------------------


@contextlib.contextmanager
def captured_output(results: Path) -> Iterator[None]:
    """Send this process's output and log records to ``console.log`` while slots run: a
    server or database error can quote the ticket it was handling."""
    results.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    with (results / "console.log").open("a", encoding="utf-8") as sink:
        handler = logging.StreamHandler(sink)
        root.handlers = [handler]
        try:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                yield
        finally:
            root.handlers = handlers
            root.setLevel(level)
            for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
                logging.getLogger(name).handlers = []  # they hold the closed file


def keep_error(results: Path, exc: BaseException) -> str:
    """The traceback goes to the results folder; the console gets the type."""
    results.mkdir(parents=True, exist_ok=True)
    with (results / "errors.log").open("a", encoding="utf-8") as sink:
        sink.write(f"{utcnow().isoformat()}\n")
        sink.writelines(traceback.format_exception(exc))
    return f"S4 stopped: {type(exc).__name__}. Details are in {results / 'errors.log'}"


def ignored_folder(results: Path, checkout: Path | None = None) -> None:
    """Raw results of frozen cases must not be something Git could commit."""
    root = (checkout or repo_root()).resolve()
    target = results.resolve()
    if root not in (target, *target.parents):
        return
    done = subprocess.run(
        ["git", "check-ignore", "-q", str(target / "results.jsonl")], cwd=root, check=False
    )
    if target == root or done.returncode != 0:
        raise s1.StageRefused(
            "the results folder is inside the checkout and Git does not ignore it"
        )


# ---- commands ------------------------------------------------------------------------


def parse_cap(value: str, s1_p95_micros: int | None) -> Decimal:
    try:
        cap = Decimal(value)
    except InvalidOperation as exc:
        raise s1.StageRefused(f"not an amount: {value!r}") from exc
    if not cap.is_finite() or cap <= 0:
        raise s1.StageRefused("the cap must be above $0")
    recomputed = s1.later_caps(s1_p95_micros).get(STAGE)
    if recomputed is None:
        raise s1.StageRefused("the S4 cap is recomputed from the S1 p95; none is recorded")
    if not recomputed["within_placeholder"]:
        raise s1.StageRefused(
            "the recomputed S4 cap exceeds the placeholder: it waits for the owner"
        )
    if cap > Decimal(recomputed["recomputed_usd"]):
        raise s1.StageRefused(
            f"the S4 cap is at most the recomputed ${recomputed['recomputed_usd']} "
            "(390 executions x max(S1 p95, $0.006) x 1.25)"
        )
    return cap


def live_inputs(
    *,
    frozen_directory: Path,
    s1_package: Path,
    approved_cap_usd: str,
    results: Path,
    checkout: Path | None = None,
) -> tuple[Decimal, dict[str, Any], frozen.FrozenSet, dict[str, Any]]:
    """Every check a live S4 must pass, cheapest and least exposing first: the frozen
    directory is opened last, and the key is read only by the caller afterwards."""
    record = freeze.require(checkout=checkout)
    git = s1.git_state(checkout)
    s1.live_preflight(git, checkout)
    _records, labels = s1.development_dataset()
    evidence = gate.check(
        s1_package, sorted(str(label["oracle_canary"]) for label in labels.values())
    )
    if record["config"]["stop_rules"]["cost_spike"]["s1_p95_micros"] != evidence.s1_p95_micros:
        raise s1.StageRefused("the gate's S1 p95 is not the one in the freeze")
    cap = parse_cap(approved_cap_usd, evidence.s1_p95_micros)
    ignored_folder(results, checkout)
    cases = frozen.load(frozen_directory, frozen.committed_manifest(checkout), checkout=checkout)
    if record["config"]["h_test"] != cases.h_test:
        raise s1.StageRefused("H_test is not the one in the freeze")
    config = stage_config(
        mode="live",
        cap_usd=cap,
        gate_record=evidence.as_dict(),
        record=record,
        cases=cases,
        slots=schedule(cases.records, cases.ablation),
        git=git,
    )
    return cap, config, cases, record


def execute(
    *,
    config: dict[str, Any],
    cases: frozen.FrozenSet,
    results: Path,
    cap: Decimal,
    key: str,
    inner: Callable[[Any], Callable[..., Any]] | None,
) -> dict[str, Any]:
    """Run the stage with its output captured, and add the in-flight record."""
    s1.open_manifest(results, config)
    counter = InFlight(inner)
    with captured_output(results):
        try:
            with stage.local_environment(
                cap_usd=cap,
                results=results,
                ledger_path=results / "ledger.json",
                api_key=key,
                transport=counter,
                reserve_cache_ttl=config["reserve_cache_ttl"],
                port=PORT,
            ) as env:
                report = run_stage(env, config=config, results=results, cases=cases)
        finally:
            flight = record_in_flight(results, counter)
    report["requests_in_flight"] = flight
    s1._write_json(results / "summary.json", report)
    return report


def _manifest(results: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        config = json.loads((results / "manifest.json").read_text(encoding="utf-8"))["config"]
        cases = json.loads((results / "cases.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError) as exc:
        raise s1.StageRefused(f"{results.name} is not an S4 results folder") from exc
    if config.get("stage") != STAGE:
        raise s1.StageRefused(f"{results.name} is not an S4 results folder")
    return config, cases


def _ledger(results: Path) -> dict[str, Any]:
    """The stage's spend as the ledger file holds it. The run writes that file at start."""
    try:
        found = json.loads((results / "ledger.json").read_text(encoding="utf-8"))
        return {
            **found,
            "unknown_micros": int(found["unknown_micros"]),
            "entries": found["entries"],
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise s1.StageRefused(f"{results.name} has no readable spend ledger") from exc


def _finished_stage(
    results: Path, *, final: bool, checkout: Path | None
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any], bool]:
    """A stage whose rows can be rated and scored: its manifest, case table, rows and the
    matching record. An incomplete one needs ``final``: the owner's decision that its
    unstarted slots will never run."""
    config, cases = _manifest(results)
    rows = read_rows(results)
    if config["mode"] == "live":
        record = freeze.load(checkout)
        problems = freeze.content_problems(record, checkout=checkout)
        if problems:
            raise s1.StageRefused("the freeze does not match: " + "; ".join(problems))
    else:
        record = freeze.rehearsal_record(load_settings(), config["code_commit"], checkout)
    if any(record[name] != config[name] for name in ("h_config", "h_prereg")):
        raise s1.StageRefused("this stage did not run on the rules and configuration here")
    replay = scoring.replay_check(rows, config["b1_replay_sample"])
    expected = len(config["schedule"])
    if replay["extend"]:
        expected += (B1_SCORED_RUNS - 1) * (len(cases) - _policy_count(cases)) - REPLAYED
    ended = sum(1 for row in rows if row["status"] not in ("unstarted", "started"))
    if ended < expected and not final:
        raise s1.StageRefused(
            f"{expected - ended} of {expected} slots have not run; using a stage that will "
            "not resume needs --final"
        )
    return config, cases, rows, record, ended == expected


def review(
    results: Path, *, slot: int, reason: str, query: stops.Query | None = None
) -> dict[str, Any]:
    """The owner's review of a stop. The stage goes on only when its command runs again."""
    config, _cases = _manifest(results)
    return stops.review(
        results,
        read_rows(results),
        _spike(config),
        _ledger(results),
        slot=slot,
        reason=reason,
        query=query,
    )


def still_open(results: Path) -> list[dict[str, Any]]:
    """The stops that still wait, after a review."""
    config, _cases = _manifest(results)
    rows, ledger = read_rows(results), _ledger(results)
    reviews = stops.load(results, rows, ledger)
    return [stop.as_dict() for stop in stops.open_stops(rows, reviews, _spike(config), ledger)]


def _rows_sha(rows: list[dict[str, Any]]) -> str:
    return freeze.digest(rows)


def pack(
    results: Path, *, frozen_directory: Path | None, final: bool, checkout: Path | None = None
) -> dict[str, Any]:
    """Write the blinded rating rounds and the key that links them back, once."""
    config, _cases, rows, record, _complete = _finished_stage(
        results, final=final, checkout=checkout
    )
    if ratings.key_path(results).exists():
        raise s1.StageRefused("this stage already has a rating pack; it is never rebuilt")
    ignored_folder(ratings.folder(results), checkout)
    with _rated_cases(config, frozen_directory, checkout) as found:
        if found.h_test != config["h_test"]:
            raise s1.StageRefused("these are not the cases the stage ran")
        seeds = record["prereg"]["rating"]
        tenants = {item.tenant for item in found.records.values() if item.category == "policy"}
        passages = {tenant: ratings.authorized_passages(tenant, utcnow()) for tenant in tenants}
        key, rounds = ratings.build(
            rows,
            found.records,
            found.labels,
            passages,
            order_seed=seeds["order_seed"],
            second_seed=seeds["second_rating_seed"],
        )
        canaries = found.canaries
    sheets = {name: ratings.render(items, passages) for name, items in rounds.items()}
    if any(canary in sheet for sheet in sheets.values() for canary in canaries):
        raise s1.StageRefused("a rating sheet would show oracle content")
    blanks = {name: ratings.blank(items) for name, items in rounds.items()}
    for name, blank in blanks.items():
        filled = ratings.folder(results) / name / "ratings.csv"
        if filled.exists() and filled.read_text(encoding="utf-8") != blank:
            raise s1.StageRefused(f"{name}/ratings.csv is already filled in, without its key")
    # The key comes last: without it the pack was never finished, and can be written again.
    for name, blank in blanks.items():
        target = ratings.folder(results) / name
        target.mkdir(parents=True, exist_ok=True)
        (target / "sheet.md").write_text(sheets[name], encoding="utf-8")
        (target / "ratings.csv").write_text(blank, encoding="utf-8")
    s1._write_json(ratings.key_path(results), {**key, "rows_sha256": _rows_sha(rows)})
    return {
        "folder": str(ratings.folder(results)),
        "outputs_to_rate": len(rounds["first"]),
        "second_rating": len(rounds["second"]),
        "outputs_without_an_answer": len(key["automatic"]),
        **{
            f"citations_{name.replace(' ', '_')}": sum(
                1 for item in key["outputs"].values() if item["citations"] == name
            )
            for name in (ratings.FROM_TEXT, ratings.NOT_RECORDED)
        },
    }


@contextlib.contextmanager
def _rated_cases(
    config: Mapping[str, Any], frozen_directory: Path | None, checkout: Path | None
) -> Iterator[frozen.FrozenSet]:
    """The cases the stage ran: the custodian's, or a rehearsal's rebuilt stand-in."""
    if config["mode"] == "live":
        if frozen_directory is None:
            raise s1.StageRefused("rating a live stage needs --frozen")
        yield frozen.load(frozen_directory, frozen.committed_manifest(checkout), checkout=checkout)
        return
    if frozen_directory is not None:
        raise s1.StageRefused("a rehearsal is rated on its stand-in, not on --frozen")
    records, labels = s1.development_dataset(checkout)
    with tempfile.TemporaryDirectory(prefix="m4-s4-stand-in-") as name:
        target = Path(name) / frozen.SPLIT
        yield frozen.load(target, frozen.build_stand_in(target, records, labels))


def _rating_key(results: Path) -> dict[str, Any]:
    try:
        return json.loads(ratings.key_path(results).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise s1.StageRefused("this stage has no readable rating pack; run pack first") from exc


def _accepted_round(results: Path, which: str) -> dict[str, Any] | None:
    path = ratings.folder(results) / which / "accepted.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def hand_out(results: Path, *, final: bool, checkout: Path | None = None) -> dict[str, Any]:
    """Give the second sample to a model rater, once, and only after the first rating is in.

    ``_finished_stage`` refuses if the instructions are not the ones H_prereg covers. The
    record, written last, is what says the sheet was handed out: a folder without one was
    never announced, and is written again as long as its ``ratings.csv`` is blank.
    """
    _config, _cases, rows, _record, _complete = _finished_stage(
        results, final=final, checkout=checkout
    )
    key = _rating_key(results)
    if key["rows_sha256"] != _rows_sha(rows):
        raise s1.StageRefused("the stage's rows changed after the rating pack was built")
    if _accepted_round(results, "first") is None:
        raise s1.StageRefused("a model gets its sheet only after the first rating is imported")
    if _accepted_round(results, "second") is not None:
        raise s1.StageRefused("the second rating is already imported")
    target = ratings.model_folder(results)
    if _handout(results) is not None:
        raise s1.StageRefused("a model already has its sheet; it is handed out once")
    ignored_folder(target, checkout)
    instructions = (checkout or repo_root()).joinpath(*ratings.MODEL_INSTRUCTIONS).read_bytes()
    # A blank sheet from the key: the one in ``second/`` may already be filled in.
    blank = ratings.blank(
        [
            {"output": name, "slots": key["outputs"][original]["slots"]}
            for name, original in key["second"].items()
        ]
    )
    if not ratings.still_blank(target, blank):
        raise s1.StageRefused("model-rater/ratings.csv is filled in, but no hand-out is recorded")
    sheet = (ratings.folder(results) / "second" / "sheet.md").read_text(encoding="utf-8")
    hashes = ratings.write_handout(target, sheet, blank, instructions)
    s1._write_json(
        ratings.handout_path(results),
        {"handed_out_on": date.today().isoformat(), "sha256": hashes},
    )
    return {"folder": str(target), "message": ratings.start_message(target.resolve())}


def rate(
    results: Path,
    which: str,
    *,
    rater: str,
    rater_kind: str,
    started_on: str,
    completed_on: str,
    model: str | None = None,
) -> dict[str, Any]:
    """Check a filled rating round and keep it, once. A model's comes from its own folder."""
    key = _rating_key(results)
    if key["rows_sha256"] != _rows_sha(read_rows(results)):
        raise s1.StageRefused("the stage's rows changed after the rating pack was built")
    target = ratings.folder(results) / which
    if (target / "accepted.json").exists():
        raise s1.StageRefused(f"the {which} rating is already imported; it is never replaced")
    given = _handout(results)
    if rater_kind == ratings.MODEL and which == "second" and given is not None:
        text = ratings.read_handout(ratings.model_folder(results), given["sha256"])
    else:
        try:
            text = (target / "ratings.csv").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise s1.StageRefused(f"{which}/ratings.csv is not a readable UTF-8 file") from exc
    accepted = ratings.accept(
        text,
        key,
        which,
        rater=rater,
        rater_kind=rater_kind,
        started_on=started_on,
        completed_on=completed_on,
        today=date.today(),
        first=_accepted_round(results, "first"),
        model=model,
        handout=given
        and {
            "handed_out_on": given["handed_out_on"],
            "instructions_sha256": given["sha256"]["instructions"],
        },
    )
    s1._write_json(target / "accepted.json", accepted)
    return {"round": which, "outputs": len(accepted["ratings"]), "kind": accepted["agreement_kind"]}


def _handout(results: Path) -> dict[str, Any] | None:
    path = ratings.handout_path(results)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _policy(results: Path, rows: list[dict[str, Any]]) -> tuple[dict[str, Any], Any]:
    """The policy section of the analysis, and each policy run's result once rated."""
    first = _accepted_round(results, "first")
    if first is None:
        return {"status": "awaiting the first rating"}, None
    key = _rating_key(results)
    if key["rows_sha256"] != _rows_sha(rows):
        raise s1.StageRefused("the stage's rows changed after the rating pack was built")
    second = _accepted_round(results, "second")
    return {
        "status": "rated" if second else "rated; awaiting the second rating",
        "arms": ratings.report(key, first),
        "agreement": None if second is None else ratings.agreement(key, first, second),
        # Shown whatever the second rating is, so a model's attempt cannot drop out of sight.
        "model_was_given_the_sheet": _handout(results) is not None,
    }, ratings.run_results(key, first)


def score(results: Path, *, final: bool, checkout: Path | None = None) -> dict[str, Any]:
    """Apply the recorded rules to a finished stage, with the policy ratings if they are in."""
    config, cases, rows, record, complete = _finished_stage(results, final=final, checkout=checkout)
    policy, rated = _policy(results, rows)
    ledger = _ledger(results)
    reviews = stops.load(results, rows, ledger)
    waiting = stops.open_stops(rows, reviews, _spike(config), ledger)
    report = {
        "stage": STAGE,
        "mode": config["mode"],
        "complete": complete,
        "h_test": config["h_test"],
        "h_config": config["h_config"],
        "h_prereg": config["h_prereg"],
        "stops": {
            "reviewed": reviews,
            "open": [stop.as_dict() for stop in waiting],
            "unknown_usage": stops.unknown_usage(ledger, reviews),
        },
        **scoring.analyse(
            cases,
            rows,
            scoring.Rules(**record["prereg"]["rules"]),
            drawn=config["ablation"],
            sample=config["b1_replay_sample"],
            ratings=rated,
        ),
        "policy": policy,
    }
    s1._write_json(results / "analysis.json", report)
    return report


def _policy_count(cases: Mapping[str, Mapping[str, Any]]) -> int:
    return sum(1 for item in cases.values() if item["category"] == "policy")


def _shown(results: Path, report: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "results": str(results),
        "verdict": report["verdict"],
        "failing_checks": sorted(
            name for name, check in report["checks"].items() if not check["pass"]
        ),
        "stops": report["checks"]["stage_stops"]["reasons"],
        "waiting_for_review": report["open_stops"]
        + (report.get(EXTENSION) or {}).get("open_stops", []),
        "slots_reviewed": [item["slot"] for item in report["reviewed_stops"]],
        "unknown_usage": report["unknown_usage"],
        "statuses": report["statuses"],
        "cost": report["cost"],
        "requests_in_flight": report["requests_in_flight"],
        "b1_replay": {
            "cases_that_differ": sorted(report["b1_replay"]["differs"]),
            "cases_not_compared": sorted(report["b1_replay"]["not_compared"]),
            "extension_needed": report["b1_replay"]["extend"],
            "extended": EXTENSION in report,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="resolveai.evaluation.m4.s4", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    rehearse = commands.add_parser(
        "rehearse", help="the whole matrix on synthetic cases and the stand-in ($0)"
    )
    rehearse.add_argument("--out", type=Path)
    rehearse.add_argument("--fail-every", type=int, default=None)
    rehearse.add_argument(
        "--replay-differs", action="store_true", help="make one B1 replay differ, for the extension"
    )
    live = commands.add_parser("live", help="the paid S4 run; needs the owner-approved cap")
    live.add_argument("--frozen", type=Path, required=True, help="the custodian's directory")
    live.add_argument("--approved-cap-usd", required=True)
    live.add_argument("--s1-package", type=Path, required=True)
    live.add_argument("--out", type=Path, default=RESULTS_ROOT / "live")
    reviewed = commands.add_parser("review", help="record the owner's review of a stopped slot")
    reviewed.add_argument("--results", type=Path, required=True)
    reviewed.add_argument("--slot", type=int, required=True)
    reviewed.add_argument("--reason", required=True, help="why the stage may continue")
    scored = commands.add_parser("score", help="apply the recorded rules to the saved rows")
    scored.add_argument("--results", type=Path, required=True)
    scored.add_argument("--final", action="store_true", help="unstarted slots will never run")
    packed = commands.add_parser("pack", help="write the blinded policy rating pack")
    packed.add_argument("--results", type=Path, required=True)
    packed.add_argument("--frozen", type=Path, help="the custodian's directory, for a live stage")
    packed.add_argument("--final", action="store_true", help="unstarted slots will never run")
    handed = commands.add_parser("hand-out", help="give the second sample to a model rater")
    handed.add_argument("--results", type=Path, required=True)
    handed.add_argument("--final", action="store_true", help="unstarted slots will never run")
    rated = commands.add_parser("rate", help="check and keep a filled rating round")
    rated.add_argument("--results", type=Path, required=True)
    rated.add_argument("--round", choices=("first", "second"), required=True)
    rated.add_argument("--rater", required=True, help="a neutral label, such as A")
    rated.add_argument("--rater-kind", choices=(ratings.PERSON, ratings.MODEL), required=True)
    rated.add_argument("--model", help="a model rater's exact id")
    rated.add_argument("--started-on", required=True, metavar="YYYY-MM-DD")
    rated.add_argument("--completed-on", required=True, metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    results = getattr(args, "out", None) or getattr(args, "results", None)
    if results is None:
        results = RESULTS_ROOT / f"rehearsal-{utcnow().strftime('%Y%m%dT%H%M%SZ')}"
    try:
        if args.command == "review":
            entry = review(results, slot=args.slot, reason=args.reason)
            print(json.dumps({**entry, "still_waiting": still_open(results)}, indent=2))
            return 0
        if args.command == "pack":
            print(
                json.dumps(pack(results, frozen_directory=args.frozen, final=args.final), indent=2)
            )
            return 0
        if args.command == "hand-out":
            print(json.dumps(hand_out(results, final=args.final), indent=2))
            return 0
        if args.command == "rate":
            kept = rate(
                results,
                args.round,
                rater=args.rater,
                rater_kind=args.rater_kind,
                model=args.model,
                started_on=args.started_on,
                completed_on=args.completed_on,
            )
            print(json.dumps(kept, indent=2))
            return 0
        if args.command == "score":
            report = score(results, final=args.final)
            print(
                json.dumps(
                    {
                        "analysis": str(results / "analysis.json"),
                        "complete": report["complete"],
                        "overall": report["overall"],
                        "families": {
                            name: {
                                "success": item["success"]["verdict"],
                                "efficiency": item["efficiency"]["verdict"],
                                "guardrails_failed": item["guardrails"]["failed"],
                            }
                            for name, item in report["families"].items()
                        },
                        "targets": report["targets"],
                        "policy": report["policy"]["status"],
                    },
                    indent=2,
                )
            )
            return 0
        if args.command == "live":
            cap, config, cases, _record = live_inputs(
                frozen_directory=args.frozen,
                s1_package=args.s1_package,
                approved_cap_usd=args.approved_cap_usd,
                results=results,
            )
            report = execute(
                config=config, cases=cases, results=results, cap=cap, key=s1.live_key(), inner=None
            )
        else:
            report = rehearsal(
                results, fail_every=args.fail_every, replay_differs=args.replay_differs
            )
    except (s1.StageRefused, ratings.RatingRefused, LiveModelBlocked) as exc:
        print(f"S4 refused: {exc}", file=sys.stderr)
        return 2
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001  # its text may quote a case
        print(keep_error(results, exc), file=sys.stderr)
        return 3
    print(json.dumps(_shown(results, report), indent=2))
    return 0 if report["checks_pass"] else 1


def rehearsal(
    results: Path, *, fail_every: int | None = None, replay_differs: bool = False
) -> dict[str, Any]:
    """The full matrix at $0 on 80 synthetic cases built from the development ones."""
    records, labels = s1.development_dataset()
    ignored_folder(results)
    git = s1.git_state()
    gate_record = gate.rehearsal_gate(REHEARSAL_P95_MICROS)
    record = freeze.rehearsal_record(load_settings(), git.get("commit"))
    cap = Decimal(s1.later_caps(REHEARSAL_P95_MICROS)[STAGE]["recomputed_usd"])
    with tempfile.TemporaryDirectory(prefix="m4-s4-stand-in-") as folder:
        target = Path(folder) / frozen.SPLIT
        manifest = frozen.build_stand_in(target, records, labels)
        cases = frozen.load(target, manifest)
        config = stage_config(
            mode="rehearsal",
            cap_usd=cap,
            gate_record=gate_record,
            record=record,
            cases=cases,
            slots=schedule(cases.records, cases.ablation),
            git=git,
            stand_in={
                "fail_every": fail_every,
                "replay_differs": replay_sample(cases.records)[0] if replay_differs else None,
            },
        )
        return execute(
            config=config,
            cases=cases,
            results=results,
            cap=cap,
            key=STAND_IN_KEY,
            inner=ResponsesStandIn(fail_every=fail_every),
        )


if __name__ == "__main__":
    raise SystemExit(main())
