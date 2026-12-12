"""Reply text is rendered from verified records, not from model prose."""

from typing import Any
from uuid import UUID

from resolveai.domain.money import format_usd
from resolveai.locale import phrase


def confirmed_reply(
    *,
    customer_name: str,
    amount_cents: int,
    operation_id: str,
    payment_id: UUID | str,
    event_id: str,
    invoice_number: str | None,
) -> str:
    invoice = phrase("invoice_clause", invoice_number=invoice_number) if invoice_number else ""
    return phrase(
        "reply_confirmed",
        customer_name=customer_name,
        amount=format_usd(amount_cents),
        invoice=invoice,
        operation_id=operation_id,
        payment_id=payment_id,
        event_id=event_id,
    )


def unknown_reply(*, customer_name: str, amount_cents: int, action_id: str) -> str:
    return phrase(
        "reply_unknown",
        customer_name=customer_name,
        amount=format_usd(amount_cents),
        action_id=action_id,
    )


def rejected_reply(*, customer_name: str) -> str:
    return phrase("reply_rejected", customer_name=customer_name)


def policy_reply(*, customer_name: str, entries: list[dict[str, Any]]) -> str:
    """Cited claims and fixed abstentions only. Model question labels are not rendered."""
    lines = [phrase("policy_reply_open", customer_name=customer_name)]
    for number, entry in enumerate(entries, start=1):
        text = entry["claim"] or phrase(f"policy_abstain.{entry['abstain']}")
        lines.append(phrase("policy_reply_item", number=number, text=text))
    return "".join(lines)
