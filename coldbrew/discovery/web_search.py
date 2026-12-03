"""Discovery method 2 (a few cents a day): web search restricted to job boards.

This is the `site:jobs.ashbyhq.com "growth associate"` idea from the spec, using
Claude's web search tool with `allowed_domains` set to one job board. Because
every result is guaranteed to be on that board, the company's slug can be read
straight out of the result URL (jobs.ashbyhq.com/<slug>/...). No AI judgment is
involved in extracting slugs; Claude only runs the search.

Each day rotates through (role keyword x job board) pairs from config.yaml, so
over a couple of weeks every combination gets searched.

Docs: https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool
"""

import re
from dataclasses import dataclass, field
from datetime import date

import anthropic

from coldbrew.db import store
from coldbrew.discovery.probe import probe

# Which websites each job board lives on (no https://, per the tool's rules).
BOARD_DOMAINS = {
    "ashby": ["jobs.ashbyhq.com"],
    "greenhouse": ["boards.greenhouse.io", "job-boards.greenhouse.io"],
    "lever": ["jobs.lever.co"],
    "workable": ["apply.workable.com"],
}
# Pull the slug out of a job URL. Group 1 is the slug.
SLUG_FROM_URL = {
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)"),
    "greenhouse": re.compile(r"(?:job-)?boards\.greenhouse\.io/(?:embed/job_app\?for=)?([^/?#&]+)"),
    "lever": re.compile(r"jobs\.lever\.co/([^/?#]+)"),
    "workable": re.compile(r"apply\.workable\.com/([^/?#]+)"),
}
NOT_SLUGS = {"embed", "j", "api", "jobs", "careers"}


@dataclass
class SearchResult:
    ats: str
    keyword: str
    urls: list[str] = field(default_factory=list)
    searches: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None


def plan_queries(cfg: dict, today: date | None = None) -> list[tuple[str, str]]:
    """Today's (keyword, board) pairs. Deterministic, so re-running on the same
    day repeats the same searches instead of doubling up."""
    d = cfg["discovery"]["web_search"]
    pairs = [(kw, ats) for kw in d["keywords"] for ats in d["boards"]]
    per_day = d["searches_per_day"]
    start = ((today or date.today()).toordinal() * per_day) % len(pairs)
    return [pairs[(start + i) % len(pairs)] for i in range(per_day)]


def slug_from_url(ats: str, url: str) -> str | None:
    match = SLUG_FROM_URL[ats].search(url)
    if not match:
        return None
    slug = match.group(1).lower()
    return None if slug in NOT_SLUGS else slug


def search_once(client: anthropic.Anthropic, cfg: dict, keyword: str, ats: str) -> SearchResult:
    d = cfg["discovery"]["web_search"]
    result = SearchResult(ats, keyword)
    try:
        response = client.messages.create(
            model=d["model"],
            max_tokens=1024,
            output_config={"effort": "low"},
            tools=[{
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": 1,  # hard cap: one billed search per call
                "allowed_domains": BOARD_DOMAINS[ats],
            }],
            messages=[{
                "role": "user",
                "content": f'Run exactly one web search for: "{keyword}" job. Then reply with only the word done.',
            }],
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
        # Success: content is a list of results. Error: a single error object
        # (still HTTP 200), so check the shape before looping.
        if isinstance(block.content, list):
            result.urls += [item.url for item in block.content]
        else:
            result.error = f"search error: {block.content.error_code}"
    return result


def discover(conn, cfg: dict, client: anthropic.Anthropic) -> dict:
    counts = {"searches": 0, "urls": 0, "new_companies": 0, "already_tracked": 0, "no_open_jobs": 0,
              "input_tokens": 0, "output_tokens": 0, "errors": []}
    tracked = {(c["ats"], c["slug"]) for c in store.list_companies(conn)}

    for keyword, ats in plan_queries(cfg):
        res = search_once(client, cfg, keyword, ats)
        counts["searches"] += res.searches
        counts["input_tokens"] += res.input_tokens
        counts["output_tokens"] += res.output_tokens
        counts["urls"] += len(res.urls)
        if res.error:
            counts["errors"].append(f"{keyword} on {ats}: {res.error}")

        for slug in {s for s in (slug_from_url(ats, u) for u in res.urls) if s}:
            if (ats, slug) in tracked:
                counts["already_tracked"] += 1
                continue
            hit = probe(ats, slug)  # confirm the board has open jobs before tracking it
            if not hit:
                counts["no_open_jobs"] += 1
                continue
            name = hit.board_name or slug.replace("-", " ").title()
            # The slug came from a real URL on that board, so it's confirmed.
            store.add_company(conn, name, ats, slug, "web_search")
            tracked.add((ats, slug))
            counts["new_companies"] += 1
    return counts
