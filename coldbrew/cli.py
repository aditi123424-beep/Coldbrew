"""Coldbrew command line.

Usage:
    python -m coldbrew.cli greenhouse <board_token> [--limit N]
        fetch one board, save it, filter what's new, show what passed
    python -m coldbrew.cli filter [--company X]
        re-check every stored job (run after editing config.yaml)
    python -m coldbrew.cli jobs [--status pass|review|reject] [--kept] [--company X] [--limit N]
        show stored jobs and why they got their verdict
    python -m coldbrew.cli classify [--dry-run] [--limit N] [--yes]
        ask Claude to judge and tag every pass/review job not yet classified

Example:
    python -m coldbrew.cli greenhouse anthropic --limit 20
"""

import argparse
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

import anthropic
import httpx
from dotenv import load_dotenv
from pydantic import ValidationError
from rich.console import Console
from rich.progress import Progress
from rich.table import Table

from coldbrew import costs
from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.db.store import PROJECT_ROOT
from coldbrew.filters import classifier, rules
from coldbrew.models import Job
from coldbrew.sources import greenhouse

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


def cmd_greenhouse(board_token: str, limit: int) -> int:
    try:
        raw_jobs = greenhouse.fetch_jobs(board_token)
    except greenhouse.BoardNotFound as e:
        console.print(f"[red]{e}[/red]. Check the slug in boards.greenhouse.io/<slug>.")
        return 1
    except httpx.HTTPStatusError as e:
        console.print(f"[red]Greenhouse returned {e.response.status_code}[/red] for {e.request.url}")
        return 1
    except httpx.RequestError as e:
        # Network problems: no internet, DNS failure, timeout.
        console.print(f"[red]Couldn't reach Greenhouse:[/red] {e}")
        return 1

    # Normalize. One malformed job shouldn't sink the whole run, so we skip it,
    # count it, and say so, rather than crash or silently drop it.
    jobs: list[Job] = []
    invalid = 0
    for raw in raw_jobs:
        try:
            jobs.append(greenhouse.to_job(raw, board_token))
        except (ValidationError, KeyError) as e:
            invalid += 1
            console.print(f"[yellow]Skipped job {raw.get('id', '?')}: {e}[/yellow]")

    conn = store.connect()
    new_jobs, duplicates = store.save_jobs(conn, jobs)

    # Filter everything not yet checked: new jobs, plus older ones that just got
    # their description filled in. Already-checked jobs keep their verdict.
    to_check = store.list_jobs(conn, limit=None, company=board_token, unfiltered=True)
    counts = run_filter(conn, to_check)

    store.log_run(conn, greenhouse.SOURCE, board_token, len(raw_jobs), len(new_jobs), duplicates,
                  invalid, counts[rules.PASS], counts[rules.REVIEW], counts[rules.REJECT])

    summary = f"[bold]{board_token}[/bold]: {len(raw_jobs)} fetched · [green]{len(new_jobs)} new[/green] · {duplicates} already seen"
    if invalid:
        summary += f" · [yellow]{invalid} invalid[/yellow]"
    console.print(summary)

    if to_check:
        console.print(f"Filtered {len(to_check)}: {format_counts(counts)}")
        keepers = [j for j in to_check if j.filter_status == rules.PASS]
        if keepers:
            print_jobs(keepers[:limit], f"Passed the rules (showing {min(limit, len(keepers))} of {len(keepers)})")
        console.print("[dim]See the rest with: python -m coldbrew.cli jobs --status review  (or reject)[/dim]")
    return 0


def cmd_filter(company: str | None) -> int:
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=None, company=company)
    if not jobs:
        console.print("No jobs stored yet. Try: python -m coldbrew.cli greenhouse anthropic")
        return 0
    before = Counter(j.filter_status for j in jobs)
    counts = run_filter(conn, jobs)
    console.print(f"Re-checked {len(jobs)} jobs: {format_counts(counts)}")
    changed = sum(abs(counts[s] - before[s]) for s in (rules.PASS, rules.REVIEW, rules.REJECT)) // 2
    if before[None] == 0:
        console.print(f"[dim]About {changed} jobs changed verdict since the last check.[/dim]")
    return 0


def print_kept(jobs: list[Job], title: str) -> None:
    """The view you'll actually use: Claude's keepers with their tags."""
    table = Table(title=title, show_lines=True)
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

    client = anthropic.Anthropic()
    total_usage = classifier.Usage()
    counts: Counter = Counter()

    # Send several jobs at once. Only the API calls run in parallel threads;
    # every database write happens here in the main thread, because a SQLite
    # connection shouldn't be shared between threads.
    with ThreadPoolExecutor(max_workers=cfg["classifier"]["concurrency"]) as pool, Progress(console=console) as progress:
        task = progress.add_task("Classifying", total=len(jobs))
        futures = [pool.submit(classifier.classify_job, client, job, cfg, schema, system_prompt) for job in jobs]
        try:
            for future in as_completed(futures):
                result = future.result()
                total_usage += result.usage
                store.save_classification(conn, result.job_id, model, result.classification, result.error)
                if result.error:
                    counts["error"] += 1
                    progress.console.print(f"[yellow]Job {result.job_id}: {result.error}[/yellow]")
                else:
                    counts["kept" if result.classification["keep"] else "dropped"] += 1
                progress.advance(task)
        except anthropic.AuthenticationError:
            # A bad key fails every job; stop instead of sending the rest.
            for f in futures:
                f.cancel()
            console.print("[red]Anthropic rejected the API key.[/red] Check ANTHROPIC_API_KEY in .env.")
            return 1

    run_cost = costs.cost_usd(total_usage, model, cfg)
    store.log_run(
        conn, "classify", model, fetched=len(jobs), new=0, duplicates=0, invalid=counts["error"],
        passed=counts["kept"], rejected=counts["dropped"],
        input_tokens=total_usage.input_tokens + total_usage.cache_write_tokens + total_usage.cache_read_tokens,
        output_tokens=total_usage.output_tokens, cost_usd=run_cost,
    )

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


def main() -> int:
    parser = argparse.ArgumentParser(prog="coldbrew")
    sub = parser.add_subparsers(dest="command", required=True)

    gh = sub.add_parser("greenhouse", help="Fetch one Greenhouse board, save, filter, show passes")
    gh.add_argument("board_token", help="Company slug, e.g. 'anthropic'")
    gh.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    fl = sub.add_parser("filter", help="Re-check stored jobs against config.yaml")
    fl.add_argument("--company", help="Only this company (board token)")

    jb = sub.add_parser("jobs", help="Show jobs stored in the database")
    jb.add_argument("--company", help="Only this company (board token)")
    jb.add_argument("--status", choices=[rules.PASS, rules.REVIEW, rules.REJECT], help="Only this verdict")
    jb.add_argument("--kept", action="store_true", help="Only jobs Claude said to keep, with tags")
    jb.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    cl = sub.add_parser("classify", help="Ask Claude to judge and tag pass/review jobs")
    cl.add_argument("--dry-run", action="store_true", help="Show count and estimated cost; send nothing")
    cl.add_argument("--limit", type=int, help="Only classify this many (newest first)")
    cl.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")

    # Load ANTHROPIC_API_KEY (and later, other secrets) from .env into the
    # environment. Real environment variables win, which is what GitHub Actions uses.
    load_dotenv(PROJECT_ROOT / ".env")

    args = parser.parse_args()
    if args.command == "greenhouse":
        return cmd_greenhouse(args.board_token, args.limit)
    if args.command == "filter":
        return cmd_filter(args.company)
    if args.command == "jobs":
        return cmd_jobs(args.company, args.status, args.kept, args.limit)
    if args.command == "classify":
        return cmd_classify(args.dry_run, args.limit, args.yes)
    return 1


if __name__ == "__main__":
    sys.exit(main())
