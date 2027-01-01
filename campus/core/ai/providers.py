"""Model providers (TR-ARC-08). Only campus.core.ai.gateway calls them.

A provider is any object with a `model` name and a `complete(request)` method that
returns a ModelReply, or raises ProviderNetworkError or ProviderTimeout. Any other
exception is logged as provider_error and handed over to a person, with no retry
(TR-AI-05, TR-AI-06). The gateway uses StubProvider unless the caller passes another
provider.

The gateway calls complete() in a thread of its own and stops waiting when
request.timeout_s runs out, even if complete() goes on (TR-AI-05). So complete() must not
use the database: that thread would get a connection of its own, outside the caller's
organisation transaction. StubProvider uses none.

A request carries only text: there are no tools or functions the model could call, so
a model reply can never change state by itself (TR-AI-08, REQ-GEN-12). Each request
stands alone; no conversation is carried from one task to the next.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

# The stub pretends that every call costs 50 paise, so the daily cost limit (TR-AI-07)
# can be shown in tests and the demo. A real provider reports the real cost.
STUB_COST_PAISE = 50


class ProviderNetworkError(Exception):
    """The provider could not be reached or the connection broke (TR-AI-05: one retry)."""


class ProviderTimeout(Exception):
    """No reply within `request.timeout_s` (TR-AI-05: hand over to a person). Raised by the
    provider, or by the gateway when it stops waiting."""


@dataclass(frozen=True)
class ModelRequest:
    prompt: str  # the rendered prompt: the only text a real model receives
    inputs: Mapping[str, str]  # the same values that are in the prompt (used by the stub)
    timeout_s: float  # time left before the gateway gives up (TR-AI-05)


@dataclass(frozen=True)
class ModelReply:
    text: str  # the raw reply; the gateway validates it as JSON (TR-AI-02)
    input_tokens: int
    output_tokens: int
    cost_paise: int  # TR-DAT-02


class Provider(Protocol):
    model: str

    def complete(self, request: ModelRequest) -> ModelReply: ...


class StubProvider:
    """Deterministic stand-in for a model, the default for tests and the demo (TR-ARC-08).

    It calls no model. It replies with the task's own canned answer for the given inputs
    (AiTask.stub_answer), written as JSON with sorted keys, so the same inputs always
    give the same reply, token counts and cost.
    """

    model = "stub-1"

    def __init__(self, answer: Callable[[Mapping[str, str]], dict[str, Any]]) -> None:
        self.answer = answer

    def complete(self, request: ModelRequest) -> ModelReply:
        text = json.dumps(self.answer(request.inputs), sort_keys=True)
        return ModelReply(
            text=text,
            input_tokens=len(request.prompt.split()),  # words stand in for tokens
            output_tokens=len(text.split()),
            cost_paise=STUB_COST_PAISE,
        )
