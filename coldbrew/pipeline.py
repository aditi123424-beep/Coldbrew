"""The fetch loop: check every company that's due, save new jobs, filter them.

Kept out of cli.py so the scheduled runs in Phase 8 can call the same code.
"""

import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import httpx

from coldbrew import sources
from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.filters import rules
from coldbrew.models import Job


@dataclass
class FetchSummary:
    per_source: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    filtered: Counter = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    deactivated: list[str] = field(default_factory=list)


def run_filter(conn, jobs: list[Job]) -> Counter:
    """Evaluate jobs against the rules, save each verdict, return counts."""
    cfg = load_config()
    counts: Counter = Counter()
    verdicts = []
    for job in jobs:
        verdict = rules.evaluate(job, cfg)
        job.filter_status, job.filter_reasons = verdict.status, verdict.reasons
        verdicts.append((job.id, verdict.status, verdict.reasons))
        counts[verdict.status] += 1
    store.save_verdicts(conn, verdicts)
    return counts


def fetch_all(conn, cfg: dict, force: bool = False, source: str | None = None,
              slug: str | None = None, limit: int | None = None, on_progress=None) -> FetchSummary:
    f = cfg["fetch"]
    companies = store.companies_due(conn, f["hours_between_checks"], force=force or bool(slug))
    if source:
        companies = [c for c in companies if c["ats"] == source]
    if slug:
        companies = [c for c in companies if c["slug"] == slug.lower()]
    if limit:
        companies = companies[:limit]

    summary = FetchSummary()
    if not companies:
        return summary

    # A semaphore is a counter of free slots: a thread takes one before
    # fetching and returns it after. It caps one source (e.g. Workable at 1)
    # while other sources keep running in parallel.
    slots = {ats: threading.Semaphore(f["max_concurrent_per_source"].get(ats, f["concurrency"])) for ats in sources.SOURCES}

    def work(company, known: frozenset[str]) -> sources.FetchResult:
        with slots[company["ats"]]:
            return sources.fetch_jobs(company["ats"], company["slug"], company["name"], known)

    with ThreadPoolExecutor(max_workers=f["concurrency"]) as pool:
        futures = {}
        for c in companies:
            # Read from the database here, in the main thread, before handing off.
            known = store.known_urls(conn, c["id"]) if c["ats"] == "yc" else frozenset()
            futures[pool.submit(work, c, known)] = c

        for future in as_completed(futures):
            c = futures[future]
            stats = summary.per_source[c["ats"]]
            label = f"{c['name']} ({c['ats']}/{c['slug']})"
            try:
                result = future.result()
            except sources.BoardNotFound:
                stats["not_found"] += 1
                if store.mark_company_failed(conn, c["id"], "board not found (404)", True, f["max_failures"]):
                    summary.deactivated.append(label)
            except (httpx.HTTPError, ValueError, KeyError) as e:
                stats["errors"] += 1
                if isinstance(e, httpx.HTTPStatusError):  # httpx's own message is long
                    reason = f"HTTP {e.response.status_code} from {e.request.url.host}"
                else:
                    reason = f"{type(e).__name__}: {e}"
                summary.errors.append(f"{label}: {reason}")
                store.mark_company_failed(conn, c["id"], str(e), False, f["max_failures"])
            else:
                for job in result.jobs:
                    job.company_id = c["id"]
                new_jobs, duplicates = store.save_jobs(conn, result.jobs)
                store.mark_company_checked(conn, c["id"], len(result.jobs))
                stats["companies"] += 1
                stats["fetched"] += len(result.jobs)
                stats["new"] += len(new_jobs)
                stats["duplicates"] += duplicates
                stats["invalid"] += result.invalid
                summary.errors += result.errors
            if on_progress:
                on_progress()

    # Filter everything not yet checked: new jobs, plus older ones that just got
    # a description. Already-checked jobs keep their verdict.
    summary.filtered = run_filter(conn, store.list_jobs(conn, limit=None, unfiltered=True))

    for ats, s in summary.per_source.items():
        store.log_run(conn, ats, "fetch", s["fetched"], s["new"], s["duplicates"], s["invalid"])
    return summary
