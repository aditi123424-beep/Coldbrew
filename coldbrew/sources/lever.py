"""Lever job board source.

Public postings API, no key: https://api.lever.co/v0/postings/{slug}?mode=json
Docs: https://github.com/lever/postings-api
"""

from datetime import datetime, timezone

from coldbrew.models import Job
from coldbrew.sources import http
from coldbrew.text import html_to_text

SOURCE = "lever"
BASE_URL = "https://api.lever.co/v0/postings/{slug}"


def fetch_raw(slug: str) -> list[dict]:
    return http.get_json(BASE_URL.format(slug=slug), params={"mode": "json"})  # a plain list


def _location(raw: dict) -> str:
    cats = raw.get("categories") or {}
    places = cats.get("allLocations") or ([cats["location"]] if cats.get("location") else [])
    # Lever marks remote roles separately; add it so the location filter sees it.
    if raw.get("workplaceType") == "remote":
        country = raw.get("country") or ""
        places.append(f"Remote, {country}" if country else "Remote")
    return " | ".join(places)


def _description(raw: dict) -> str:
    # Lever splits a posting into an intro, titled lists ("Requirements",
    # "Nice to have"...) and a closing section. Keeping list titles as their own
    # lines lets the experience filter tell required from preferred.
    parts = [raw.get("descriptionPlain") or ""]
    for section in raw.get("lists") or []:
        parts.append(f"{section.get('text', '')}:")
        parts.append(html_to_text(section.get("content")))
    parts.append(raw.get("additionalPlain") or "")
    return "\n".join(p.strip() for p in parts if p and p.strip())


def to_job(raw: dict, company: str) -> Job:
    created_ms = raw.get("createdAt")
    return Job(
        source=SOURCE,
        source_job_id=raw["id"],
        company=company,
        title=raw.get("text", ""),
        location=_location(raw),
        url=raw["hostedUrl"],
        # Lever sends milliseconds since 1 Jan 1970 (a "Unix timestamp").
        posted_at=datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc) if created_ms else None,
        description=_description(raw) or None,
    )
