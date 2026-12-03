"""Discovery method 1 (free): YC's list of hiring companies, then guess slugs.

1. Download the yc-oss dataset of YC companies that are currently hiring.
2. Keep companies that hire in the US or remotely.
3. For each, guess slugs from its YC slug, website and name ("credal.ai" -> "credal"),
   and check Ashby, Greenhouse and Lever for a board with open jobs.
4. Found: track that board. Not found: track the company's YC job page instead.

Workable is left out of probing: it rate-limits after a few dozen requests,
and probing means ~4,000 requests.

Dataset: https://github.com/yc-oss/api
"""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from urllib.parse import urlparse

from coldbrew.db import store
from coldbrew.discovery.probe import ProbeHit, probe
from coldbrew.sources import http

YC_HIRING_URL = "https://yc-oss.github.io/api/companies/hiring.json"
PROBE_ORDER = ("ashby", "greenhouse", "lever")  # Ashby first: most common among startups


@dataclass
class ProbeOutcome:
    company: dict
    hit: ProbeHit | None


def _clean(text: str) -> str:
    return re.sub(r"[^a-z0-9-]", "", text.lower())


def candidate_slugs(company: dict) -> list[str]:
    """Most likely first: YC's own slug, the website's first word, the name squashed."""
    options = [company.get("slug") or "", website_name(company),
               _clean(company.get("name", "").replace(" ", "")), _clean(company.get("name", "").replace(" ", "-"))]
    seen, ordered = set(), []
    for slug in options:
        if slug and slug not in seen:
            seen.add(slug)
            ordered.append(slug)
    return ordered


def _names_match(a: str | None, b: str) -> bool:
    if not a:
        return False
    a, b = _clean(a), _clean(b)
    return a == b or a.startswith(b) or b.startswith(a)


def website_name(company: dict) -> str:
    """"https://www.eightsleep.com/" -> "eightsleep"."""
    host = urlparse(company.get("website") or "").netloc.lower().removeprefix("www.")
    return host.split(".")[0] if host else ""


def confidence(hit: ProbeHit, company: dict) -> str:
    """"confirmed" when the board reports the same company name (Greenhouse,
    Workable), or the slug is the company's own website name (webflow.com ->
    ashby/webflow). Otherwise "probable": a guess like "apollo" for
    apollographql.com could be a different Apollo's board, so it's worth a look."""
    if _names_match(hit.board_name, company["name"]) or hit.slug == website_name(company):
        return "confirmed"
    return "probable"


def probe_company(company: dict) -> ProbeOutcome:
    for slug in candidate_slugs(company):
        for ats in PROBE_ORDER:
            hit = probe(ats, slug)
            if hit:
                return ProbeOutcome(company, hit)
    return ProbeOutcome(company, None)


def wanted(company: dict, regions: list[str]) -> bool:
    return bool(set(company.get("regions") or []) & set(regions))


def discover(conn, cfg: dict, recheck: bool = False, limit: int | None = None, on_progress=None) -> dict:
    d = cfg["discovery"]["yc"]
    companies = [c for c in http.get_json(YC_HIRING_URL) if wanted(c, d["regions"])]
    known = store.known_websites(conn)
    todo = [c for c in companies if recheck or c.get("website") not in known]
    counts = {"checked": 0, "on_job_board": 0, "yc_page_only": 0,
              "already_tracked": len(companies) - len(todo), "left_for_later": 0}
    if limit:
        counts["left_for_later"] = max(len(todo) - limit, 0)
        todo = todo[:limit]

    # Probing is many small independent requests, so we run several at once.
    # All database writes stay here in the main thread.
    with ThreadPoolExecutor(max_workers=d["probe_concurrency"]) as pool:
        for future in as_completed([pool.submit(probe_company, c) for c in todo]):
            outcome = future.result()
            c, hit = outcome.company, outcome.hit
            counts["checked"] += 1
            if hit:
                store.add_company(conn, c["name"], hit.ats, hit.slug, "yc_probe", c.get("website"), confidence(hit, c))
                counts["on_job_board"] += 1
            else:
                store.add_company(conn, c["name"], "yc", c["slug"], "yc_probe", c.get("website"))
                counts["yc_page_only"] += 1
            if on_progress:
                on_progress()
    counts["total_todo"] = len(todo)
    return counts
