"""The S0 fake adapter: the exact request an arm would send, answered at $0.

ADR 0013 sections 1 and 3: in S0 the fake adapter records the exact request it
would send, with the tool schemas offered and the tools the runner permitted,
and scans it before "dispatch" exactly as the live adapter does. Nothing leaves
the process and no spend ledger is touched; a fake decision (B2, B0 or
plan-once) stands in for the model's reply.
"""

from __future__ import annotations

import json
from typing import Any, cast

from resolveai.agent.leak_guard import LeakGuard
from resolveai.agent.live_models import OpenAILunaProvider
from resolveai.agent.provider import Provider, ProviderAction, RunSnapshot

FAKE_ADAPTER_PREFIX = "fake-adapter+"


class FakeLunaAdapter(OpenAILunaProvider):
    def __init__(
        self,
        inner: Provider,
        *,
        planning: str = "adaptive",
        system: str = "agent",
        guard: LeakGuard | None = None,
        captured: list[dict[str, Any]] | None = None,
    ) -> None:
        # No ledger and no key: this adapter never reaches ``_post``.
        super().__init__(ledger=cast(Any, None), api_key="", planning=planning, system=system)
        self.inner = inner
        self.billable = False
        self.provider_name = "fake"
        self.prompt_version = FAKE_ADAPTER_PREFIX + self.prompt_version
        self.leak_guard = guard
        self.captured = [] if captured is None else captured
        self._current: RunSnapshot | None = None

    def next_action(self, snapshot: RunSnapshot) -> ProviderAction:
        self._current = snapshot
        return super().next_action(snapshot)

    def request_next(self) -> ProviderAction:
        payload = self.request_payload()
        self._before_send(payload)  # records it; a leak raises and the run stops
        if self._current is None:
            raise RuntimeError("the fake adapter has no snapshot")
        action = self.inner.next_action(self._current)
        self.captured[-1]["decision"] = {"route": action.route, "tool": action.tool_name}
        if action.route != "tool":
            self._input.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": action.reason}],
                }
            )
            return action
        self._pending_call_id = f"fake_call_{len(self.captured)}"
        self._input.append(
            {
                "type": "function_call",
                "call_id": self._pending_call_id,
                "name": action.tool_name,
                "arguments": json.dumps(action.arguments, sort_keys=True),
            }
        )
        return action
