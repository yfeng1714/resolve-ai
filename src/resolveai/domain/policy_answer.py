"""Shape and text rules for a grounded policy answer. Pure, no database.

The hard boundary is the quote rule: every sentence of a claim must be a whole
sentence copied from the policy text it cites. A claim therefore cannot say
anything about one customer's account, or anything else the policy does not say.

The lexical rules run first, as a second layer. They refuse statements ADR 0013
keeps on the record-backed paths (amounts, eligibility, account status) even when
the policy text itself contains them, such as a refund cap. They are not complete
on their own; the quote rule is what makes the boundary hold.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from uuid import UUID

ABSTAIN_REASONS = ("not_in_policy", "conflicting", "account_specific")
MAX_ENTRIES = 6
MAX_EVIDENCE = 3
MAX_CLAIM = 400
MAX_QUESTION = 200

_KEYS = {"question", "claim", "evidence_ids", "abstain"}
_PUNCTUATION = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
# English corpus and English filters, so other scripts are refused rather than unfiltered.
_PLAIN = re.compile(r"[\x20-\x7e]+")
_MARKUP = re.compile(r"[<>\[\]{}|\\`*_#~^@]|https?:|www\.|\b[a-z0-9-]+\.(?:com|net|org|io|test)\b")
_UNIT = r"(?:business |calendar |working )?(?:minute|hour|day|week|month|year)"
_AMOUNT = re.compile(
    r"[$%]|\b(?:usd|eur|gbp|dollars?|cents?|euros?|pounds?|bucks?|percent)\b"
    r"|\b\d[\d,]*\.\d{2}\b"
    r"|\b(?:refund|charge|pay|paid|owe|fee|cost|price|credit|discount)\w*\b[^.;]{0,40}?"
    rf"\b\d[\d,]*(?![\d,])(?!\s*-?\s*{_UNIT})"
)
_ELIGIBILITY = re.compile(
    r"\b(?:in)?eligib|\bqualif|\bentitl"
    r"|\byou (?:will|shall|would|should|can|may|are going to|are able to|'ll)\b[^.;]{0,30}"
    r"\b(?:get|receive|be (?:refunded|credited|reimbursed|compensated)|expect)\b"
    r"|\byou'll (?:get|receive|be refunded|be credited)\b"
    r"|\bwe(?:'ll|'ve| will| have| are| can| did| already)\b[^.;]{0,30}"
    r"\b(?:refund|cancel|credit|reimburs|compensat|approv|process|schedul|grant|issu)"
)
_THINGS = (
    r"(?:account|subscription|plan|invoice|payment|charge|refund|card|order|cancellation"
    r"|request|ticket|balance|billing)"
)
_STATE = r"(?:is|are|was|were|has|have|had|isn't|wasn't|hasn't|remains?|shows?)"
_ACCOUNT = re.compile(
    rf"\b(?:your|this|the customer's) (?:\w+ ){{0,2}}{_THINGS}s? "
    rf"(?:currently |already |now |still |just )?{_STATE}\b"
    r"|\byou (?:were|owe|owed|paid|have been|had been|subscribed)\b"
    r"|\byou are (?:currently|already|now|still|on|subscribed|signed)\b"
    r"|\byou've been\b|\byour (?:current )?balance\b"
    r"|\binv-?\d+|\b[0-9a-f]{8}-[0-9a-f]{4}-"
)


_HEADING_LINE = re.compile(r"^\s*#+\s.*$", re.MULTILINE)
_SENTENCE_END = re.compile(r"(?<=[.?!])\s+")


def _sentences(text: str) -> list[str]:
    body = re.sub(r"\s+", " ", normalized(_HEADING_LINE.sub(" ", text))).strip()
    return [part.strip() for part in _SENTENCE_END.split(body) if part.strip()]


def quote_sources(claim: str, sources: list[str]) -> list[set[int]] | None:
    """For each sentence of the claim, the indexes of the sources that contain it.

    None when the claim is empty or any sentence is not a whole sentence of some
    source. Comparison folds Unicode compatibility forms, curly quotes and
    whitespace, and is otherwise exact, including case. A part of a sentence is not
    enough, because dropping a clause can reverse what a policy sentence means.
    """
    per_source = [set(_sentences(text)) for text in sources]
    parts = _sentences(claim)
    if not parts:
        return None
    mapping = [{index for index, found in enumerate(per_source) if part in found} for part in parts]
    return None if any(not indexes for indexes in mapping) else mapping


def quoted(claim: str, sources: list[str]) -> bool:
    return quote_sources(claim, sources) is not None


def quote_error(claim: str, sources: list[str]) -> str | None:
    """Every sentence must be quoted, and every cited source must supply one.

    The second rule keeps an unrelated passage from riding along on a valid quote,
    so each attachment is evidence for at least one sentence of the claim.
    """
    mapping = quote_sources(claim, sources)
    if mapping is None:
        return "claim_not_quoted"
    used = set().union(*mapping)
    return None if used == set(range(len(sources))) else "citation_not_used"


@dataclass(frozen=True)
class Entry:
    question: str
    claim: str | None
    evidence_ids: tuple[str, ...]
    abstain: str | None


def normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).translate(_PUNCTUATION).strip()


def text_error(value: str, *, customer_label: str = "") -> str | None:
    """Why a claim may not be put in front of a customer, or None."""
    if not _PLAIN.fullmatch(value) or not re.search(r"[A-Za-z]{2}", value):
        return "unsupported_text"
    text = re.sub(r"\s+", " ", value).lower()
    if _MARKUP.search(text):
        return "unsupported_text"
    if _AMOUNT.search(text):
        return "amount_not_allowed"
    if _ELIGIBILITY.search(text):
        return "eligibility_not_allowed"
    if _ACCOUNT.search(text):
        return "account_status_not_allowed"
    label = re.sub(r"\s+", " ", normalized(customer_label)).lower()
    if label and label in text:
        return "account_status_not_allowed"
    return None


def parse_entries(raw: Any) -> tuple[list[Entry], list[dict[str, Any]]]:
    """Strict parse. Any problem refuses the whole call, so nothing is dropped silently."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ENTRIES:
        return [], [{"index": None, "error_code": "malformed_entries"}]
    entries: list[Entry] = []
    errors: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        entry = _parse(item)
        if entry is None:
            errors.append({"index": index, "error_code": "malformed_entry"})
        else:
            entries.append(entry)
    return entries, errors


def _parse(item: Any) -> Entry | None:
    if not isinstance(item, dict) or set(item) - _KEYS:
        return None
    question = item.get("question")
    if not isinstance(question, str) or not 1 <= len(normalized(question)) <= MAX_QUESTION:
        return None
    if "abstain" in item:
        if "claim" in item or "evidence_ids" in item or item["abstain"] not in ABSTAIN_REASONS:
            return None
        return Entry(normalized(question), None, (), item["abstain"])
    claim, ids = item.get("claim"), item.get("evidence_ids")
    if not isinstance(claim, str) or not 1 <= len(normalized(claim)) <= MAX_CLAIM:
        return None
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_EVIDENCE:
        return None
    try:
        canonical = tuple(str(UUID(value)) for value in ids)
    except (ValueError, AttributeError, TypeError):
        return None
    if len(set(canonical)) != len(canonical):
        return None
    return Entry(normalized(question), normalized(claim), canonical, None)
