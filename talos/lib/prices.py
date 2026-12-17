"""Notional run costs, for a coding-agent CLI that reports none (agy): a run's tokens times the model's list price
from a config price table, and how a run's log line says its cost.

A price table maps a model to USD per million `input`, `output` and `cacheRead` tokens; cache reads cost the input
price when the entry gives none. The figure is notional: what the tokens would cost at list price, not what is billed.
"""

from typing import NamedTuple, Optional

from .config import log, settings

PER_TOKENS = 1_000_000
RATES = ("input", "output", "cacheRead")


def table(key):
    """The config's price table under `key`, read now (a new price applies without a restart). An unreadable config
    gives none: a cost is a display figure, so it never stops a finished run's bookkeeping."""
    try:
        cfg = settings()
    except (OSError, ValueError, TypeError) as e:     # unreadable, not JSON, or a local file that is not an object
        log(f"no notional cost, config unreadable: {e}")
        return None
    return cfg.get(key) if isinstance(cfg, dict) else None


def notional_cost(prices, model, stats):
    """What the run's token `stats` (runner.usage_since's keys) cost at the model's price, or None without a price
    for it (or one that is not a number)."""
    price = prices.get(model) if isinstance(prices, dict) else None
    if not isinstance(price, dict):
        return None
    rates = {key: price.get(key, price.get("input") if key == "cacheRead" else None) for key in RATES}
    if not all(isinstance(r, (int, float)) and not isinstance(r, bool) for r in rates.values()):
        return None
    return (stats.get("input_tokens", 0) * rates["input"] + stats.get("output_tokens", 0) * rates["output"]
            + stats.get("cache_read_tokens", 0) * rates["cacheRead"]) / PER_TOKENS


class RunCost(NamedTuple):
    """A run's cost in USD (None = unknown) and whether it is notional (the CLI reported none)."""
    usd: Optional[float]
    notional: bool

    @property
    def text(self):
        """As the run's log line says it."""
        if self.usd is None:
            return "cost unknown"
        return f"~${self.usd:.2f} notional" if self.notional else f"${self.usd:.2f}"


def run_cost(reported, engine, model, stats):
    """The run's cost: the CLI's `reported` one, else the engine's notional one from the run's token `stats`."""
    if reported is not None:
        return RunCost(reported, False)
    return RunCost(engine.notional_cost(model, stats), True)
