"""Extensible LLM model pricing registry for Agent Command cost telemetry."""

from __future__ import annotations

import json
import os
import re

# USD per 1M tokens: (uncached_input, cache_read, output)
# Ordered most-specific first so substring fallback picks the exact tier.
DEFAULT_MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    # Google Gemini
    "gemini-2.5-pro": (1.25, 0.125, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.01, 0.40),
    "gemini-2.5-flash": (0.30, 0.03, 2.50),
    "gemini-2.0-flash": (0.10, 0.025, 0.40),
    # Anthropic Claude
    "claude-opus-4": (15.00, 1.50, 75.00),
    "claude-opus": (15.00, 1.50, 75.00),
    "claude-sonnet-4": (3.00, 0.30, 15.00),
    "claude-sonnet": (3.00, 0.30, 15.00),
    "claude-haiku-4-5": (1.00, 0.10, 5.00),
    "claude-haiku": (0.80, 0.08, 4.00),
    # OpenAI
    "gpt-5": (1.25, 0.125, 10.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4o": (2.50, 1.25, 10.00),
    "o4-mini": (1.10, 0.275, 4.40),
    "o3": (2.00, 0.50, 8.00),
    # Local / Free models
    "ollama": (0.0, 0.0, 0.0),
    "local": (0.0, 0.0, 0.0),
}

_VARIANT_SUFFIX_RE = re.compile(
    r"-(?:extra-low|low|medium|high|thinking|agent|orchestrator)$"
)


def load_pricing_table() -> dict[str, tuple[float, float, float]]:
    table = dict(DEFAULT_MODEL_PRICING_PER_1M)
    raw = os.getenv("MODEL_PRICING_JSON", "").strip()
    if raw:
        try:
            overrides = json.loads(raw)
            if isinstance(overrides, dict):
                for model, rates in overrides.items():
                    if isinstance(rates, (list, tuple)) and len(rates) == 3:
                        table[str(model).strip().lower()] = (
                            float(rates[0]),
                            float(rates[1]),
                            float(rates[2]),
                        )
        except (ValueError, TypeError):
            pass
    return table


MODEL_PRICING_PER_1M = load_pricing_table()


def normalize_model_name(model: str) -> str:
    m = (model or "").strip().lower()
    if "[" in m:
        m = m.split("[", 1)[0].strip()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    return _VARIANT_SUFFIX_RE.sub("", m)


def estimate_run_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    pricing_table: dict[str, tuple[float, float, float]] | None = None,
) -> float:
    table = pricing_table if pricing_table is not None else MODEL_PRICING_PER_1M
    raw = (model or "").strip().lower()
    if raw.startswith(("ollama/", "local/")):
        return 0.0
    m = normalize_model_name(model)
    in_rate, cache_rate, out_rate = (2.00, 0.20, 10.00)
    if m in table:
        in_rate, cache_rate, out_rate = table[m]
    else:
        for key, rates in table.items():
            if key in m:
                in_rate, cache_rate, out_rate = rates
                break
    cache_write_rate = in_rate * 1.25 if "claude" in m else in_rate
    return round(
        (
            max(0, input_tokens) * in_rate
            + max(0, cache_read_tokens) * cache_rate
            + max(0, cache_creation_tokens) * cache_write_rate
            + max(0, output_tokens) * out_rate
        )
        / 1_000_000.0,
        6,
    )
