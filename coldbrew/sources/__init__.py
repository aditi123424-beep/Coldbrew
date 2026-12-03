"""Every job source, behind one shared interface.

Each source module provides:
  SOURCE                         its name, e.g. "lever"
  fetch_raw(slug) -> list[dict]  the job board's own JSON, unchanged
  to_job(raw, company) -> Job    translate one item into Coldbrew's Job

fetch_jobs() below works for all of them, so the rest of Coldbrew never needs
to know which job board a job came from. To add a source: write one module with
those three things, and add it to SOURCES.
"""

import inspect
from dataclasses import dataclass, field

from pydantic import ValidationError

from coldbrew.models import Job
from coldbrew.sources import ashby, greenhouse, lever, workable, yc
from coldbrew.sources.http import BoardNotFound  # noqa: F401  (re-exported for callers)

SOURCES = {module.SOURCE: module for module in (greenhouse, lever, ashby, workable, yc)}


@dataclass
class FetchResult:
    jobs: list[Job]
    invalid: int = 0
    errors: list[str] = field(default_factory=list)


def fetch_jobs(source: str, slug: str, company: str, known_urls: frozenset[str] = frozenset()) -> FetchResult:
    """Fetch and normalize one company's jobs from one source.

    Raises BoardNotFound (wrong slug) or httpx errors (network trouble); the
    caller decides what to do. One malformed job doesn't sink the rest: it's
    counted as invalid and skipped.
    """
    module = SOURCES[source]
    # Only some sources can use known_urls (to skip re-fetching details).
    if "known_urls" in inspect.signature(module.fetch_raw).parameters:
        raws = module.fetch_raw(slug, known_urls=known_urls)
    else:
        raws = module.fetch_raw(slug)

    result = FetchResult(jobs=[])
    for raw in raws:
        try:
            result.jobs.append(module.to_job(raw, company))
        except (ValidationError, KeyError, TypeError, ValueError) as e:
            result.invalid += 1
            result.errors.append(f"{source}/{slug}: skipped one job: {e}")
    return result
