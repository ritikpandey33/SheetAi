"""
One JSON object out of the sheet model, with no planner envelope.

`planner.call_gpt` validates the `{explanation, actions}` shape a chat turn
needs. Extraction and rule-writing want a different object each, so they call
this instead. Provider, model and reasoning settings are the planner's — same
env vars — so there is one place to change which model the product uses.
"""
from __future__ import annotations

import os

from openai import AsyncOpenAI

from app.ai.planner import _parse_json_lenient


class LLMError(RuntimeError):
    """The model did not produce a usable JSON object."""


def _client_model_extra() -> tuple[AsyncOpenAI, str, dict]:
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    provider = os.environ.get(
        "SHEET_AI_PROVIDER", "deepseek" if deepseek_key else "openai"
    ).lower()

    if provider == "deepseek":
        if not deepseek_key:
            raise LLMError("SHEET_AI_PROVIDER=deepseek but DEEPSEEK_API_KEY is not set")
        model = os.environ.get("SHEET_AI_MODEL", "deepseek-v4-flash")
        return (
            AsyncOpenAI(api_key=deepseek_key, base_url="https://api.deepseek.com"),
            model,
            # Thinking disabled for the same reason as the planner: under
            # json_object the thinking mode intermittently returns whitespace.
            {"temperature": 0.1, "extra_body": {"thinking": {"type": "disabled"}}},
        )
    if provider == "openai":
        if not openai_key:
            raise LLMError("SHEET_AI_PROVIDER=openai but OPENAI_API_KEY is not set")
        model = os.environ.get("SHEET_AI_MODEL", "gpt-5-mini")
        extra = (
            {"reasoning_effort": os.environ.get("SHEET_AI_REASONING", "minimal")}
            if model.startswith("gpt-5") else {"temperature": 0.1}
        )
        return AsyncOpenAI(api_key=openai_key), model, extra
    raise LLMError(f"Unknown SHEET_AI_PROVIDER: {provider!r}")


async def call_json(messages: list[dict]) -> dict:
    """Ask for a JSON object; retry once without JSON mode if the first try
    is empty or unparseable (the planner's recovery chain, minus the envelope)."""
    client, model, extra = _client_model_extra()
    last = "empty response"
    for attempt in range(2):
        json_mode = attempt == 0
        msgs = messages if json_mode else messages + [{
            "role": "system",
            "content": "Your previous response was empty or not valid JSON. "
                       "Answer again with ONLY the JSON object, nothing else.",
        }]
        response = await client.chat.completions.create(
            model=model,
            messages=msgs,
            **({"response_format": {"type": "json_object"}} if json_mode else {}),
            **extra,
        )
        raw = (response.choices[0].message.content or "").strip()
        parsed = _parse_json_lenient(raw)
        if isinstance(parsed, dict):
            return parsed
        last = "empty response" if not raw else f"not a JSON object: {raw[:120]!r}"
    raise LLMError(f"{model} did not return usable JSON after 2 attempts ({last})")
