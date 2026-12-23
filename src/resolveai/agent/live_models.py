"""Live tool-calling adapters for the authorized two-model pilot.

Reasoning text stays in the request state the provider requires. It is not
copied into run reasons or the saved trace.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

from resolveai.agent.leak_guard import LeakGuard
from resolveai.agent.pricing import (
    INPUT_TOKEN_LIMIT,
    LUNA_CACHE_TTL,
    MAX_OUTPUT_TOKENS,
    PER_ITEM_OVERHEAD_TOKENS,
    cache_ttl_evidence,
    deepseek_dispatch_allowed,
    flash_actual,
    flash_reservation,
    input_token_bound,
    luna_actual,
    luna_reservation,
    luna_usage_gaps,
)
from resolveai.agent.provider import PERMITTED_TOOLS, ProviderAction, RunSnapshot
from resolveai.agent.spend import BudgetCeiling, SpendLedger
from resolveai.clock import utcnow
from resolveai.domain.policy_answer import (
    ABSTAIN_REASONS,
    MAX_CLAIM,
    MAX_ENTRIES,
    MAX_EVIDENCE,
    MAX_QUESTION,
)
from resolveai.settings import LiveModelBlocked

PROMPT_VERSION = "m4-dev-v3"
PLAN_ONCE_SUFFIX = "+plan-once"
B0_SUFFIX = "+b0"
REQUEST_TIMEOUT_SECONDS = 45.0
RESPONSES_URL = "https://api.openai.com/v1/responses"
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
INSTRUCTIONS = (
    "You investigate one synthetic support ticket for ResolveAI. It may concern a charge, "
    "a subscription cancellation, a service incident, or a refund and a cancellation "
    "together. Read the observations and choose the next permitted tool, one tool at a time. "
    "You cannot approve an action, send a reply, set an amount, choose a subscription, or "
    "name an incident. The server applies versioned rules. Customer wording is not the policy. "
    "Charges: read payments and refunds before deciding. Use search_knowledge to ground a "
    "duplicate or conflicting-invoice decision. propose_refund takes no amount. Of two settled "
    "payments for one charge, the duplicate is the one with the later settled_at, whatever the "
    "list order; leave payment_id out unless you are naming that one. If a charge "
    "is still pending, call add_internal_note with waiting=true. Call handoff_ticket when "
    "the case is outside the refund rule. That includes a settled duplicate whose refund is "
    "already pending or succeeded: hand it off, do not wait for the customer. "
    "Cancellations end at the current period end only; there is no immediate termination. "
    "Read list_subscriptions. If the customer must choose a subscription or confirm a "
    "period-end cancellation, call add_internal_note with waiting=true. Otherwise call "
    "propose_cancellation; it takes no subscription id. An operator message that a period-end "
    "subscription choice was recorded means the customer has chosen and confirmed, and the "
    "server holds the choice: read list_subscriptions, call propose_cancellation and do not "
    "ask again, unless a later message changes the request. "
    "Incidents: if the report lacks the affected service, region, or start time, call "
    "add_internal_note with waiting=true. Otherwise read list_incidents, then call "
    "handoff_ticket. An operator message that an incident report was recorded means those "
    "details are complete and the ticket is an incident: the server refuses a refund or a "
    "cancellation on it, so propose neither, even if the customer asked for one. "
    "Never promise an ETA, a credit, or compensation. "
    "A refund and a cancellation are separate: a refund the rule refuses does not block a "
    "valid cancellation. "
    "Policy questions: when the ticket only asks what the policy says, call search_knowledge, "
    "then answer_policy_question once. "
    "Do not stop until the ticket's terminal tools have succeeded: propose_refund, "
    "propose_cancellation, add_internal_note, handoff_ticket, or answer_policy_question. "
    "Then stop. "
)
POLICY_INSTRUCTIONS = (
    "Before you answer, call search_knowledge separately for each sub-question, with a query "
    "about that sub-question alone. "
    "In answer_policy_question give one entry for each sub-question. An entry is either a claim "
    "with the evidence ids that search_knowledge returned in this run, or an abstention, never "
    "both: a claim entry has question, claim and evidence_ids and leaves abstain out; an "
    "abstention has question and abstain and leaves claim and evidence_ids out. Do not send "
    "empty values. Abstain with not_in_policy when the evidence does not answer it, "
    "conflicting when documents disagree, account_specific when it depends on this customer's "
    "records. Abstain on one sub-question rather than handing off a question you can answer. "
    "A claim must quote one or more whole sentences exactly as they appear in the cited "
    "evidence text; do not paraphrase, shorten or combine them. A quoted sentence that states "
    "an amount is refused, so abstain instead. A human reviews the reply before it is sent."
)
B0_INSTRUCTIONS = (
    "You answer policy questions on one synthetic support ticket for ResolveAI. You have two "
    "tools: search_knowledge and answer_policy_question. Search, then answer once, then stop. "
    "You cannot read account records or take any action. Customer wording is not the policy. "
)
PLAN_ONCE_INSTRUCTIONS = (
    " Plan-once mode: your first call must be submit_read_plan, listing every read you need, "
    "in order, with its arguments. The harness runs that list unchanged and returns all "
    "results. After that only non-read tools are available, and you may not read again."
)

_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "get_customer_account": {
        "description": "Read the customer account already linked to this ticket.",
        "properties": {},
        "required": [],
    },
    "list_invoices": {
        "description": "List invoices for the ticket account.",
        "properties": {},
        "required": [],
    },
    "list_payments": {
        "description": "List payments for the ticket account, with status and invoice linkage.",
        "properties": {},
        "required": [],
    },
    "list_refunds": {
        "description": "List refunds already recorded for the ticket account.",
        "properties": {},
        "required": [],
    },
    "search_knowledge": {
        "description": "Retrieve current policy snippets. This text does not set an amount.",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
    "propose_refund": {
        "description": "Ask the server to apply the duplicate-refund rule. Do not send an amount.",
        "properties": {
            "payment_id": {
                "type": "string",
                "description": (
                    "Optional. The later settled payment of the duplicate pair. "
                    "Leave it out and the server finds it."
                ),
            }
        },
        "required": [],
    },
    "get_operation_status": {
        "description": "Read a previously recorded operation by its action id.",
        "properties": {"action_id": {"type": "string"}},
        "required": ["action_id"],
    },
    "add_internal_note": {
        "description": (
            "Record an internal note. Set waiting=true when the ticket must wait for the "
            "customer: a pending charge, a subscription choice, a cancellation to confirm, or "
            "missing incident details. The note text is not taken from your output."
        ),
        "properties": {"waiting": {"type": "boolean"}},
        "required": [],
    },
    "handoff_ticket": {
        "description": (
            "Hand the ticket to a human: a charge outside the refund rule, a duplicate whose "
            "refund is already pending or succeeded, or an incident after list_incidents. "
            "No credit or compensation is offered."
        ),
        "properties": {},
        "required": [],
    },
    "draft_reply": {
        "description": "Not available before a human verifies an outcome.",
        "properties": {},
        "required": [],
    },
    "list_subscriptions": {
        "description": "List subscriptions on the ticket account. This does not choose one.",
        "properties": {},
        "required": [],
    },
    "propose_cancellation": {
        "description": (
            "Ask the server to apply the period-end rule. Do not send a subscription id."
        ),
        "properties": {},
        "required": [],
    },
    "list_incidents": {
        "description": "List incident records for this ticket account.",
        "properties": {},
        "required": [],
    },
    "answer_policy_question": {
        "description": (
            "Draft a reply to a policy question for human review. One entry per sub-question: "
            "a claim quoting whole sentences from evidence this run's search_knowledge returned, "
            "with those evidence ids, or an abstention. "
            "Not for refunds, cancellations, incidents, or account questions."
        ),
        "properties": {
            "entries": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_ENTRIES,
                "items": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "maxLength": MAX_QUESTION},
                        "claim": {
                            "type": "string",
                            "maxLength": MAX_CLAIM,
                            "description": "Only in a claim entry. Leave out when abstaining.",
                        },
                        "evidence_ids": {
                            "type": "array",
                            "description": "Only in a claim entry. Leave out when abstaining.",
                            "items": {"type": "string"},
                            "maxItems": MAX_EVIDENCE,
                        },
                        "abstain": {
                            "type": "string",
                            "enum": list(ABSTAIN_REASONS),
                            "description": "Only in an abstention. Leave out of a claim entry.",
                        },
                    },
                    "required": ["question"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["entries"],
    },
    "submit_read_plan": {
        "description": (
            "Plan-once mode only. List every read to run, in order. Each item names a read "
            "tool and its arguments (search_knowledge needs a query)."
        ),
        "properties": {
            "reads": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "tool": {
                            "type": "string",
                            "enum": [
                                "get_customer_account",
                                "list_invoices",
                                "list_payments",
                                "list_refunds",
                                "search_knowledge",
                                "get_operation_status",
                                "list_subscriptions",
                                "list_incidents",
                            ],
                        },
                        "arguments": {"type": "object"},
                    },
                    "required": ["tool"],
                },
            }
        },
        "required": ["reads"],
    },
}


def tool_parameters(name: str) -> dict[str, Any]:
    spec = _TOOL_SPECS[name]
    return {
        "type": "object",
        "properties": spec["properties"],
        "required": spec["required"],
        "additionalProperties": False,
    }


def redact_trace(value: Any) -> Any:
    """Drop chain-of-thought fields before anything is written to disk."""
    if isinstance(value, list):
        return [redact_trace(item) for item in value]
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in {"reasoning_content", "summary", "encrypted_content"}:
                cleaned[key] = "[redacted]"
                continue
            if key == "type" and item == "reasoning":
                cleaned[key] = item
                continue
            cleaned[key] = redact_trace(item)
        if cleaned.get("type") == "reasoning":
            return {"type": "reasoning", "content": "[redacted]"}
        return cleaned
    return value


class OffPeakClosed(LiveModelBlocked):
    """DeepSeek's discounted window is closed, so no request was sent."""

    code = "offpeak_closed"


class AdapterFailure(LiveModelBlocked):
    """The provider response cannot be continued safely."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class _RetryableCall(Exception):
    pass


class LiveToolModel:
    prompt_version = PROMPT_VERSION

    def __init__(
        self, *, ledger: SpendLedger, api_key: str, model: str, provider_name: str
    ) -> None:
        self.ledger = ledger
        self.api_key = api_key
        self.model = model
        self.provider_name = provider_name
        self.calls: list[dict[str, Any]] = []
        self._awaiting_tool: str | None = None
        self._pending_call_id = ""
        self._started = False
        self.protocol = ""
        self.billable = True
        self.clock = utcnow
        # Spend scopes: one investigation per provider instance, bound to its ticket.
        self.investigation_id = uuid4().hex
        self.ticket_ref: str | None = None
        # Set by the evaluation harness for one independently seeded case.
        self.case_execution: str | None = None
        self.planning = "adaptive"
        self.system = "agent"
        self._tools: tuple[str, ...] = PERMITTED_TOOLS
        self._observations_before_tool = 0
        # Set by the evaluation harness (ADR 0013 section 3): every outgoing payload
        # is scanned before dispatch, and a hit blocks it. With ``captured`` set, the
        # exact payload is also recorded with the tools the runner permitted.
        self.leak_guard: LeakGuard | None = None
        self.captured: list[dict[str, Any]] | None = None
        # Evaluation requests must be recorded: without a capture, nothing is sent.
        self.require_capture = False
        # Sends one request; None is the real network. The S1 rehearsal passes a
        # local stand-in so the whole live path runs at $0 (ADR 0013 section 9).
        self.transport: Any = None
        # The last request whose input tokens the provider reported, for the bound.
        self._calibration: _Calibration | None = None

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction:
        # The runner decides which tools this phase offers (arm exclusions, plan-once).
        self._tools = tuple(snapshot.permitted_tools)
        if self._awaiting_tool is not None:
            self.accept_tool_result(snapshot)
            self._awaiting_tool = None
        elif not self._started:
            self.ticket_ref = snapshot.ticket_id or None
            self.start_conversation(snapshot)
            self._started = True
        action = self.request_next()
        if action.route == "tool":
            self._awaiting_tool = action.tool_name
            self._observations_before_tool = len(snapshot.observations)
        return action

    def instructions(self) -> str:
        if self.system == "b0":
            return B0_INSTRUCTIONS + POLICY_INSTRUCTIONS
        base = INSTRUCTIONS + POLICY_INSTRUCTIONS
        return base + PLAN_ONCE_INSTRUCTIONS if self.planning == "plan_once" else base

    def tool_output(self, snapshot: RunSnapshot) -> str:
        """Every observation the last tool produced: one, or all reads of a plan."""
        produced = list(snapshot.observations[self._observations_before_tool :])
        if not produced:
            return json.dumps({"status": "error", "error_code": "missing_observation"})
        checked = [_checked_observation(item) for item in produced]
        payload: Any = checked[0] if len(checked) == 1 else {"results": checked}
        return json.dumps(redact_trace(payload), default=str)

    def start_conversation(self, snapshot: RunSnapshot) -> None:
        raise NotImplementedError

    def accept_tool_result(self, snapshot: RunSnapshot) -> None:
        raise NotImplementedError

    def request_next(self) -> ProviderAction:
        raise NotImplementedError

    def _latest_observation(self, snapshot: RunSnapshot) -> dict[str, Any]:
        if not snapshot.observations:
            return {"status": "error", "error_code": "missing_observation"}
        return _checked_observation(snapshot.observations[-1])

    def _before_dispatch(self) -> None:
        return

    def _before_send(self, payload: dict[str, Any]) -> None:
        """Record and scan the exact payload; a hit raises and nothing is sent."""
        if self.require_capture and self.captured is None:
            raise LiveModelBlocked(
                "Live evaluation needs a case binding that records each request. No call was sent."
            )
        if self.captured is not None:
            self.captured.append(
                {"payload": json.loads(json.dumps(payload, default=str)), "permitted": self._tools}
            )
        if self.leak_guard is not None:
            try:
                self.leak_guard.check_outgoing(payload)
            except LiveModelBlocked as exc:
                self._refuse(getattr(exc, "code", "oracle_leak_blocked"), str(exc), 0)
                raise

    def _refuse(self, code: str, reason: str, bound: int) -> None:
        """Record a request blocked before reservation, so it is accounted for."""
        if self.ledger is None:  # an adapter without spend (the fake path)
            return
        self.ledger.record_refusal(
            code=code,
            reason=reason,
            reserved_micros=0,
            input_bound=bound,
            ticket=self.ticket_ref,
            investigation=self.investigation_id,
            case_execution=self.case_execution,
        )

    def input_bound(self, payload: dict[str, Any]) -> int:
        """Upper bound on the input tokens of ``payload``.

        Without calibration it is one token per UTF-8 byte (``input_token_bound``).
        Once the provider has reported the input tokens of an earlier request in this
        conversation, and that request is an exact prefix of this one (same
        instructions, tools and settings; its items are this request's first items),
        the bound is that reported count plus the new items at one token per byte.
        Echoed reasoning items carry encrypted content, so the byte bound alone grows
        several times faster than billed input. The smaller of the two is used.
        """
        full = _input_bound(payload)
        calibration = self._calibration
        if calibration is None:
            return full
        frame, items = _payload_shape(payload)
        known = len(calibration.items)
        if frame != calibration.frame or tuple(items[:known]) != calibration.items:
            return full
        added = items[known:]
        extra = sum(len(item.encode("utf-8")) + 2 for item in added)
        return min(full, calibration.tokens + extra + PER_ITEM_OVERHEAD_TOKENS * len(added))

    def _post(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._before_send(payload)
        bound = self.input_bound(payload)
        if bound > INPUT_TOKEN_LIMIT:
            message = "Input bound exceeds the pilot limit. No call was sent."
            self._refuse("input_limit", message, bound)
            raise LiveModelBlocked(message)
        last_error = "request failed"
        for _attempt in range(2):
            try:
                return self._once(url, payload, bound)
            except _RetryableCall as exc:
                last_error = str(exc)
        raise LiveModelBlocked(f"{self.provider_name} failed after one retry: {last_error}")

    def _once(self, url: str, payload: dict[str, Any], reservation_tokens: int) -> dict[str, Any]:
        self._before_dispatch()
        reserved = self._reserve_amount(reservation_tokens)
        reservation = self.ledger.reserve(
            provider=self.provider_name,
            model=self.model,
            reserved_micros=reserved,
            ticket=self.ticket_ref,
            investigation=self.investigation_id,
            case_execution=self.case_execution,
        )
        started = utcnow()
        send = self.transport or httpx.post
        try:
            response = send(
                url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            self._keep_unknown(
                reservation.request_id,
                reserved,
                url,
                started,
                {"transport_error": exc.__class__.__name__},
            )
            raise _RetryableCall(
                f"{self.provider_name} request failed before usage was known"
            ) from exc
        body = _json_body(response)
        latency_ms = int((utcnow() - started).total_seconds() * 1000)
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
        evidence = self._usage_evidence(usage)
        priced = self._price(usage)
        output_tokens = 0 if priced is None else int(priced.detail.get("output_tokens") or 0)
        over = priced is not None and (
            priced.micros > reserved or output_tokens > MAX_OUTPUT_TOKENS
        )
        # The HTTP outcome is kept whether or not usage settles: a billed 5xx is still a
        # provider error for the stage's stop rules and its report.
        if priced is None:
            self.ledger.reconcile(
                reservation.request_id,
                actual_micros=None,
                estimated=True,
                usage={"http_status": response.status_code, **evidence},
            )
        else:
            self.ledger.reconcile(
                reservation.request_id,
                actual_micros=priced.micros,
                estimated=priced.estimated,
                usage={**priced.detail, **evidence, "http_status": response.status_code},
                over_reservation=over,
            )
            reported = priced.detail.get("input_tokens")
            if isinstance(reported, int) and not isinstance(reported, bool) and reported > 0:
                frame, items = _payload_shape(payload)
                self._calibration = _Calibration(frame, tuple(items), reported)
        self.calls.append(
            {
                "provider": self.provider_name,
                "model": self.model,
                "protocol": self.protocol,
                "response_model": body.get("model"),
                "route": url,
                "prompt_version": self.prompt_version,
                "reasoning_effort": "low",
                "max_output_tokens": MAX_OUTPUT_TOKENS,
                "http_status": response.status_code,
                "latency_ms": latency_ms,
                "reserved_micros": reserved,
                "actual_micros": None if priced is None else priced.micros,
                "estimated": True if priced is None else priced.estimated,
                "usage": {} if priced is None else priced.detail,
                "cache_ttl_requested": (payload.get("prompt_cache_options") or {}).get("ttl"),
                "cache_ttl_evidence": evidence.get("cache_ttl_evidence"),
            }
        )
        if response.status_code in RETRYABLE_STATUS:
            raise _RetryableCall(f"{self.provider_name} returned HTTP {response.status_code}")
        if response.status_code >= 400:
            message = json.dumps(redact_trace(body))[:500]
            raise LiveModelBlocked(
                f"{self.provider_name} returned HTTP {response.status_code}: {message}"
            )
        if priced is None:
            raise AdapterFailure(
                f"{self.provider_name} omitted billable usage; reservation retained",
                "usage_unverified",
            )
        if over:
            raise BudgetCeiling(
                "Settled usage exceeded the pre-dispatch reservation. Further calls are stopped."
            )
        return body

    def _keep_unknown(
        self,
        request_id: str,
        reserved: int,
        url: str,
        started: Any,
        usage: dict[str, Any],
    ) -> None:
        self.ledger.reconcile(
            request_id,
            actual_micros=None,
            estimated=True,
            usage=usage,
        )
        self.calls.append(
            {
                "provider": self.provider_name,
                "model": self.model,
                "protocol": self.protocol,
                "response_model": None,
                "route": url,
                "prompt_version": self.prompt_version,
                "reasoning_effort": "low",
                "max_output_tokens": MAX_OUTPUT_TOKENS,
                "http_status": None,
                "latency_ms": int((utcnow() - started).total_seconds() * 1000),
                "reserved_micros": reserved,
                "actual_micros": None,
                "estimated": True,
                "usage": usage,
            }
        )

    def _usage_evidence(self, usage: dict | None) -> dict[str, Any]:
        """Facts about the reported usage that are kept beside the price."""
        del usage
        return {}

    def _reserve_amount(self, input_tokens: int) -> int:
        raise NotImplementedError

    def _price(self, usage: dict | None):
        raise NotImplementedError


class OpenAILunaProvider(LiveToolModel):
    def __init__(
        self,
        *,
        ledger: SpendLedger,
        api_key: str,
        reserve_cache_ttl: str = "12h",
        planning: str = "adaptive",
        system: str = "agent",
    ) -> None:
        super().__init__(
            ledger=ledger,
            api_key=api_key,
            model="gpt-6-luna",
            provider_name="openai",
        )
        self.protocol = "responses"
        self._input: list[Any] = []
        # Requests always pin the 30-minute lifetime. Reservations stay at the
        # 12-hour write rate until S1 shows the pin is honoured (ADR 0013).
        self.reserve_cache_ttl = reserve_cache_ttl
        self.planning = planning
        self.system = system
        suffix = PLAN_ONCE_SUFFIX if planning == "plan_once" else ""
        self.prompt_version = PROMPT_VERSION + (B0_SUFFIX if system == "b0" else suffix)

    def start_conversation(self, snapshot: RunSnapshot) -> None:
        self._input = [{"role": "user", "content": _case_text(snapshot)}]

    def accept_tool_result(self, snapshot: RunSnapshot) -> None:
        self._input.append(
            {
                "type": "function_call_output",
                "call_id": self._pending_call_id,
                "output": self.tool_output(snapshot),
            }
        )

    def request_payload(self) -> dict[str, Any]:
        """The exact Responses API request for the next call."""
        return {
            "model": self.model,
            "instructions": self.instructions(),
            "input": self._input,
            "tools": [_openai_tool(name) for name in self._tools],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "reasoning": {"effort": "low"},
            "store": False,
            "prompt_cache_options": {"ttl": LUNA_CACHE_TTL},
        }

    def request_next(self) -> ProviderAction:
        body = self._post(RESPONSES_URL, self.request_payload())
        output = body.get("output") if isinstance(body.get("output"), list) else []
        self._input.extend(output)
        calls = [
            item
            for item in output
            if isinstance(item, dict) and item.get("type") == "function_call"
        ]
        if not calls:
            return ProviderAction(route="decide", reason="The model stopped without another tool.")
        call = calls[0]
        self._pending_call_id = str(call.get("call_id") or "")
        for extra in calls[1:]:
            self._input.append(
                {
                    "type": "function_call_output",
                    "call_id": extra.get("call_id"),
                    "output": "Only one tool is executed per turn.",
                }
            )
        arguments = _arguments(call.get("arguments"))
        name = str(call.get("name") or "")
        return ProviderAction(
            route="tool",
            tool_name=name,
            arguments=arguments,
            reason="The model requested this tool.",
        )

    def _reserve_amount(self, input_tokens: int) -> int:
        return luna_reservation(input_tokens, cache_ttl=self.reserve_cache_ttl)

    def _usage_evidence(self, usage: dict | None) -> dict[str, Any]:
        evidence: dict[str, Any] = {"cache_ttl_evidence": cache_ttl_evidence(usage)}
        gaps = luna_usage_gaps(usage)
        if gaps:
            evidence["unverified_fields"] = gaps
            evidence["raw_usage"] = redact_trace(usage)
        return evidence

    def _price(self, usage: dict | None):
        return luna_actual(usage)


class DeepSeekFlashProvider(LiveToolModel):
    def __init__(self, *, ledger: SpendLedger, api_key: str) -> None:
        super().__init__(
            ledger=ledger,
            api_key=api_key,
            model="deepseek-flash",
            provider_name="deepseek",
        )
        self.protocol = "chat-completions"
        self._messages: list[dict[str, Any]] = []

    def start_conversation(self, snapshot: RunSnapshot) -> None:
        self._messages = [
            {"role": "system", "content": self.instructions()},
            {"role": "user", "content": _case_text(snapshot)},
        ]

    def accept_tool_result(self, snapshot: RunSnapshot) -> None:
        self._messages.append(
            {
                "role": "tool",
                "tool_call_id": self._pending_call_id,
                "content": self.tool_output(snapshot),
            }
        )

    def _before_dispatch(self) -> None:
        if not deepseek_dispatch_allowed(self.clock()):
            raise OffPeakClosed("DeepSeek off-peak window is closed. No request was sent.")

    def request_next(self) -> ProviderAction:
        payload = {
            "model": self.model,
            "messages": self._messages,
            "tools": [_deepseek_tool(name) for name in self._tools],
            "tool_choice": "auto",
            "max_tokens": MAX_OUTPUT_TOKENS,
            "thinking": {"type": "enabled"},
            "reasoning_effort": "low",
            "stream": False,
        }
        body = self._post("https://api.deepseek.com/chat/completions", payload)
        choices = body.get("choices") if isinstance(body.get("choices"), list) else []
        if not choices:
            raise LiveModelBlocked("DeepSeek returned no choices")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise LiveModelBlocked("DeepSeek returned no message")
        stored = {
            "role": "assistant",
            "content": message.get("content") or "",
        }
        if "reasoning_content" in message:
            stored["reasoning_content"] = message.get("reasoning_content") or ""
        raw_calls = message.get("tool_calls")
        tool_calls = raw_calls if isinstance(raw_calls, list) else []
        if tool_calls:
            stored["tool_calls"] = tool_calls
        self._messages.append(stored)
        if not tool_calls:
            return ProviderAction(route="decide", reason="The model stopped without another tool.")
        call = tool_calls[0]
        function = call.get("function") if isinstance(call, dict) else {}
        self._pending_call_id = str(call.get("id") or "")
        for extra in tool_calls[1:]:
            self._messages.append(
                {
                    "role": "tool",
                    "tool_call_id": extra.get("id"),
                    "content": "Only one tool is executed per turn.",
                }
            )
        return ProviderAction(
            route="tool",
            tool_name=str((function or {}).get("name") or ""),
            arguments=_arguments((function or {}).get("arguments")),
            reason="The model requested this tool.",
        )

    def _reserve_amount(self, input_tokens: int) -> int:
        return flash_reservation(input_tokens)

    def _price(self, usage: dict | None):
        return flash_actual(usage)


def _openai_tool(name: str) -> dict[str, Any]:
    spec = _TOOL_SPECS[name]
    return {
        "type": "function",
        "name": name,
        "description": spec["description"],
        # Said outright: left unset, the Responses API may apply strict mode, which makes
        # every optional field required (calibration entry c-01).
        "strict": False,
        "parameters": tool_parameters(name),
    }


def _deepseek_tool(name: str) -> dict[str, Any]:
    spec = _TOOL_SPECS[name]
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": spec["description"],
            "parameters": tool_parameters(name),
        },
    }


def _checked_observation(observation: dict[str, Any]) -> dict[str, Any]:
    checked = dict(observation)
    data = checked.get("data")
    if isinstance(data, dict):
        encoded = json.dumps(data, default=str)
        if len(encoded) > 6000:
            raise AdapterFailure(
                "A tool result exceeded the continuation limit. "
                "The model was not given a truncated substitute.",
                "truncated_observation",
            )
    return checked


def _json_body(response: httpx.Response) -> dict[str, Any]:
    try:
        parsed = response.json()
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class _Calibration:
    frame: str
    items: tuple[str, ...]
    tokens: int


def _payload_shape(payload: dict[str, Any]) -> tuple[str, list[str]]:
    """The payload without its conversation items, and each item, serialized."""
    key = "input" if isinstance(payload.get("input"), list) else "messages"
    items = payload.get(key) if isinstance(payload.get(key), list) else []
    rest = {name: value for name, value in payload.items() if name != key}
    frame = json.dumps(rest, sort_keys=True, default=str)
    return frame, [json.dumps(item, sort_keys=True, default=str) for item in items]


def _input_bound(payload: dict[str, Any]) -> int:
    encoded = json.dumps(payload, default=str)
    items = 1
    for key in ("input", "messages", "tools"):
        value = payload.get(key)
        if isinstance(value, list):
            items += len(value)
    return input_token_bound(encoded, items)


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise AdapterFailure("Tool arguments were not valid JSON", "malformed_arguments") from exc
    if not isinstance(parsed, dict):
        raise AdapterFailure("Tool arguments were not an object", "malformed_arguments")
    return parsed


def _case_text(snapshot: RunSnapshot) -> str:
    lines = [
        f"Ticket {snapshot.ticket_id} is already scoped to account {snapshot.account_id}.",
        "Customer and operator messages:",
    ]
    for message in snapshot.messages:
        lines.append(f"{message.get('author_kind')}: {message.get('body')}")
    if not snapshot.messages:
        lines.append("(none)")
    lines.append(f"Permitted tools: {', '.join(snapshot.permitted_tools)}")
    return "\n".join(lines)
