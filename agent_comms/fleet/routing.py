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
# These weights are calibrated from measured token use when available.
COST = {"light": 0.25, "standard": 0.6, "heavy": 1.0}

# Override any of these with the `fleet_models` setting, e.g. {"codex": {"heavy": "gpt-6.2-astra"}}.
# An empty or missing model means "use that CLI's own default".
DEFAULT_MODELS: Dict[str, Dict[str, str]] = {
    "claude": {"light": "haiku", "standard": "sonnet", "heavy": "opus"},
    "codex": {"light": "gpt-6-luna", "standard": "gpt-6.2-sol", "heavy": "gpt-6.2-astra"},
    "agy": {"light": "gemini-4-hydrogen-medium", "standard": "gemini-4-carbon-medium", "heavy": "gemini-4-neon-high"},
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
    r"|migrat\w*|rewrite|optimi[sz]\w*|algorithm|root cause|debug\w*|flaky|intermittent|across (?:the|all) \w+"
    r"|data loss|production|performance|multi[- ]file|several files|across modules)\b",
    re.I,
)
LIGHT_WORDS = re.compile(
    r"\b(summari[sz]e|list|look up|find out|check whether|rename|typo|format\w*|lint|docstring|comment"
    r"|readme|docs?|documentation|changelog|translate|count|grep|search for|bump|version"
    r"|reply|respond|read[- ]only|do not edit|don't edit|do not modify|don't change)\b",
    re.I,
)
NEGATED_CODE_CHANGE = re.compile(
    r"\b(?:do\s+not|don't|never|without|no)\s+"
    r"(?:edit\w*|chang\w*|modif\w*|writ\w*|touch\w*|implement\w*|add\w*|fix\w*|refactor\w*)[^.;,\n]*",
    re.I,
)
BENIGN_FIX = re.compile(
    r"\bfix\w*\s+(?:a\s+|the\s+|any\s+)?(?:typos?|spelling|format\w*|docstrings?|comments?|readme|docs?|documentation)\b",
    re.I,
)
CODE_CHANGE_WORDS = re.compile(
    r"\b(implement\w*|refactor\w*|integrat\w*|wir(?:e|ing|ed)|bugs?|fix\w*"
    r"|add\w*\s+(?:[^.;,\n]{0,40}\b)?(?:feature|function|endpoint|test|option|flag|subcommand|command|method|class|module|handler|support|arg|param)\w*"
    r"|chang\w*\s+(?:the\s+)?(?:code|behavio(?:u)?r|implementation|logic)"
    r"|(?:writ\w*|edit\w*|modif\w*)\s+(?:[^.;,\n]{0,30}\b)?(?:code|tests?|source|files?|modules?|functions?|classes?)"
    r"|[\w./-]+\.(?:py|js|jsx|ts|tsx|mjs|cjs|go|rs|java|c|cc|cpp|h|hpp|cs|rb|php|swift|kt|scala|sh|bash|zsh|sql|html|css|scss|vue|svelte))\b",
    re.I,
)


def classify(task: str) -> str:
    """Guesses a tier from the task text. Cautious: only returns 'light' when clearly read-only/trivial with no code changes."""
    cleaned = BENIGN_FIX.sub(" ", NEGATED_CODE_CHANGE.sub(" ", task))
    heavy = len(HEAVY_WORDS.findall(cleaned))
    light = len(LIGHT_WORDS.findall(task))
    code_change = len(CODE_CHANGE_WORDS.findall(cleaned))
    words = len(task.split())
    if heavy >= 2 or (heavy and words > 120) or words > 400:
        return "heavy"
    if light > 0 and code_change == 0 and heavy == 0 and words < 150:
        return "light"
    return DEFAULT_TIER


def tier_of(tier: Optional[str], task: str) -> str:
    tier = (tier or "").strip().lower()
    return tier if tier in TIERS else classify(task)


def model_for(agent: str, tier: str, host: Optional[str] = None) -> Optional[str]:
    """The model `agent` (provider name, no @host) should run for `tier`, or None for its default."""
    models = {**DEFAULT_MODELS.get(agent, {}), **((config_manager.get("fleet_models") or {}).get(agent) or {})}
    if host:
        for machine in config_manager.get("fleet_hosts") or []:
            if machine["name"] == host:
                models.update((machine.get("models") or {}).get(agent) or {})
                break
    return models.get(tier) or None


def model_args(agent: str, model: Optional[str]) -> List[str]:
    """Arguments that select `model`, placed right after the CLI name."""
    flag = MODEL_FLAG.get(agent)
    return [flag, model] if flag and model else []


def cost(tier: Optional[str]) -> float:
    """Relative quota cost per minute for `tier`, calibrated from measured token use when available."""
    return COST.get(tier or DEFAULT_TIER, COST[DEFAULT_TIER])


def fit_penalty(agent: str, tier: str) -> float:
    fit = config_manager.get("fleet_fit") or DEFAULT_FIT
    return float((fit.get(tier) or {}).get(agent, 0.0))


TOKENS_USED = re.compile(
    r"tokens\s+used\s*:?\s*(?:\r?\n\s*)?(\d[\d,]*(?:\.\d+)?)\s*([km])?\b",
    re.I,
)


def tokens_used(agent: str, output: str) -> Optional[int]:
    """Parse the token count printed by a CLI (e.g. codex exec 'tokens used'). Returns None if absent."""
    if not output:
        return None
    matches = list(TOKENS_USED.finditer(output[-2000:]))
    if not matches:
        return None
    raw_num, suffix = matches[-1].group(1), (matches[-1].group(2) or "").lower()
    value = float(raw_num.replace(",", ""))
    if suffix == "k":
        value *= 1000
    elif suffix == "m":
        value *= 1_000_000
    return int(round(value))


# Lines a CLI prints when it doesn't know or can't use the model it was given.
MODEL_REJECTED = re.compile(
    r"^.{0,40}(?:model\b[^\n]{0,80}\b(?:not found|not supported|not recognized|does not exist|is not available|unknown|invalid)"
    r"|(?:unknown|invalid|unsupported) model\b|There's an issue with the selected model)",
    re.I | re.M,
)


def model_rejected(output: str) -> bool:
    return bool(MODEL_REJECTED.search(output[-3000:]))
