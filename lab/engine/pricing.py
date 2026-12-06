"""Shared 4-bucket token pricing and cost-cap helpers across evaluation drivers."""

from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger("blyte_eval.pricing")

MODEL_PRICING: dict[str, tuple[float, float, float]] = {
    "gemini-3.8-flash-high": (0.75, 3.75, 0.075),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-2.5-flash": (0.15, 0.60, 0.15),
    "gemini-2.5-pro": (1.25, 5.00, 1.25),
    "gemini-4-argon": (2.00, 10.00, 0.10),
    "vertex/gemini-4-argon": (2.00, 10.00, 0.10),
    "gemini-4-neon": (3.00, 15.00, 0.15),
    "vertex/gemini-4-neon": (3.00, 15.00, 0.15),
}

PROVIDER_PREFIXES = ("google-vertex/", "vertex/", "google/")
EFFORT_SUFFIXES = ("-off", "-minimal", "-low", "-medium", "-high", "-xhigh", "-max")


def base_model_name(model: str) -> str:
    """Strip provider prefixes and effort suffixes to resolve base model pricing."""
    name = model.strip().lower()
    for prefix in PROVIDER_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    for suffix in EFFORT_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    thinking_tokens: int = 0,
) -> float:
    """USD cost of fresh input, cached input, and output including thinking.

    Returns 0.0 for an unpriced model rather than guessing.
    """
    pricing = MODEL_PRICING.get(model) or MODEL_PRICING.get(base_model_name(model))
    if not pricing:
        logger.warning(
            "No pricing for model %s: cost will be reported as $0.00, not estimated.", model
        )
        return 0.0
    in_rate, out_rate, cached_rate = pricing
    return (
        input_tokens * in_rate
        + cached_tokens * cached_rate
        + (output_tokens + thinking_tokens) * out_rate
    ) / 1_000_000.0


def read_max_cost() -> Optional[float]:
    """Read BLYTE_EVAL_MAX_COST from the environment, rejecting non-positive values."""
    raw = os.environ.get("BLYTE_EVAL_MAX_COST")
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    val = float(raw)
    if val <= 0:
        raise ValueError(f"BLYTE_EVAL_MAX_COST must be positive, got {val}")
    return val
