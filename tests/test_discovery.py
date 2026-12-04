"""Discovery helpers and the companies table, with no network calls."""

from datetime import date, datetime, timedelta, timezone

import pytest

from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.discovery import web_search, yc_probe


@pytest.mark.parametrize("ats, url, slug", [
    ("ashby", "https://jobs.ashbyhq.com/Acme/1234-abcd", "acme"),
    ("ashby", "https://jobs.ashbyhq.com/acme?utm=x", "acme"),
    ("greenhouse", "https://boards.greenhouse.io/acme/jobs/123", "acme"),
    ("greenhouse", "https://job-boards.greenhouse.io/acme-co/jobs/123", "acme-co"),
    ("greenhouse", "https://boards.greenhouse.io/embed/job_app?for=acme&token=1", "acme"),
    ("lever", "https://jobs.lever.co/acme/uuid", "acme"),
    ("workable", "https://apply.workable.com/acme/j/AB12/", "acme"),
    ("workable", "https://apply.workable.com/j/AB12", None),  # short link, no company in it
    ("ashby", "https://example.com/acme", None),
])
def test_slug_from_url(ats, url, slug):
    assert web_search.slug_from_url(ats, url) == slug


def test_plan_queries_rotates_daily():
    cfg = load_config()
    per_day = cfg["discovery"]["web_search"]["searches_per_day"]
    day1 = web_search.plan_queries(cfg, date(2026, 6, 1))
    assert len(day1) == per_day
    assert web_search.plan_queries(cfg, date(2026, 6, 1)) == day1  # same day, same searches
    assert web_search.plan_queries(cfg, date(2026, 6, 2)) != day1
    # Over enough days, every (keyword, board) pair gets its turn.
    d = cfg["discovery"]["web_search"]
    all_pairs = {(k, b) for k in d["keywords"] for b in d["boards"]}
    days_needed = -(-len(all_pairs) // per_day)
    seen = {q for i in range(days_needed) for q in web_search.plan_queries(cfg, date(2026, 6, 1) + timedelta(days=i))}
    assert seen == all_pairs


def test_candidate_slugs():
    company = {"slug": "credal-ai", "website": "https://www.credal.ai/", "name": "Credal AI"}
    assert yc_probe.candidate_slugs(company) == ["credal-ai", "credal", "credalai"]


def test_candidate_slugs_missing_fields():
    assert yc_probe.candidate_slugs({"name": "Acme"}) == ["acme"]


@pytest.mark.parametrize("company, hit, expected", [
    ({"name": "Webflow", "website": "https://webflow.com"}, ("ashby", "webflow", None), "confirmed"),
    ({"name": "Apollo", "website": "http://apollographql.com/"}, ("ashby", "apollo", None), "probable"),
    ({"name": "Gusto", "website": "https://gusto.com"}, ("greenhouse", "gustohq", "Gusto"), "confirmed"),
    ({"name": "Magic", "website": "https://getmagic.com"}, ("ashby", "magic", None), "probable"),
])
def test_match_confidence(company, hit, expected):
    ats, slug, board_name = hit
    assert yc_probe.confidence(yc_probe.ProbeHit(ats, slug, 5, board_name), company) == expected


def test_wanted_regions():
    regions = ["United States of America", "Remote"]
    assert yc_probe.wanted({"regions": ["Remote", "Europe"]}, regions)
    assert not yc_probe.wanted({"regions": ["Europe"]}, regions)
    assert not yc_probe.wanted({}, regions)


@pytest.fixture
def conn(tmp_path):
    return store.connect(tmp_path / "test.db")


def test_add_company_is_idempotent(conn):
    assert store.add_company(conn, "Acme", "ashby", "acme", "manual")
    assert not store.add_company(conn, "Acme Again", "ashby", "acme", "manual")
    assert store.add_company(conn, "Acme", "lever", "acme", "manual")  # different board, separate row
    assert len(store.list_companies(conn)) == 2


def test_companies_due(conn):
    hours = {"ashby": 1, "yc": 24}
    store.add_company(conn, "A", "ashby", "a", "manual")
    store.add_company(conn, "B", "yc", "b", "manual")
    assert {c["slug"] for c in store.companies_due(conn, hours)} == {"a", "b"}  # never checked

    two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    conn.execute("UPDATE companies SET last_checked_at = ?", (two_hours_ago,))
    assert {c["slug"] for c in store.companies_due(conn, hours)} == {"a"}  # YC waits a day
    assert len(store.companies_due(conn, hours, force=True)) == 2

    store.set_company_active(conn, "ashby", "a", False)
    assert store.companies_due(conn, hours) == []


def test_failures_only_deactivate_on_404(conn):
    store.add_company(conn, "A", "ashby", "a", "manual")
    cid = store.list_companies(conn)[0]["id"]
    for _ in range(5):
        assert not store.mark_company_failed(conn, cid, "timeout", not_found=False, max_failures=3)
    assert store.list_companies(conn)[0]["active"] == 1
    assert not store.mark_company_failed(conn, cid, "404", True, 3)
    assert not store.mark_company_failed(conn, cid, "404", True, 3)
    assert store.mark_company_failed(conn, cid, "404", True, 3)
    assert store.list_companies(conn)[0]["active"] == 0


def test_seed_companies_from_old_jobs(conn):
    """A Phase 2-4 database stored the Greenhouse slug as the company name."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM companies")
    conn.execute(
        """INSERT INTO jobs (source, source_job_id, company, title, location, url, dedupe_key, first_seen_at, last_seen_at)
           VALUES ('greenhouse', '1', 'acme-labs', 'Growth Associate', 'NYC', 'https://x/1', 'acme-labs|growth associate|nyc', ?, ?)""",
        (now, now),
    )
    store._seed_companies_from_jobs(conn)
    company = store.list_companies(conn)[0]
    assert (company["name"], company["ats"], company["slug"]) == ("Acme Labs", "greenhouse", "acme-labs")
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["company"] == "Acme Labs" and job["company_id"] == company["id"]
    assert job["dedupe_key"] == "acme labs|growth associate|nyc"
    store._seed_companies_from_jobs(conn)  # running again changes nothing
    assert len(store.list_companies(conn)) == 1


class FakeMessages:
    """Stands in for client.messages; returns a canned web search response."""

    def __init__(self, content):
        self.content, self.calls = content, []

    def create(self, **kwargs):
        from types import SimpleNamespace as NS
        self.calls.append(kwargs)
        usage = NS(input_tokens=900, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                   server_tool_use=NS(web_search_requests=1))
        return NS(content=self.content, usage=usage)


def _client(content):
    from types import SimpleNamespace as NS
    return NS(messages=FakeMessages(content))


def test_search_once_collects_urls():
    from types import SimpleNamespace as NS
    results = [NS(url="https://jobs.ashbyhq.com/acme/1"), NS(url="https://jobs.ashbyhq.com/beta/2")]
    client = _client([NS(type="server_tool_use"), NS(type="web_search_tool_result", content=results),
                      NS(type="text", text="done")])
    res = web_search.search_once(client, load_config(), "growth associate", "ashby")
    assert res.urls == ["https://jobs.ashbyhq.com/acme/1", "https://jobs.ashbyhq.com/beta/2"]
    assert res.searches == 1 and res.input_tokens == 900 and res.error is None
    tool = client.messages.calls[0]["tools"][0]
    assert tool["max_uses"] == 1 and tool["allowed_domains"] == ["jobs.ashbyhq.com"]


def test_search_once_reports_search_errors():
    from types import SimpleNamespace as NS
    client = _client([NS(type="web_search_tool_result", content=NS(error_code="too_many_requests"))])
    res = web_search.search_once(client, load_config(), "growth associate", "lever")
    assert res.urls == [] and res.error == "search error: too_many_requests"


def test_companies_due_puts_fast_boards_first_then_longest_waiting(conn):
    hours = {"ashby": 1, "yc": 72}
    for name, ats in [("Y1", "yc"), ("A1", "ashby"), ("Y2", "yc"), ("A2", "ashby")]:
        store.add_company(conn, name, ats, name.lower(), "manual")
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    conn.execute("UPDATE companies SET last_checked_at = ? WHERE slug IN ('a1', 'y1')", (old,))
    # Job-board APIs before YC pages; within each, never-checked before older checks.
    assert [c["slug"] for c in store.companies_due(conn, hours)] == ["a2", "a1", "y2", "y1"]


def test_fetch_stops_starting_companies_when_time_is_up(conn, monkeypatch):
    from coldbrew import pipeline, sources

    cfg = load_config()
    for i in range(6):
        store.add_company(conn, f"C{i}", "ashby", f"c{i}", "manual")
    started = []

    def fake_fetch(ats, slug, company, known):
        started.append(slug)
        return sources.FetchResult(jobs=[])

    monkeypatch.setattr(sources, "fetch_jobs", fake_fetch)
    monkeypatch.setattr(pipeline, "load_config", lambda: cfg)

    # Time already up: nothing is fetched, everything stays due for next run.
    summary = pipeline.fetch_all(conn, cfg, time_limit_s=-1)
    assert started == [] and summary.left_for_later == 6
    assert len(store.companies_due(conn, cfg["fetch"]["hours_between_checks"])) == 6

    # Plenty of time: all six are checked and none are left.
    summary = pipeline.fetch_all(conn, cfg, time_limit_s=600)
    assert len(started) == 6 and summary.left_for_later == 0
    assert store.companies_due(conn, cfg["fetch"]["hours_between_checks"]) == []
