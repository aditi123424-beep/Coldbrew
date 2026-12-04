"""Coldbrew's shared data shapes.

Every source (Greenhouse, Lever, Ashby, YC...) translates its own JSON into a Job.
Everything downstream (database, filters, digest) only ever sees Job, so adding a
new source never requires changing the rest of the system.
"""

import json
from datetime import datetime, timezone

from pydantic import BaseModel, field_validator


class Job(BaseModel):
    id: int | None = None     # database row id; None until saved
    source: str               # which source found it, e.g. "greenhouse"
    source_job_id: str        # the source's own id for the posting
    company: str              # display name, e.g. "Anthropic"
    title: str
    location: str = ""
    url: str                  # direct link to the application page
    posted_at: datetime | None = None
    posted_approx: bool = False  # True when the source only gives fuzzy dates ("7 days")
    company_id: int | None = None
    first_seen_at: datetime | None = None  # set by the database when first saved
    description: str | None = None  # plain text (HTML already stripped)
    filter_status: str | None = None          # pass / review / reject
    filter_reasons: list[str] = []
    # Claude classifier (Phase 4); None until classified
    ai_keep: bool | None = None
    ai_reason: str | None = None
    ai_experience: str | None = None
    ai_category: str | None = None
    ai_timing: str | None = None
    ai_fit: str | None = None
    ai_track: str | None = None
    ai_error: str | None = None
    digested_at: datetime | None = None
    # Your application tracking (Phase 7); status None means "new"
    status: str | None = None
    applied_at: str | None = None
    notes: str | None = None
    sheet_status: str | None = None   # what the Google Sheet said at the last sync
    sheet_notes: str | None = None

    @field_validator("filter_reasons", mode="before")
    @classmethod
    def parse_reasons(cls, value):
        # The database stores the list as JSON text; turn it back into a list.
        if value is None:
            return []
        if isinstance(value, str):
            return json.loads(value)
        return value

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
