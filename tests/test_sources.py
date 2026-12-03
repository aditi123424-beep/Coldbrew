"""Each job board answers in its own shape; these check that each one is turned
into the same Job. The sample responses are trimmed copies of real ones, so the
tests run without the internet."""

from datetime import datetime, timedelta, timezone

import pytest

from coldbrew.sources import ashby, greenhouse, lever, workable, yc

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def test_lever_to_job():
    raw = {
        "id": "abc-123",
        "text": "Growth Associate",
        "hostedUrl": "https://jobs.lever.co/acme/abc-123",
        "createdAt": 1780315200000,  # 2026-06-01 12:00 UTC, in milliseconds
        "categories": {"location": "New York, NY", "allLocations": ["New York, NY", "San Francisco, CA"]},
        "workplaceType": "remote",
        "country": "US",
        "descriptionPlain": "Join our growth team.",
        "lists": [{"text": "Requirements", "content": "<li>1-2 years of experience</li><li>Excel</li>"}],
        "additionalPlain": "We sponsor visas.",
    }
    job = lever.to_job(raw, "Acme")
    assert job.source == "lever" and job.source_job_id == "abc-123"
    assert job.location == "New York, NY | San Francisco, CA | Remote, US"
    assert job.url == raw["hostedUrl"]
    assert job.posted_at == NOW
    # List titles stay on their own line so the rules can see "Requirements:".
    assert "Requirements:\n1-2 years of experience\nExcel" in job.description
    assert job.description.endswith("We sponsor visas.")


def test_lever_without_all_locations():
    raw = {"id": "x", "text": "Ops", "hostedUrl": "https://jobs.lever.co/a/x", "categories": {"location": "Austin, TX"}}
    job = lever.to_job(raw, "A")
    assert job.location == "Austin, TX"
    assert job.posted_at is None and job.description is None


def test_ashby_to_job():
    raw = {
        "id": "u-1", "title": "Marketing Associate", "jobUrl": "https://jobs.ashbyhq.com/acme/u-1",
        "publishedAt": "2026-06-01T12:00:00.000+00:00",
        "location": "New York", "secondaryLocations": [{"location": "Boston"}],
        "isRemote": True, "address": {"postalAddress": {"addressCountry": "United States"}},
        "descriptionPlain": "Write campaigns.",
    }
    job = ashby.to_job(raw, "Acme")
    assert job.location == "New York | Boston | Remote, United States"
    assert job.posted_at == NOW
    assert job.description == "Write campaigns."


def test_ashby_remote_not_added_twice():
    raw = {"id": "u", "title": "T", "jobUrl": "https://x", "location": "Remote (US)", "isRemote": True}
    assert ashby.to_job(raw, "A").location == "Remote (US)"


def test_ashby_skips_unlisted(monkeypatch):
    monkeypatch.setattr(ashby.http, "get_json", lambda url: {"jobs": [
        {"id": "1", "isListed": True}, {"id": "2", "isListed": False}, {"id": "3"}]})
    assert [j["id"] for j in ashby.fetch_raw("acme")] == ["1", "3"]


def test_workable_to_job():
    raw = {
        "title": "Customer Success Associate", "shortcode": "AB12CD",
        "url": "https://apply.workable.com/j/AB12CD",
        "city": "Chicago", "state": "Illinois", "country": "United States", "telecommuting": True,
        "published_on": "2026-05-29", "experience": "Entry level",
        "description": "<p>Help customers.</p>",
    }
    job = workable.to_job(raw, "Acme")
    assert job.source_job_id == "AB12CD"
    assert job.location == "Chicago, Illinois, United States | Remote, United States"
    assert job.description == "Experience level: Entry level\nHelp customers."
    assert job.posted_at.date().isoformat() == "2026-05-29"


def test_workable_without_description():
    raw = {"title": "T", "shortcode": "S", "url": "https://x", "country": "United States"}
    job = workable.to_job(raw, "A")
    assert job.description is None and job.location == "United States"


def test_yc_to_job():
    raw = {
        "id": 42, "title": "Founding GTM Associate", "full_url": "https://www.ycombinator.com/companies/acme/jobs/42",
        "location": "San Francisco, CA, US / Remote (US)", "createdAt": "7 days",
        "minExperience": "0-1 years", "type": "Full-time", "description": "Sell things.",
    }
    job = yc.to_job(raw, "Acme")
    assert job.source_job_id == "42" and job.posted_approx
    assert job.location == "San Francisco, CA, US | Remote (US)"
    assert job.description.startswith("Minimum experience: 0-1 years\nJob type: Full-time")
    assert job.description.endswith("Sell things.")


@pytest.mark.parametrize("text, expected", [
    ("7 days", timedelta(days=7)),
    ("about 1 year", timedelta(days=365)),
    ("an hour", timedelta(hours=1)),
    ("3 weeks", timedelta(weeks=3)),
    ("over 2 months", timedelta(days=60)),
    ("less than a minute", timedelta(minutes=1)),
])
def test_yc_fuzzy_age(text, expected):
    assert yc.parse_fuzzy_age(text, NOW) == NOW - expected


@pytest.mark.parametrize("text", [None, "", "recently"])
def test_yc_fuzzy_age_unreadable(text):
    assert yc.parse_fuzzy_age(text, NOW) is None


def test_yc_skips_descriptions_for_known_jobs(monkeypatch):
    pages = {
        yc.LIST_URL.format(slug="acme"): {"jobPostings": [{"id": 1, "url": "/companies/acme/jobs/1"},
                                                          {"id": 2, "url": "/companies/acme/jobs/2"}]},
        yc.SITE + "/companies/acme/jobs/2": {"job": {"description": "New one."}},
    }
    opened = []

    def fake_props(url):
        opened.append(url)
        return pages[url]

    monkeypatch.setattr(yc, "_page_props", fake_props)
    monkeypatch.setattr(yc, "PAUSE_SECONDS", 0)
    postings = yc.fetch_raw("acme", known_urls=frozenset({yc.SITE + "/companies/acme/jobs/1"}))
    assert len(opened) == 2  # the list page + only the new job's page
    assert "description" not in postings[0] and postings[1]["description"] == "New one."


def test_yc_keeps_partial_results_when_throttled(monkeypatch):
    import httpx

    def fake_props(url):
        if url == yc.LIST_URL.format(slug="acme"):
            return {"jobPostings": [{"id": i, "url": f"/companies/acme/jobs/{i}"} for i in (1, 2, 3)]}
        if url.endswith("/2"):
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("429", request=request, response=httpx.Response(429, request=request))
        return {"job": {"description": "ok"}}

    monkeypatch.setattr(yc, "_page_props", fake_props)
    monkeypatch.setattr(yc, "PAUSE_SECONDS", 0)
    # Job 2 is throttled: keep job 1, stop there, and pick up 2 and 3 next run.
    assert [p["id"] for p in yc.fetch_raw("acme")] == [1]


def test_every_source_has_the_same_interface():
    for module in (greenhouse, lever, ashby, workable, yc):
        assert callable(module.fetch_raw) and callable(module.to_job) and module.SOURCE
