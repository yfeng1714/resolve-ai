"""A local stand-in for the Responses API: the S1 rehearsal at $0, with no network.

The rehearsal runs the real live path: the live API app, ``OpenAILunaProvider``,
its pre-dispatch scan and capture, the stage spend ledger with its reservations
and scopes, and settlement from reported usage. Only the sender changes: each
provider gets a function that answers in-process instead of posting to OpenAI.

Decisions come from ``FakeProvider`` on the provider's current snapshot, as in
S0. Usage is synthetic but shaped like a real Responses body, so settlement and
the go/no-go checks run on it: the first request of an investigation writes the
instructions-and-tools prefix to the cache, later requests read it. ``cache``
picks what the stand-in reports about the write lifetime, so a rehearsal can
also show each no-go: ``12h`` (the pin was ignored), ``no_breakdown`` (the
lifetime split is missing), ``no_write`` (nothing was written) and ``omit``
(the cache counts are missing, so usage cannot be settled). ``fail_every``
makes every n-th request a provider error (HTTP 500 with no usage).

Like the live provider with ``store`` off, each answer opens with a reasoning
item carrying encrypted content of about the size S1 observed. The adapter
sends it back on the next turn, so requests grow as they do live, several times
faster in bytes than in reported tokens. ``reasoning=False`` leaves it out.

A B0 provider (``system="b0"``) is answered with ``FakeB0Provider``'s decisions,
so the S2 rehearsal runs B0 on its two tools, and a plan-once provider (A3) with
``FakePlanOnceProvider``'s. The request counter is shared by
every sender and guarded by a lock, because S3 runs five executions at once.
``delay_s`` makes every answer take that long outside the lock, so concurrent
executions overlap inside their model calls; ``most_at_once`` records how many
requests were in flight together.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from resolveai.agent.live_models import RESPONSES_URL
from resolveai.agent.provider import FakeB0Provider, FakePlanOnceProvider, FakeProvider

CACHE_MODES = ("30m", "12h", "no_breakdown", "no_write", "omit")
MAX_DELAY_S = 10.0
OUTPUT_TOKENS = 48
REASONING_TOKENS = 16
# About the size of the encrypted reasoning the live provider returned in S1.
ENCRYPTED_REASONING_CHARS = 3200
STAND_IN_MODEL = "gpt-6-luna"
STAND_IN_KEY = "s1-rehearsal-no-network"


def _tokens(value: Any) -> int:
    return max(1, len(json.dumps(value, default=str)) // 4)


@dataclass
class _Response:
    status_code: int
    body: dict[str, Any]

    def json(self) -> dict[str, Any]:
        return self.body


@dataclass
class ResponsesStandIn:
    cache: str = "30m"
    fail_every: int | None = None
    reasoning: bool = True
    delay_s: float = 0.0
    requests: int = 0
    most_at_once: int = 0
    _at_once: int = field(default=0, repr=False, compare=False)
    payloads: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.cache not in CACHE_MODES:
            raise ValueError(f"cache must be one of {CACHE_MODES}")
        if not 0 <= self.delay_s <= MAX_DELAY_S:
            raise ValueError(f"delay_s must be between 0 and {MAX_DELAY_S}")

    def __call__(self, provider: Any) -> Callable[..., _Response]:
        """A sender for one provider (one investigation)."""
        seen: dict[str, Any] = {"snapshot": None, "written": False}
        original = provider.next_action

        def remember(snapshot: Any) -> Any:
            seen["snapshot"] = snapshot
            return original(snapshot)

        provider.next_action = remember

        def send(url: str, headers: Any = None, json: Any = None, timeout: Any = None):  # noqa: A002
            del timeout
            if url != RESPONSES_URL:
                raise AssertionError(f"the stand-in only answers {RESPONSES_URL}")
            if not str((headers or {}).get("Authorization", "")).startswith("Bearer "):
                raise AssertionError("the request carries no credential header")
            with self._lock:
                self.requests += 1
                number = self.requests
                self.payloads.append(json)
                self._at_once += 1
                self.most_at_once = max(self.most_at_once, self._at_once)
            if self.delay_s:
                time.sleep(self.delay_s)
            with self._lock:
                self._at_once -= 1
            if self.fail_every and number % self.fail_every == 0:
                return _Response(500, {"error": {"message": "stand-in provider error"}})
            action = _decider(provider).next_action(seen["snapshot"])
            output: list[dict[str, Any]] = []
            if self.reasoning:
                output.append(
                    {
                        "type": "reasoning",
                        "id": f"rs_{number}",
                        "summary": [],
                        "content": [],
                        "encrypted_content": _encrypted(number),
                    }
                )
            if action.route == "tool":
                output.append(
                    {
                        "type": "function_call",
                        "name": action.tool_name,
                        "call_id": f"call_{number}",
                        "arguments": _dumps(action.arguments),
                    }
                )
            else:
                output.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": action.reason}],
                    }
                )
            first = not seen["written"]
            seen["written"] = True
            body = {
                "model": STAND_IN_MODEL,
                "output": output,
                "usage": self.usage(json, first=first),
            }
            return _Response(200, body)

        return send

    def usage(self, payload: dict[str, Any], *, first: bool) -> dict[str, Any]:
        total = _tokens(payload)
        prefix = min(total, _tokens({"i": payload.get("instructions"), "t": payload.get("tools")}))
        written = prefix if first and self.cache != "no_write" else 0
        cached = 0 if first else prefix
        details: dict[str, Any] = {"cached_tokens": cached, "cache_write_tokens": written}
        if self.cache in ("30m", "no_write"):
            details["cache_write_tokens_details"] = {"ttl_30m_tokens": written, "ttl_12h_tokens": 0}
        elif self.cache == "12h":
            details["cache_write_tokens_details"] = {"ttl_30m_tokens": 0, "ttl_12h_tokens": written}
        elif self.cache == "omit":
            details = {}
        return {
            "input_tokens": total,
            "output_tokens": OUTPUT_TOKENS,
            "total_tokens": total + OUTPUT_TOKENS,
            "input_tokens_details": details,
            "output_tokens_details": {"reasoning_tokens": REASONING_TOKENS},
        }


def _decider(provider: Any) -> Any:
    if getattr(provider, "system", "") == "b0":
        return FakeB0Provider()
    if getattr(provider, "planning", "") == "plan_once":
        return FakePlanOnceProvider()
    return FakeProvider()


def _encrypted(seed: int) -> str:
    """Opaque, base64-like filler of the observed size; no canary shape."""
    block = f"gAAAAAB{seed:08d}" + "QkFTRTY0LXN0YW5kLWlu" * 4
    return (block * (ENCRYPTED_REASONING_CHARS // len(block) + 1))[:ENCRYPTED_REASONING_CHARS]


def _dumps(value: Any) -> str:
    return json.dumps(value, default=str)
