"""Coldbrew command line.

Usage:
    python -m coldbrew.cli greenhouse <board_token> [--limit N]   fetch, save, show new jobs
    python -m coldbrew.cli jobs [--company X] [--limit N]         show stored jobs

Example:
    python -m coldbrew.cli greenhouse anthropic --limit 20
"""

import argparse
import sys

import httpx
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from coldbrew.db import store
from coldbrew.models import Job
from coldbrew.sources import greenhouse

console = Console()


def format_age(hours: float | None) -> str:
    """Turn hours into something readable: '5h', '3d'."""
    if hours is None:
        return "?"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def print_jobs(jobs: list[Job], title: str) -> None:
    table = Table(title=title)
    table.add_column("Posted", justify="right", style="cyan", no_wrap=True)
    table.add_column("Company", style="magenta")
    table.add_column("Title", style="bold")
    table.add_column("Location")
    table.add_column("Link", style="dim", overflow="fold")
    for job in jobs:
        table.add_row(format_age(job.hours_since_posted()), job.company, job.title, job.location, job.url)
    console.print(table)


def newest_first(jobs: list[Job]) -> list[Job]:
    # Jobs with no timestamp sort to the bottom.
    return sorted(jobs, key=lambda j: j.hours_since_posted() if j.posted_at else float("inf"))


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
    store.log_run(conn, greenhouse.SOURCE, board_token, len(raw_jobs), len(new_jobs), duplicates, invalid)

    summary = f"[bold]{board_token}[/bold]: {len(raw_jobs)} fetched · [green]{len(new_jobs)} new[/green] · {duplicates} already seen"
    if invalid:
        summary += f" · [yellow]{invalid} invalid[/yellow]"
    console.print(summary)

    if new_jobs:
        shown = newest_first(new_jobs)[:limit]
        print_jobs(shown, f"New jobs (showing {len(shown)} of {len(new_jobs)})")
    return 0


def cmd_jobs(company: str | None, limit: int) -> int:
    conn = store.connect()
    jobs = store.list_jobs(conn, limit=limit, company=company)
    total = store.count_jobs(conn, company=company)
    if not jobs:
        console.print("No jobs stored yet. Try: python -m coldbrew.cli greenhouse anthropic")
        return 0
    label = company or "all companies"
    print_jobs(jobs, f"Stored jobs, {label}: {total} total (showing {len(jobs)})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="coldbrew")
    sub = parser.add_subparsers(dest="command", required=True)

    gh = sub.add_parser("greenhouse", help="Fetch one Greenhouse board, save it, show new jobs")
    gh.add_argument("board_token", help="Company slug, e.g. 'anthropic'")
    gh.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    jb = sub.add_parser("jobs", help="Show jobs stored in the database")
    jb.add_argument("--company", help="Only this company (board token)")
    jb.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    args = parser.parse_args()
    if args.command == "greenhouse":
        return cmd_greenhouse(args.board_token, args.limit)
    if args.command == "jobs":
        return cmd_jobs(args.company, args.limit)
    return 1


if __name__ == "__main__":
    sys.exit(main())
