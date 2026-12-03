"""Greenhouse job board source.

Greenhouse hosts public job boards for thousands of companies. Each company has a
"board token" (its slug), e.g. "anthropic" in boards.greenhouse.io/anthropic.
The Job Board API lets anyone read open jobs with a plain GET request, no API key.

Docs: https://docs.greenhouse.io/job-board.html
"""

import httpx

from coldbrew.models import Job
from coldbrew.text import html_to_text

SOURCE = "greenhouse"
BASE_URL = "https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs"

# Why a timeout: without one, a slow server could hang the request forever.
# Later this runs unattended in GitHub Actions, where a hang would stall the whole run.
TIMEOUT_SECONDS = 20.0


class BoardNotFound(Exception):
    """Raised when the board token doesn't match any Greenhouse board."""


def fetch_jobs(board_token: str) -> list[dict]:
    """Return the raw list of open jobs for one Greenhouse board, exactly as
    Greenhouse sends them. to_job() turns each one into a Job."""
    url = BASE_URL.format(board_token=board_token)
    # content=true adds each job's full description, which the experience and
    # undergrad filters need. It makes the response much bigger (~10 MB for a
    # 650-job board) but Greenhouse is free and that's fine once an hour.
    response = httpx.get(url, params={"content": "true"}, timeout=TIMEOUT_SECONDS)

    # 404 means the slug is wrong. Give a clear message instead of a stack trace.
    if response.status_code == 404:
        raise BoardNotFound(f"No Greenhouse board called '{board_token}'")

    # Any other non-2xx (429 rate limit, 500 server error...) raises httpx.HTTPStatusError.
    response.raise_for_status()

    data = response.json()  # shape: {"jobs": [...], "meta": {"total": N}}
    return data["jobs"]


def to_job(raw: dict, board_token: str) -> Job:
    """Translate one Greenhouse job dict into Coldbrew's shared Job.

    This is the only place that knows Greenhouse's field names. pydantic checks
    the result: a missing title or an unparseable date raises ValidationError here.
    """
    return Job(
        source=SOURCE,
        source_job_id=str(raw["id"]),
        company=board_token,
        title=raw.get("title", ""),
        location=(raw.get("location") or {}).get("name", ""),
        url=raw["absolute_url"],
        # Why first_published over updated_at: updated_at changes on every recruiter
        # edit, so an old job can look brand new. first_published is when it actually
        # went live. It isn't in the docs' list example but the live API returns it;
        # we fall back to updated_at in case some boards omit it.
        # pydantic turns the ISO text into a real datetime for us.
        posted_at=raw.get("first_published") or raw.get("updated_at"),
        description=html_to_text(raw.get("content")) or None,
    )
