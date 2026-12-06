"""Tests for shared 4-bucket model pricing in lab/engine/pricing.py."""

from __future__ import annotations

import pytest

from lab.engine.drivers import agy_cli
from lab.engine.pricing import (
    EFFORT_SUFFIXES,
    MODEL_PRICING,
    base_model_name,
    estimate_cost_usd,
    read_max_cost,
)


def test_base_model_name_strips_provider_prefixes_and_effort_suffixes() -> None:
    assert base_model_name("vertex/gemini-4-neon") == "gemini-4-neon"
    assert base_model_name("vertex/gemini-4-neon-high") == "gemini-4-neon"
    assert base_model_name("google/gemini-4-neon-xhigh") == "gemini-4-neon"
    assert base_model_name("google-vertex/gemini-3.8-flash-medium") == "gemini-3.8-flash"
    assert base_model_name("gemini-3.8-flash-max") == "gemini-3.8-flash"
    assert base_model_name("gemini-3.8-flash-low") == "gemini-3.8-flash"
    assert base_model_name("  VERTEX/Gemini-4-Neon-High  ") == "gemini-4-neon"


def test_gemini_4_neon_pricing_entries_and_4_bucket_calculation() -> None:
    assert MODEL_PRICING["gemini-4-neon"] == (3.00, 15.00, 0.15)
    assert MODEL_PRICING["vertex/gemini-4-neon"] == (3.00, 15.00, 0.15)

    cost = estimate_cost_usd(
        "vertex/gemini-4-neon-high",
        input_tokens=1_000_000,
        output_tokens=500_000,
        cached_tokens=2_000_000,
        thinking_tokens=500_000,
    )
    expected = 3.00 + 15.00 * (0.5 + 0.5) + 0.15 * 2.0
    assert cost == pytest.approx(expected)


def test_unknown_model_returns_zero() -> None:
    assert estimate_cost_usd("unknown/model-99", 100_000, 50_000, 10_000, 10_000) == 0.0


def test_agy_cli_reexports_pricing_symbols() -> None:
    assert agy_cli.MODEL_PRICING is MODEL_PRICING
    assert agy_cli.EFFORT_SUFFIXES is EFFORT_SUFFIXES
    assert agy_cli.base_model_name is base_model_name
    assert agy_cli.estimate_cost_usd is estimate_cost_usd


def test_read_max_cost_validates_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    assert read_max_cost() is None

    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "2.5")
    assert read_max_cost() == pytest.approx(2.5)

    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "0")
    with pytest.raises(ValueError, match="positive"):
        read_max_cost()

    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "abc")
    with pytest.raises(ValueError):
        read_max_cost()
