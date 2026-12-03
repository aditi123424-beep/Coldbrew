"""Ashby job board source (the most common job board among startups).

Public posting API, no key: https://api.ashbyhq.com/posting-api/job-board/{slug}
Docs: https://developers.ashbyhq.com/docs/public-job-posting-api
"""

from coldbrew.models import Job
from coldbrew.sources import http

SOURCE = "ashby"
BASE_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"


def fetch_raw(slug: str) -> list[dict]:
    data = http.get_json(BASE_URL.format(slug=slug))
    # Unlisted jobs are reachable only by direct link; the company doesn't want
    # them advertised, so we skip them.
    return [j for j in data["jobs"] if j.get("isListed", True)]


def _location(raw: dict) -> str:
    places = [raw.get("location") or ""]
    places += [s.get("location", "") for s in raw.get("secondaryLocations") or []]
    if raw.get("isRemote") and not any("remote" in p.lower() for p in places):
        country = (((raw.get("address") or {}).get("postalAddress") or {}).get("addressCountry")) or ""
        places.append(f"Remote, {country}" if country else "Remote")
    return " | ".join(p for p in places if p)


def to_job(raw: dict, company: str) -> Job:
    return Job(
        source=SOURCE,
        source_job_id=raw["id"],
        company=company,
        title=raw.get("title", ""),
        location=_location(raw),
        url=raw["jobUrl"],
        posted_at=raw.get("publishedAt"),
        description=raw.get("descriptionPlain") or None,
    )
