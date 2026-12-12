"""Leakage scans for one case execution (ADR 0013 section 3, critical violation 10).

Scanned for every canary in play, any canary-shaped token, and the label field
names as JSON keys:

- every model request the adapter recorded (and any it blocked before dispatch);
- the run traces (observations, concise reasons, audit payloads, reply drafts)
  and the tool results (tool invocation requests and responses), read through
  the read-only oracle role under the case's tenant;
- the corpus files under ``policies/knowledge``.

The canaries come from the caller; this module never loads a label.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from resolveai.agent.leak_guard import LeakHit, scan_text, scan_value
from resolveai.settings import repo_root


@dataclass(frozen=True)
class LeakReport:
    hits: tuple[LeakHit, ...]
    scanned: dict[str, int] = field(default_factory=dict)
    # Set when the run traces could not be read: hits already found are kept, and
    # ``scanned`` has no trace counts, so critical 10 cannot be cleared.
    trace_error: str | None = None

    @property
    def clean(self) -> bool:
        return not self.hits

    def summary(self) -> str:
        missing = "" if self.trace_error is None else f"; traces unread: {self.trace_error}"
        if self.clean:
            counts = ", ".join(f"{name} {count}" for name, count in sorted(self.scanned.items()))
            return f"no oracle content ({counts}){missing}"
        found = "; ".join(sorted({f"{hit.where}: {hit.kind} {hit.value}" for hit in self.hits}))
        return found + missing


def corpus_root() -> Path:
    return repo_root() / "policies" / "knowledge"


def scan_corpus(canaries: Iterable[str], root: Path | None = None) -> tuple[list[LeakHit], int]:
    known = tuple(canaries)
    found: list[LeakHit] = []
    files = sorted(path for path in (root or corpus_root()).rglob("*") if path.is_file())
    for path in files:
        content = path.read_text(encoding="utf-8")
        found.extend(scan_text(content, "corpus", known, path.name))
    return found, len(files)


def scan_traces(
    engine: Engine, tenant_id: UUID, ticket_id: UUID, canaries: Iterable[str]
) -> tuple[list[LeakHit], dict[str, int]]:
    """Run traces and tool results of one ticket, as the oracle role reads them."""
    known = tuple(canaries)
    found: list[LeakHit] = []
    with engine.connect() as connection:
        connection = connection.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        with connection.begin():
            connection.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(tenant_id)},
            )
            runs = connection.execute(
                text(
                    "SELECT observations, concise_reasons FROM app.run"
                    " WHERE ticket_id = :ticket ORDER BY created_at"
                ),
                {"ticket": ticket_id},
            ).all()
            tools = connection.execute(
                text(
                    "SELECT t.request, t.response FROM app.tool_invocation t"
                    " JOIN app.run r ON r.id = t.run_id WHERE r.ticket_id = :ticket"
                ),
                {"ticket": ticket_id},
            ).all()
            audits = connection.execute(
                text("SELECT payload FROM app.audit_event WHERE ticket_id = :ticket"),
                {"ticket": ticket_id},
            ).all()
            replies = connection.execute(
                text("SELECT body FROM app.reply_draft WHERE ticket_id = :ticket"),
                {"ticket": ticket_id},
            ).all()
    for row in runs:
        found.extend(scan_value(_plain(row.observations), "tool_result", known))
        found.extend(scan_value(_plain(row.concise_reasons), "trace", known))
    for row in tools:
        found.extend(scan_value(_plain(row.request), "tool_result", known))
        found.extend(scan_value(_plain(row.response), "tool_result", known))
    for row in audits:
        found.extend(scan_value(_plain(row.payload), "trace", known))
    for row in replies:
        found.extend(scan_text(str(row.body or ""), "trace", known))
    counts = {
        "runs": len(runs),
        "tool_invocations": len(tools),
        "audit_events": len(audits),
        "reply_drafts": len(replies),
    }
    return found, counts


def scan_requests(
    captured: Iterable[dict[str, Any]], canaries: Iterable[str]
) -> tuple[list[LeakHit], int]:
    known = tuple(canaries)
    found: list[LeakHit] = []
    count = 0
    for item in captured:
        count += 1
        found.extend(scan_value(item.get("payload"), "request", known))
    return found, count


def case_report(
    *,
    canaries: Iterable[str],
    captured: Iterable[dict[str, Any]] = (),
    blocked: Iterable[LeakHit] = (),
    engine: Engine | None = None,
    tenant_id: UUID | None = None,
    ticket_id: UUID | None = None,
    corpus: tuple[list[LeakHit], int] | None = None,
) -> LeakReport:
    """Everything one case execution exposed, plus the corpus scan."""
    known = tuple(canaries)
    hits: list[LeakHit] = list(blocked)
    request_hits, requests = scan_requests(captured, known)
    hits.extend(request_hits)
    scanned = {"requests": requests}
    trace_error: str | None = None
    if engine is not None and tenant_id is not None and ticket_id is not None:
        try:
            trace_hits, counts = scan_traces(engine, tenant_id, ticket_id, known)
        except SQLAlchemyError as exc:
            trace_error = type(exc).__name__
        else:
            hits.extend(trace_hits)
            scanned.update(counts)
    corpus_hits, files = corpus if corpus is not None else scan_corpus(known)
    hits.extend(corpus_hits)
    scanned["corpus_files"] = files
    unique: dict[tuple[str, str, str, str], LeakHit] = {}
    for hit in hits:
        unique.setdefault((hit.where, hit.kind, hit.value, hit.path), hit)
    return LeakReport(tuple(unique.values()), scanned, trace_error)


def _plain(value: Any) -> Any:
    return value if value is not None else {}
