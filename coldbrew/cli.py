"""Coldbrew command line.

Usage:
    python -m coldbrew.cli greenhouse <board_token> [--limit N]
        fetch one board, save it, filter what's new, show what passed
    python -m coldbrew.cli filter [--company X]
        re-check every stored job (run after editing config.yaml)
    python -m coldbrew.cli jobs [--status pass|review|reject] [--company X] [--limit N]
        show stored jobs and why they got their verdict

Example:
    python -m coldbrew.cli greenhouse anthropic --limit 20
"""

import argparse
import sys
from collections import Counter

import httpx
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.filters import rules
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


def cmd_jobs(company: str | None, status: str | None, limit: int) -> int:
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=limit, company=company, status=status)
    total = store.count_jobs(conn, company=company, status=status)
    if not jobs:
        console.print("No matching jobs stored.")
        return 0
    label = " · ".join(x for x in [company, status] if x) or "all"
    print_jobs(jobs, f"Stored jobs ({label}): {total} total (showing {len(jobs)})")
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
    jb.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    args = parser.parse_args()
    if args.command == "greenhouse":
        return cmd_greenhouse(args.board_token, args.limit)
    if args.command == "filter":
        return cmd_filter(args.company)
    if args.command == "jobs":
        return cmd_jobs(args.company, args.status, args.limit)
    return 1


if __name__ == "__main__":
    sys.exit(main())
