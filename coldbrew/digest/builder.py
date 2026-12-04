"""Turn the jobs Claude kept into one digest email (HTML + plain text).

Choosing jobs and laying them out lives here; sending lives in coldbrew/gmail.py.
Keeping them apart means `digest --preview` runs this exact code without
touching Gmail.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader

from coldbrew import costs
from coldbrew.db import store
from coldbrew.models import Job, Signal

TEMPLATES = Path(__file__).with_name("templates")
OTHER_TRACK = "Other"

# Autoescape: any "<", ">", "&" or quote in job text is shown as text, never
# treated as HTML. Job boards are written by other people, so we never trust
# their text inside our email. The plain-text version needs no escaping.
_env = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=lambda name: bool(name) and name.endswith(".html.j2"),
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass
class Section:
    track: str
    jobs: list[dict] = field(default_factory=list)


@dataclass
class Digest:
    subject: str
    html: str
    text: str
    job_ids: list[int]      # mark these as emailed once Gmail confirms delivery
    held_back: int          # kept jobs over max_jobs, saved for the next digest
    signal_ids: list[int] = field(default_factory=list)   # same, for hiring signals

    @property
    def is_empty(self) -> bool:
        return not self.job_ids and not self.signal_ids


def age_label(job: Job, now: datetime) -> str:
    """'5h ago', '3d ago'; '~7d ago' for YC's fuzzy dates; 'found 2d ago' if no date."""
    when, prefix = job.posted_at, ""
    if when is None:
        when, prefix = job.first_seen_at, "found "
    elif job.posted_approx:
        prefix = "~"
    if when is None:
        return "date unknown"
    hours = max((now - when).total_seconds() / 3600, 0)
    amount = f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"
    return f"{prefix}{amount} ago"


def safe_url(url: str) -> str:
    """Only real web links become buttons. A link starting with something like
    "javascript:" is never clickable, whatever a job board sends us."""
    return url if url.startswith(("https://", "http://")) else "#"


def rank(jobs: list[Job]) -> list[Job]:
    """High fit first; within each, newest first (jobs arrive newest-first and
    Python's sort keeps that order among equals)."""
    return sorted(jobs, key=lambda j: j.ai_fit != "high")


def group_by_track(jobs: list[Job], cfg: dict, now: datetime) -> list[Section]:
    """Sections in the order your resume tracks appear in config.yaml."""
    sections = {track: Section(track) for track in cfg["resume_tracks"]}
    for job in jobs:
        track = job.ai_track if job.ai_track in sections else OTHER_TRACK
        sections.setdefault(track, Section(track)).jobs.append({
            "id": job.id,
            "title": job.title,
            "company": job.company,
            "location": job.location or "Location not listed",
            "age": age_label(job, now),
            "fit": job.ai_fit or "medium",
            "timing": job.ai_timing,
            "experience": job.ai_experience,
            "reason": job.ai_reason,
            "url": safe_url(job.url),
            "source": job.source,
        })
    return [s for s in sections.values() if s.jobs]


def subject_line(count: int, high: int, signals: int = 0) -> str:
    extra = f" · {signals} hiring signal{'' if signals == 1 else 's'}" if signals else ""
    if not count:
        return f"Coldbrew: no new jobs today{extra}"
    jobs = "job" if count == 1 else "jobs"
    return f"Coldbrew: {count} new {jobs}" + (f" ({high} high fit)" if high else "") + extra


STAGE_LABELS = {"pre-seed": "Pre-seed", "seed": "Seed", "Series A": "Series A", "Series B": "Series B"}


def signal_card(signal: Signal, now: datetime) -> dict:
    """What one signal shows. Only fields Claude found in the text appear; a
    missing founder is simply left out rather than filled with a guess."""
    when = signal.published_at or signal.first_seen_at
    hours = max((now - when).total_seconds() / 3600, 0) if when else None
    age = "" if hours is None else (f"{hours:.0f}h ago" if hours < 48 else f"{hours / 24:.0f}d ago")
    is_funding = signal.kind == "funding"
    facts = [STAGE_LABELS.get(signal.stage or ""), signal.amount] if is_funding else [signal.role]
    return {
        "label": "Funding" if is_funding else "Hiring post",
        "headline": signal.headline,
        "company": signal.company,
        "facts": " · ".join(f for f in facts if f),
        "founder": signal.founder,
        "posted_by": None if is_funding else signal.posted_by,
        "summary": signal.summary,
        "source": signal.source,
        "age": age,
        "url": safe_url(signal.url),
        "button": "Read the news" if is_funding else "See the post",
    }


def activity(conn, now: datetime, cfg: dict) -> dict:
    """The footer: what Coldbrew did in the last day, and what it cost."""
    runs = store.last_runs_since(conn, (now - timedelta(days=1)).isoformat())
    fetch_runs = [r for r in runs if r["target"] == "fetch"]
    problems = conn.execute(
        "SELECT COUNT(*) FROM companies WHERE active = 1 AND last_error IS NOT NULL").fetchone()[0]
    return {
        "companies": len(store.list_companies(conn, active_only=True)),
        "jobs_found": sum(r["new"] for r in fetch_runs),
        "problems": problems,
        "spent": costs.month_to_date_usd(conn),
        "cap": cfg["costs"]["monthly_cap_usd"],
    }


def build_digest(conn, cfg: dict, now: datetime | None = None) -> Digest:
    now = now or datetime.now(timezone.utc)
    d = cfg["digest"]
    ranked = rank(store.jobs_for_digest(conn, d["max_age_days"]))
    chosen, held_back = ranked[: d["max_jobs"]], max(len(ranked) - d["max_jobs"], 0)
    high = sum(1 for j in chosen if j.ai_fit == "high")
    sections = group_by_track(chosen, cfg, now)
    s = cfg["signals"]
    signals = store.signals_for_digest(conn, s["max_age_days"])[: s["digest_max"]]

    context = {
        "subject": subject_line(len(chosen), high, len(signals)),
        # Your local date, not the server's: at 9pm in New York it's already
        # tomorrow in UTC.
        "date": now.astimezone(ZoneInfo(d["timezone"])).strftime("%A, %B %-d"),
        "count": len(chosen),
        "high": high,
        "held_back": held_back,
        "sections": sections,
        "track_counts": {sec.track: len(sec.jobs) for sec in sections},
        "signals": [signal_card(sig, now) for sig in signals],
        "activity": activity(conn, now, cfg),
    }
    return Digest(
        subject=context["subject"],
        html=_env.get_template("digest.html.j2").render(**context),
        text=_env.get_template("digest.txt.j2").render(**context),
        job_ids=[j.id for j in chosen],
        held_back=held_back,
        signal_ids=[sig.id for sig in signals],
    )
