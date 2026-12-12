"""List prices for the live pilots and M4 stages. Amounts are integer USD micros per 1M tokens."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# $1 = 1_000_000 micros. Rates are micros per 1,000,000 tokens.
LUNA_INPUT = 100_000  # $0.10
LUNA_CACHED_INPUT = 10_000  # $0.01
LUNA_OUTPUT = 500_000  # $0.50
LUNA_LONG_INPUT = 200_000  # $0.20, prompts at or above 272k
LUNA_LONG_OUTPUT = 750_000  # $0.75
LUNA_LONG_THRESHOLD = 272_000
# Cache writes are total rates, not surcharges (prompt-caching guide, checked 2026-11-25).
LUNA_CACHE_WRITE_30M = 125_000  # $0.125, 1.25x input, prompt_cache_options.ttl = "30m"
LUNA_CACHE_WRITE_12H = 250_000  # $0.25, 2.5x input, ttl = "12h"
LUNA_CACHE_TTL = "30m"
CACHE_WRITE_RATES = {"30m": LUNA_CACHE_WRITE_30M, "12h": LUNA_CACHE_WRITE_12H}

# DeepSeek V4.1 Flash off-peak, from the official pricing page on 2026-10-17.
FLASH_OFFPEAK_MISS = 150_000  # $0.15
FLASH_OFFPEAK_HIT = 3_000  # $0.003
FLASH_OFFPEAK_OUTPUT = 600_000  # $0.60

PILOT_CAP_MICROS = 2_000_000
MAX_OUTPUT_TOKENS = 2048
INPUT_TOKEN_LIMIT = 24_000
# Byte fallback in the BPE tokenizers used by these APIs is one token per unknown
# byte. Role and tool wrappers are not inside the JSON body, so they are added here.
PROTOCOL_OVERHEAD_TOKENS = 64
PER_ITEM_OVERHEAD_TOKENS = 16
# DeepSeek bills the request it accepts. The margin covers the 45s timeout plus clock drift.
DISPATCH_MARGIN = timedelta(seconds=90)


def tokens_cost(tokens: int, micros_per_million: int) -> int:
    if tokens <= 0:
        return 0
    return (tokens * micros_per_million + 1_000_000 - 1) // 1_000_000


def input_token_bound(payload: str, item_count: int) -> int:
    """Upper bound on billable input tokens for the exact payload about to be sent.

    `len(payload) / 3` can undercount. UTF-8 byte length does not, for a tokenizer
    that falls back to one token per unknown byte. Item overhead covers protocol
    framing that the provider adds around messages and tools.
    """
    items = item_count if item_count > 0 else 1
    body = len(payload.encode("utf-8"))
    framing = PROTOCOL_OVERHEAD_TOKENS + PER_ITEM_OVERHEAD_TOKENS * items
    return body + framing


@dataclass(frozen=True)
class PricedUsage:
    micros: int
    estimated: bool
    detail: dict[str, int]


def luna_reservation(input_tokens: int, cache_ttl: str = LUNA_CACHE_TTL) -> int:
    """Price every input token at the highest input-side rate: a cache write.

    `cache_ttl` names the write rate to reserve at. S1 reserves at the 12-hour
    rate until a live response shows the 30-minute pin is honoured (ADR 0013).
    """
    if cache_ttl not in CACHE_WRITE_RATES:
        raise ValueError("cache_ttl must be 30m or 12h")
    long_context = input_tokens >= LUNA_LONG_THRESHOLD
    output_rate = LUNA_LONG_OUTPUT if long_context else LUNA_OUTPUT
    write_rate = CACHE_WRITE_RATES[cache_ttl] * (2 if long_context else 1)
    return tokens_cost(input_tokens, write_rate) + tokens_cost(MAX_OUTPUT_TOKENS, output_rate)


def flash_reservation(input_tokens: int) -> int:
    return tokens_cost(input_tokens, FLASH_OFFPEAK_MISS) + tokens_cost(
        MAX_OUTPUT_TOKENS, FLASH_OFFPEAK_OUTPUT
    )


def _is_count(value: object) -> bool:
    """A reported token count. `True` is an int in Python, and is not a count."""
    return type(value) is int and value >= 0


def luna_usage_gaps(usage: object) -> list[str]:
    """Name every field that stops this usage from being settled.

    An absent cache field is not a zero: a write that was never reported would
    be settled at the ordinary rate. Every count must be present and valid. The
    one allowed absence is the TTL breakdown, because a verified write total can
    still be priced at the higher rate.
    """
    if not isinstance(usage, dict):
        return ["usage"]
    gaps = [name for name in ("input_tokens", "output_tokens") if not _is_count(usage.get(name))]
    if "output_tokens_details" in usage:
        reasoning = usage["output_tokens_details"]
        if not isinstance(reasoning, dict) or (
            "reasoning_tokens" in reasoning and not _is_count(reasoning["reasoning_tokens"])
        ):
            gaps.append("output_tokens_details.reasoning_tokens")
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        return [*gaps, "input_tokens_details"]
    prefix = "input_tokens_details."
    counted = ("cached_tokens", "cache_write_tokens")
    gaps += [prefix + name for name in counted if not _is_count(details.get(name))]
    if "cache_write_tokens_details" in details:
        parts = details["cache_write_tokens_details"]
        ttls = ("ttl_30m_tokens", "ttl_12h_tokens")
        if not isinstance(parts, dict) or not all(_is_count(parts.get(name)) for name in ttls):
            gaps.append(prefix + "cache_write_tokens_details")
        elif not gaps and sum(parts[name] for name in ttls) != details["cache_write_tokens"]:
            gaps.append(prefix + "cache_write_tokens_details")
    if not gaps and sum(details[name] for name in counted) > usage["input_tokens"]:
        gaps.append("input_tokens_details")
    return gaps


def cache_ttl_evidence(usage: object) -> str:
    """What one response shows about the pinned lifetime.

    `no_write` is an explicit zero. It is valid usage, but nothing was written,
    so it is not evidence that the 30-minute pin was honoured.
    """
    if luna_usage_gaps(usage):
        return "unverified"
    parts = usage["input_tokens_details"].get("cache_write_tokens_details")  # type: ignore[index]
    if parts is None:
        return "unverified"
    if parts["ttl_12h_tokens"]:
        return "mismatch_12h"
    return "verified_30m" if parts["ttl_30m_tokens"] else "no_write"


def cache_lifetime_verdict(entries: list[dict]) -> dict:
    """The S1 go/no-go check on ledger entries. Absence of evidence is a no-go."""
    counts = {"verified_30m": 0, "no_write": 0, "mismatch_12h": 0, "unverified": 0}
    for entry in entries:
        evidence = (entry.get("usage") or {}).get("cache_ttl_evidence")
        counts[evidence if evidence in counts else "unverified"] += 1
    verified = (
        counts["verified_30m"] > 0 and not counts["mismatch_12h"] and not counts["unverified"]
    )
    return {"verified": verified, "counts": counts}


def luna_actual(usage: dict | None) -> PricedUsage | None:
    """Settle one Responses call from reported usage, or None when it is unverifiable.

    Uncached input is `input_tokens - cached_tokens - cache_write_tokens`; the
    guide reports cached reads net of writes. Writes are priced by their TTL
    breakdown. A verified write total without a breakdown is priced at the
    12-hour rate and marked estimated.
    """
    if usage is None or luna_usage_gaps(usage):
        return None
    input_tokens = usage["input_tokens"]
    output_tokens = usage["output_tokens"]
    details = usage["input_tokens_details"]
    cached = details["cached_tokens"]
    written = details["cache_write_tokens"]
    reasoning = (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
    breakdown = details.get("cache_write_tokens_details")
    if breakdown is None:
        written_30m, written_12h = 0, written
    else:
        written_30m, written_12h = breakdown["ttl_30m_tokens"], breakdown["ttl_12h_tokens"]
    long_context = input_tokens >= LUNA_LONG_THRESHOLD
    scale = 2 if long_context else 1
    input_rate = LUNA_LONG_INPUT if long_context else LUNA_INPUT
    output_rate = LUNA_LONG_OUTPUT if long_context else LUNA_OUTPUT
    cached_rate = LUNA_CACHED_INPUT * scale
    uncached = input_tokens - cached - written
    # Responses usage counts reasoning tokens inside output_tokens.
    billed_output = output_tokens if reasoning <= output_tokens else output_tokens + reasoning
    micros = (
        tokens_cost(uncached, input_rate)
        + tokens_cost(cached, cached_rate)
        + tokens_cost(written_30m, LUNA_CACHE_WRITE_30M * scale)
        + tokens_cost(written_12h, LUNA_CACHE_WRITE_12H * scale)
        + tokens_cost(billed_output, output_rate)
    )
    known = {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "input_tokens_details",
        "output_tokens_details",
    }
    estimated = (
        bool(set(usage) - known)
        or reasoning > output_tokens
        or (written > 0 and not isinstance(breakdown, dict))
    )
    return PricedUsage(
        micros=micros,
        estimated=estimated,
        detail={
            "input_tokens": input_tokens,
            "uncached_input_tokens": uncached,
            "cached_input_tokens": cached,
            "cache_write_tokens": written,
            "cache_write_30m_tokens": written_30m,
            "cache_write_12h_tokens": written_12h,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning,
        },
    )


def flash_actual(usage: dict | None) -> PricedUsage | None:
    if not usage:
        return None
    hit = usage.get("prompt_cache_hit_tokens")
    miss = usage.get("prompt_cache_miss_tokens")
    output_tokens = usage.get("completion_tokens")
    if output_tokens is None:
        return None
    if int(output_tokens) < 0:
        return None
    estimated = False
    if hit is None or miss is None:
        prompt = usage.get("prompt_tokens")
        if prompt is None:
            return None
        hit = 0
        miss = int(prompt)
        estimated = True
    if int(hit) < 0 or int(miss) < 0:
        return None
    completion_details = usage.get("completion_tokens_details") or {}
    reasoning = int(completion_details.get("reasoning_tokens") or 0)
    billed_output = int(output_tokens)
    if reasoning > billed_output:
        billed_output += reasoning
        estimated = True
    micros = tokens_cost(int(miss), FLASH_OFFPEAK_MISS) + tokens_cost(int(hit), FLASH_OFFPEAK_HIT)
    micros += tokens_cost(billed_output, FLASH_OFFPEAK_OUTPUT)
    return PricedUsage(
        micros=micros,
        estimated=estimated,
        detail={
            "cache_hit_tokens": int(hit),
            "cache_miss_tokens": int(miss),
            "output_tokens": int(output_tokens),
            "reasoning_tokens": reasoning,
        },
    )


def deepseek_offpeak(moment: datetime) -> bool:
    """Official peak is 01:00-04:00 and 06:00-10:00 UTC, weekdays.

    Weekends are off-peak. DeepSeek also treats a weekday Chinese public holiday
    as off-peak. This clock has no holiday calendar, so those weekday hours stay
    paused instead of being billed at the peak rate.
    """
    if moment.tzinfo is None:
        raise ValueError("off-peak checks require a timezone-aware timestamp")
    utc = moment.astimezone(UTC)
    if utc.weekday() >= 5:
        return True
    hour = utc.hour
    minute = utc.minute
    clock = hour * 60 + minute
    peak = (1 * 60 <= clock < 4 * 60) or (6 * 60 <= clock < 10 * 60)
    return not peak


def deepseek_dispatch_allowed(moment: datetime) -> bool:
    """Allow a call only when the timeout window cannot enter peak.

    DeepSeek's published boundary is the time the service accepts the request.
    Checking once before a retry is not enough: a 503 near 01:00 UTC can be
    retried after the peak rate has started. The margin is the 45-second request
    timeout plus allowance for clock drift.
    """
    return deepseek_offpeak(moment) and deepseek_offpeak(moment + DISPATCH_MARGIN)
