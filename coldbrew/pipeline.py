"""The fetch loop: check every company that's due, save new jobs, filter them.
Also the signals loop (Phase 9): read the news feeds and X, ask Claude, save.

Kept out of cli.py so the scheduled runs in Phase 8 can call the same code.
"""

import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import anthropic
import httpx

from coldbrew import costs, sources
from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.filters import classifier, rules, signal_judge
from coldbrew.models import Job, Signal
from coldbrew.sources import funding_news, x_search


@dataclass
class FetchSummary:
    per_source: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    filtered: Counter = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    deactivated: list[str] = field(default_factory=list)
    left_for_later: int = 0   # not checked because the time limit ran out; first in line next run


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
              slug: str | None = None, limit: int | None = None, on_progress=None,
              time_limit_s: float | None = None) -> FetchSummary:
    """With time_limit_s set (the scheduled runs), no new company is started
    once the time is up, so classifying and the digest always get their turn.
    Companies already being fetched finish normally; the rest stay due."""
    f = cfg["fetch"]
    deadline = time.monotonic() + time_limit_s if time_limit_s else None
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

    def work(company, known: frozenset[str]) -> sources.FetchResult | None:
        with slots[company["ats"]]:
            # Checked after getting a slot, because a company can wait a long
            # time for one (YC runs two at a time). None = skipped for time.
            if deadline and time.monotonic() > deadline:
                return None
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
                if result is None:   # time ran out before this one started
                    summary.left_for_later += 1
                    if on_progress:
                        on_progress()
                    continue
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


# --- Classifying (shared by `classify` and the scheduled `run`) --------------


@dataclass
class ClassifySummary:
    attempted: int = 0
    counts: Counter = field(default_factory=Counter)     # kept / dropped / error
    usage: "classifier.Usage" = None
    cost_usd: float = 0.0
    left_for_budget: int = 0     # jobs not sent because the monthly budget ran out
    errors: list[str] = field(default_factory=list)


def affordable(jobs: list[Job], budget_usd: float, cfg: dict, system_chars: int) -> int:
    """How many of these jobs (in order) fit in the budget, by the same rough
    estimate `classify --dry-run` shows. Estimates can be a little off, so this
    is a guard rail, not an exact meter."""
    model = cfg["classifier"]["model"]
    chars: list[int] = []
    for i, job in enumerate(jobs):
        chars.append(len(classifier.build_user_message(job)))
        if costs.estimate_usd(chars, system_chars, model, cfg) > budget_usd:
            return i
    return len(jobs)


def classify_pending(conn, cfg: dict, client, jobs: list[Job], budget_usd: float | None = None,
                     on_progress=None) -> ClassifySummary:
    """Ask Claude about each job, several at once. With budget_usd set (the
    scheduled runs), only as many jobs as the budget covers are sent; the rest
    wait for next month or a higher cap. Raises AuthenticationError on a bad key."""
    model = cfg["classifier"]["model"]
    schema = classifier.build_schema(cfg)
    system_prompt = classifier.build_system_prompt(cfg)
    summary = ClassifySummary(usage=classifier.Usage())
    if budget_usd is not None:
        fit = affordable(jobs, budget_usd, cfg, len(system_prompt))
        summary.left_for_budget = len(jobs) - fit
        jobs = jobs[:fit]
    summary.attempted = len(jobs)
    if not jobs:
        return summary

    # Only the API calls run in parallel threads; every database write happens
    # here in the main thread, because a SQLite connection shouldn't be shared.
    with ThreadPoolExecutor(max_workers=cfg["classifier"]["concurrency"]) as pool:
        futures = [pool.submit(classifier.classify_job, client, job, cfg, schema, system_prompt) for job in jobs]
        try:
            for future in as_completed(futures):
                result = future.result()
                summary.usage += result.usage
                store.save_classification(conn, result.job_id, model, result.classification, result.error)
                if result.error:
                    summary.counts["error"] += 1
                    summary.errors.append(f"Job {result.job_id}: {result.error}")
                else:
                    summary.counts["kept" if result.classification["keep"] else "dropped"] += 1
                if on_progress:
                    on_progress()
        except anthropic.AuthenticationError:
            for f in futures:   # a bad key fails every job; don't send the rest
                f.cancel()
            raise

    u = summary.usage
    summary.cost_usd = costs.cost_usd(u, model, cfg)
    store.log_run(
        conn, "classify", model, fetched=len(jobs), new=0, duplicates=0, invalid=summary.counts["error"],
        passed=summary.counts["kept"], rejected=summary.counts["dropped"],
        input_tokens=u.input_tokens + u.cache_write_tokens + u.cache_read_tokens,
        output_tokens=u.output_tokens, cost_usd=summary.cost_usd,
    )
    return summary


# ---------------------------------------------------------------------------
# Hiring signals (Phase 9)
# ---------------------------------------------------------------------------

@dataclass
class SignalSummary:
    found: int = 0             # everything the feeds and searches returned
    too_old: int = 0
    already_seen: int = 0
    judged: list[Signal] = field(default_factory=list)   # new ones Claude read
    searches: int = 0
    usage: classifier.Usage = field(default_factory=classifier.Usage)
    cost_usd: float = 0.0
    left_for_budget: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def kept(self) -> list[Signal]:
        return [s for s in self.judged if s.keep]


def gather_signals(cfg: dict, client, include_x: bool, summary: SignalSummary) -> list[Signal]:
    """Everything the feeds (free) and today's X searches (paid) turn up."""
    found: list[Signal] = []
    for feed in cfg["signals"]["funding"]["feeds"]:
        try:
            found += funding_news.fetch_feed(feed["name"], feed["url"])
        except (httpx.HTTPError, funding_news.FeedUnreadable, sources.BoardNotFound) as e:
            # One broken feed shouldn't stop the others (or the X search).
            summary.errors.append(f"{feed['name']}: {e}")
    if include_x:
        for query in x_search.plan_queries(cfg):
            result = x_search.search(client, cfg, query)
            summary.searches += result.searches
            summary.usage += classifier.Usage(result.input_tokens, result.output_tokens)
            found += result.signals
            if result.error:
                summary.errors.append(f"X search {query!r}: {result.error}")
    return found


def collect_signals(conn, cfg: dict, client, include_x: bool, save: bool = True,
                    budget_usd: float | None = None) -> SignalSummary:
    """Find new signals and ask Claude about each one.

    Order matters for cost: the free checks (too old? seen before?) run first,
    so Claude only reads what's genuinely new. With save=False (a dry run)
    nothing is written to the signals table, but the spend is still logged:
    the money was really spent. Raises AuthenticationError on a bad key."""
    s = cfg["signals"]
    summary = SignalSummary()
    found = gather_signals(cfg, client, include_x, summary)
    summary.found = len(found)

    cutoff = datetime.now(timezone.utc) - timedelta(days=s["max_age_days"])
    known = store.known_signal_urls(conn)
    fresh: list[Signal] = []
    for signal in found:
        if signal.published_at and signal.published_at < cutoff:
            summary.too_old += 1
        elif signal.url in known:
            summary.already_seen += 1
        else:
            known.add(signal.url)   # also catches the same link twice in one batch
            fresh.append(signal)

    # Signals are few (a dozen a day), so one at a time is quick enough and
    # keeps this simpler than the threaded job classifier. About $0.0002 each.
    spent = costs.cost_usd(summary.usage, s["model"], cfg) + costs.web_search_usd(summary.searches, cfg)
    for i, signal in enumerate(fresh):
        if budget_usd is not None and spent >= budget_usd:
            summary.left_for_budget = len(fresh) - i
            break
        judged, usage, error = signal_judge.judge(client, signal, cfg)
        summary.usage += usage
        spent = costs.cost_usd(summary.usage, s["model"], cfg) + costs.web_search_usd(summary.searches, cfg)
        if error:
            summary.errors.append(f"{signal.headline[:60]}: {error}")
            continue   # not saved, so the next run tries it again
        summary.judged.append(judged)
        if save:
            judged.id = store.save_signal(conn, judged, s["model"])

    summary.cost_usd = spent
    u = summary.usage
    store.log_run(
        # A dry run is labelled, so it doesn't count as today's X search.
        conn, "signals", ("feeds+x" if include_x else "feeds") + ("" if save else " (dry run)"),
        fetched=summary.found, new=len(summary.judged), duplicates=summary.already_seen,
        invalid=len(summary.errors), passed=len(summary.kept), rejected=len(summary.judged) - len(summary.kept),
        input_tokens=u.input_tokens + u.cache_write_tokens + u.cache_read_tokens,
        output_tokens=u.output_tokens, cost_usd=summary.cost_usd,
    )
    return summary
