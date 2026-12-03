"""Check whether a slug exists on a job board, cheaply.

A full fetch pulls every description (megabytes for big companies). To answer
"is there a board here, and does it have jobs?" we use the lightest request
each board offers.
"""

from dataclasses import dataclass

import httpx

from coldbrew.sources import http
from coldbrew.sources.http import BoardNotFound


@dataclass
class ProbeHit:
    ats: str
    slug: str
    job_count: int
    board_name: str | None  # the board's own company name, when it tells us


def _greenhouse(slug: str) -> ProbeHit:
    jobs = http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")["jobs"]  # no content = small
    name = jobs[0].get("company_name") if jobs else None
    return ProbeHit("greenhouse", slug, len(jobs), name)


def _lever(slug: str) -> ProbeHit:
    jobs = http.get_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    return ProbeHit("lever", slug, len(jobs), None)


def _ashby(slug: str) -> ProbeHit:
    jobs = http.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")["jobs"]
    return ProbeHit("ashby", slug, len(jobs), None)


def _workable(slug: str) -> ProbeHit:
    data = http.get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    return ProbeHit("workable", slug, len(data.get("jobs", [])), data.get("name"))


PROBES = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby, "workable": _workable}


def probe(ats: str, slug: str, raise_errors: bool = False) -> ProbeHit | None:
    """A hit only if the board exists AND has at least one open job.

    In bulk discovery, network trouble counts as "not found here" so one bad
    answer can't crash a long run. For a single manual add, raise_errors=True
    lets the caller say "couldn't check" instead of wrongly saying "no board"."""
    try:
        hit = PROBES[ats](slug)
    except BoardNotFound:
        return None
    except (httpx.HTTPError, ValueError, KeyError):
        if raise_errors:
            raise
        return None
    return hit if hit.job_count > 0 else None
