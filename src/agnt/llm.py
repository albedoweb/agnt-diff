import os
import time
from dataclasses import dataclass

import httpx


@dataclass
class LLMResult:
    response: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    cost_usd: float | None
    raw_request: dict
    raw_response: dict


def call_openrouter(
    model: str,
    messages: list[dict],
    temperature: float = 0.7,
) -> LLMResult:
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY environment variable is not set")

    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }

    start = time.time()
    response = httpx.post(url, headers=headers, json=payload, timeout=120.0)
    latency_ms = int((time.time() - start) * 1000)

    if response.status_code != 200:
        raise RuntimeError(
            f"OpenRouter API error ({response.status_code}): {response.text}"
        )

    data = response.json()

    choice = data.get("choices", [{}])[0]
    content = choice.get("message", {}).get("content", "")

    usage = data.get("usage", {})
    tokens_in = usage.get("prompt_tokens", 0)
    tokens_out = usage.get("completion_tokens", 0)

    raw_cost = usage.get("cost")
    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else None

    return LLMResult(
        response=content or "",
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        raw_request=payload,
        raw_response=data,
    )
