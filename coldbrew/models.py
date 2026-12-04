"""Coldbrew's shared data shapes.

Every source (Greenhouse, Lever, Ashby, YC...) translates its own JSON into a Job.
Everything downstream (database, filters, digest) only ever sees Job, so adding a
new source never requires changing the rest of the system.
"""

import json
from datetime import datetime, timezone

from pydantic import BaseModel, field_validator


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        # A time without a zone is ambiguous; assume UTC rather than crash.
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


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
        return as_utc(value)

    def hours_since_posted(self) -> float | None:
        if self.posted_at is None:
            return None
        return (datetime.now(timezone.utc) - self.posted_at).total_seconds() / 3600


class Signal(BaseModel):
    """A hint that a company may hire soon, before any job is posted (Phase 9).

    Not a Job: there's no application page, location or experience level, just
    a piece of news or a post. Every signal source returns this same shape.
    """
    id: int | None = None
    kind: str                  # "funding" (news of a round) or "hiring_post" (someone posting "we're hiring")
    source: str                # e.g. "TechCrunch Startups" or "X"
    url: str                   # the article or post; also how we spot repeats
    headline: str
    text: str = ""             # the summary or post text Claude reads (plain text)
    posted_by: str | None = None   # for posts: whose account it is (from the page title, not guessed)
    published_at: datetime | None = None
    first_seen_at: datetime | None = None
    # Claude's reading (None until judged)
    keep: bool | None = None
    company: str | None = None
    stage: str | None = None   # pre-seed / seed / Series A / Series B / later / unknown / none
    amount: str | None = None  # as written, e.g. "$12.5 million"
    founder: str | None = None # only if the text names them as a founder or CEO
    role: str | None = None    # for hiring posts: the role being hired for
    summary: str | None = None # one sentence, facts from the text only
    reason: str | None = None  # why Claude kept or dropped it
    digested_at: datetime | None = None

    @field_validator("headline", "text")
    @classmethod
    def tidy(cls, value: str) -> str:
        return " ".join(value.split())

    @field_validator("published_at")
    @classmethod
    def to_utc(cls, value: datetime | None) -> datetime | None:
        return as_utc(value)
