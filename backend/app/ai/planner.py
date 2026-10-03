"""
Sheet-chat planner model call. Two providers, both OpenAI-compatible:
  - deepseek (default when DEEPSEEK_API_KEY is set): deepseek-v4-flash,
    a non-thinking model — fast, cheap, no silent reasoning delay
  - openai: gpt-5-mini with reasoning_effort pinned to "minimal"
Select via SHEET_AI_PROVIDER; override the model id via SHEET_AI_MODEL.
No LangChain, no LangGraph — direct SDK only.

STREAMING
---------
With `on_event`, the call streams: the model's thinking summary as it is
written, then the answer text token by token. On OpenAI that needs the
Responses API — Chat Completions never returns any of the reasoning, only the
silence while it happens. DeepSeek runs with thinking disabled (see below), so
there it streams the answer only. Parsing, retries and the degraded paths are
identical either way: streaming changes when the user sees text, not what the
turn does.
"""
import os
import json
from typing import Awaitable, Callable, Optional
from openai import AsyncOpenAI

from app.ai.schemas import prepare
from app.ai.stream_text import ExplanationStream
from app.ai.validators import _normalize_actions

# Receives {"type": "thinking" | "text" | "reset", ...} while a call streams.
OnEvent = Callable[[dict], Awaitable[None]]


async def call_gpt(messages: list[dict], on_event: Optional[OnEvent] = None) -> dict:
    """
    Send messages to the planner model and parse the JSON response.

    Args:
        messages: The messages array from prompt_builder
        on_event: Optional. When given, the call streams and reports
            thinking/answer text through it as they arrive.

    Returns:
        Parsed dict with 'explanation' and 'actions' keys

    Raises:
        ValueError: If the model returns non-JSON or unparseable content
    """
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")
    provider = os.environ.get(
        "SHEET_AI_PROVIDER", "deepseek" if deepseek_key else "openai"
    ).lower()

    if provider == "deepseek":
        if not deepseek_key:
            raise ValueError("SHEET_AI_PROVIDER=deepseek but DEEPSEEK_API_KEY is not set in .env")
        api_key = deepseek_key
        base_url = "https://api.deepseek.com"
        model = os.environ.get("SHEET_AI_MODEL", "deepseek-v4-flash")
        # thinking DISABLED is essential, not just faster: v4-flash in its
        # default thinking mode intermittently returns whitespace-only
        # content under json_object (reproduced deterministically with long
        # histories). Non-thinking: clean JSON, ~3x fewer output tokens.
        extra = {
            "temperature": 0.1,
            "extra_body": {"thinking": {"type": "disabled"}},
        }
    elif provider == "openai":
        if not openai_key:
            raise ValueError("SHEET_AI_PROVIDER=openai but OPENAI_API_KEY is not set in .env")
        api_key = openai_key
        base_url = None  # OpenAI default
        model = os.environ.get("SHEET_AI_MODEL", "gpt-5-mini")
        # gpt-5 family: no custom temperature (rejected); reasoning effort
        # pinned to "minimal" — constrained JSON planning must not burn
        # seconds of silent thinking per call (the product's latency thesis).
        if model.startswith("gpt-5"):
            extra = {"reasoning_effort": os.environ.get("SHEET_AI_REASONING", "minimal")}
        else:
            extra = {"temperature": 0.1}
    else:
        raise ValueError(f"Unknown SHEET_AI_PROVIDER: {provider!r} (use 'deepseek' or 'openai')")

    client = AsyncOpenAI(
        api_key=api_key,
        **({"base_url": base_url} if base_url else {}),
    )

    # DeepSeek v4's json_object mode is DEFECTIVE for some prompts: the
    # grammar-constrained decoder deterministically emits a few whitespace
    # tokens and stops (reproduced 12/12 on both flash and pro; same prompt
    # answers fine without the constraint). Recovery chain:
    #   attempt 1: json_object (fast, works for the vast majority of turns)
    #   attempt 2: NO response_format + explicit nudge; lenient JSON
    #              extraction handles wrapping prose
    #   last resort: non-empty plain text is wrapped as a read-only answer
    #              ({explanation: text, actions: []}) — the user gets their
    #              answer instead of a 502; a model that failed the protocol
    #              twice must not be trusted with actions anyway.
    last_error = "unknown"
    plain_text_fallback: str | None = None
    # Set when a response PARSED as JSON but failed the envelope schema. The
    # retry then quotes the actual problem instead of a generic "that wasn't
    # JSON" — same call budget, a far better correction signal.
    schema_errors: list[str] = []
    salvaged: dict | None = None

    for attempt in range(2):
        use_json_mode = attempt == 0
        if schema_errors:
            nudge = (
                "Your previous response was JSON but did not match the required "
                "format: " + "; ".join(schema_errors) + ". Answer again, "
                "outputting ONLY a JSON object shaped exactly like "
                '{"explanation": "...", "actions": [{"name": "...", '
                '"params": {...}}]}. Use "actions": [] if no action is needed.'
            )
        else:
            nudge = (
                "Your previous response was empty or not valid JSON. Answer "
                "the user's request again. Output ONLY the JSON object in the "
                "required format ({\"explanation\": ..., \"actions\": [...]}), "
                "nothing else."
            )
        attempt_messages = messages if use_json_mode else messages + [{
            "role": "system", "content": nudge,
        }]
        if on_event is None:
            response = await client.chat.completions.create(
                model=model,
                messages=attempt_messages,
                **({"response_format": {"type": "json_object"}} if use_json_mode else {}),
                **extra,
            )
            raw_content = (response.choices[0].message.content or "").strip()
        else:
            raw_content = (await _stream_attempt(
                client, provider, model, attempt_messages, use_json_mode, extra, on_event,
            )).strip()

        # ── DEBUG: print raw response to backend terminal ──────────────
        print("\n" + "=" * 60)
        print(f"[planner] Model: {model} (attempt {attempt + 1}, json_mode={use_json_mode})")
        print(f"[planner] RAW RESPONSE:\n{raw_content[:3000]}")
        print("=" * 60 + "\n")
        # ────────────────────────────────────────────────────────────────

        parsed = _parse_json_lenient(raw_content)
        if parsed is not None:
            # Canonicalize the salvageable shapes, then check the envelope —
            # and surface anything normalization had to throw away.
            parsed, schema_errors = prepare(parsed, _normalize_actions)
            if not schema_errors:
                return parsed
            # Valid JSON, wrong shape. Previously this sailed through and
            # `_normalize_actions` quietly yielded [] — a turn that did nothing
            # and said nothing. Keep it as a fallback but retry with the reason.
            salvaged = parsed
            last_error = "schema mismatch: " + "; ".join(schema_errors)
            print(f"[planner] SCHEMA MISMATCH (attempt {attempt + 1}): {last_error}")
            continue

        schema_errors = []
        if raw_content:
            plain_text_fallback = raw_content
        last_error = "empty response" if not raw_content else f"non-JSON output: {raw_content[:200]!r}"

    if salvaged is not None:
        # JSON that never matched the envelope. Keep whatever explanation it
        # gave, run NOTHING, and mark the turn degraded — a wrongly-shaped plan
        # is not a plan, and must not pass for an ordinary reply.
        explanation = salvaged.get("explanation")
        return {
            "explanation": (
                str(explanation) if isinstance(explanation, (str, int, float))
                else "I couldn't produce a valid plan for that."
            ),
            "actions": [],
            "protocol_failed": (
                f"{model} returned JSON that did not match the required format "
                f"after 2 attempts ({'; '.join(schema_errors)[:160]})"
            ),
        }

    if plain_text_fallback:
        print(f"[planner] Falling back to plain-text wrap ({len(plain_text_fallback)} chars)")
        # MARKED as degraded. This path returns the model's prose with no
        # actions, which is a fine answer to a QUESTION and a silent failure
        # for a COMMAND — the user asked to delete a column, the model wrote
        # prose about deleting it, and nothing ran. Callers must be able to
        # tell this apart from a genuine no-action turn and say so. Never
        # present a protocol failure as an ordinary reply.
        return {
            "explanation": plain_text_fallback,
            "actions": [],
            "protocol_failed": (
                f"{model} did not return valid JSON after 2 attempts "
                f"({last_error[:120]})"
            ),
        }

    raise ValueError(f"Model returned unusable output after retry ({last_error})")


async def _stream_attempt(
    client, provider: str, model: str, messages: list[dict],
    use_json_mode: bool, extra: dict, on_event: OnEvent,
) -> str:
    """One model call, streamed. Returns the full raw output, like the
    non-streaming call's `message.content`."""
    # Whatever an earlier attempt or round streamed is not this answer.
    await on_event({"type": "reset"})
    answer = ExplanationStream()
    raw: list[str] = []

    async def take(delta: str) -> None:
        raw.append(delta)
        shown = answer.feed(delta)
        if shown:
            await on_event({"type": "text", "text": shown})

    if provider == "openai":
        kwargs: dict = {"model": model, "input": messages, "stream": True, "store": False}
        if "reasoning_effort" in extra:
            # "auto" = the most detailed summary the model offers. A summary,
            # not the raw chain of thought: OpenAI does not release that.
            kwargs["reasoning"] = {"effort": extra["reasoning_effort"], "summary": "auto"}
        if "temperature" in extra:
            kwargs["temperature"] = extra["temperature"]
        if use_json_mode:
            kwargs["text"] = {"format": {"type": "json_object"}}
        stream = await client.responses.create(**kwargs)
        async for ev in stream:
            kind = getattr(ev, "type", "")
            if kind == "response.reasoning_summary_part.added":
                await on_event({"type": "thinking", "text": "", "new_part": True})
            elif kind == "response.reasoning_summary_text.delta":
                await on_event({"type": "thinking", "text": ev.delta})
            elif kind == "response.output_text.delta":
                await take(ev.delta)
            elif kind in ("response.failed", "error"):
                err = getattr(getattr(ev, "response", None), "error", None) or getattr(ev, "message", "")
                raise ValueError(f"{model} stream failed: {err}")
    else:
        stream = await client.chat.completions.create(
            model=model,
            messages=messages,
            stream=True,
            **({"response_format": {"type": "json_object"}} if use_json_mode else {}),
            **extra,
        )
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                await take(chunk.choices[0].delta.content)

    # The caller's debug print shows the raw output, as for a normal call.
    return "".join(raw)


def _parse_json_lenient(content: str):
    """Parse model output as JSON; salvage the outermost {...} if the model
    wrapped it in stray text. Returns None when nothing parseable exists."""
    if not content:
        return None
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    start, end = content.find("{"), content.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(content[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None
