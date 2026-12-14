"""Which model the agent uses, how to reach it, and what its tokens cost.

The site answers with one pinned model id. PLAINSIGHT_MODEL can override it for local experiments
and benchmark runs; /healthz and /scorecard always show the model actually serving.

Model ids with a slash ("deepseek/deepseek-v4-flash") go through OpenRouter; ids without one
("gpt-5.4-mini-2026-03-17") go to OpenAI directly.
"""
import os

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

# Chosen by the 60-item screen (results/agent/screen_choice.json): the cheapest model that clears the
# bar fixed in bench/screen.yaml and is within 5 points of the best. A dated snapshot, so it can't change
# under the benchmark.
PINNED_MODEL = "deepseek/deepseek-v4-flash-0731"
MODEL = os.environ.get("PLAINSIGHT_MODEL", "").strip() or PINNED_MODEL
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# US dollars per million tokens: (input, cached input, output).
# Source: OpenRouter's public model list (https://openrouter.ai/api/v1/models), fetched 13 Dec 2026.
# OpenRouter also reports the charged cost of each call; when it does, that number is used instead.
PRICES_AS_OF = "2026-12-13"
PRICES = {
    "qwen/qwen3.7-flash": (0.03, 0.006, 0.13),
    "deepseek/deepseek-v4-flash-0731": (0.06, 0.015, 0.18),
    "deepseek/deepseek-v4-flash": (0.09, 0.018, 0.18),
    "google/gemini-2.5-flash-lite": (0.10, 0.01, 0.40),
    "openai/gpt-5.4-nano": (0.20, 0.02, 1.25),
    "openai/gpt-5.4-mini": (0.75, 0.075, 4.50),
    "gpt-5.4-mini": (0.75, 0.075, 4.50),
    "gpt-5.4-mini-2026-03-17": (0.75, 0.075, 4.50),
}


def via_openrouter(model: str) -> bool:
    return "/" in model


# OpenRouter providers to pin for a model, when its default route misbehaves. None needed today.
PROVIDERS: dict[str, list[str]] = {}


def extra_body(model: str) -> dict | None:
    """OpenRouter-only request fields: report the cost of each call, and pin the provider if needed."""
    if not via_openrouter(model):
        return None
    body = {"usage": {"include": True}}
    if model in PROVIDERS:
        body["provider"] = {"order": PROVIDERS[model], "allow_fallbacks": False}
    return body


def make_client(model: str = MODEL) -> OpenAI:
    name = "OPENROUTER_API_KEY" if via_openrouter(model) else "OPENAI_API_KEY"
    key = os.environ.get(name, "").strip()
    if not key:
        raise RuntimeError(f"{name} isn't set. Paste your key into .env in the project folder (see .env.example).")
    if via_openrouter(model):
        return OpenAI(api_key=key, base_url=OPENROUTER_BASE_URL, timeout=60)
    return OpenAI(api_key=key, timeout=60)


def price_cost(model: str, input_tokens: int, cached_tokens: int, output_tokens: int) -> float | None:
    """Cost from the price table, or None for a model that isn't in it."""
    if model not in PRICES:
        return None
    p_in, p_cached, p_out = PRICES[model]
    uncached = max(0, input_tokens - cached_tokens)
    return (uncached * p_in + cached_tokens * p_cached + output_tokens * p_out) / 1_000_000
