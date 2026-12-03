"""Greenhouse job board source.

Greenhouse hosts public job boards for thousands of companies. Each company has a
"board token" (its slug), e.g. "anthropic" in boards.greenhouse.io/anthropic.
The Job Board API lets anyone read open jobs with a plain GET request, no API key.

Docs: https://docs.greenhouse.io/job-board.html
"""

from coldbrew.models import Job
from coldbrew.sources import http
from coldbrew.text import html_to_text

SOURCE = "greenhouse"
BASE_URL = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"


def fetch_raw(slug: str) -> list[dict]:
    # content=true adds each job's full description, which the experience and
    # undergrad filters need. It makes the response much bigger (~10 MB for a
    # 650-job board) but Greenhouse is free and that's fine once an hour.
    data = http.get_json(BASE_URL.format(slug=slug), params={"content": "true"})
    return data["jobs"]  # shape: {"jobs": [...], "meta": {"total": N}}


def to_job(raw: dict, company: str) -> Job:
    """Translate one Greenhouse job dict into Coldbrew's shared Job.

    This is the only place that knows Greenhouse's field names. pydantic checks
    the result: a missing title or an unparseable date raises ValidationError here.
    """
    return Job(
        source=SOURCE,
        source_job_id=str(raw["id"]),
        company=company,
        title=raw.get("title", ""),
        location=(raw.get("location") or {}).get("name", ""),
        url=raw["absolute_url"],
        # Why first_published over updated_at: updated_at changes on every recruiter
        # edit, so an old job can look brand new. first_published is when it actually
        # went live. It isn't in the docs' list example but the live API returns it;
        # we fall back to updated_at in case some boards omit it.
        posted_at=raw.get("first_published") or raw.get("updated_at"),
        description=html_to_text(raw.get("content")) or None,
    )
