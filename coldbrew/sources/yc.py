"""YC company job pages: https://www.ycombinator.com/companies/{slug}/jobs

These are the same jobs as Work at a Startup, visible without logging in, and
YC's robots.txt allows them. There's no JSON API: each page embeds its data as
JSON in a `data-page` attribute (an "Inertia.js" page), which we read directly
instead of scraping visible HTML. That's far less fragile.

Two quirks:
  - Dates are fuzzy ("7 days", "about 1 year"), so posted_at is approximate
    (posted_approx=True). Freshness for YC jobs should use first_seen_at instead.
  - The list page has no descriptions, so we open each job's own page. We skip
    that for jobs already in the database (known_urls), so hourly runs stay light.
"""

import html
import json
import re
import time

import httpx
from datetime import datetime, timedelta, timezone

from coldbrew.models import Job
from coldbrew.sources import http

SOURCE = "yc"
SITE = "https://www.ycombinator.com"
LIST_URL = SITE + "/companies/{slug}/jobs"
DATA_PAGE = re.compile(r'data-page="([^"]+)"')
PAUSE_SECONDS = 1.0  # between job pages: YC throttles quick bursts


def _page_props(url: str) -> dict:
    match = DATA_PAGE.search(http.get_text(url))
    if not match:
        raise ValueError(f"no data-page JSON on {url} (page layout may have changed)")
    return json.loads(html.unescape(match.group(1)))["props"]


UNITS = {"minute": 1 / 60, "hour": 1, "day": 24, "week": 24 * 7, "month": 24 * 30, "year": 24 * 365}
FUZZY_AGE = re.compile(r"(?:about|over|almost|less than)?\s*(\d+|an?|one)?\s*(minute|hour|day|week|month|year)s?", re.IGNORECASE)


def parse_fuzzy_age(text: str | None, now: datetime | None = None) -> datetime | None:
    """"7 days" -> 7 days ago. "about 1 year" -> ~365 days ago. None if unreadable."""
    if not text:
        return None
    match = FUZZY_AGE.search(text)
    if not match:
        return None
    count = match.group(1)
    n = 1 if count is None or not count.isdigit() else int(count)
    now = now or datetime.now(timezone.utc)
    return now - timedelta(hours=n * UNITS[match.group(2).lower()])


def fetch_raw(slug: str, known_urls: frozenset[str] = frozenset()) -> list[dict]:
    postings = _page_props(LIST_URL.format(slug=slug)).get("jobPostings") or []
    ready = []
    for posting in postings:
        full_url = SITE + posting["url"]
        posting["full_url"] = full_url
        if full_url not in known_urls:
            # One extra request per NEW job, for the description.
            time.sleep(PAUSE_SECONDS)
            try:
                posting["description"] = (_page_props(full_url).get("job") or {}).get("description")
            except httpx.HTTPStatusError:
                # Throttled partway through: keep what we have. Jobs we didn't
                # reach aren't saved, so they count as new (and get their
                # description) on the next run.
                break
        ready.append(posting)
    return ready


def to_job(raw: dict, company: str) -> Job:
    # Put YC's structured fields at the top of the description, where both the
    # rules ("3+ years") and Claude will read them.
    header = [f"Minimum experience: {raw['minExperience']}" if raw.get("minExperience") else "",
              f"Job type: {raw['type']}" if raw.get("type") else "",
              f"Open to students: {raw['minSchoolYear']}" if raw.get("minSchoolYear") else ""]
    description = "\n".join([h for h in header if h] + [raw.get("description") or ""]).strip()
    return Job(
        source=SOURCE,
        source_job_id=str(raw["id"]),
        company=company,
        title=raw.get("title", ""),
        # YC writes "San Francisco, CA, US / Remote (US)"; turn " / " into our separator.
        location=(raw.get("location") or "").replace(" / ", " | "),
        url=raw["full_url"],
        posted_at=parse_fuzzy_age(raw.get("createdAt")),
        posted_approx=True,
        description=description or None,
    )
