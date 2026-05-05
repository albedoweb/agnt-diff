"""Local API-style cost estimates from YAML tables (not provider invoices)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_PKG_DIR = Path(__file__).resolve().parent
_pricing_cache: dict[str, dict[str, dict[str, float]]] = {}


def load_pricing(provider: str) -> dict[str, dict[str, float]]:
    """Return model_id -> rate fields for a provider ('anthropic' | 'openai')."""
    if provider in _pricing_cache:
        return _pricing_cache[provider]

    if provider not in ("anthropic", "openai"):
        _pricing_cache[provider] = {}
        return _pricing_cache[provider]

    path = _PKG_DIR / f"{provider}.yaml"
    if not path.exists():
        _pricing_cache[provider] = {}
        return _pricing_cache[provider]

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    models = data.get("models", {})
    _pricing_cache[provider] = models
    return models


def _resolve_model_key(pricing: dict[str, Any], model: str) -> str | None:
    if model in pricing:
        return model
    prefix_matches = [known for known in pricing if model.startswith(known)]
    if not prefix_matches:
        return None
    return max(prefix_matches, key=len)


def calculate_cost(provider: str, model: str, usage: dict[str, Any]) -> float | None:
    """Estimate USD cost from token usage. Returns None if model is unknown."""
    pricing = load_pricing(provider)
    model_key = _resolve_model_key(pricing, model)
    if model_key is None:
        return None
    rates = pricing[model_key]

    if provider == "anthropic":
        return _anthropic_cost(rates, usage)
    if provider == "openai":
        return _openai_cost(rates, usage)
    return None


def _anthropic_cost(rates: dict[str, float], usage: dict[str, Any]) -> float:
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)
    cache_create = int(usage.get("cache_creation_input_tokens", 0) or 0)
    cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    cache_create_breakdown = usage.get("cache_creation", {}) or {}
    cache_create_5m = int(cache_create_breakdown.get("ephemeral_5m_input_tokens", 0) or 0)
    cache_create_1h = int(cache_create_breakdown.get("ephemeral_1h_input_tokens", 0) or 0)

    if cache_create_5m + cache_create_1h == 0:
        cache_create_5m = cache_create

    cost = 0.0
    cost += (input_tokens / 1_000_000) * float(rates.get("input", 0))
    cost += (output_tokens / 1_000_000) * float(rates.get("output", 0))
    if cache_create_5m > 0 and rates.get("cache_write", 0):
        cost += (cache_create_5m / 1_000_000) * float(rates["cache_write"])
    if cache_create_1h > 0 and rates.get("cache_write_1h", 0):
        cost += (cache_create_1h / 1_000_000) * float(rates["cache_write_1h"])
    if cache_read > 0 and rates.get("cache_read", 0):
        cost += (cache_read / 1_000_000) * float(rates["cache_read"])

    return round(cost, 6)


def _openai_cost(rates: dict[str, float], usage: dict[str, Any]) -> float:
    prompt = int(
        usage.get("prompt_tokens", 0)
        or usage.get("input_tokens", 0)
        or 0
    )
    completion = int(
        usage.get("completion_tokens", 0)
        or usage.get("output_tokens", 0)
        or 0
    )
    cost = 0.0
    cost += (prompt / 1_000_000) * float(rates.get("input", 0))
    cost += (completion / 1_000_000) * float(rates.get("output", 0))
    return round(cost, 6)
