"""Founder "we're hiring" posts on X, found through web search (Phase 9).

No X API (it's paid). Instead we use the same Claude web search tool as
company discovery (Phase 5), limited to x.com, one billed search per call.

What the test on 2026-12-03 showed: search engines see only part of X, and most
results are months old. Two things make that workable:
  - Every post link ends in the post's ID, and X IDs ("snowflakes") contain
    the exact time the post was made. So we can drop old posts for free,
    before Claude ever reads them.
  - Search result titles look like: Name on X: "the post text" / X
    so the account name and text come straight from the result, no scraping.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import anthropic

from coldbrew.models import Signal

STATUS_URL = re.compile(r"^https://(?:www\.)?(?:x|twitter)\.com/(\w+)/status/(\d+)")
# 'Name on X: "text" / X'  ->  ("Name", "text")
TITLE = re.compile(r'^(?P<name>.+?) on X: "(?P<text>.*?)"?(?: / X)?$', re.DOTALL)
# X's snowflake IDs count milliseconds from this moment (4 Nov 2010).
X_EPOCH_MS = 1288834974657


def posted_at_from_id(post_id: int) -> datetime:
    """The top bits of an X post ID are a timestamp: shift away the lower 22
    bits (machine and sequence numbers) and add X's starting point."""
    return datetime.fromtimestamp(((post_id >> 22) + X_EPOCH_MS) / 1000, timezone.utc)


def to_signal(url: str, title: str) -> Signal | None:
    """One search result -> Signal, or None if it isn't a single post
    (profile pages and search pages show up in results too)."""
    match = STATUS_URL.match(url)
    if not match:
        return None
    parts = TITLE.match(title.strip())
    posted_by = parts["name"].strip() if parts else None
    text = parts["text"] if parts else title
    return Signal(
        kind="hiring_post",
        source="X",
        url=url.split("?")[0],          # drop ?lang=en etc., so one post = one link
        headline=text[:200],
        text=text,
        posted_by=posted_by,
        published_at=posted_at_from_id(int(match.group(2))),
    )


def plan_queries(cfg: dict, today: date | None = None) -> list[str]:
    """Today's searches, rotating through the list in config.yaml. Same day,
    same searches, so a re-run doesn't pay for different ones."""
    x = cfg["signals"]["x_search"]
    queries, per_day = x["queries"], x["searches_per_day"]
    start = ((today or date.today()).toordinal() * per_day) % len(queries)
    return [queries[(start + i) % len(queries)] for i in range(min(per_day, len(queries)))]


@dataclass
class XSearchResult:
    query: str
    signals: list[Signal] = field(default_factory=list)
    searches: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None


def search(client: anthropic.Anthropic, cfg: dict, query: str) -> XSearchResult:
    result = XSearchResult(query)
    try:
        response = client.messages.create(
            model=cfg["signals"]["model"],
            max_tokens=512,
            output_config={"effort": "low"},
            tools=[{
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": 1,                   # hard cap: one billed search per call
                "allowed_domains": ["x.com"],
            }],
            messages=[{"role": "user",
                       "content": f"Run exactly one web search for: {query}. Then reply with only the word done."}],
        )
    except anthropic.AuthenticationError:
        raise
    except anthropic.APIError as e:
        result.error = f"API error: {e}"
        return result

    u = response.usage
    result.input_tokens = (u.input_tokens or 0) + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
    result.output_tokens = u.output_tokens or 0
    result.searches = (u.server_tool_use.web_search_requests if u.server_tool_use else 0) or 0
    for block in response.content:
        if block.type != "web_search_tool_result":
            continue
        if not isinstance(block.content, list):   # an error comes back as one object
            result.error = f"search error: {block.content.error_code}"
            continue
        for item in block.content:
            signal = to_signal(item.url, item.title or "")
            if signal:
                result.signals.append(signal)
    return result
