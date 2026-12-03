"""Turn token counts into dollars, and keep an eye on monthly spend.

You pay per token: text you send (input) and text Claude writes (output, which
includes its brief internal reasoning). Prices live in config.yaml so you can
update them when Anthropic changes them.
"""

import sqlite3
from datetime import datetime, timezone

from coldbrew.filters.classifier import Usage


def cost_usd(usage: Usage, model: str, cfg: dict) -> float:
    prices = cfg["costs"]["prices_per_million"][model]
    return (
        usage.input_tokens * prices["input"]
        + usage.output_tokens * prices["output"]
        + usage.cache_write_tokens * prices["cache_write"]
        + usage.cache_read_tokens * prices["cache_read"]
    ) / 1_000_000


def web_search_usd(searches: int, cfg: dict) -> float:
    return searches * cfg["costs"]["web_search_per_1000"] / 1000


def estimate_usd(prompt_chars: list[int], system_chars: int, model: str, cfg: dict,
                 output_tokens_each: int = 400) -> float:
    """Rough pre-run estimate. ~4 characters per token is a common rule of thumb
    for English; good enough to decide "pennies or dollars?" before spending.
    Assumes the system prompt is written to cache once, then read from cache."""
    to_tokens = lambda chars: chars / 4
    usage = Usage(
        input_tokens=int(sum(to_tokens(c) for c in prompt_chars)),
        output_tokens=output_tokens_each * len(prompt_chars),
        cache_write_tokens=int(to_tokens(system_chars)),
        cache_read_tokens=int(to_tokens(system_chars) * max(len(prompt_chars) - 1, 0)),
    )
    return cost_usd(usage, model, cfg)


def month_to_date_usd(conn: sqlite3.Connection) -> float:
    start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE started_at >= ?", (start.isoformat(),)).fetchone()
    return row[0]
