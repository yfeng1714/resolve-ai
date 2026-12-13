"""Aggregate spend for authorized live stages. One file, one request at a time.

The ledger reserves every billable attempt before it is sent. Besides the stage
cap it can enforce three narrower scopes from ADR 0013: attempts per
investigation, investigations per ticket, and cumulative spend per ticket.
Unknown usage counts at its full reservation in every scope.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from resolveai.agent.pricing import PILOT_CAP_MICROS
from resolveai.settings import LiveModelBlocked


class BudgetCeiling(LiveModelBlocked):
    """The next reservation would pass the authorized total, or a settled call overran."""

    code = "budget_ceiling"


class ScopeLimit(LiveModelBlocked):
    """A ticket or investigation scope would be exceeded. No call was sent."""

    code = "budget_exhausted"


class UnknownUsageLimit(LiveModelBlocked):
    """Usage the stage cannot settle is above its limit. No call was sent."""

    code = "unknown_usage_limit"


@dataclass
class Reservation:
    request_id: str
    reserved_micros: int


class SpendLedger:
    def __init__(
        self,
        path: Path,
        cap_micros: int = PILOT_CAP_MICROS,
        *,
        ticket_cap_micros: int | None = None,
        attempts_per_investigation: int | None = None,
        investigations_per_ticket: int | None = None,
        unknown_limit_micros: int | None = None,
    ) -> None:
        self.path = path
        # A stage stops once its unknown usage exceeds this (ADR 0013 section 9). It is
        # checked before every reservation, so neither a retry nor the next turn of the
        # same execution is sent past it.
        self.unknown_limit_micros = unknown_limit_micros
        self.cap_micros = cap_micros
        self.ticket_cap_micros = ticket_cap_micros
        self.attempts_per_investigation = attempts_per_investigation
        self.investigations_per_ticket = investigations_per_ticket
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = path.with_suffix(".lock")
        # The empty ledger is written under the lock that guards reservations. Two
        # participants starting together must not overwrite each other's spend.
        with self._lock():
            if self.path.exists():
                self._read()
            elif self._started_path.exists():
                raise LiveModelBlocked("The spend ledger for this stage is missing")
            else:
                self._write(
                    {"settled_micros": 0, "unknown_micros": 0, "breached": False, "entries": []}
                )
                self._started_path.touch()

    @property
    def _started_path(self) -> Path:
        """Left beside the ledger, so a deleted ledger is not mistaken for a new stage."""
        return self.path.with_name(self.path.name + ".started")

    def total_micros(self) -> int:
        with self._lock():
            state = self._read()
        return int(state["settled_micros"]) + int(state["unknown_micros"])

    def reserve(
        self,
        *,
        provider: str,
        model: str,
        reserved_micros: int,
        ticket: str | None = None,
        investigation: str | None = None,
        case_execution: str | None = None,
    ) -> Reservation:
        if reserved_micros <= 0:
            raise LiveModelBlocked("A live request needs a positive cost reservation")
        with self._lock():
            state = self._read()
            used = int(state["settled_micros"]) + int(state["unknown_micros"])
            scope = _scope(ticket, case_execution)
            try:
                if state.get("breached"):
                    raise BudgetCeiling(
                        "A previous request settled above its reservation. No call was sent."
                    )
                if used + reserved_micros > self.cap_micros:
                    raise BudgetCeiling(
                        "The next request would exceed the spending ceiling. No call was sent."
                    )
                limit = self.unknown_limit_micros
                if limit is not None and int(state["unknown_micros"]) > limit:
                    raise UnknownUsageLimit(
                        "Unknown usage is above the stage limit. No call was sent."
                    )
                self._check_scopes(state["entries"], reserved_micros, scope, investigation)
            except LiveModelBlocked as exc:
                # A refusal is evidence too: the stage stops on a cap refusal (ADR 0013
                # section 9), and S1 reports each scope refusal with its execution.
                state.setdefault("refusals", []).append(
                    {
                        "code": getattr(exc, "code", "live_model_blocked"),
                        "reason": str(exc),
                        "reserved_micros": reserved_micros,
                        "ticket": ticket,
                        "investigation": investigation,
                        "case_execution": case_execution,
                    }
                )
                self._write(state)
                raise
            request_id = uuid4().hex
            state["unknown_micros"] = int(state["unknown_micros"]) + reserved_micros
            state["entries"].append(
                {
                    "request_id": request_id,
                    "provider": provider,
                    "model": model,
                    "reserved_micros": reserved_micros,
                    "status": "unknown",
                    "actual_micros": None,
                    "estimated": None,
                    "usage": {},
                    "ticket": ticket,
                    "investigation": investigation,
                    "case_execution": case_execution,
                }
            )
            self._write(state)
        return Reservation(request_id=request_id, reserved_micros=reserved_micros)

    def reconcile(
        self,
        request_id: str,
        *,
        actual_micros: int | None,
        estimated: bool | None,
        usage: dict,
        over_reservation: bool = False,
    ) -> None:
        with self._lock():
            state = self._read()
            entry = next(
                (item for item in state["entries"] if item["request_id"] == request_id),
                None,
            )
            if entry is None:
                raise LiveModelBlocked(
                    "Spend ledger is missing a reservation that was already made"
                )
            reserved = int(entry["reserved_micros"])
            if entry["status"] == "settled":
                return
            state["unknown_micros"] = int(state["unknown_micros"]) - reserved
            if actual_micros is None:
                state["unknown_micros"] = int(state["unknown_micros"]) + reserved
                entry["status"] = "unknown"
                entry["estimated"] = True
            else:
                settled = int(actual_micros)
                state["settled_micros"] = int(state["settled_micros"]) + settled
                entry["status"] = "settled"
                entry["actual_micros"] = settled
                entry["estimated"] = bool(estimated)
                if settled > reserved or over_reservation:
                    state["breached"] = True
                    entry["over_reservation"] = True
            entry["usage"] = usage
            self._write(state)

    def _check_scopes(
        self,
        entries: list[dict],
        reserved_micros: int,
        scope: tuple[str, str] | None,
        investigation: str | None,
    ) -> None:
        if investigation is not None and self.attempts_per_investigation is not None:
            attempts = sum(1 for item in entries if item.get("investigation") == investigation)
            if attempts >= self.attempts_per_investigation:
                raise ScopeLimit(
                    "This investigation has used its billable attempts. No call was sent."
                )
        if scope is None:
            return
        on_ticket = [
            item
            for item in entries
            if _scope(item.get("ticket"), item.get("case_execution")) == scope
        ]
        if self.investigations_per_ticket is not None and investigation is not None:
            seen = {item.get("investigation") for item in on_ticket}
            if investigation not in seen and len(seen) >= self.investigations_per_ticket:
                raise ScopeLimit(
                    "This ticket has used its model-calling investigations. No call was sent."
                )
        if self.ticket_cap_micros is not None:
            spent = sum(_charged(item) for item in on_ticket)
            if spent + reserved_micros > self.ticket_cap_micros:
                raise ScopeLimit(
                    "The next request would exceed this ticket's spending limit. No call was sent."
                )

    def record_refusal(
        self,
        *,
        code: str,
        reason: str,
        reserved_micros: int = 0,
        input_bound: int | None = None,
        ticket: str | None = None,
        investigation: str | None = None,
        case_execution: str | None = None,
    ) -> None:
        """Record a request the sender blocked before reserving: nothing was sent."""
        with self._lock():
            state = self._read()
            refusal: dict[str, object] = {
                "code": code,
                "reason": reason,
                "reserved_micros": reserved_micros,
                "ticket": ticket,
                "investigation": investigation,
                "case_execution": case_execution,
            }
            if input_bound is not None:
                refusal["input_bound"] = input_bound
            state.setdefault("refusals", []).append(refusal)
            self._write(state)

    def summary(self) -> dict:
        with self._lock():
            state = self._read()
        return {
            "cap_micros": self.cap_micros,
            "ticket_cap_micros": self.ticket_cap_micros,
            "attempts_per_investigation": self.attempts_per_investigation,
            "investigations_per_ticket": self.investigations_per_ticket,
            "unknown_limit_micros": self.unknown_limit_micros,
            "settled_micros": int(state["settled_micros"]),
            "unknown_micros": int(state["unknown_micros"]),
            "breached": bool(state.get("breached")),
            "entries": list(state["entries"]),
            "refusals": list(state.get("refusals") or []),
        }

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._lock_path.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    def _read(self) -> dict:
        if not self.path.exists():
            raise LiveModelBlocked("The spend ledger for this stage is missing")
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, state: dict) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)


def _scope(ticket: str | None, case_execution: str | None) -> tuple[str, str] | None:
    """A seeded case execution is one scope. Outside the harness the ticket is."""
    if case_execution is not None:
        return ("case_execution", case_execution)
    return None if ticket is None else ("ticket", ticket)


def _charged(entry: dict) -> int:
    """Settled spend, or the full reservation while usage is unknown."""
    if entry.get("status") == "settled" and entry.get("actual_micros") is not None:
        return int(entry["actual_micros"])
    return int(entry.get("reserved_micros") or 0)
