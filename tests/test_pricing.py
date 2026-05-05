"""Tests for agnt.pricing (API-style cost estimates)."""

from agnt.pricing import calculate_cost


def test_calculate_cost_known_model():
    usage = {"input_tokens": 1000, "output_tokens": 500}
    cost = calculate_cost("anthropic", "claude-sonnet-4-20250514", usage)
    assert cost is not None
    assert cost > 0
    assert abs(cost - 0.0105) < 0.001


def test_calculate_cost_unknown_model():
    usage = {"input_tokens": 1000, "output_tokens": 500}
    cost = calculate_cost("anthropic", "unknown-model", usage)
    assert cost is None


def test_calculate_cost_longest_prefix_match():
    usage = {"input_tokens": 1_000_000, "output_tokens": 0}
    cost = calculate_cost("anthropic", "claude-3-5-sonnet-20241022-v2", usage)
    assert cost is not None
    assert abs(cost - 3.0) < 0.0001


def test_calculate_cost_with_cache():
    usage = {
        "input_tokens": 100,
        "output_tokens": 200,
        "cache_creation_input_tokens": 5000,
        "cache_read_input_tokens": 10000,
    }
    cost = calculate_cost("anthropic", "claude-sonnet-4-20250514", usage)
    assert cost is not None
    assert cost > 0


def test_calculate_cost_opus_47_current_rates():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_creation_input_tokens": 2000,
        "cache_read_input_tokens": 10000,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 2000,
            "ephemeral_1h_input_tokens": 0,
        },
    }
    cost = calculate_cost("anthropic", "claude-opus-4-7", usage)
    assert cost is not None
    assert abs(cost - 0.035) < 0.0001


def test_calculate_cost_opus_47_one_hour_cache_write():
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 1000,
        "cache_read_input_tokens": 0,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 0,
            "ephemeral_1h_input_tokens": 1000,
        },
    }
    cost = calculate_cost("anthropic", "claude-opus-4-7", usage)
    assert cost is not None
    assert abs(cost - 0.01) < 0.0001


def test_openai_calculate_cost_prompt_completion():
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 0}
    cost = calculate_cost("openai", "gpt-5", usage)
    assert cost is not None
    assert abs(cost - 2.5) < 0.0001
