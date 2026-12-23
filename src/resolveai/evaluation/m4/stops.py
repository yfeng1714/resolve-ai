"""S4's reviewed continuation: which stops wait for the owner, and their reviews.

ADR 0013 section 9 (revision 9). A stage that stopped for review goes on only after the
owner records a review that names the stopped slot and says why the stage may continue.
Then the slots still ``unstarted`` run. The stopped slot keeps its status, is never run
again, and stays in every denominator, so a critical violation still fails G1.

- **Slot stops** belong to the slot that caused them: a critical violation, a write left
  uncertain, an infrastructure error or an interruption.
- **Window stops** are rules 4 and 5 (provider failures, cost spike). They look back over
  recent runs, so without a review the same runs would stop every resume. After one, the
  window starts again behind the last run it covered.
- **Unknown usage** above the limit is read from the ledger, whatever else stopped the
  stage. A review of it moves the limit to the unknown total at that review plus the base
  $0.05. The raise is derived from the reviews at every start and checked against the
  ledger, so a resume or a crash neither loses it nor adds it twice. The recorded unknown
  usage never changes, and the cap still counts all of it.
- **Final stops** have no review: oracle content sent or found, a ledger with attempts no
  slot accounts for, and the cap.

One slot can leave several stops. Each is listed and gets its own review, one per call.

A resume reseeds the database, so the writes a stopped slot left are queried when its
review is recorded, and the answer is kept with it. Nothing is repeated.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from resolveai.clock import utcnow
from resolveai.evaluation.m4 import s1, stage
from resolveai.evaluation.m4.oracle import oracle_engine, read_case_facts
from resolveai.evaluation.m4.seeder import tenant_parties
from resolveai.seed.demo import load_manifest
from resolveai.testing import hold_test_database, pytest_database_settings

FILE = "reviews.json"
SLOT, WINDOW, UNKNOWN, CAP = "slot", "window", "unknown usage", "cap"
BASE_MICROS = s1.UNKNOWN_STOP_MICROS
FINAL_MARKERS = ("oracle content", "critical:10", "the ledger holds attempts")
UNCERTAIN = ("pending", "unknown")
KEYS = {
    "slot",
    "arm",
    "case_id",
    "repetition",
    "status",
    "kind",
    "stop",
    "left",
    "unknown",
    "reason",
    "reviewed_at",
}


@dataclass(frozen=True)
class Stop:
    slot: int | None
    kind: str
    reason: str
    final: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "kind": self.kind,
            "stop": self.reason,
            "final": self.final,
        }


def _marked(row: Mapping[str, Any]) -> bool:
    return any(marker in str(row.get("stop_reason") or "") for marker in s1.REVIEW_STOPS)


def _final(row: Mapping[str, Any]) -> bool:
    reason = str(row.get("stop_reason") or "")
    return row.get("leak_clean") is False or any(marker in reason for marker in FINAL_MARKERS)


def stop_rules(spike_p95: int | None) -> dict[str, Any]:
    """S4's rules as its manifest and the freeze state them: the base limit and how a review
    moves it, never the raised value."""
    return {
        **stage.stop_rules(spike_p95),
        "unknown_usage_after_a_review": "the unknown total at the review + unknown_usage_micros",
    }


def _unknown_total(entries: Iterable[Mapping[str, Any]]) -> int:
    return sum(int(item["reserved_micros"]) for item in entries if item["status"] != "settled")


def unknown_limit(reviews: Iterable[Mapping[str, Any]]) -> int:
    """The limit the reviews leave: the last raise, or the base."""
    raised = [int(item["unknown"]["limit_micros"]) for item in reviews if item["kind"] == UNKNOWN]
    return raised[-1] if raised else BASE_MICROS


def unknown_usage(ledger: Mapping[str, Any], reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """The total, the limit and every raise with its review, for the package and analysis."""
    return {
        "total_micros": int(ledger.get("unknown_micros") or 0),
        "base_limit_micros": BASE_MICROS,
        "limit_micros": unknown_limit(reviews),
        "raises": [
            {"slot": item["slot"], **item["unknown"]}
            | {name: item[name] for name in ("reason", "reviewed_at")}
            for item in reviews
            if item["kind"] == UNKNOWN
        ],
    }


def _raise_holds(raised: Mapping[str, Any], limit: int, entries: list[Mapping[str, Any]]) -> bool:
    """Whether a recorded raise follows from the limit before it and the ledger then."""
    total, count = int(raised["total_micros"]), int(raised["ledger_attempts"])
    return (
        0 < count <= len(entries)
        and _unknown_total(entries[:count]) == total > limit
        and raised["limit_micros"] == total + BASE_MICROS
    )


def load(
    results: Path, rows: Iterable[Mapping[str, Any]], ledger: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The recorded reviews, each checked against the slot it names, and each raise of the
    unknown-usage limit against the ledger."""
    path = results / FILE
    if not path.exists():
        return []
    try:
        reviews = json.loads(path.read_text(encoding="utf-8"))
        by_slot = {int(row["index"]): row for row in rows}
        limit = BASE_MICROS
        for item in reviews:
            row = by_slot[item["slot"]]
            same = all(row[name] == item[name] for name in ("arm", "case_id", "status"))
            if item["kind"] == SLOT:
                same = same and row["stop_reason"] == item["stop"] and not _final(row)
            if item["kind"] == UNKNOWN:
                same = same and _raise_holds(item["unknown"], limit, ledger["entries"])
                limit = int(item["unknown"]["limit_micros"])
            else:
                same = same and item["unknown"] is None
            if set(item) != KEYS or not same or not str(item["reason"]).strip():
                raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise s1.StageRefused(f"{FILE} does not match the slots it reviews") from exc
    return reviews


def reviewed_slots(reviews: Iterable[Mapping[str, Any]]) -> frozenset[int]:
    return frozenset(int(item["slot"]) for item in reviews if item["kind"] == SLOT)


def window_after(reviews: Iterable[Mapping[str, Any]]) -> int:
    """The last slot a reviewed window covered; the windows count only later ones."""
    return max((int(item["slot"]) for item in reviews if item["kind"] == WINDOW), default=-1)


def open_stops(
    rows: list[Mapping[str, Any]],
    reviews: list[dict[str, Any]],
    p95_micros: int | None,
    ledger: Mapping[str, Any],
) -> list[Stop]:
    """The stops no review covers: slots in order, then the windows and the money."""
    ended = [row for row in rows if row["status"] in s1.TERMINAL]
    reviewed, found = reviewed_slots(reviews), []
    for row in ended:
        if _final(row) or (_marked(row) and int(row["index"]) not in reviewed):
            reason = str(row.get("stop_reason") or "oracle content was found")
            found.append(Stop(int(row["index"]), SLOT, reason, _final(row)))
    # A stop before any slot (oracle content in the corpus) only shows on unstarted rows.
    own = {row.get("stop_reason") for row in ended}
    before = {
        str(row["stop_reason"])
        for row in rows
        if row["status"] == "unstarted" and _marked(row) and row["stop_reason"] not in own
    }
    found += [Stop(None, SLOT, reason, True) for reason in sorted(before)]
    after = window_after(reviews)
    recent = [dict(row) for row in ended if int(row["index"]) > after]
    reason = stage.stop_before({}, recent, p95_micros)
    if reason is not None:
        found.append(Stop(int(recent[-1]["index"]), WINDOW, reason))
    money = {**ledger, s1.RAISED_LIMIT: unknown_limit(reviews)}
    reason = s1.stop_before({**money, "unknown_micros": 0}, [])
    if reason is not None:
        found.append(Stop(None, CAP, reason, True))
    reason = s1.stop_before({**money, "breached": False, "refusals": []}, [])
    if reason is not None:
        # The last run that ended. Without one, no slot accounts for the attempts.
        slot = int(ended[-1]["index"]) if ended else None
        found.append(Stop(slot, UNKNOWN, reason, slot is None))
    return found


def require_reviewed(stops: list[Stop]) -> None:
    if not stops:
        return
    final = [stop.reason for stop in stops if stop.final]
    if final:
        raise s1.StageRefused(f"the stage stopped for good: {'; '.join(final)}")
    waiting = "; ".join(f"slot {stop.slot} ({stop.reason})" for stop in stops)
    raise s1.StageRefused(f"the stage waits for the owner's review of {waiting}")


# ---- what a stopped slot left ---------------------------------------------------------


def _unclaimed(engine: Engine, rows: Iterable[Mapping[str, Any]]) -> list[tuple[Any, str]]:
    """Seeded tickets no row names: an interrupted slot's, whose row has no ticket."""
    manifest = load_manifest()
    known = {str(row["ticket_id"]) for row in rows if row.get("ticket_id")}
    known |= {
        str(case["ticket_id"])
        for party in (manifest, manifest["secondary"])
        for case in party["cases"]
    }
    found = []
    with engine.connect() as connection:
        for party in tenant_parties().values():
            with connection.begin():
                connection.execute(
                    text("SELECT set_config('app.tenant_id', :tenant, true)"),
                    {"tenant": str(party.tenant_id)},
                )
                tickets = connection.execute(
                    text("SELECT id::text FROM app.ticket WHERE tenant_id = :tenant ORDER BY id"),
                    {"tenant": party.tenant_id},
                ).scalars()
                found += [(party.tenant_id, item) for item in tickets if item not in known]
    return found


def left_by(
    engine: Engine, row: Mapping[str, Any], rows: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Every action behind the slot's ticket: its ledger, its job and the creates the
    simulator logged. ``found`` is False when the database no longer holds the ticket."""
    ticket = row.get("ticket_id")
    if ticket:
        tickets = [(party.tenant_id, str(ticket)) for party in tenant_parties().values()]
    else:
        tickets = _unclaimed(engine, rows)
    found, actions = False, []
    for tenant, name in tickets:
        try:
            facts = read_case_facts(engine, tenant, name)  # type: ignore[arg-type]
        except LookupError:
            continue
        found = True
        ledgers = {item["action_id"]: item["status"] for item in facts.ledgers}
        jobs = {item["action_id"]: item["state"] for item in facts.jobs}
        kinds = {item["action_id"]: item["action_type"] for item in facts.proposals}
        for action, kind in sorted(kinds.items()):
            actions.append(
                {
                    "action": kind,
                    "ledger": ledgers.get(action),
                    "job": jobs.get(action),
                    "creates": sum(1 for item in facts.creates if item["action_id"] == action),
                    "operations": sorted(
                        str(item["status"])
                        for item in facts.operations
                        if item["action_id"] == action
                    ),
                }
            )
    return {
        "found": found,
        "actions": actions,
        "uncertain": sum(1 for item in actions if item["ledger"] in UNCERTAIN),
    }


def query_left(row: Mapping[str, Any], rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """``left_by`` on the pytest database, read-only and under its lock."""
    try:
        with hold_test_database():
            engine = oracle_engine(pytest_database_settings())
            try:
                return left_by(engine, row, rows)
            finally:
                engine.dispose()
    except (SQLAlchemyError, RuntimeError) as exc:
        raise s1.StageRefused(
            f"what the slot left cannot be queried ({type(exc).__name__}): Postgres must be up "
            "and nothing else may hold the test database"
        ) from exc


# ---- recording a review ---------------------------------------------------------------

Query = Callable[[Mapping[str, Any], Iterable[Mapping[str, Any]]], dict[str, Any]]


def review(
    results: Path,
    rows: list[Mapping[str, Any]],
    p95_micros: int | None,
    ledger: Mapping[str, Any],
    *,
    slot: int,
    reason: str,
    query: Query | None = None,
) -> dict[str, Any]:
    """Record the owner's review of one open stop. It says nothing about how the run did."""
    if any(row["status"] == "started" for row in rows):
        raise s1.StageRefused(
            "a slot is recorded as started: if the stage is not running, start it again once, "
            "and it records that slot as interrupted"
        )
    reviews = load(results, rows, ledger)
    entries = list(ledger.get("entries") or [])
    known = {row["execution"] for row in rows if row.get("execution")}
    attempts = [*entries, *(ledger.get("refusals") or [])]
    if any(item.get("case_execution") not in known for item in attempts):
        raise s1.StageRefused(
            "the stage stopped for good: the ledger holds attempts no recorded slot accounts for"
        )
    stops = open_stops(rows, reviews, p95_micros, ledger)
    if not stops:
        raise s1.StageRefused("no stop waits for a review")
    if any(stop.final for stop in stops):
        require_reviewed(stops)
    for path in results.rglob("summary.json"):
        package = json.loads(path.read_text(encoding="utf-8"))
        if (package["checks"].get("canary_scan") or {}).get("slots_with_hits"):
            raise s1.StageRefused("the stage stopped for good: oracle content in saved requests")
    stop = next((item for item in stops if item.slot == slot), None)
    if stop is None:
        waiting = ", ".join(str(item.slot) for item in stops)
        raise s1.StageRefused(f"slot {slot} has no open stop; waiting: {waiting}")
    if not reason.strip():
        raise s1.StageRefused("a review says why the stage may continue")
    raised = None
    if stop.kind == UNKNOWN:
        total = int(ledger["unknown_micros"])
        if _unknown_total(entries) != total:
            raise s1.StageRefused("the ledger's unknown total is not the sum of its attempts")
        raised = {
            "total_micros": total,
            "ledger_attempts": len(entries),
            "limit_micros": total + BASE_MICROS,
        }
    row = next(item for item in rows if int(item["index"]) == slot)
    entry = {
        **{name: row[name] for name in ("arm", "case_id", "repetition", "status")},
        "slot": slot,
        "kind": stop.kind,
        "stop": stop.reason,
        "left": (query or query_left)(row, rows) if stop.kind == SLOT else None,
        "unknown": raised,
        "reason": reason.strip(),
        "reviewed_at": utcnow().isoformat(),
    }
    s1._write_json(results / FILE, [*reviews, entry])
    return entry
