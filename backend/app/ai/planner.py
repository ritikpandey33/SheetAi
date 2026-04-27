"""
Calls Grok 4.1 Fast via the xAI API (OpenAI-compatible).
No LangChain, no LangGraph — direct SDK only.
"""
import os
import json
from openai import AsyncOpenAI


async def call_gpt(messages: list[dict]) -> dict:
    """
    Send messages to GPT and parse the JSON response.
    
    Args:
        messages: The messages array from prompt_builder
        
    Returns:
        Parsed dict with 'explanation' and 'actions' keys
        
    Raises:
        ValueError: If GPT returns non-JSON or unparseable content
    """
    # Prefer xAI Grok; fall back to OpenAI if XAI_API_KEY is not configured
    xai_key = os.environ.get("XAI_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    if xai_key:
        # Use Grok 4.1 Fast via xAI's OpenAI-compatible API
        api_key = xai_key
        base_url = "https://api.x.ai/v1"
        model = os.environ.get("AI_MODEL", "grok-4.1-fast")
    elif openai_key:
        # Fall back to OpenAI (useful during transition)
        api_key = openai_key
        base_url = None  # Use OpenAI default
        model = "gpt-4o-mini"
        print("[planner] XAI_API_KEY not set — falling back to OpenAI gpt-4o-mini")
    else:
        raise ValueError("No AI API key configured. Set XAI_API_KEY or OPENAI_API_KEY in .env")

    client = AsyncOpenAI(
        api_key=api_key,
        **({"base_url": base_url} if base_url else {}),
    )

    response = await client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=0.1,  # Low temperature for deterministic JSON output
        response_format={"type": "json_object"},  # Force JSON mode
    )

    raw_content = response.choices[0].message.content

    if not raw_content:
        raise ValueError("GPT returned empty response")

    # ── DEBUG: print raw response to backend terminal ──────────────────
    print("\n" + "=" * 60)
    print(f"[planner] Model: {model}")
    print(f"[planner] RAW RESPONSE:\n{raw_content[:3000]}")
    print("=" * 60 + "\n")
    # ──────────────────────────────────────────────────────────────────

    try:
        parsed = json.loads(raw_content)
    except json.JSONDecodeError as e:
        raise ValueError(f"GPT returned invalid JSON: {e}\nRaw: {raw_content[:500]}")

    return parsed
