"""Coldbrew command line.

Usage:
    python -m coldbrew.cli greenhouse <board_token> [--limit N]

Example:
    python -m coldbrew.cli greenhouse anthropic --limit 20
"""

import argparse
import sys

import httpx
from rich.console import Console
from rich.table import Table

from coldbrew.sources import greenhouse

console = Console()


def format_age(hours: float | None) -> str:
    """Turn hours into something readable: '5h', '3d'."""
    if hours is None:
        return "?"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def cmd_greenhouse(board_token: str, limit: int) -> int:
    try:
        jobs = greenhouse.fetch_jobs(board_token)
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

    # Newest first, which is what we'll care about for freshness alerts later.
    # Jobs with no timestamp sort to the bottom.
    jobs.sort(key=lambda j: greenhouse.hours_since_posted(j) or float("inf"))

    table = Table(title=f"{board_token} on Greenhouse: {len(jobs)} open jobs (showing {min(limit, len(jobs))})")
    table.add_column("Posted", justify="right", style="cyan", no_wrap=True)
    table.add_column("Title", style="bold")
    table.add_column("Location")
    table.add_column("Link", style="dim", overflow="fold")

    for job in jobs[:limit]:
        table.add_row(
            format_age(greenhouse.hours_since_posted(job)),
            job.get("title", ""),
            (job.get("location") or {}).get("name", ""),
            job.get("absolute_url", ""),
        )

    console.print(table)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="coldbrew")
    sub = parser.add_subparsers(dest="command", required=True)

    gh = sub.add_parser("greenhouse", help="Fetch and print jobs from one Greenhouse board")
    gh.add_argument("board_token", help="Company slug, e.g. 'anthropic'")
    gh.add_argument("--limit", type=int, default=25, help="Max rows to print (default 25)")

    args = parser.parse_args()
    if args.command == "greenhouse":
        return cmd_greenhouse(args.board_token, args.limit)
    return 1


if __name__ == "__main__":
    sys.exit(main())
