"""Grounded policy answers: a drafted reply that a human must still review.

The model supplies claims and evidence ids. The server decides whether the
ticket is only a policy question, whether each id came from this run's own search
and is still current for the support role, and whether the text stays off the
record-backed paths.

A policy draft is identified by its own row: its send identity starts with
`policy-reply:`. That identity, not the tool record, decides that a draft must be
checked. The tool record is its binding, and it must be complete: the reply is
rendered again from the recorded entries and must match the draft byte for byte.
A missing or damaged binding refuses the send. The check runs under the ticket lock.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from resolveai.db.models import ActionLedger, Proposal, ReplyDraft, Run, Ticket, ToolInvocation
from resolveai.domain.cancellation import intent_gate
from resolveai.domain.hashing import body_hash
from resolveai.domain.policy_answer import (
    ABSTAIN_REASONS,
    MAX_CLAIM,
    MAX_ENTRIES,
    MAX_EVIDENCE,
    MAX_QUESTION,
    Entry,
    parse_entries,
    quote_error,
    text_error,
)
from resolveai.domain.policy_route import policy_only
from resolveai.domain.replies import policy_reply
from resolveai.errors import APIError
from resolveai.locale import LOCALES, get_locale, push_locale, reset_locale
from resolveai.retrieval.corpus import get_evidence
from resolveai.services.input import latest_input_revision
from resolveai.services.replies import upsert_reply_draft
from resolveai.services.tenancy import require_bound_account

TOOL = "answer_policy_question"
IDENTITY = "policy-reply"
# The reply goes to a customer, so approver-only text is never acceptable evidence.
EVIDENCE_ROLE = "support"
_OPEN_RUNS = ("analyzing", "gathering_evidence")


class AnswerRefused(Exception):
    def __init__(self, code: str, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.errors = errors or []


def create_policy_answer(
    session: Session,
    *,
    actor: Any,
    ticket: Ticket,
    run: Run,
    messages: list[dict[str, Any]],
    raw_entries: Any,
) -> dict[str, Any]:
    """Draft the reply and return the data that binds it. The caller records it."""
    _require_policy_scope(session, ticket, run, messages)
    entries, errors = parse_entries(raw_entries)
    if errors:
        raise AnswerRefused("invalid_policy_answer", errors)
    offered = _offered_evidence(run)
    resolved: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        code, evidence = _check_entry(session, actor, ticket, entry, offered)
        if code is not None:
            errors.append({"index": index, "error_code": code})
        resolved.append(_entry_view(entry, evidence))
    if errors:
        raise AnswerRefused("invalid_policy_answer", errors)
    body = policy_reply(customer_name=ticket.customer_label, entries=resolved)
    draft = upsert_reply_draft(
        session,
        ticket=ticket,
        run=run,
        body=body,
        actor_user_id=actor.user_id,
        kind="policy_answer",
        identity=IDENTITY,
    )
    run.state = "awaiting_reply_review"
    ticket.status = "awaiting_reply"
    session.flush()
    return {
        "reply_id": str(draft.id),
        "body_hash": draft.body_hash,
        "input_revision": run.message_revision,
        "locale": get_locale(),
        "entries": resolved,
    }


def _require_policy_scope(
    session: Session, ticket: Ticket, run: Run, messages: list[dict[str, Any]]
) -> None:
    from resolveai.services.cancellation import current_choice
    from resolveai.services.incident import current_report

    if run.state not in _OPEN_RUNS:
        raise AnswerRefused("run_concluded")
    routed, reason = policy_only(messages)
    if (
        not routed
        or intent_gate(messages) is not None
        or current_report(session, ticket.id) is not None
        or current_choice(session, ticket.id) is not None
    ):
        raise AnswerRefused("not_a_policy_question", [{"index": None, "error_code": reason}])
    proposals = session.scalars(select(Proposal).where(Proposal.ticket_id == ticket.id)).all()
    live = any(row.run_id == run.id or row.status in {"open", "approved"} for row in proposals)
    if proposals and not live:
        live = (
            session.scalar(
                select(ActionLedger.id).where(
                    ActionLedger.proposal_id.in_([row.id for row in proposals]),
                    ActionLedger.status.in_(("pending", "unknown")),
                )
            )
            is not None
        )
    waiting = session.scalar(
        select(ReplyDraft.id).where(ReplyDraft.ticket_id == ticket.id, ReplyDraft.status == "draft")
    )
    if live or waiting is not None:
        raise AnswerRefused("action_in_progress")
    try:
        require_bound_account(session, ticket)
    except APIError as exc:
        raise AnswerRefused(exc.error_code) from exc


def _offered_evidence(run: Run) -> set[str]:
    """Evidence ids this run's own successful searches returned.

    Stored observations are data, so anything that is not the expected shape is
    skipped rather than trusted; a citation it would have offered is then simply
    not offered, and the provenance check refuses it.
    """
    found: set[str] = set()
    observations = run.observations if isinstance(run.observations, list) else []
    for item in observations:
        if not isinstance(item, dict) or item.get("tool") != "search_knowledge":
            continue
        data = item.get("data")
        if item.get("status") != "ok" or not isinstance(data, dict):
            continue
        rows = data.get("citations")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("evidence_id"), str):
                found.add(row["evidence_id"])
    return found


def _check_entry(
    session: Session, actor: Any, ticket: Ticket, entry: Entry, offered: set[str]
) -> tuple[str | None, list[dict[str, str]]]:
    if entry.claim is None:
        return None, []
    code = text_error(entry.claim, customer_label=ticket.customer_label)
    if code is not None:
        return code, []
    evidence: list[dict[str, str]] = []
    for evidence_id in entry.evidence_ids:
        if evidence_id not in offered:
            return "evidence_not_from_this_run", []
        row = _current_evidence(session, actor.tenant_id, evidence_id)
        if row is None:
            return "evidence_not_current", []
        evidence.append(row)
    quote = quote_error(entry.claim, [row["text"] for row in evidence])
    if quote is not None:
        return quote, []
    return None, evidence


def _current_evidence(session: Session, tenant_id: UUID, evidence_id: str) -> dict[str, str] | None:
    row = get_evidence(
        session, tenant_id=tenant_id, role=EVIDENCE_ROLE, evidence_id=UUID(evidence_id)
    )
    if row is None:
        return None
    body = str(row["body"])
    return {
        "evidence_id": evidence_id,
        "title": row["title"],
        "version": row["version"],
        "source_path": row["source_path"],
        "heading": row["heading"],
        "text": body,
        "content_hash": hashlib.sha256(
            "\n".join((row["source_path"], row["version"], row["heading"], body)).encode()
        ).hexdigest(),
    }


def _entry_view(entry: Entry, evidence: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "question": entry.question,
        "claim": entry.claim,
        "abstain": entry.abstain,
        "evidence": evidence,
    }


def is_policy_draft(draft: ReplyDraft) -> bool:
    return draft.send_action_id.startswith(f"{IDENTITY}:")


def policy_bindings(session: Session, run_id: UUID) -> list[dict[str, Any] | None]:
    """The recorded answer data for a run; None for a record that is not an object.

    Every stored response is checked for shape before it is read, so a damaged
    record becomes a refusal, never an exception.
    """
    rows = session.scalars(
        select(ToolInvocation)
        .where(
            ToolInvocation.run_id == run_id,
            ToolInvocation.tool_name == TOOL,
            ToolInvocation.status == "ok",
        )
        .order_by(ToolInvocation.observed_at, ToolInvocation.id)
    ).all()
    found: list[dict[str, Any] | None] = []
    for row in rows:
        response = row.response
        data = response.get("data") if isinstance(response, dict) else None
        found.append(data if isinstance(data, dict) else None)
    return found


_EVIDENCE_FIELDS = ("evidence_id", "title", "version", "source_path", "heading", "text")
_EVIDENCE_KEYS = {*_EVIDENCE_FIELDS, "content_hash"}
_ENTRY_KEYS = {"question", "claim", "abstain", "evidence"}


def _canonical_id(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _well_formed(entry: Any) -> bool:
    """Strict shape of one recorded entry. Extra or missing keys are a problem."""
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        return False
    question, claim = entry["question"], entry["claim"]
    abstain, evidence = entry["abstain"], entry["evidence"]
    if not isinstance(question, str) or not 1 <= len(question) <= MAX_QUESTION:
        return False
    if not isinstance(evidence, list):
        return False
    if claim is None:
        return abstain in ABSTAIN_REASONS and evidence == []
    if abstain is not None or not isinstance(claim, str) or not 1 <= len(claim) <= MAX_CLAIM:
        return False
    if not 1 <= len(evidence) <= MAX_EVIDENCE:
        return False
    for item in evidence:
        if not isinstance(item, dict) or set(item) != _EVIDENCE_KEYS:
            return False
        if not all(isinstance(item[name], str) for name in _EVIDENCE_KEYS):
            return False
        if not _canonical_id(item["evidence_id"]):
            return False
    ids = [item["evidence_id"] for item in evidence]
    return len(set(ids)) == len(ids)


def _recorded_problem(binding: dict[str, Any], draft: ReplyDraft, customer_name: str) -> str | None:
    """Is the record well formed, and does it render this draft's actual body?"""
    if binding.get("reply_id") != str(draft.id):
        return "binding_mismatch"
    entries, locale = binding.get("entries"), binding.get("locale")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
        return "binding_malformed"
    if locale not in LOCALES or not all(_well_formed(entry) for entry in entries):
        return "binding_malformed"
    token = push_locale(locale)
    try:
        rendered = policy_reply(customer_name=customer_name, entries=entries)
    finally:
        reset_locale(token)
    # The persisted body is what gets sent, so the body itself is compared, and a
    # record that disagrees with its own draft in any field is treated as corrupt.
    if (
        rendered != draft.body
        or body_hash(draft.body) != draft.body_hash
        or binding.get("body_hash") != draft.body_hash
    ):
        return "body_mismatch"
    return None


def _evidence_problem(
    session: Session, ticket: Ticket, run: Run, entries: list[dict[str, Any]]
) -> str | None:
    """Recheck every cited passage as it is now, and every claim against it."""
    offered = _offered_evidence(run)
    for entry in entries:
        if entry["claim"] is None:
            continue
        current = []
        for cited in entry["evidence"]:
            if cited["evidence_id"] not in offered:
                return "evidence_not_from_this_run"
            row = _current_evidence(session, ticket.tenant_id, cited["evidence_id"])
            # The reviewer sees the recorded copy, so every displayed field must match.
            if row is None or row != cited:
                return "evidence_changed"
            current.append(row["text"])
        if text_error(entry["claim"], customer_label=ticket.customer_label) is not None:
            return "claim_not_allowed"
        if quote_error(entry["claim"], current) is not None:
            return "claim_not_quoted"
    return None


def validated_review(
    session: Session, ticket: Ticket, run: Run, draft: ReplyDraft
) -> tuple[str | None, list[dict[str, Any]]]:
    """(problem, entries): the one snapshot that was checked, or the reason it failed.

    Shared by the send path and the reviewer view. The view renders exactly the
    entries returned here, read once, so it never shows something it did not check.
    """
    bindings = policy_bindings(session, run.id)
    if not bindings:
        return "binding_missing", []
    if len(bindings) != 1:
        return "binding_duplicated", []
    binding = bindings[0]
    if binding is None:
        return "binding_malformed", []
    problem = _recorded_problem(binding, draft, ticket.customer_label)
    if problem is not None:
        return problem, []
    entries = binding["entries"]
    if draft.status != "draft":
        return None, entries
    if run.state != "awaiting_reply_review":
        return "run_not_waiting", []
    revision = latest_input_revision(session, ticket.id)
    if binding.get("input_revision") != revision or run.message_revision != revision:
        return "input_changed", []
    problem = _evidence_problem(session, ticket, run, entries)
    return (problem, []) if problem is not None else (None, entries)


def review_problem(session: Session, ticket: Ticket, run: Run, draft: ReplyDraft) -> str | None:
    return validated_review(session, ticket, run, draft)[0]


def lock_policy_reply(session: Session, reply_id: UUID, *, sending: bool) -> bool:
    """Lock ticket, run, then draft. True when the draft is a policy answer.

    The draft's own send identity decides this, so losing or damaging the tool
    record makes the send fail rather than turning it into an ordinary reply.
    """
    located = session.execute(
        select(ReplyDraft.ticket_id, ReplyDraft.run_id, ReplyDraft.send_action_id).where(
            ReplyDraft.id == reply_id
        )
    ).one_or_none()
    if located is None or not located.send_action_id.startswith(f"{IDENTITY}:"):
        return False
    ticket = session.scalar(
        select(Ticket)
        .where(Ticket.id == located.ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    run = session.scalar(
        select(Run)
        .where(Run.id == located.run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    draft = session.scalar(
        select(ReplyDraft)
        .where(ReplyDraft.id == reply_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ticket is None or run is None or draft is None:
        raise APIError(404, "not_found", "Reply draft was not found")
    if not sending or draft.status == "sent":
        return True
    if draft.status != "draft" or review_problem(session, ticket, run, draft) is not None:
        raise APIError(409, "stale_proposal", "The policy reply is not current")
    return True


def invalidate_policy_reply(session: Session, ticket: Ticket) -> None:
    """Supersede an unsent policy reply when the customer or operator writes again.

    Keyed on the drafts' own identity, so it does not depend on the tool record.
    """
    current = latest_input_revision(session, ticket.id)
    drafts = session.scalars(
        select(ReplyDraft).where(
            ReplyDraft.ticket_id == ticket.id,
            ReplyDraft.status == "draft",
            ReplyDraft.send_action_id.startswith(f"{IDENTITY}:"),
        )
    ).all()
    for draft in drafts:
        run = session.get(Run, draft.run_id)
        if run is not None and run.message_revision == current:
            continue
        draft.status = "superseded"
        ticket.status = "open"
        if run is not None and run.state == "awaiting_reply_review":
            run.state = "cancelled"
            run.error_code = "input_changed"


def policy_view(session: Session, draft: ReplyDraft) -> dict[str, Any] | None:
    """What the reviewer sees beside the draft: every claim with the text it cites.

    The same check as the send path runs first. If it fails, no recorded evidence
    is shown, only the reason, so a damaged record cannot mislead the approver.
    """
    if not is_policy_draft(draft):
        return None
    ticket = session.get(Ticket, draft.ticket_id)
    run = session.get(Run, draft.run_id)
    if ticket is None or run is None:
        return {"entries": [], "problem": "binding_missing"}
    problem, entries = validated_review(session, ticket, run, draft)
    return {"entries": entries, "problem": problem}
