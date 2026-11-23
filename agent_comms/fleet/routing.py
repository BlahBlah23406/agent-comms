"""
Model Routing
=============
Each task gets a tier (light, standard, heavy). The provider picked for it runs the model it has for
that tier, so easy work doesn't burn a provider's strongest (most quota-hungry) model. Work is counted
in minutes weighted by tier cost, which is what the runner balances providers on.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

from agent_comms.config import config_manager

TIERS = ("light", "standard", "heavy")
DEFAULT_TIER = "standard"

# How much of a provider's quota a minute of work at each tier uses, compared with its top model.
COST = {"light": 0.25, "standard": 0.6, "heavy": 1.0}

# Override any of these with the `fleet_models` setting, e.g. {"codex": {"heavy": "gpt-6.2-astra"}}.
# An empty or missing model means "use that CLI's own default".
DEFAULT_MODELS: Dict[str, Dict[str, str]] = {
    "claude": {"light": "haiku", "standard": "sonnet", "heavy": "opus"},
    "codex": {"light": "gpt-6-luna", "standard": "gpt-6.2-sol", "heavy": "gpt-6.2-astra"},
    "agy": {"light": "gemini-3.8-flash-medium", "standard": "gemini-4-argon-medium", "heavy": "gemini-4-neon-high"},
    "gemini": {"light": "", "standard": "", "heavy": ""},
    "ollama": {"light": "", "standard": "", "heavy": ""},
}

# Flag each CLI takes to choose a model. Ollama's model is part of its command instead.
MODEL_FLAG = {"claude": "--model", "codex": "-m", "agy": "--model", "gemini": "-m"}

# A small push toward providers that suit a tier, in weighted minutes. Spreading usage still wins
# once a provider is clearly ahead. Override with `fleet_fit`.
DEFAULT_FIT: Dict[str, Dict[str, float]] = {
    "light": {"claude": 3.0},
    "heavy": {"agy": 3.0, "ollama": 10.0, "gemini": 3.0},
}

HEAVY_WORDS = re.compile(
    r"\b(architect\w*|design|redesign|refactor\w*|race condition|concurren\w*|deadlock|security|vulnerab\w*"
    r"|migrat\w*|rewrite|optimi[sz]\w*|algorithm|root cause|debug\w*|flaky|intermittent|across (?:the|all) \w+)\b",
    re.I,
)
LIGHT_WORDS = re.compile(
    r"\b(summari[sz]e|list|look up|find out|check whether|rename|typo|format\w*|lint|docstring|comment"
    r"|readme|docs?|documentation|changelog|translate|count|grep|search for|bump|version)\b",
    re.I,
)


def classify(task: str) -> str:
    """Guesses a tier from the task text. Callers can always set one explicitly."""
    heavy = len(HEAVY_WORDS.findall(task))
    light = len(LIGHT_WORDS.findall(task))
    words = len(task.split())
    if heavy >= 2 or (heavy and words > 120) or words > 400:
        return "heavy"
    if light > heavy and words < 150:
        return "light"
    return DEFAULT_TIER


def tier_of(tier: Optional[str], task: str) -> str:
    tier = (tier or "").strip().lower()
    return tier if tier in TIERS else classify(task)


def model_for(agent: str, tier: str) -> Optional[str]:
    """The model `agent` (provider name, no @host) should run for `tier`, or None for its default."""
    models = {**DEFAULT_MODELS.get(agent, {}), **((config_manager.get("fleet_models") or {}).get(agent) or {})}
    return models.get(tier) or None


def model_args(agent: str, model: Optional[str]) -> List[str]:
    """Arguments that select `model`, placed right after the CLI name."""
    flag = MODEL_FLAG.get(agent)
    return [flag, model] if flag and model else []


def cost(tier: Optional[str]) -> float:
    return COST.get(tier or DEFAULT_TIER, COST[DEFAULT_TIER])


def fit_penalty(agent: str, tier: str) -> float:
    fit = config_manager.get("fleet_fit") or DEFAULT_FIT
    return float((fit.get(tier) or {}).get(agent, 0.0))


# Lines a CLI prints when it doesn't know or can't use the model it was given.
MODEL_REJECTED = re.compile(
    r"^.{0,40}(?:model\b[^\n]{0,80}\b(?:not found|not supported|not recognized|does not exist|is not available|unknown|invalid)"
    r"|(?:unknown|invalid|unsupported) model\b|There's an issue with the selected model)",
    re.I | re.M,
)


def model_rejected(output: str) -> bool:
    return bool(MODEL_REJECTED.search(output[-3000:]))
