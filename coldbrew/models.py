"""Coldbrew's shared data shapes.

Every source (Greenhouse, Lever, Ashby, YC...) translates its own JSON into a Job.
Everything downstream (database, filters, digest) only ever sees Job, so adding a
new source never requires changing the rest of the system.
"""

from datetime import datetime, timezone

from pydantic import BaseModel, field_validator


class Job(BaseModel):
    source: str               # which source found it, e.g. "greenhouse"
    source_job_id: str        # the source's own id for the posting
    company: str              # board token for now; real display names later
    title: str
    location: str = ""
    url: str                  # direct link to the application page
    posted_at: datetime | None = None
    description: str | None = None  # filled in from Phase 3 when filters need it

    @field_validator("title", "company", "location")
    @classmethod
    def strip_whitespace(cls, value: str) -> str:
        # Sources often send stray spaces/newlines. Cleaning here means every
        # comparison later (dedupe, filters) works on tidy text.
        return " ".join(value.split())

    @field_validator("posted_at")
    @classmethod
    def to_utc(cls, value: datetime | None) -> datetime | None:
        # Sources send times in their own time zones (-05:00, +01:00...).
        # We store everything in UTC so times from different sources compare
        # correctly and sort correctly as text in SQLite.
        if value is None:
            return None
        if value.tzinfo is None:
            # A time without a zone is ambiguous; assume UTC rather than crash.
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def hours_since_posted(self) -> float | None:
        if self.posted_at is None:
            return None
        return (datetime.now(timezone.utc) - self.posted_at).total_seconds() / 3600
