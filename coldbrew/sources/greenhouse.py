"""Greenhouse job board source.

Greenhouse hosts public job boards for thousands of companies. Each company has a
"board token" (its slug), e.g. "anthropic" in boards.greenhouse.io/anthropic.
The Job Board API lets anyone read open jobs with a plain GET request, no API key.

Docs: https://docs.greenhouse.io/job-board.html
"""

from datetime import datetime, timezone

import httpx

BASE_URL = "https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs"

# Why a timeout: without one, a slow server could hang the request forever.
# Later this runs unattended in GitHub Actions, where a hang would stall the whole run.
TIMEOUT_SECONDS = 20.0


class BoardNotFound(Exception):
    """Raised when the board token doesn't match any Greenhouse board."""


def fetch_jobs(board_token: str) -> list[dict]:
    """Return the raw list of open jobs for one Greenhouse board.

    We return Greenhouse's dicts unchanged for now. Phase 2 converts them
    into Coldbrew's shared Job model.
    """
    url = BASE_URL.format(board_token=board_token)
    response = httpx.get(url, timeout=TIMEOUT_SECONDS)

    # 404 means the slug is wrong. Give a clear message instead of a stack trace.
    if response.status_code == 404:
        raise BoardNotFound(f"No Greenhouse board called '{board_token}'")

    # Any other non-2xx (429 rate limit, 500 server error...) raises httpx.HTTPStatusError.
    response.raise_for_status()

    data = response.json()  # shape: {"jobs": [...], "meta": {"total": N}}
    return data["jobs"]


def posted_at(job: dict) -> datetime | None:
    """When the job first went live.

    Why first_published over updated_at: updated_at changes on every recruiter edit,
    so an old job can look brand new. first_published is when it was actually posted.
    It isn't in the docs' list example but the live API returns it, so we fall back
    to updated_at in case some boards omit it.
    """
    raw = job.get("first_published") or job.get("updated_at")
    if not raw:
        return None
    # Greenhouse sends ISO 8601 with a UTC offset, e.g. "2026-12-02T14:03:00-05:00".
    # fromisoformat keeps the offset, so the comparison below is time-zone-correct.
    return datetime.fromisoformat(raw)


def hours_since_posted(job: dict) -> float | None:
    """Hours between the posting time and now (both in UTC)."""
    posted = posted_at(job)
    if posted is None:
        return None
    return (datetime.now(timezone.utc) - posted).total_seconds() / 3600
