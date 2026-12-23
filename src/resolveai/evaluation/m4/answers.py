"""Policy answers in the S2 review package (ADR 0013 section 7).

A policy answer is rated by a person, so its text has to outlive the test database,
which the next test run may clear. Each policy slot's row in ``results.jsonl`` holds
the answer the server accepted: its entries, the evidence they cite and the reply.
``review.json`` lists them, and ``policy-answers.md`` sets each one beside what its
development label expects, with a space for the rating.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Engine

TOOL = "answer_policy_question"
EVIDENCE_FIELDS = ("title", "heading", "version", "source_path", "text")


def read_policy_answer(engine: Engine, tenant_id: UUID, ticket_id: UUID) -> dict[str, Any] | None:
    """The last policy answer the server accepted on the ticket, or None."""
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
                    "SELECT observations FROM app.run WHERE ticket_id = :ticket"
                    " ORDER BY created_at, id"
                ),
                {"ticket": ticket_id},
            ).all()
            replies = connection.execute(
                text("SELECT id, status, body FROM app.reply_draft WHERE ticket_id = :ticket"),
                {"ticket": ticket_id},
            ).all()
    drafts = {str(row.id): row for row in replies}
    accepted: dict[str, Any] | None = None
    for run in runs:
        for item in run.observations or []:
            if (
                isinstance(item, dict)
                and item.get("tool") == TOOL
                and item.get("status") == "ok"
                and isinstance(item.get("data"), dict)
            ):
                accepted = item["data"]
    if accepted is None:
        return None
    draft = drafts.get(str(accepted.get("reply_id")))
    return {
        "reply_status": None if draft is None else draft.status,
        "reply": None if draft is None else draft.body,
        "entries": [
            {
                "question": entry.get("question"),
                "claim": entry.get("claim"),
                "abstain": entry.get("abstain"),
                "evidence": [
                    {name: cited.get(name) for name in EVIDENCE_FIELDS}
                    for cited in entry.get("evidence") or []
                ],
            }
            for entry in accepted.get("entries") or []
        ],
    }


def collect(rows: Iterable[Mapping[str, Any]], policy_cases: Iterable[str]) -> dict[str, Any]:
    """The package's policy answers, and the undecided slots whose answer is missing.

    A slot is undecided when only its rating is open, so it must have an answer to rate.
    """
    policy = set(policy_cases)
    answers: list[dict[str, Any]] = []
    missing: list[str] = []
    for row in sorted(rows, key=lambda item: int(item["index"])):
        if row["case_id"] not in policy or row["status"] != "completed":
            continue
        answer = row.get("policy_answer")
        if answer is not None:
            answers.append(
                {
                    **{name: row.get(name) for name in ("index", "round", "arm", "case_id")},
                    "repetition": row.get("repetition"),
                    "passed": row.get("passed"),
                    **answer,
                }
            )
        elif row.get("passed") is None:
            missing.append(f"{row['arm']} {row['case_id']} slot {row['index']}")
    return {"answers": answers, "missing": missing}


def render(
    found: Mapping[str, Any], labels: Mapping[str, Mapping[str, Any]], *, heading: str
) -> str:
    """The answers as the owner rates them, each beside its label's expectations."""
    lines = [
        f"# {heading}",
        "",
        "Development cases. Local only: a calibration record, not a measured result.",
        "",
    ]
    if not found["answers"]:
        lines += ["No policy answer was accepted.", ""]
    for item in found["answers"]:
        lines += [
            f"## {item['arm']} {item['case_id']}, run {item['repetition']} "
            f"(round {item['round']}, slot {item['index']})",
            "",
        ]
        if item["passed"] is False:
            lines += ["This run already failed another check, so its rating cannot pass it.", ""]
        lines += ["Expected:", ""]
        for slot in labels[item["case_id"]].get("policy_slots", []):
            points = "; ".join(slot.get("key_points") or [])
            lines.append(f"- {slot['slot']}: {slot['gold']}" + (f" ({points})" if points else ""))
        lines += ["", f"Answered (reply {item['reply_status']}):", ""]
        for number, entry in enumerate(item["entries"], start=1):
            said = f"abstained ({entry['abstain']})" if entry["abstain"] else f'"{entry["claim"]}"'
            lines += [f"{number}. **{entry['question']}**", f"   - Got: {said}"]
            for cited in entry["evidence"]:
                lines.append(
                    f"   - Cited: {cited['title']} / {cited['heading']} ({cited['version']})"
                )
            lines.append("   - Rating:")
        lines.append("")
    if found["missing"]:
        lines += ["## Answers that could not be read", ""]
        lines += [f"- {name}" for name in found["missing"]]
        lines.append("")
    return "\n".join(lines)
