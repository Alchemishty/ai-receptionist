"""Benchmark-only composition root: owns SDK clients and synthetic demo inputs.

No voice device/STT/TTS credentials or database are needed for Responder measurements.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Literal

import anthropic
import structlog

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.brain.ports.call_context import current_config_version
from receptionist.brain.ports.models import ChatMessage, ModelRole, TextRequest
from receptionist.brain.responder import (
    MAX_OUTPUT_TOKENS,
    RESPONDER_PROMPT_VERSION,
    directive_note,
    system_prefix,
)
from receptionist.core.directives import learn_purpose
from receptionist.core.models import CallerFile
from receptionist.textmode.composition import DEFAULT_MODELS, Settings, demo_owner
from receptionist.voice.harness.responder_benchmark import BenchmarkTarget

RouteChoice = Literal["anthropic", "bedrock", "both"]


def benchmark_request(max_output_tokens: int, prompt_repetitions: int) -> TextRequest:
    if max_output_tokens < 1:
        raise ValueError("max_output_tokens must be positive")
    if prompt_repetitions < 1:
        raise ValueError("prompt_repetitions must be positive")
    owner = demo_owner()
    caller_file = CallerFile(None, "withheld", None, None, (), (), (), owner, False, ())
    # Same public prompt/directive builder as the production Responder. Repetition is an
    # explicitly labelled prompt-size experiment; the production default is exactly once.
    return TextRequest(
        ModelRole.RESPONDER,
        "\n\n".join([system_prefix(owner)] * prompt_repetitions),
        (ChatMessage("user", "Hi, this is Rahul. I need to talk to Aasha."),),
        directive_note(caller_file, learn_purpose(), "en", False),
        max_output_tokens,
        RESPONDER_PROMPT_VERSION,
    )


@asynccontextmanager
async def benchmark_targets(
    route: RouteChoice,
    *,
    settings: Settings | None = None,
    max_output_tokens: int = MAX_OUTPUT_TOKENS,
    prompt_repetitions: int = 1,
) -> AsyncIterator[tuple[BenchmarkTarget, ...]]:
    if route not in ("anthropic", "bedrock", "both"):
        raise ValueError(f"route must be anthropic, bedrock or both, got {route!r}")
    settings = settings or Settings.from_environment()
    request = benchmark_request(max_output_tokens, prompt_repetitions)
    routes = ("anthropic", "bedrock") if route == "both" else (route,)
    keys = {"anthropic": "ANTHROPIC_API_KEY", "bedrock": "AWS_BEARER_TOKEN_BEDROCK"}
    for selected in routes:
        if not os.environ.get(keys[selected], "").strip():
            raise ValueError(f"{keys[selected]}: required non-empty API key is missing")
    token = current_config_version.set("voice-benchmark-1")
    try:
        with structlog.contextvars.bound_contextvars(config_version="voice-benchmark-1"):
            async with AsyncExitStack() as stack:
                targets: list[BenchmarkTarget] = []
                for selected in routes:
                    model_ids = (
                        (settings.models[ModelRole.RESPONDER], "claude-haiku-5-5")
                        if selected == "anthropic"
                        else (
                            settings.bedrock_models[ModelRole.RESPONDER],
                            "anthropic.claude-haiku-5-5",
                        )
                    )
                    for model_id in model_ids:
                        for cache_prefix in (False, True):
                            client: anthropic.AsyncAnthropic | anthropic.AsyncAnthropicBedrock
                            if selected == "anthropic":
                                client = await stack.enter_async_context(
                                    anthropic.AsyncAnthropic(
                                        api_key=os.environ["ANTHROPIC_API_KEY"],
                                        max_retries=0,
                                    )
                                )
                            else:
                                client = await stack.enter_async_context(
                                    anthropic.AsyncAnthropicBedrock(
                                        api_key=os.environ["AWS_BEARER_TOKEN_BEDROCK"],
                                        aws_region=settings.bedrock_region,
                                        max_retries=0,
                                    )
                                )
                            records = InMemoryCallStore()
                            models = {**DEFAULT_MODELS, ModelRole.RESPONDER: model_id}
                            chat = AnthropicChatModel(
                                client, models, records, cache_prefix=cache_prefix
                            )
                            source = settings.bedrock_region if selected == "bedrock" else "direct"
                            label = f"{selected}/{source}/{model_id}/cache-{cache_prefix}"
                            targets.append(
                                BenchmarkTarget(
                                    selected, model_id, label, chat, records, request, cache_prefix
                                )
                            )
                yield tuple(targets)
    finally:
        current_config_version.reset(token)
