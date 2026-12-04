"""Coldbrew command line.

Usage:
    python -m coldbrew.cli fetch [--force] [--source ats] [--company slug] [--limit N]
        check every tracked company that's due, save new jobs, filter them
    python -m coldbrew.cli companies list [--ats X] [--all]
    python -m coldbrew.cli companies add <ats> <slug> [--name "Name"]
    python -m coldbrew.cli companies disable|enable <ats> <slug>
        see and manage the companies Coldbrew watches
    python -m coldbrew.cli discover yc [--limit N] [--recheck]
        free: find YC companies that are hiring and locate their job boards
    python -m coldbrew.cli discover search [--force]
        ~4 cents: today's web searches for new companies on the job boards
    python -m coldbrew.cli filter [--company X]
        re-check every stored job (run after editing config.yaml)
    python -m coldbrew.cli jobs [--status pass|review|reject] [--kept] [--company X] [--limit N]
        show stored jobs and why they got their verdict
    python -m coldbrew.cli classify [--dry-run] [--limit N] [--yes]
        ask Claude to judge and tag every pass/review job not yet classified
    python -m coldbrew.cli auth google
        one-time Google sign-in (email the digest, keep your tracker sheet)
    python -m coldbrew.cli digest [--send]
        build the digest of new kept jobs; preview in your browser, or --send it
    python -m coldbrew.cli mark <job#> <status> [--note "..."]
        record what you did: saved, applied, interviewing, offer, rejected...
    python -m coldbrew.cli tracker
        your pipeline: counts per status and recent applications
    python -m coldbrew.cli sheets setup | sync
        create your Google Sheet tracker, or sync it both ways now
    python -m coldbrew.cli signals [--dry-run] [--no-x] [--force] [--list]
        hiring signals: funding news (free) + today's X searches (~2 cents)
    python -m coldbrew.cli draft job|signal <#> [--again]
        research the company and draft a cold email for you to approve (~10-60 cents)
    python -m coldbrew.cli drafts
        outreach drafts you approved or threw away
    python -m coldbrew.cli auth google-drafts
        one-time, separate Google sign-in that lets Coldbrew create Gmail drafts
    python -m coldbrew.cli setup
        first thing in a new copy: answer questions, and it writes your settings
    python -m coldbrew.cli run
        the whole routine, unattended (what GitHub Actions runs)
    python -m coldbrew.cli db pull | push
        download the cloud copy of the database, or upload yours (once, at setup)

Example:
    python -m coldbrew.cli companies add greenhouse anthropic
    python -m coldbrew.cli fetch
"""

import argparse
import os
import subprocess
import tempfile
import sys
import time
import webbrowser
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic
import httpx
from dotenv import load_dotenv
from rich.console import Console
from rich.progress import Progress
from rich.table import Table

from coldbrew import costs, gmail, google_auth, pipeline, sheets, sources
from coldbrew.config import load_config
from coldbrew.db import archive, store
from coldbrew.db.store import PROJECT_ROOT
from coldbrew.digest.builder import build_digest
from coldbrew.filters import classifier, rules
from coldbrew.models import Job, Signal
from coldbrew.discovery import probe, web_search, yc_probe
# coldbrew.outreach (Phase 10) is imported inside the draft commands: it needs
# the Agent SDK, which only your Mac installs (requirements-outreach.txt).
from coldbrew.sources import x_search

console = Console()

STATUS_STYLE = {rules.PASS: "green", rules.REVIEW: "yellow", rules.REJECT: "red"}


def format_age(hours: float | None) -> str:
    """Turn hours into something readable: '5h', '3d'."""
    if hours is None:
        return "?"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def print_jobs(jobs: list[Job], title: str, show_reasons: bool = True) -> None:
    table = Table(title=title, show_lines=show_reasons)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("Posted", justify="right", style="cyan", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Company", style="magenta")
    table.add_column("Title", style="bold")
    table.add_column("Location")
    if show_reasons:
        table.add_column("Why", style="dim", ratio=2)
    table.add_column("Link", style="dim", overflow="fold")
    for job in jobs:
        status = job.filter_status or "-"
        row = [
            str(job.id),
            format_age(job.hours_since_posted()),
            f"[{STATUS_STYLE.get(status, 'white')}]{status}[/]",
            job.company, job.title, job.location,
        ]
        if show_reasons:
            row.append("\n".join(job.filter_reasons))
        row.append(job.url)
        table.add_row(*row)
    console.print(table)


def format_counts(counts: Counter) -> str:
    return (f"[green]{counts[rules.PASS]} pass[/green] · "
            f"[yellow]{counts[rules.REVIEW]} review[/yellow] · "
            f"[red]{counts[rules.REJECT]} reject[/red]")


def cmd_fetch(force: bool, source: str | None, slug: str | None, limit: int | None, show: int,
              time_limit_min: float | None = None) -> int:
    cfg = load_config()
    conn = store.connect()
    due = store.companies_due(conn, cfg["fetch"]["hours_between_checks"], force=force or bool(slug))
    due = [c for c in due if (not source or c["ats"] == source) and (not slug or c["slug"] == slug.lower())]
    total = min(len(due), limit) if limit else len(due)
    if not total:
        tracked = len(store.list_companies(conn, active_only=True))
        if not tracked:
            console.print("No companies tracked yet. Try: python -m coldbrew.cli discover yc  "
                          "(or companies add greenhouse anthropic)")
        else:
            console.print(f"All {tracked} companies were checked recently. Use --force to check again now.")
        return 0

    with Progress(console=console) as progress:
        task = progress.add_task(f"Checking {total} companies", total=total)
        summary = pipeline.fetch_all(conn, cfg, force, source, slug, limit,
                                     on_progress=lambda: progress.advance(task),
                                     time_limit_s=time_limit_min * 60 if time_limit_min else None)

    table = Table(title="Fetch results")
    for col in ("Source", "Companies", "Jobs seen", "New", "Already had", "Invalid", "Gone (404)", "Errors"):
        table.add_column(col, justify="right" if col != "Source" else "left")
    for ats, s in sorted(summary.per_source.items()):
        table.add_row(ats, str(s["companies"]), str(s["fetched"]), f"[green]{s['new']}[/green]",
                      str(s["duplicates"]), str(s["invalid"]), str(s["not_found"]), str(s["errors"]))
    console.print(table)
    if summary.filtered:
        console.print(f"Filtered {sum(summary.filtered.values())} new jobs: {format_counts(summary.filtered)}")
    for label in summary.deactivated:
        console.print(f"[yellow]Stopped tracking {label}: board gone {cfg['fetch']['max_failures']} checks in a row.[/yellow]")
    if summary.left_for_later:
        console.print(f"Time limit ({time_limit_min:g} min) reached: {summary.left_for_later} companies "
                      "left for the next run, which checks them first.")
    if summary.errors:
        console.print(f"[yellow]{len(summary.errors)} problems[/yellow] (first {min(5, len(summary.errors))}):")
        for e in summary.errors[:5]:
            console.print(f"  [dim]{e}[/dim]")

    keepers = store.list_jobs(conn, limit=show, status=rules.PASS)
    if summary.filtered[rules.PASS] and keepers:
        print_jobs(keepers, f"Newest jobs that passed the rules (showing {len(keepers)})", show_reasons=False)
    console.print("[dim]Next: python -m coldbrew.cli classify --dry-run[/dim]")
    return 0


def cmd_companies_list(ats: str | None, show_all: bool) -> int:
    conn = store.connect()
    rows = store.list_companies(conn, active_only=not show_all, ats=ats)
    if not rows:
        console.print("No companies tracked yet. Try: python -m coldbrew.cli discover yc")
        return 0
    table = Table(title=f"Tracked companies: {len(rows)}")
    for col in ("Name", "Board", "Slug", "Found via", "Match", "Jobs", "Last checked", "Status"):
        table.add_column(col)
    for r in rows:
        status = "[green]active[/green]" if r["active"] else "[red]off[/red]"
        if r["consecutive_failures"]:
            status += f" [yellow]({r['consecutive_failures']}x not found)[/yellow]"
        match = r["match_confidence"] if r["match_confidence"] == "confirmed" else f"[yellow]{r['match_confidence']}[/yellow]"
        table.add_row(r["name"], r["ats"], r["slug"], r["discovered_via"], match,
                      "-" if r["last_job_count"] is None else str(r["last_job_count"]),
                      (r["last_checked_at"] or "never")[:16].replace("T", " "), status)
    console.print(table)
    by_ats = Counter(r["ats"] for r in rows)
    console.print("[dim]" + " · ".join(f"{n} {a}" for a, n in sorted(by_ats.items())) + "[/dim]")
    return 0


def cmd_companies_add(ats: str, slug: str, name: str | None) -> int:
    slug = slug.lower()
    conn = store.connect()
    if ats == "yc":
        hit_name = None  # YC pages aren't probed; the fetch will tell us if it's wrong
    else:
        # Check the board before tracking it, so a typo doesn't sit there failing.
        try:
            hit = probe.probe(ats, slug, raise_errors=True)
        except httpx.HTTPStatusError as e:
            console.print(f"[red]Couldn't check {ats}/{slug}: the board answered {e.response.status_code}[/red] "
                          f"({'rate-limited, try again in a while' if e.response.status_code == 429 else 'try again later'}).")
            return 1
        except httpx.HTTPError as e:
            console.print(f"[red]Couldn't reach {ats}:[/red] {e}")
            return 1
        if not hit:
            console.print(f"[red]No {ats} board with open jobs at '{slug}'.[/red] "
                          f"Check the slug in the company's job-board URL.")
            return 1
        hit_name = hit.board_name
        console.print(f"Found {hit.job_count} open jobs on {ats}/{slug}.")
    final_name = name or hit_name or slug.replace("-", " ").title()
    if store.add_company(conn, final_name, ats, slug, "manual"):
        console.print(f"[green]Now tracking {final_name}[/green] ({ats}/{slug}). Run: python -m coldbrew.cli fetch")
    else:
        store.set_company_active(conn, ats, slug, True)
        console.print(f"Already tracking {ats}/{slug} (made sure it's switched on).")
    return 0


def cmd_companies_toggle(ats: str, slug: str, active: bool) -> int:
    conn = store.connect()
    if not store.set_company_active(conn, ats, slug.lower(), active):
        console.print(f"[red]Not tracking {ats}/{slug}.[/red] See: python -m coldbrew.cli companies list --all")
        return 1
    console.print(f"{ats}/{slug} switched {'on' if active else 'off'}.")
    return 0


def cmd_discover_yc(limit: int | None, recheck: bool) -> int:
    cfg = load_config()
    conn = store.connect()
    console.print("Downloading YC's list of hiring companies...")
    with Progress(console=console) as progress:
        task = progress.add_task("Looking for job boards", total=None)

        def tick():
            progress.advance(task)

        counts = yc_probe.discover(conn, cfg, recheck=recheck, limit=limit, on_progress=tick)
    console.print(
        f"Checked {counts['checked']} companies ({counts['already_tracked']} already tracked): "
        f"[green]{counts['on_job_board']} on Ashby/Greenhouse/Lever[/green] · "
        f"{counts['yc_page_only']} via their YC job page"
    )
    if counts["left_for_later"]:
        console.print(f"[dim]{counts['left_for_later']} more not checked yet (--limit). Run again to continue.[/dim]")
    store.log_run(conn, "discover_yc", "yc-oss", counts["checked"], counts["on_job_board"] + counts["yc_page_only"], 0, 0)
    console.print("[dim]Slug guesses marked 'probable' are worth a glance: companies list --ats ashby[/dim]")
    console.print("[dim]Next: python -m coldbrew.cli fetch[/dim]")
    return 0


def cmd_discover_search(force: bool) -> int:
    cfg = load_config()
    conn = store.connect()
    today = datetime.now(timezone.utc).date().isoformat()
    ran_today = conn.execute(
        "SELECT COUNT(*) FROM runs WHERE source = 'discover_search' AND started_at >= ?", (today,)
    ).fetchone()[0]
    if ran_today and not force:
        console.print("Already searched today (each day has a fixed set of searches). Use --force to run again.")
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No ANTHROPIC_API_KEY found.[/red] Put your key in .env (see .env.example).")
        return 1

    d = cfg["discovery"]["web_search"]
    cap = cfg["costs"]["monthly_cap_usd"]
    spent = costs.month_to_date_usd(conn)
    if spent >= cap:
        console.print(f"[red]Monthly cap reached (${spent:.2f} of ${cap:.2f}).[/red] Not searching.")
        return 1
    for keyword, ats in web_search.plan_queries(cfg):
        console.print(f"  [dim]searching {ats} for \"{keyword}\"[/dim]")

    try:
        counts = web_search.discover(conn, cfg, anthropic.Anthropic())
    except anthropic.AuthenticationError:
        console.print("[red]Anthropic rejected the API key.[/red] Check ANTHROPIC_API_KEY in .env.")
        return 1

    usage = classifier.Usage(input_tokens=counts["input_tokens"], output_tokens=counts["output_tokens"])
    run_cost = costs.cost_usd(usage, d["model"], cfg) + costs.web_search_usd(counts["searches"], cfg)
    store.log_run(conn, "discover_search", "web_search", counts["urls"], counts["new_companies"], counts["already_tracked"], 0,
                  input_tokens=counts["input_tokens"], output_tokens=counts["output_tokens"], cost_usd=run_cost)

    console.print(
        f"{counts['searches']} searches · {counts['urls']} job links · "
        f"[green]{counts['new_companies']} new companies[/green] · {counts['already_tracked']} already tracked · "
        f"{counts['no_open_jobs']} with no open jobs"
    )
    for e in counts["errors"]:
        console.print(f"  [yellow]{e}[/yellow]")
    console.print(f"Cost: [bold]${run_cost:.4f}[/bold] · this month ${costs.month_to_date_usd(conn):.3f} of ${cap:.2f}")
    return 0

def x_searched_today(conn) -> bool:
    today = datetime.now(timezone.utc).date().isoformat()
    return bool(conn.execute("SELECT 1 FROM runs WHERE source = 'signals' AND target = 'feeds+x' "
                             "AND started_at >= ? LIMIT 1", (today,)).fetchone())


def signal_who(signal: Signal) -> str:
    """The person to show: a named founder, else (for posts) whose account it is."""
    if signal.founder:
        return f"founder {signal.founder}"
    return f"posted by {signal.posted_by}" if signal.posted_by else ""


def print_signals(signals: list[Signal], title: str, show_dropped: bool = True) -> None:
    table = Table(title=title, show_lines=False)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("", width=2)
    table.add_column("When", no_wrap=True)
    table.add_column("Company")
    table.add_column("What")
    table.add_column("Headline / why")
    now = datetime.now(timezone.utc)
    for sig in signals:
        if not sig.keep and not show_dropped:
            continue
        mark = "[green]✓[/green]" if sig.keep else "[dim]✗[/dim]"
        when = sig.published_at or sig.first_seen_at
        what = (" · ".join(x for x in (sig.stage if sig.stage not in ("none", "unknown") else None, sig.amount) if x)
                if sig.kind == "funding" else (sig.role or "hiring post"))
        who = signal_who(sig)
        table.add_row(str(sig.id or ""), mark, format_age((now - when).total_seconds() / 3600 if when else None),
                      sig.company or "[dim]?[/dim]", what + (f"\n[dim]{who}[/dim]" if who else ""),
                      f"{sig.headline[:90]}\n[dim]{sig.reason or ''}[/dim]")
    console.print(table)


def cmd_signals(dry_run: bool = False, no_x: bool = False, force: bool = False, list_only: bool = False) -> int:
    cfg = load_config()
    conn = store.connect()
    if list_only:
        print_signals(store.list_signals(conn), "Recent kept signals")
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No ANTHROPIC_API_KEY found.[/red] Put your key in .env (see .env.example).")
        return 1
    cap = cfg["costs"]["monthly_cap_usd"]
    budget = cap - costs.month_to_date_usd(conn)
    if budget <= 0:
        console.print(f"[red]Monthly cap reached (${cap:.2f}).[/red] Not checking signals.")
        return 1

    x_cfg = cfg["signals"]["x_search"]
    include_x = x_cfg["enabled"] and not no_x and (force or dry_run or not x_searched_today(conn))
    if x_cfg["enabled"] and not no_x and not include_x:
        console.print("[dim]X already searched today; reading the news feeds only (use --force to search again).[/dim]")
    for feed in cfg["signals"]["funding"]["feeds"]:
        console.print(f"  [dim]reading {feed['name']}[/dim]")
    if include_x:
        for query in x_search.plan_queries(cfg):
            console.print(f"  [dim]searching X for {query}[/dim]")

    try:
        summary = pipeline.collect_signals(conn, cfg, anthropic.Anthropic(), include_x,
                                           save=not dry_run, budget_usd=budget)
    except anthropic.AuthenticationError:
        console.print("[red]Anthropic rejected the API key.[/red] Check ANTHROPIC_API_KEY in .env.")
        return 1

    if summary.judged:
        print_signals(summary.judged, "New signals" + (" (dry run: nothing saved)" if dry_run else ""))
    console.print(f"Found {summary.found} · {summary.too_old} too old · {summary.already_seen} seen before · "
                  f"{len(summary.judged)} new: [green]{len(summary.kept)} kept[/green] · "
                  f"{len(summary.judged) - len(summary.kept)} dropped"
                  + (f" · {summary.searches} X searches" if summary.searches else ""))
    for e in summary.errors:
        console.print(f"  [yellow]{e}[/yellow]")
    if summary.left_for_budget:
        console.print(f"[yellow]{summary.left_for_budget} signals wait: this month's ${cap:.2f} cap is reached.[/yellow]")
    console.print(f"Cost: [bold]${summary.cost_usd:.4f}[/bold] · this month ${costs.month_to_date_usd(conn):.3f} of ${cap:.2f}")
    if dry_run:
        console.print("[dim]Dry run: nothing saved. Save them with: python -m coldbrew.cli signals[/dim]")
    return 0


def cmd_filter(company: str | None) -> int:
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=None, company=company)
    if not jobs:
        console.print("No jobs stored yet. Try: python -m coldbrew.cli fetch")
        return 0
    before = Counter(j.filter_status for j in jobs)
    counts = pipeline.run_filter(conn, jobs)
    console.print(f"Re-checked {len(jobs)} jobs: {format_counts(counts)}")
    changed = sum(abs(counts[s] - before[s]) for s in (rules.PASS, rules.REVIEW, rules.REJECT)) // 2
    if before[None] == 0:
        console.print(f"[dim]About {changed} jobs changed verdict since the last check.[/dim]")
    return 0


def print_kept(jobs: list[Job], title: str) -> None:
    """The view you'll actually use: Claude's keepers with their tags."""
    table = Table(title=title, show_lines=True)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("Posted", justify="right", style="cyan", no_wrap=True)
    table.add_column("Fit", no_wrap=True)
    table.add_column("Company", style="magenta")
    table.add_column("Title", style="bold")
    table.add_column("Tags")
    table.add_column("Why it fits", ratio=2)
    table.add_column("Link", style="dim", overflow="fold")
    for job in jobs:
        fit_style = "green" if job.ai_fit == "high" else "yellow"
        table.add_row(
            str(job.id),
            format_age(job.hours_since_posted()),
            f"[{fit_style}]{job.ai_fit}[/]",
            job.company,
            f"{job.title}\n[dim]{job.location}[/dim]",
            f"{job.ai_track}\n{job.ai_timing}\n[dim]exp: {job.ai_experience}[/dim]",
            job.ai_reason,
            job.url,
        )
    console.print(table)


def cmd_jobs(company: str | None, status: str | None, kept: bool, limit: int) -> int:
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=limit, company=company, status=status, kept=kept)
    total = store.count_jobs(conn, company=company, status=status, kept=kept)
    if not jobs:
        console.print("No matching jobs stored.")
        return 0
    label = " · ".join(x for x in [company, status, "kept by Claude" if kept else None] if x) or "all"
    heading = f"Stored jobs ({label}): {total} total (showing {len(jobs)})"
    if kept:
        print_kept(jobs, heading)
    else:
        print_jobs(jobs, heading)
    return 0


def cmd_classify(dry_run: bool, limit: int | None, yes: bool) -> int:
    cfg = load_config()
    model = cfg["classifier"]["model"]
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=limit, to_classify=True)
    if not jobs:
        console.print("Nothing to classify: every pass/review job already has Claude's verdict.")
        return 0

    schema = classifier.build_schema(cfg)
    system_prompt = classifier.build_system_prompt(cfg)

    # Estimate before spending anything.
    estimate = costs.estimate_usd(
        [len(classifier.build_user_message(j)) for j in jobs], len(system_prompt), model, cfg,
    )
    spent = costs.month_to_date_usd(conn)
    cap = cfg["costs"]["monthly_cap_usd"]
    console.print(f"{len(jobs)} jobs to classify with [bold]{model}[/bold] · estimated cost ~${estimate:.3f}")
    console.print(f"[dim]Spent this month so far: ${spent:.3f} of your ${cap:.2f} cap[/dim]")
    if dry_run:
        console.print("[dim]Dry run: nothing sent to Claude.[/dim]")
        return 0

    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No ANTHROPIC_API_KEY found.[/red] Put your key in .env (see .env.example).")
        return 1

    # Guardrails: ask before an unusually expensive run, or one that crosses the cap.
    over_cap = spent + estimate > cap
    if over_cap:
        console.print(f"[yellow]Warning: this run would take you past your ${cap:.2f} monthly cap.[/yellow]")
    if (over_cap or estimate > cfg["classifier"]["confirm_above_usd"]) and not yes:
        if input("Continue? [y/N] ").strip().lower() != "y":
            console.print("Cancelled.")
            return 0

    with Progress(console=console) as progress:
        task = progress.add_task("Classifying", total=len(jobs))
        try:
            result = pipeline.classify_pending(conn, cfg, anthropic.Anthropic(), jobs,
                                               on_progress=lambda: progress.advance(task))
        except anthropic.AuthenticationError:
            console.print("[red]Anthropic rejected the API key.[/red] Check ANTHROPIC_API_KEY in .env.")
            return 1
    for line in result.errors:
        console.print(f"[yellow]{line}[/yellow]")
    counts, total_usage, run_cost = result.counts, result.usage, result.cost_usd

    console.print(
        f"Classified {len(jobs)}: [green]{counts['kept']} kept[/green] · "
        f"[red]{counts['dropped']} dropped[/red]" + (f" · [yellow]{counts['error']} errors (retried next run)[/yellow]" if counts["error"] else "")
    )
    console.print(
        f"Cost: [bold]${run_cost:.4f}[/bold] · tokens in {total_usage.input_tokens:,} "
        f"(+{total_usage.cache_read_tokens:,} from cache, {total_usage.cache_write_tokens:,} written to cache) · out {total_usage.output_tokens:,}"
    )
    month = costs.month_to_date_usd(conn)
    style = "red" if month > cap else "dim"
    console.print(f"[{style}]This month: ${month:.3f} of ${cap:.2f} cap[/]")
    console.print("[dim]See the keepers with: python -m coldbrew.cli jobs --kept[/dim]")
    return 0


GOOGLE_SETUP = """[bold]One-time Google setup[/bold] (about 10 minutes):
  1. https://console.cloud.google.com -> create a project (any name, e.g. Coldbrew)
  2. APIs & Services -> Library -> enable "Gmail API" and "Google Sheets API"
  3. Google Auth platform -> Branding: app name Coldbrew, your email as support contact
     Audience: choose Personal if offered (sign-ins don't expire weekly, needed for
     scheduled runs). Otherwise External, and add your own Gmail under Test users.
  4. Clients -> Create client -> Application type: Desktop app -> Create -> Download JSON
  5. Save that file as credentials.json in {root}
  6. Run this command again."""


def cmd_auth_google() -> int:
    if not google_auth.CREDENTIALS_PATH.exists():
        console.print(GOOGLE_SETUP.format(root=PROJECT_ROOT))
        return 1
    console.print("Opening your browser to sign in to Google...")
    console.print("[dim]Google may warn that the app isn't verified: that's your own app. "
                  "Click Continue, and tick both permissions.[/dim]")
    try:
        google_auth.sign_in()
    except google_auth.GoogleNotReady as e:
        console.print(f"[red]{e}[/red]")
        return 1
    console.print(f"[green]Signed in.[/green] Saved {google_auth.TOKEN_PATH.name} (git-ignored). Coldbrew can "
                  "send email as you and use files it creates in your Drive, nothing else.")
    console.print("[dim]Next: python -m coldbrew.cli sheets setup[/dim]")
    return 0


def cmd_auth_google_drafts() -> int:
    if not google_auth.CREDENTIALS_PATH.exists():
        console.print(GOOGLE_SETUP.format(root=PROJECT_ROOT))
        return 1
    console.print("Opening your browser for the drafts sign-in (permission: create Gmail drafts)...")
    console.print("[dim]Google will warn that the app isn't verified and that this permission is sensitive: "
                  "that's your own app. Click Advanced, then Go to ColdBrew, and allow it.[/dim]")
    try:
        google_auth.sign_in(google_auth.DRAFT_SCOPES, google_auth.DRAFTS_TOKEN_PATH)
    except google_auth.GoogleNotReady as e:
        console.print(f"[red]{e}[/red]")
        return 1
    console.print(f"[green]Signed in.[/green] Saved {google_auth.DRAFTS_TOKEN_PATH.name} (git-ignored, stays on "
                  "this Mac). Coldbrew uses it only to create drafts, never to send.")
    return 0


def cmd_digest(send: bool, sync: bool = True) -> int:
    cfg = load_config()
    conn = store.connect()
    digest = build_digest(conn, cfg)
    count = len(digest.job_ids)
    console.print(f"Digest: [bold]{digest.subject}[/bold]"
                  + (f" · {digest.held_back} more held for next time" if digest.held_back else ""))

    if not send:
        # Preview: write the email to a file and open it. Sends and marks nothing.
        path = PROJECT_ROOT / cfg["digest"]["preview_file"]
        path.write_text(digest.html)
        webbrowser.open(path.as_uri())
        console.print(f"Preview saved to {path.name} and opened in your browser. Nothing was sent.")
        console.print("[dim]Send it with: python -m coldbrew.cli digest --send[/dim]")
        return 0

    if digest.is_empty and not cfg["digest"]["send_when_empty"]:
        console.print("Nothing new to send (send_when_empty is off in config.yaml).")
        return 0
    to = os.environ.get("DIGEST_TO", "").strip()
    if not to:
        console.print("[red]No DIGEST_TO in .env.[/red] Add your own email address there (see .env.example).")
        return 1

    try:
        message_id = gmail.send(gmail.build_message(to, digest.subject, digest.html, digest.text))
    except google_auth.GoogleNotReady as e:
        console.print(f"[red]{e}[/red]")
        return 1
    except Exception as e:  # network or Gmail API error: report it, mark nothing
        console.print(f"[red]Gmail didn't accept the email:[/red] {e}")
        console.print("[dim]No jobs were marked as sent, so they'll be in the next digest.[/dim]")
        return 1

    # Only now, with Gmail's confirmation, do we mark these jobs as emailed.
    store.mark_digested(conn, digest.job_ids)
    store.mark_signals_digested(conn, digest.signal_ids)
    store.log_run(conn, "digest", "gmail", fetched=count, new=count, duplicates=0, invalid=0)
    console.print(f"[green]Sent to {to}[/green] (Gmail id {message_id}). {count} jobs"
                  + (f" and {len(digest.signal_ids)} signals" if digest.signal_ids else "") + " marked as emailed.")

    if sync and cfg["sheets"]["sync_after_digest"] and os.environ.get("SHEET_ID", "").strip():
        # The email already went out, so a sync problem is a warning, not a failure.
        if run_sheet_sync(conn, cfg) != 0:
            console.print("[yellow]The digest was sent; only the sheet sync failed. Retry with: sheets sync[/yellow]")
    return 0


def cmd_mark(job_id: int, status: str, note: str | None) -> int:
    conn = store.connect()
    job = store.get_job(conn, job_id)
    if not job:
        console.print(f"[red]No job #{job_id}.[/red] Job numbers are in the digest and in `jobs`.")
        return 1
    today = sheets.today_in(load_config()["digest"]["timezone"])
    store.set_status(conn, job_id, status, note, today)
    job = store.get_job(conn, job_id)
    console.print(f"#{job_id} [bold]{job.title}[/bold] at {job.company}: [green]{status}[/green]"
                  + (f" (applied {job.applied_at})" if job.applied_at else "")
                  + (f"\n  [dim]Notes: {job.notes}[/dim]" if job.notes else ""))
    if load_config()["run"]["cloud"]:
        console.print("[yellow]Note: GitHub holds the main copy of your data, so this local change will be "
                      "overwritten by the next cloud run. Change the Status column in your sheet instead.[/yellow]")
    elif os.environ.get("SHEET_ID", "").strip():
        console.print("[dim]Your sheet picks this up at the next sync (after a digest, or: sheets sync).[/dim]")
    return 0


def cmd_tracker() -> int:
    conn = store.connect()
    jobs = store.jobs_for_tracker(conn)
    if not jobs:
        console.print("Nothing tracked yet: jobs appear here once they're in a digest or you `mark` them.")
        return 0
    counts = Counter(j.status or "new" for j in jobs)
    console.print("  ·  ".join(f"{counts[s]} {s}" for s in store.STATUSES if counts[s]))
    active = [j for j in jobs if j.status in ("saved", "applied", "interviewing", "offer")]
    if active:
        table = Table(title="In progress")
        for col in ("#", "Status", "Company", "Title", "Applied", "Notes"):
            table.add_column(col)
        for j in sorted(active, key=lambda j: store.STATUSES.index(j.status), reverse=True):
            table.add_row(str(j.id), j.status, j.company, j.title, j.applied_at or "", j.notes or "")
        console.print(table)
    return 0


def sheet_id_or_none() -> str | None:
    sheet_id = os.environ.get("SHEET_ID", "").strip()
    if not sheet_id:
        console.print("[red]No SHEET_ID in .env.[/red] Create your tracker with: python -m coldbrew.cli sheets setup")
    return sheet_id or None


def run_sheet_sync(conn, cfg: dict) -> int:
    sheet_id = sheet_id_or_none()
    if not sheet_id:
        return 1
    try:
        plan = sheets.sync(conn, sheets.service(), sheet_id, cfg["digest"]["timezone"])
    except google_auth.GoogleNotReady as e:
        console.print(f"[red]{e}[/red]")
        return 1
    except Exception as e:  # network or Sheets API error; nothing in the database changed
        console.print(f"[red]Google Sheets didn't accept the sync:[/red] {e}")
        return 1
    console.print(f"Sheet synced: {len(plan.new_rows)} new rows · {len(plan.cell_updates)} rows updated · "
                  f"{len(plan.db_updates)} changes from the sheet saved here")
    for line in plan.conflicts + plan.warnings:
        console.print(f"  [yellow]{line}[/yellow]")
    if plan.deleted:
        console.print(f"  [dim]{plan.deleted} jobs whose rows you deleted were left out.[/dim]")
    return 0


def cmd_sheets(action: str) -> int:
    cfg = load_config()
    conn = store.connect()
    if action == "sync":
        return run_sheet_sync(conn, cfg)

    if os.environ.get("SHEET_ID", "").strip():
        console.print("You already have a tracker (SHEET_ID is set in .env). "
                      "To start over, remove SHEET_ID from .env first.")
        return 1
    try:
        sheet_id, url = sheets.create_tracker(sheets.service(), cfg["sheets"]["title"])
    except google_auth.GoogleNotReady as e:
        console.print(f"[red]{e}[/red]")
        return 1
    console.print(f"[green]Created your tracker:[/green] {url}")
    console.print(f"Add this line to .env so Coldbrew can find it:\n\n  SHEET_ID={sheet_id}\n")
    console.print("[dim]Then fill it with: python -m coldbrew.cli sheets sync[/dim]")
    return 0


# --- Unattended runs (Phase 8) ----------------------------------------------


def print_brief(brief, result) -> None:
    table = Table(title=f"What Coldbrew found about {brief.company}", show_lines=True)
    table.add_column("", width=10, style="dim")
    table.add_column("Fact")
    table.add_column("Source", style="dim", overflow="fold")
    for f in brief.facts:
        table.add_row(f.kind, f.fact + (f" [dim]({f.date})[/dim]" if f.date else "") + f'\n[dim]"{f.evidence}"[/dim]',
                      f.source_url)
    console.print(table)
    for f, why in brief.removed:
        console.print(f"  [yellow]removed:[/yellow] {f.fact} [dim]({why})[/dim]")
    if brief.contact:
        c = brief.contact
        console.print(f"Write to: [bold]{c.name}[/bold], {c.role}"
                      + (f" · {c.email}" if c.email else " · [dim]no published email: add it in Gmail[/dim]")
                      + f"\n  [dim]{c.source_url}[/dim]")
    else:
        console.print("Write to: [yellow]no person found on the pages read[/yellow]")
    if brief.contact_note:
        console.print(f"  [yellow]{brief.contact_note}[/yellow]")
    console.print(f"[dim]Not found: {brief.not_found}[/dim]")
    console.print(f"[dim]{len(result.searches)} searches · {len(result.pages) - 1} pages read · "
                  f"{result.turns} turns · ${result.cost_usd:.3f}[/dim]")


def print_draft(draft, profile, warnings: list[str]) -> None:
    from coldbrew.outreach import writer
    console.rule("Draft")
    console.print(f"[bold]Subject:[/bold] {draft.subject}\n")
    console.print(writer.full_text(draft, profile), markup=False, highlight=False)
    for w in warnings:
        console.print(f"  [yellow]check: {w}[/yellow]")
    console.rule()


def load_lead(conn, kind: str, lead_id: int):
    from coldbrew.outreach import research
    if kind == "job":
        job = store.get_job(conn, lead_id)
        return research.Lead.from_job(job) if job else None
    signal = store.get_signal(conn, lead_id)
    return research.Lead.from_signal(signal) if signal else None


def cmd_draft(kind: str, lead_id: int, again: bool = False, ask=input) -> int:
    """Research -> brief -> draft -> YOUR decision. The approval step is the
    point: nothing reaches Gmail until you type a, and even then it's a draft."""
    # A person has to be here to approve, so never run where nobody can answer
    # (a scheduled run, a pipe). Tests pass their own `ask`.
    if ask is input and not sys.stdin.isatty():
        console.print("[red]draft needs you at the keyboard to approve; it can't run unattended.[/red]")
        return 1
    try:
        from coldbrew.outreach import profile as outreach_profile, research, writer
    except ImportError:
        console.print("[red]The research agent isn't installed.[/red] Run: pip install -r requirements-outreach.txt")
        return 1
    cfg = load_config()
    conn = store.connect()
    lead = load_lead(conn, kind, lead_id)
    if lead is None:
        console.print(f"[red]No {kind} #{lead_id}.[/red] Find numbers with `jobs --kept` or `signals --list`.")
        return 1
    previous = store.drafts_for_lead(conn, kind, lead_id)
    if previous and not again:
        last = previous[-1]
        console.print(f"Already drafted for this {kind} ({last['status']}, {last['created_at'][:10]}): "
                      f"{last['subject']}\nUse --again to research and draft it again.")
        return 0
    try:
        profile = outreach_profile.load_profile()
    except outreach_profile.ProfileMissing as e:
        console.print(f"[red]{e}[/red]")
        return 1
    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No ANTHROPIC_API_KEY found.[/red] Put your key in .env (see .env.example).")
        return 1
    cap = cfg["costs"]["monthly_cap_usd"]
    left = cap - costs.month_to_date_usd(conn)
    if left < cfg["outreach"]["research"]["max_budget_usd"]:
        console.print(f"[red]Not enough left under this month's ${cap:.2f} cap for a draft.[/red]")
        return 1

    started = time.monotonic()
    console.print(f"Researching [bold]{lead.company or lead.title}[/bold] (the agent decides what to look up)...")
    result = research.research(lead, cfg, on_step=lambda step: console.print(f"  [dim]{step}[/dim]"))
    spent = result.cost_usd

    def log(note: str) -> None:
        store.log_run(conn, "draft", f"{kind} {lead_id} {note}", 0, 0, 0, 0,
                      cost_usd=spent, duration_s=time.monotonic() - started)

    if result.error:
        console.print(f"[red]Research didn't finish: {result.error}.[/red] (${spent:.3f})")
        log("failed")
        return 1
    brief = result.brief
    print_brief(brief, result)
    if not brief.facts:
        console.print("[yellow]No fact passed the check, so there's nothing true to write from. Stopping.[/yellow]")
        log("no facts")
        return 1

    client = anthropic.Anthropic()
    draft, feedback = None, None
    while True:
        new, usage, error = writer.write_draft(client, lead, brief, profile, cfg, previous=draft, feedback=feedback)
        spent += costs.cost_usd(usage, cfg["outreach"]["writer"]["model"], cfg)
        if error:
            console.print(f"[red]{error}[/red]")
            if draft is None:
                log("failed")
                return 1
        else:
            draft = new
        warnings = writer.check_draft(draft, brief, profile, cfg["outreach"]["max_words"])
        print_draft(draft, profile, warnings)
        choice = ask("[a]pprove → Gmail draft · [r]evise · [d]iscard: ").strip().lower()[:1]
        if choice == "r":
            feedback = ask("What should change? ").strip()
            if feedback:
                continue
            choice = ask("[a]pprove · [d]iscard: ").strip().lower()[:1]
        if choice in ("a", "d"):
            break
        console.print("[dim]Type a, r or d.[/dim]")
        feedback = None

    to = brief.contact.email if brief.contact else None
    gmail_id = None
    if choice == "a":
        message = gmail.build_draft(to, draft.subject, writer.full_html(draft, profile),
                                    writer.full_text(draft, profile))
        try:
            gmail_id = gmail.create_draft(message)
        except google_auth.GoogleNotReady as e:
            console.print(f"[red]{e}[/red] The draft is saved in Coldbrew; run `draft {kind} {lead_id} --again` after.")
            choice = "d"
    status = "approved" if choice == "a" else "discarded"
    store.save_draft(conn, kind, lead_id, brief.company, to, draft.subject, writer.full_text(draft, profile),
                     brief.to_json(), status, gmail_id, spent)
    log(status)
    if status == "approved":
        console.print(f"[green]Saved to your Gmail Drafts.[/green] Coldbrew never sends: open Gmail, "
                      f"check it, {'add the address, ' if not to else ''}and send it yourself "
                      f"(Tuesday to Thursday, 8-9am their time, works best).")
    else:
        console.print("Discarded. Nothing went to Gmail.")
    console.print(f"Cost: [bold]${spent:.3f}[/bold]")
    return 0


def cmd_drafts() -> int:
    rows = store.list_drafts(store.connect())
    if not rows:
        console.print("No drafts yet. Start one with: python -m coldbrew.cli draft job <#>")
        return 0
    table = Table(title="Outreach drafts")
    for col in ("#", "Date", "For", "Company", "Subject", "To", "Status", "Cost"):
        table.add_column(col)
    for r in rows:
        table.add_row(str(r["id"]), r["created_at"][:10], f"{r['lead_kind']} {r['lead_id']}", r["company"] or "",
                      r["subject"], r["to_email"] or "[dim]-[/dim]",
                      "[green]in Gmail[/green]" if r["status"] == "approved" else "[dim]discarded[/dim]",
                      f"${r['cost_usd']:.2f}")
    console.print(table)
    return 0


NEXT_STEPS = """
[bold]Next steps[/bold] (the README has the details):
  1. Check it works:  python -m coldbrew.cli fetch   then   python -m coldbrew.cli classify
  2. Google (digest email + tracker sheet): put credentials.json in this folder, then
       python -m coldbrew.cli auth google      and      python -m coldbrew.cli sheets setup
  3. Run it in the cloud: add 4 secrets to your GitHub copy (ANTHROPIC_API_KEY,
     GOOGLE_TOKEN_JSON, DIGEST_TO, SHEET_ID), then  python -m coldbrew.cli db push
  4. Outreach drafts (optional):  pip install -r requirements-outreach.txt
       python -m coldbrew.cli auth google-drafts      then      python -m coldbrew.cli draft job <#>
"""


def cmd_setup(ask=None, ask_secret=None) -> int:
    from getpass import getpass
    from coldbrew import setup_wizard

    def default_ask(question: str, default: str) -> str:
        shown = f" [dim]({default})[/dim]" if default else ""
        return console.input(f"{question}{shown}: ").strip() or default

    console.print("Coldbrew setup. Press Enter to keep the value in brackets.\n")
    try:
        setup_wizard.run(ask or default_ask, ask_secret or getpass, console.print)
    except setup_wizard.SetupError as e:
        console.print(f"[red]{e}[/red] Nothing was changed.")
        return 1
    except (KeyboardInterrupt, EOFError):
        console.print("\nStopped. Nothing was changed.")
        return 1
    console.print(NEXT_STEPS)
    return 0


def classify_within_budget() -> int:
    """`classify` for when nobody's there to answer "Continue?": never spend
    past the monthly cap. Whatever doesn't fit waits (and the run says so)."""
    cfg = load_config()
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=None, to_classify=True)
    if not jobs:
        console.print("Nothing new to classify.")
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        console.print("[red]No ANTHROPIC_API_KEY.[/red]")
        return 1
    per_run = cfg["classifier"]["run_max_jobs"]
    waiting = max(len(jobs) - per_run, 0)
    jobs = jobs[:per_run]   # newest postings first (list_jobs orders by posted_at)
    cap = cfg["costs"]["monthly_cap_usd"]
    budget = max(cap - costs.month_to_date_usd(conn), 0)
    try:
        result = pipeline.classify_pending(conn, cfg, anthropic.Anthropic(), jobs, budget_usd=budget)
    except anthropic.AuthenticationError:
        console.print("[red]Anthropic rejected the API key.[/red]")
        return 1
    console.print(f"Classified {result.attempted}: {result.counts['kept']} kept · {result.counts['dropped']} dropped"
                  + (f" · {result.counts['error']} errors" if result.counts["error"] else "")
                  + f" · ${result.cost_usd:.4f}")
    if waiting:
        console.print(f"{waiting} more jobs wait for the next run (at most {per_run} per run).")
    if result.left_for_budget:
        # Not a failure: the cap is doing its job. But you should know.
        console.print(f"[yellow]{result.left_for_budget} jobs not classified: this month's ${cap:.2f} cap is reached. "
                      "Raise costs.monthly_cap_usd in config.yaml to include them.[/yellow]")
    return 0


def first_run_today(conn, tz: str) -> bool:
    """True if no scheduled run has happened yet today (your date, not UTC's)."""
    start = datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    return not conn.execute("SELECT 1 FROM runs WHERE source = 'run' AND started_at >= ? LIMIT 1",
                            (start.astimezone(timezone.utc).isoformat(),)).fetchone()


def cmd_run() -> int:
    """The whole routine. Each step runs even if an earlier one failed (a
    Gmail hiccup shouldn't stop job fetching), and the run reports failure at
    the end so GitHub emails you."""
    cfg = load_config()
    conn = store.connect()
    started = time.monotonic()
    morning = first_run_today(conn, cfg["run"]["timezone"])
    has_sheet = bool(os.environ.get("SHEET_ID", "").strip())

    steps = [
        ("Discover: YC companies", morning, lambda: cmd_discover_yc(None, False)),
        ("Discover: web search", morning and bool(os.environ.get("ANTHROPIC_API_KEY")), lambda: cmd_discover_search(False)),
        ("Fetch jobs", True, lambda: cmd_fetch(False, None, None, None, 0,
                                               time_limit_min=cfg["fetch"]["run_time_limit_minutes"])),
        ("Classify (within budget)", True, classify_within_budget),
        # Feeds every run (free); X searches only on the day's first run.
        ("Hiring signals", bool(os.environ.get("ANTHROPIC_API_KEY")),
         lambda: cmd_signals(no_x=not morning)),
        ("Send digest", True, lambda: cmd_digest(send=True, sync=False)),
        ("Sync sheet", has_sheet, lambda: run_sheet_sync(store.connect(), cfg)),
        ("Tidy database", True, lambda: console.print(
            f"Pruned {store.prune(store.connect(), cfg['housekeeping']['prune_after_days'])} old descriptions.") or 0),
    ]
    results = []
    for name, wanted, step in steps:
        if not wanted:
            results.append((name, "skipped"))
            continue
        console.rule(name)
        try:
            ok = step() == 0
        except Exception as e:  # one broken step mustn't stop the others
            console.print(f"[red]{type(e).__name__}: {e}[/red]")
            ok = False
        results.append((name, "ok" if ok else "FAILED"))

    duration = time.monotonic() - started
    store.log_run(conn, "run", "morning" if morning else "routine", 0, 0, 0,
                  sum(r == "FAILED" for _, r in results), duration_s=duration)
    console.rule("Summary")
    for name, outcome in results:
        style = {"ok": "green", "FAILED": "red"}.get(outcome, "dim")
        console.print(f"  [{style}]{outcome:>7}[/]  {name}")
    console.print(f"[dim]Took {duration / 60:.1f} min · this month ${costs.month_to_date_usd(conn):.2f} "
                  f"of ${cfg['costs']['monthly_cap_usd']:.2f}[/dim]")
    return 1 if any(r == "FAILED" for _, r in results) else 0


def cmd_db(action: str, path: str | None, yes: bool = False) -> int:
    """pack/unpack are for the GitHub workflow; pull and push are for you."""
    db_path = store.DEFAULT_DB_PATH
    if action == "pack":
        archive.pack(db_path, Path(path))
        return 0
    if action == "unpack":
        archive.unpack(Path(path), db_path)
        return 0
    if action == "push":
        return db_push(db_path, yes)

    # pull: fetch the `data` branch and unpack its database over the local one.
    fetched = subprocess.run(["git", "fetch", "--depth=1", "origin", "data"], cwd=PROJECT_ROOT,
                             capture_output=True, text=True)
    if fetched.returncode != 0:
        console.print(f"[red]Couldn't fetch the data branch:[/red] {fetched.stderr.strip()}")
        return 1
    blob = subprocess.run(["git", "show", "FETCH_HEAD:coldbrew.db.gz"], cwd=PROJECT_ROOT, capture_output=True)
    if blob.returncode != 0:
        console.print("[red]The data branch has no coldbrew.db.gz yet.[/red]")
        return 1
    archive_path = PROJECT_ROOT / "coldbrew.db.gz"
    archive_path.write_bytes(blob.stdout)
    if db_path.exists():
        backup = db_path.with_suffix(".db.bak")
        db_path.replace(backup)
        console.print(f"[dim]Your previous local database is saved as {backup.name}.[/dim]")
    archive.unpack(archive_path, db_path)
    archive_path.unlink()
    console.print("[green]Downloaded the cloud database.[/green] Look around freely; changes stay on this laptop.")
    return 0


def db_push(db_path: Path, yes: bool) -> int:
    """Upload this laptop's database as the cloud copy, once, before the first
    scheduled run, so the cloud starts with your history instead of empty."""
    remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=PROJECT_ROOT, capture_output=True, text=True)
    if remote.returncode != 0:
        console.print("[red]No GitHub repository connected yet[/red] (git remote 'origin').")
        return 1
    if not yes and input("This replaces the cloud copy of your database with this laptop's. Continue? [y/N] ").strip().lower() != "y":
        console.print("Cancelled.")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        archive.pack(db_path, Path(tmp) / "coldbrew.db.gz")
        # Same one-commit `data` branch the workflow writes.
        for cmd in (["git", "init", "-q", "-b", "data"], ["git", "add", "coldbrew.db.gz"],
                    ["git", "commit", "-q", "-m", "Database uploaded from laptop"],
                    ["git", "push", "-q", "--force", remote.stdout.strip(), "data"]):
            done = subprocess.run(cmd, cwd=tmp)
            if done.returncode != 0:
                console.print(f"[red]Failed at: {' '.join(cmd[:3])}[/red]")
                return 1
    console.print("[green]Uploaded.[/green] Scheduled runs will continue from this database.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="coldbrew")
    sub = parser.add_subparsers(dest="command", required=True)
    boards = sorted(sources.SOURCES)

    fe = sub.add_parser("fetch", help="Check tracked companies that are due, save and filter new jobs")
    fe.add_argument("--force", action="store_true", help="Check every company now, even if checked recently")
    fe.add_argument("--source", choices=boards, help="Only companies on this board")
    fe.add_argument("--company", help="Only this slug (always checked, recently or not)")
    fe.add_argument("--limit", type=int, help="Check at most this many companies")
    fe.add_argument("--show", type=int, default=15, help="Passing jobs to print afterwards (default 15)")

    co = sub.add_parser("companies", help="See and manage tracked companies")
    co_sub = co.add_subparsers(dest="action", required=True)
    cl_ = co_sub.add_parser("list", help="Show tracked companies")
    cl_.add_argument("--ats", choices=boards, help="Only this board")
    cl_.add_argument("--all", action="store_true", help="Include switched-off companies")
    ca = co_sub.add_parser("add", help="Track a company by its job-board slug")
    ca.add_argument("ats", choices=boards)
    ca.add_argument("slug", help="From the board URL, e.g. jobs.ashbyhq.com/<slug>")
    ca.add_argument("--name", help="Display name (default: what the board says)")
    for action in ("disable", "enable"):
        t = co_sub.add_parser(action, help=f"{action.title()} a tracked company")
        t.add_argument("ats", choices=boards)
        t.add_argument("slug")

    di = sub.add_parser("discover", help="Find new companies to track")
    di_sub = di.add_subparsers(dest="method", required=True)
    dy = di_sub.add_parser("yc", help="Free: YC companies that are hiring")
    dy.add_argument("--limit", type=int, help="Only check this many new companies")
    dy.add_argument("--recheck", action="store_true", help="Re-check companies already tracked")
    ds = di_sub.add_parser("search", help="A few cents: today's web searches on the job boards")
    ds.add_argument("--force", action="store_true", help="Search again even if already run today")

    fl = sub.add_parser("filter", help="Re-check stored jobs against config.yaml")
    fl.add_argument("--company", help="Only this company name")

    jb = sub.add_parser("jobs", help="Show jobs stored in the database")
    jb.add_argument("--company", help="Only this company name")
    jb.add_argument("--status", choices=[rules.PASS, rules.REVIEW, rules.REJECT], help="Only this verdict")
    jb.add_argument("--kept", action="store_true", help="Only jobs Claude said to keep, with tags")
    jb.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    cl = sub.add_parser("classify", help="Ask Claude to judge and tag pass/review jobs")
    cl.add_argument("--dry-run", action="store_true", help="Show count and estimated cost; send nothing")
    cl.add_argument("--limit", type=int, help="Only classify this many (newest first)")
    cl.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")

    au = sub.add_parser("auth", help="Sign in to Google (Gmail + your tracker sheet)")
    au.add_argument("service", choices=["google", "gmail", "google-drafts"],
                    help="google/gmail: the main sign-in. google-drafts: the separate one for outreach drafts")

    mk = sub.add_parser("mark", help="Record what you did with a job")
    mk.add_argument("job_id", type=int, help="the job's # (in the digest and in `jobs`)")
    mk.add_argument("status", choices=store.STATUSES)
    mk.add_argument("--note", help="Replace this job's notes")

    sub.add_parser("tracker", help="Your pipeline: counts per status and what's in progress")

    sh = sub.add_parser("sheets", help="Your Google Sheet tracker")
    sh.add_argument("action", choices=["setup", "sync"])

    sub.add_parser("run", help="The whole routine, unattended (what GitHub Actions runs)")

    db = sub.add_parser("db", help="Move the database: pull (from the cloud), or pack/unpack (used by the workflow)")
    db.add_argument("action", choices=["pull", "push", "pack", "unpack"])
    db.add_argument("--yes", action="store_true", help="push without asking")
    db.add_argument("path", nargs="?", default="coldbrew.db.gz", help="archive file for pack/unpack")

    sg = sub.add_parser("signals", help="Hiring signals: funding news and \"we're hiring\" posts on X")
    sg.add_argument("--dry-run", action="store_true", help="Show what's found and what Claude would keep; save nothing")
    sg.add_argument("--no-x", action="store_true", help="Read the news feeds only (free apart from Claude reading them)")
    sg.add_argument("--force", action="store_true", help="Search X again even if it was searched today")
    sg.add_argument("--list", action="store_true", help="Show recent kept signals; no fetching")

    dr = sub.add_parser("draft", help="Research a company and draft a cold email for your approval")
    dr.add_argument("kind", choices=["job", "signal"])
    dr.add_argument("lead_id", type=int, help="the # from `jobs` or `signals --list`")
    dr.add_argument("--again", action="store_true", help="Draft again even if this one was drafted before")
    sub.add_parser("drafts", help="Outreach drafts you approved or threw away")
    sub.add_parser("setup", help="First thing in a new copy: answer questions, and it writes your settings")

    dg = sub.add_parser("digest", help="Build the digest email; preview it, or --send it")
    dg.add_argument("--send", action="store_true", help="Email it to DIGEST_TO (default: preview only)")

    # Load ANTHROPIC_API_KEY (and later, other secrets) from .env into the
    # environment. Real environment variables win, which is what GitHub Actions uses.
    load_dotenv(PROJECT_ROOT / ".env")

    args = parser.parse_args()
    if args.command == "fetch":
        return cmd_fetch(args.force, args.source, args.company, args.limit, args.show)
    if args.command == "companies":
        if args.action == "list":
            return cmd_companies_list(args.ats, args.all)
        if args.action == "add":
            return cmd_companies_add(args.ats, args.slug, args.name)
        return cmd_companies_toggle(args.ats, args.slug, args.action == "enable")
    if args.command == "discover":
        return cmd_discover_yc(args.limit, args.recheck) if args.method == "yc" else cmd_discover_search(args.force)
    if args.command == "filter":
        return cmd_filter(args.company)
    if args.command == "jobs":
        return cmd_jobs(args.company, args.status, args.kept, args.limit)
    if args.command == "classify":
        return cmd_classify(args.dry_run, args.limit, args.yes)
    if args.command == "auth":
        return cmd_auth_google_drafts() if args.service == "google-drafts" else cmd_auth_google()
    if args.command == "draft":
        return cmd_draft(args.kind, args.lead_id, args.again)
    if args.command == "drafts":
        return cmd_drafts()
    if args.command == "setup":
        return cmd_setup()
    if args.command == "mark":
        return cmd_mark(args.job_id, args.status, args.note)
    if args.command == "tracker":
        return cmd_tracker()
    if args.command == "sheets":
        return cmd_sheets(args.action)
    if args.command == "signals":
        return cmd_signals(args.dry_run, args.no_x, args.force, args.list)
    if args.command == "run":
        return cmd_run()
    if args.command == "db":
        return cmd_db(args.action, args.path, args.yes)
    if args.command == "digest":
        return cmd_digest(args.send)
    return 1


if __name__ == "__main__":
    sys.exit(main())
