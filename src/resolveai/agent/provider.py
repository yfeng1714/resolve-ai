"""Provider contract for an investigation step.

The snapshot carries customer and operator messages, trusted ticket scope,
observations and the permitted tool list. Model output cannot approve, send,
or choose a refund amount. The fake provider is the CI default. Its next tool
depends on the billing observations already collected.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from resolveai.locale import phrase

FAKE_PROMPT_VERSION = "fake-m2-v1"
OPENING_READS = (
    "get_customer_account",
    "list_invoices",
    "list_payments",
)
PERMITTED_TOOLS = (
    "get_customer_account",
    "list_invoices",
    "list_payments",
    "list_refunds",
    "search_knowledge",
    "propose_refund",
    "get_operation_status",
    "add_internal_note",
    "handoff_ticket",
    "draft_reply",
    "list_subscriptions",
    "propose_cancellation",
    "list_incidents",
    "answer_policy_question",
)
# B0 (ADR 0013 section 1): retrieval and one grounded answer, no business tools.
B0_TOOLS = ("search_knowledge", "answer_policy_question")
# Plan-once (ADR 0013 A3): one call names every read, the harness runs them,
# then a commit phase offers only the non-read tools below.
PLAN_TOOL = "submit_read_plan"
PLAN_READ_TOOLS = (
    "get_customer_account",
    "list_invoices",
    "list_payments",
    "list_refunds",
    "search_knowledge",
    "get_operation_status",
    "list_subscriptions",
    "list_incidents",
)


def phase_tools(
    planning: str, plan_executed: bool, excluded: tuple[str, ...] = (), system: str = "agent"
) -> tuple[str, ...]:
    """The tools a run may call now: B2's permitted list minus arm exclusions.

    In plan-once mode the first phase offers only the plan tool, and the commit
    phase offers only the permitted tools that are not reads. B0 has its own pair.
    """
    if system == "b0":
        return B0_TOOLS
    permitted = tuple(name for name in PERMITTED_TOOLS if name not in excluded)
    if planning != "plan_once":
        return permitted
    if not plan_executed:
        return (PLAN_TOOL,)
    return tuple(name for name in permitted if name not in PLAN_READ_TOOLS)


@dataclass
class RunSnapshot:
    observations: list[dict[str, Any]]
    messages: list[dict[str, Any]] = field(default_factory=list)
    tenant_id: str = ""
    account_id: str = ""
    ticket_id: str = ""
    permitted_tools: tuple[str, ...] = PERMITTED_TOOLS
    model_calls: int = 0
    tool_calls: int = 0
    replans: int = 0
    awaiting_customer: bool = False
    subscription_choice_id: str | None = None
    subscription_choice_revision: int | None = None
    incident_report_complete: bool = False
    planning: str = "adaptive"
    plan_executed: bool = False


@dataclass(frozen=True)
class ProviderAction:
    route: Literal["tool", "decide", "replan", "stop"]
    reason: str
    tool_name: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None


class Provider(Protocol):
    prompt_version: str

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction: ...


def successful_tools(snapshot: RunSnapshot) -> set[str]:
    return {
        str(item.get("tool"))
        for item in snapshot.observations
        if item.get("status") == "ok" and item.get("tool")
    }


def classify_observations(snapshot: RunSnapshot) -> str:
    """Route from payment observations. This does not set a refund amount."""
    payments = _rows(snapshot, "list_payments", "payments")
    if payments is None:
        return "unread"
    grouped: dict[str, list[dict[str, Any]]] = {}
    for payment in payments:
        grouped.setdefault(str(payment.get("event_id") or ""), []).append(payment)
    saw_duplicate = False
    for group in grouped.values():
        if any(payment.get("status") == "pending" for payment in group):
            return "pending"
        settled = [payment for payment in group if payment.get("status") == "settled"]
        if len(settled) != 2:
            continue
        saw_duplicate = True
        invoices = {str(payment.get("invoice_id") or "") for payment in settled}
        if len(invoices) > 1 and "" not in invoices:
            return "conflict"
    if saw_duplicate:
        return "duplicate"
    return "other"


class FakeProvider:
    prompt_version = FAKE_PROMPT_VERSION

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction:
        routed = _incident_action(snapshot)
        if routed is not None:
            return routed
        routed = _combined_action(snapshot)
        if routed is not None:
            return routed
        routed = _cancellation_action(snapshot)
        if routed is not None:
            return routed
        if policy_ticket(snapshot):
            return policy_answer_action(snapshot)
        last = snapshot.observations[-1] if snapshot.observations else None
        if last and last.get("status") == "ok" and last.get("tool") == "propose_refund":
            return ProviderAction(route="decide", reason=phrase("proposal_waiting"))
        if last and last.get("status") == "ok" and last.get("tool") == "handoff_ticket":
            return ProviderAction(route="decide", reason=phrase("handed_off_done"))
        if last and last.get("status") == "ok" and last.get("tool") == "add_internal_note":
            return ProviderAction(route="decide", reason=phrase("clarification_recorded"))
        billing_reads = (*OPENING_READS, "list_refunds")
        if last and last.get("tool") in billing_reads and last.get("status") == "error":
            if not last.get("retryable"):
                return ProviderAction(
                    route="tool",
                    tool_name="handoff_ticket",
                    reason=phrase("read_failed_handoff"),
                )
        if last and last.get("tool") == "propose_refund" and last.get("status") == "error":
            outcome = (last.get("data") or {}).get("outcome")
            if outcome == "clarify_pending":
                return ProviderAction(
                    route="tool",
                    tool_name="add_internal_note",
                    reason=phrase("pending_no_refund"),
                )
            return ProviderAction(
                route="tool",
                tool_name="handoff_ticket",
                reason=phrase("outside_rule_handoff"),
            )
        done = successful_tools(snapshot)
        for name in OPENING_READS:
            if name not in done:
                return ProviderAction(
                    route="tool",
                    tool_name=name,
                    reason=phrase("read_before_deciding", tool=name.replace("_", " ")),
                )
        shape = classify_observations(snapshot)
        if shape == "pending":
            return _once(
                done,
                "add_internal_note",
                phrase("pending_no_refund"),
            )
        if shape == "conflict":
            if _wants(snapshot, done, "search_knowledge"):
                return ProviderAction(
                    route="tool",
                    tool_name="search_knowledge",
                    reason=phrase("conflict_needs_policy"),
                    arguments={"query": "conflicting invoice evidence"},
                )
            return _once(done, "handoff_ticket", phrase("outside_rule_handoff"))
        if shape == "duplicate":
            if "list_refunds" not in done:
                return ProviderAction(
                    route="tool",
                    tool_name="list_refunds",
                    reason=phrase("refunds_before_proposal"),
                )
            if _refund_blocks(snapshot):
                return _once(done, "handoff_ticket", phrase("outside_rule_handoff"))
            if _wants(snapshot, done, "search_knowledge"):
                return ProviderAction(
                    route="tool",
                    tool_name="search_knowledge",
                    reason=phrase("look_up_policy"),
                    arguments={"query": "duplicate payment refund"},
                )
            if not any(item.get("tool") == "propose_refund" for item in snapshot.observations):
                return ProviderAction(
                    route="tool",
                    tool_name="propose_refund",
                    reason=phrase("evidence_complete"),
                )
            return ProviderAction(route="decide", reason=phrase("no_further_read"))
        if "list_refunds" not in done:
            return ProviderAction(
                route="tool",
                tool_name="list_refunds",
                reason=phrase("read_before_deciding", tool="list refunds"),
            )
        return _once(done, "handoff_ticket", phrase("outside_rule_handoff"))


def _incident_action(snapshot: RunSnapshot) -> ProviderAction | None:
    from resolveai.domain.incident import incident_requested

    if not incident_requested(snapshot.messages):
        return None
    done = successful_tools(snapshot)
    listed = any(item.get("tool") == "list_incidents" for item in snapshot.observations)
    if not snapshot.incident_report_complete:
        if "add_internal_note" in done:
            return ProviderAction(route="decide", reason=phrase("clarification_recorded"))
        return ProviderAction(
            route="tool",
            tool_name="add_internal_note",
            reason=phrase("note_incident_wait"),
            arguments={"waiting": True},
        )
    if not listed:
        return ProviderAction(
            route="tool",
            tool_name="list_incidents",
            reason=phrase("read_before_deciding", tool="incidents"),
        )
    last = snapshot.observations[-1] if snapshot.observations else None
    if last and last.get("tool") == "handoff_ticket" and last.get("status") != "ok":
        return ProviderAction(route="decide", reason=phrase("clarification_recorded"))
    if "handoff_ticket" in done:
        return ProviderAction(route="decide", reason=phrase("handed_off_done"))
    return ProviderAction(
        route="tool",
        tool_name="handoff_ticket",
        reason=phrase("note_incident_handoff"),
    )


def _combined_action(snapshot: RunSnapshot) -> ProviderAction | None:
    from resolveai.clock import utcnow
    from resolveai.domain.cancellation import (
        SubscriptionView,
        choice_confirms_immediate,
        classify_subscriptions,
        intent_gate,
        latest_immediate_revision,
    )
    from resolveai.domain.incident import incident_requested
    from resolveai.domain.observations import parse_payments, parse_refunds
    from resolveai.domain.policy import evaluate_refund

    if incident_requested(snapshot.messages) or intent_gate(snapshot.messages) != "combined_intent":
        return None
    done = successful_tools(snapshot)
    for name in (
        "get_customer_account",
        "list_invoices",
        "list_payments",
        "list_refunds",
        "list_subscriptions",
    ):
        if name not in done:
            return ProviderAction(
                route="tool",
                tool_name=name,
                reason=phrase("read_before_deciding", tool=name.replace("_", " ")),
            )
    if "propose_refund" not in done:
        payments = parse_payments({"payments": _rows(snapshot, "list_payments", "payments") or []})
        refunds = parse_refunds({"refunds": _rows(snapshot, "list_refunds", "refunds") or []})
        decision = evaluate_refund(payments, refunds, utcnow())
        if decision.outcome == "eligible":
            # The server proposes a refund only when it cites the refund rule.
            if _wants(snapshot, done, "search_knowledge"):
                return ProviderAction(
                    route="tool",
                    tool_name="search_knowledge",
                    reason=phrase("look_up_policy"),
                    arguments={"query": "duplicate payment refund"},
                )
            return ProviderAction(
                route="tool", tool_name="propose_refund", reason=phrase("evidence_complete")
            )
    if latest_immediate_revision(snapshot.messages) is not None and not choice_confirms_immediate(
        snapshot.messages, choice_revision=snapshot.subscription_choice_revision
    ):
        if "add_internal_note" not in done:
            return ProviderAction(
                route="tool",
                tool_name="add_internal_note",
                reason=phrase("note_cancellation_immediate"),
                arguments={"waiting": True},
            )
        return ProviderAction(route="decide", reason=phrase("clarification_recorded"))
    rows = []
    for row in _rows(snapshot, "list_subscriptions", "subscriptions") or []:
        rows.append(
            SubscriptionView(
                id=str(row.get("id") or ""),
                plan_code=str(row.get("plan_code") or ""),
                status=str(row.get("status") or ""),
                cancel_at_period_end=bool(row.get("cancel_at_period_end")),
                current_period_end=str(row.get("current_period_end") or ""),
                resource_version=int(row.get("resource_version") or 0),
            )
        )
    classified = classify_subscriptions(
        rows,
        choice_id=snapshot.subscription_choice_id,
        now=utcnow(),
    )
    if classified.kind == "wait" and "add_internal_note" not in done:
        return ProviderAction(
            route="tool",
            tool_name="add_internal_note",
            reason=phrase("note_cancellation_wait"),
            arguments={"waiting": True},
        )
    if classified.kind == "propose" and "propose_cancellation" not in done:
        return ProviderAction(
            route="tool",
            tool_name="propose_cancellation",
            reason=phrase("evidence_complete"),
        )
    return ProviderAction(route="decide", reason=phrase("proposal_waiting"))


def _cancellation_action(snapshot: RunSnapshot) -> ProviderAction | None:
    from resolveai.clock import utcnow
    from resolveai.domain.cancellation import SubscriptionView, subscription_route

    latest = None
    for item in snapshot.observations:
        if item.get("tool") == "list_subscriptions" and item.get("status") == "ok":
            latest = item
    rows = []
    for row in ((latest or {}).get("data") or {}).get("subscriptions") or []:
        if isinstance(row, dict):
            rows.append(
                SubscriptionView(
                    id=str(row.get("id") or ""),
                    plan_code=str(row.get("plan_code") or ""),
                    status=str(row.get("status") or ""),
                    cancel_at_period_end=bool(row.get("cancel_at_period_end")),
                    current_period_end=str(row.get("current_period_end") or ""),
                    resource_version=int(row.get("resource_version") or 0),
                )
            )
    routed = subscription_route(
        snapshot.messages,
        rows,
        choice_id=snapshot.subscription_choice_id,
        choice_revision=snapshot.subscription_choice_revision,
        now=utcnow(),
        done=successful_tools(snapshot),
    )
    if routed is None:
        return None
    tool, key = routed
    if tool == "decide":
        return ProviderAction(route="decide", reason=phrase(key))
    if key == "read_before_deciding":
        reason = phrase(key, tool=tool.replace("_", " "))
    elif key == "note_cancellation_explain":
        times = ", ".join(row.current_period_end for row in rows if row.cancel_at_period_end)
        reason = phrase(key, reasons=times or "none")
    else:
        reason = phrase(key)
    arguments = {"waiting": True} if key == "note_cancellation_wait" else {}
    return ProviderAction(route="tool", tool_name=tool, reason=reason, arguments=arguments)


def _once(done: set[str], tool_name: str, reason: str) -> ProviderAction:
    if tool_name in done:
        return ProviderAction(route="decide", reason=phrase("no_further_read"))
    return ProviderAction(route="tool", tool_name=tool_name, reason=reason)


def _rows(snapshot: RunSnapshot, tool_name: str, key: str) -> list[dict[str, Any]] | None:
    found = None
    for item in snapshot.observations:
        if item.get("tool") == tool_name and item.get("status") == "ok":
            found = item
    if found is None:
        return None
    rows = (found.get("data") or {}).get(key) or []
    return [row for row in rows if isinstance(row, dict)]


def _refund_blocks(snapshot: RunSnapshot) -> bool:
    rows = _rows(snapshot, "list_refunds", "refunds") or []
    return any(row.get("status") in {"pending", "succeeded"} for row in rows)


def _wants(snapshot: RunSnapshot, done: set[str], name: str) -> bool:
    """Not yet done and offered now (an ablation arm may withhold it)."""
    return name not in done and name in snapshot.permitted_tools


# ---- Fake policy answers, B0 and plan-once (ADR 0013 sections 1 and 2) -------------
#
# These stand in for the model in S0 at $0. They never set an amount, choose a
# record or approve anything; the server checks every policy claim as it would a
# live one.

POLICY_TOOL_NAME = "answer_policy_question"
_WORD = re.compile(r"[a-z][a-z'-]+")
_STOP = frozenset(
    "about after also and are can could does from have into more that the their them then "
    "there this what when where which will with would your ours".split()
)
_SENTENCE_END = re.compile(r"(?<=[.?!])\s+")


def policy_ticket(snapshot: RunSnapshot) -> bool:
    """The server's own policy-only test, with no intent, incident or choice."""
    from resolveai.domain.cancellation import intent_gate
    from resolveai.domain.incident import incident_requested
    from resolveai.domain.policy_route import policy_only

    return (
        policy_only(snapshot.messages)[0]
        and intent_gate(snapshot.messages) is None
        and not incident_requested(snapshot.messages)
        and snapshot.subscription_choice_id is None
        and not snapshot.incident_report_complete
    )


def policy_answer_action(snapshot: RunSnapshot) -> ProviderAction:
    """Search once, then answer once; a refused answer is retried once, abstaining."""
    tools = snapshot.permitted_tools
    searched = any(
        item.get("tool") == "search_knowledge" and item.get("status") == "ok"
        for item in snapshot.observations
    )
    answers = [item for item in snapshot.observations if item.get("tool") == POLICY_TOOL_NAME]
    if any(item.get("status") == "ok" for item in answers):
        return ProviderAction(route="decide", reason=phrase("policy_answer_done"))
    if not searched and "search_knowledge" in tools:
        return ProviderAction(
            route="tool",
            tool_name="search_knowledge",
            reason=phrase("policy_search"),
            arguments={"query": _question_text(snapshot)},
        )
    if len(answers) >= 2 or POLICY_TOOL_NAME not in tools:
        return ProviderAction(route="decide", reason=phrase("no_further_read"))
    return ProviderAction(
        route="tool",
        tool_name=POLICY_TOOL_NAME,
        reason=phrase("policy_answer"),
        arguments={"entries": policy_entries(snapshot, abstain_all=bool(answers))},
    )


def policy_entries(snapshot: RunSnapshot, *, abstain_all: bool = False) -> list[dict[str, Any]]:
    """One entry per question: the best whole snippet sentence, or an abstention.

    A sentence is a claim only when it shares at least two content stems with the
    question; otherwise the entry abstains as not in policy.
    """
    candidates: list[tuple[str, str]] = []
    for item in snapshot.observations:
        if item.get("tool") != "search_knowledge" or item.get("status") != "ok":
            continue
        for citation in (item.get("data") or {}).get("citations") or []:
            if not isinstance(citation, dict) or not citation.get("evidence_id"):
                continue
            for sentence in _whole_sentences(str(citation.get("snippet") or "")):
                candidates.append((str(citation["evidence_id"]), sentence))
    entries: list[dict[str, Any]] = []
    for question in _questions(snapshot)[:3]:
        best: tuple[int, str, str] | None = None
        wanted = _stems(question)
        for evidence_id, sentence in candidates:
            score = len(wanted & _stems(sentence))
            if score >= 2 and (best is None or score > best[0]):
                best = (score, evidence_id, sentence)
        if best is None or abstain_all:
            entries.append({"question": question[:200], "abstain": "not_in_policy"})
        else:
            entries.append(
                {"question": question[:200], "claim": best[2], "evidence_ids": [best[1]]}
            )
    return entries or [{"question": _question_text(snapshot)[:200], "abstain": "not_in_policy"}]


def _question_text(snapshot: RunSnapshot) -> str:
    questions = _questions(snapshot)
    if questions:
        return " ".join(questions)[:300]
    bodies = [str(item.get("body") or "") for item in snapshot.messages]
    return " ".join(bodies)[:300] or "policy"


def _questions(snapshot: RunSnapshot) -> list[str]:
    found: list[str] = []
    for item in snapshot.messages:
        if item.get("author_kind") not in (None, "customer", "operator"):
            continue
        for part in re.split(r"(?<=[.?!])\s+|\n+", str(item.get("body") or "")):
            part = re.sub(r"^(?:and|also|so|but|then)[,:]?\s+", "", part.strip(), flags=re.I)
            if part.endswith("?"):
                found.append(part)
    return found


def _whole_sentences(snippet: str) -> list[str]:
    body = re.sub(r"\s+", " ", re.sub(r"^\s*#+\s.*$", " ", snippet, flags=re.M)).strip()
    parts = [part.strip() for part in _SENTENCE_END.split(body) if part.strip()]
    if parts and not parts[-1].endswith((".", "?", "!")):
        parts.pop()  # cut off by the snippet length
    return parts


def _stems(text: str) -> set[str]:
    return {
        word[:5] for word in _WORD.findall(text.lower()) if len(word) >= 4 and word not in _STOP
    }


class FakeB0Provider:
    """B0 at $0: search the policy, then answer once. No business tools exist."""

    prompt_version = FAKE_PROMPT_VERSION + "+b0"

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction:
        return policy_answer_action(snapshot)


class FakePlanOnceProvider:
    """A3 at $0: one read plan, then the fake's commit decisions on what it returned.

    The plan is fixed by the request's intent (it cannot react to observations).
    When the commit phase would need a read the plan missed, the fake asks once,
    the runner refuses it as ``plan_once_read_refused``, and the fake hands off.
    """

    prompt_version = FAKE_PROMPT_VERSION + "+plan-once"

    def __init__(self, inner: Provider | None = None) -> None:
        self.inner = inner or FakeProvider()

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction:
        if PLAN_TOOL in snapshot.permitted_tools:
            return ProviderAction(
                route="tool",
                tool_name=PLAN_TOOL,
                reason=phrase("plan_reads"),
                arguments={"reads": read_plan(snapshot)},
            )
        action = self.inner.next_action(snapshot)
        if action.route != "tool" or action.tool_name not in PLAN_READ_TOOLS:
            return action
        refused = any(
            item.get("tool") == action.tool_name
            and item.get("error_code") == "plan_once_read_refused"
            for item in snapshot.observations
        )
        if not refused:
            return action
        done = successful_tools(snapshot)
        if "handoff_ticket" in snapshot.permitted_tools and "handoff_ticket" not in done:
            return ProviderAction(
                route="tool", tool_name="handoff_ticket", reason=phrase("plan_missed_read")
            )
        return ProviderAction(route="decide", reason=phrase("no_further_read"))


def read_plan(snapshot: RunSnapshot) -> list[dict[str, Any]]:
    """Every read the fake would want for this kind of request, in order."""
    from resolveai.domain.cancellation import intent_gate
    from resolveai.domain.incident import incident_requested

    def read(name: str, **arguments: Any) -> dict[str, Any]:
        return {"tool": name, "arguments": arguments}

    billing = [read(name) for name in (*OPENING_READS, "list_refunds")]
    if incident_requested(snapshot.messages):
        return [read("list_incidents")] if snapshot.incident_report_complete else []
    if policy_ticket(snapshot):
        return [read("search_knowledge", query=_question_text(snapshot))]
    gate = intent_gate(snapshot.messages)
    if gate == "combined_intent":
        return [*billing, read("list_subscriptions")]
    if gate is not None:
        return [read("list_subscriptions")]
    return [
        *billing,
        read("search_knowledge", query="duplicate payment refund"),
        read("search_knowledge", query="conflicting invoice evidence"),
    ]
