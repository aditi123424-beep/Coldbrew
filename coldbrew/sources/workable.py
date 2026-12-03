"""Workable job board source.

Public widget API, no key: https://apply.workable.com/api/v1/widget/accounts/{slug}
Workable rate-limits quickly, and harder after requests for boards that don't
exist (HTTP 429: "too many requests for resources that do not exist"), so:
  - config.yaml gives it concurrency 1 (one company at a time)
  - it's left out of bulk slug probing; Workable companies come from web search
    discovery or manual adds.

`details=true` asks for descriptions in the same single request. If a response
comes back without them, jobs are still saved; the rules send them to REVIEW and
Claude judges from title and location.
"""

from coldbrew.models import Job
from coldbrew.sources import http
from coldbrew.text import html_to_text

SOURCE = "workable"
BASE_URL = "https://apply.workable.com/api/v1/widget/accounts/{slug}"


def fetch_raw(slug: str) -> list[dict]:
    data = http.get_json(BASE_URL.format(slug=slug), params={"details": "true"})
    return data.get("jobs", [])


def _location(raw: dict) -> str:
    place = ", ".join(p for p in (raw.get("city"), raw.get("state"), raw.get("country")) if p)
    places = [place] if place else []
    if raw.get("telecommuting"):
        places.append(f"Remote, {raw.get('country')}" if raw.get("country") else "Remote")
    return " | ".join(places)


def to_job(raw: dict, company: str) -> Job:
    description = html_to_text(raw.get("description")) if raw.get("description") else ""
    if raw.get("experience"):
        # Workable has a structured level ("Entry level", "Mid-Senior level").
        # Putting it in the text lets the rules and Claude both see it.
        description = f"Experience level: {raw['experience']}\n{description}"
    return Job(
        source=SOURCE,
        source_job_id=raw["shortcode"],
        company=company,
        title=raw.get("title", ""),
        location=_location(raw),
        url=raw["url"],
        posted_at=raw.get("published_on") or raw.get("created_at"),  # date only, e.g. "2026-05-29"
        description=description.strip() or None,
    )
