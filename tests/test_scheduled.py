"""Phase 8: the pieces that run unattended on GitHub."""

import gzip
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from coldbrew import cli, pipeline
from coldbrew.config import load_config
from coldbrew.db import archive, store
from coldbrew.models import Job


@pytest.fixture
def conn(tmp_path):
    return store.connect(tmp_path / "test.db")


def save(conn, n, description="Long text " * 50, **cols):
    j = Job(source="ashby", source_job_id=str(n), company="Acme", title=f"Job {n}",
            location="NYC", url=f"https://x/{n}", description=description)
    job_id = store.save_jobs(conn, [j])[0][0].id
    if cols:
        sets = ", ".join(f"{k} = ?" for k in cols)
        with conn:
            conn.execute(f"UPDATE jobs SET {sets} WHERE id = ?", (*cols.values(), job_id))
    return job_id


OLD = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()


def test_prune_only_old_unwanted_untracked(conn):
    rejected = save(conn, 1, filter_status="reject", first_seen_at=OLD)
    dropped = save(conn, 2, filter_status="pass", ai_keep=0, first_seen_at=OLD)
    fresh = save(conn, 3, filter_status="reject")                                  # too recent
    kept = save(conn, 4, filter_status="pass", ai_keep=1, first_seen_at=OLD)       # you might want it
    tracked = save(conn, 5, filter_status="reject", first_seen_at=OLD, status="applied")
    assert store.prune(conn, 14) == 2
    described = {r[0] for r in conn.execute("SELECT id FROM jobs WHERE description IS NOT NULL")}
    assert described == {fresh, kept, tracked}
    assert rejected not in described and dropped not in described


def test_pruned_job_stays_pruned_when_seen_again(conn):
    job_id = save(conn, 1, filter_status="reject", first_seen_at=OLD)
    store.prune(conn, 14)
    # The next fetch sees the same posting, description and all.
    again = Job(source="ashby", source_job_id="1", company="Acme", title="Job 1", location="NYC",
                url="https://x/1", description="Long text again")
    new, duplicates = store.save_jobs(conn, [again])
    row = conn.execute("SELECT description, filter_status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert (new, duplicates) == ([], 1)
    assert row["description"] is None and row["filter_status"] == "reject"   # not refilled, not re-checked


def test_archive_round_trip(conn, tmp_path):
    save(conn, 1)
    conn.close()
    archive.pack(tmp_path / "test.db", tmp_path / "db.gz")
    archive.unpack(tmp_path / "db.gz", tmp_path / "restored.db")
    assert store.connect(tmp_path / "restored.db").execute("SELECT title FROM jobs").fetchone()[0] == "Job 1"


def test_unpack_refuses_a_broken_database(tmp_path):
    with gzip.open(tmp_path / "bad.gz", "wb") as f:
        f.write(b"SQLite format 3\x00" + b"\x00" * 200)   # looks like SQLite, isn't
    with pytest.raises(Exception):
        archive.unpack(tmp_path / "bad.gz", tmp_path / "out.db")


def test_budget_limits_how_many_jobs_are_sent(conn):
    cfg = load_config()
    jobs = [Job(id=i, source="x", source_job_id=str(i), company="C", title="T", url=f"https://x/{i}",
                description="word " * 400) for i in range(50)]
    system_chars = 3000
    assert pipeline.affordable(jobs, 100.0, cfg, system_chars) == 50
    assert pipeline.affordable(jobs, 0.0, cfg, system_chars) == 0
    some = pipeline.affordable(jobs, 0.005, cfg, system_chars)
    assert 0 < some < 50


def test_classify_with_no_budget_sends_nothing(conn):
    class Explodes:
        @property
        def messages(self):
            raise AssertionError("no API call should happen with a $0 budget")
    jobs = [Job(id=1, source="x", source_job_id="1", company="C", title="T", url="https://x/1")]
    summary = pipeline.classify_pending(conn, load_config(), Explodes(), jobs, budget_usd=0)
    assert summary.attempted == 0 and summary.left_for_budget == 1


def test_first_run_of_the_day(conn):
    tz = "America/New_York"
    assert cli.first_run_today(conn, tz)
    store.log_run(conn, "run", "morning", 0, 0, 0, 0)
    assert not cli.first_run_today(conn, tz)


def test_run_keeps_going_after_a_failed_step(conn, monkeypatch):
    calls = []

    def step(name, result):
        def fn(*args, **kwargs):
            calls.append(name)
            if isinstance(result, Exception):
                raise result
            return result
        return fn

    monkeypatch.setattr(cli.store, "connect", lambda *a: conn)
    monkeypatch.setattr(cli, "cmd_discover_yc", step("yc", 0))
    monkeypatch.setattr(cli, "cmd_discover_search", step("search", 0))
    monkeypatch.setattr(cli, "cmd_fetch", step("fetch", RuntimeError("network down")))
    monkeypatch.setattr(cli, "classify_within_budget", step("classify", 0))
    signal_calls = []
    monkeypatch.setattr(cli, "cmd_signals", lambda no_x=False: signal_calls.append(no_x) or 0)
    monkeypatch.setattr(cli, "cmd_digest", step("digest", 1))
    monkeypatch.setattr(cli.store, "prune", lambda *a: 0)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.delenv("SHEET_ID", raising=False)

    assert cli.cmd_run() == 1                     # failures are reported...
    assert calls == ["yc", "search", "fetch", "classify", "digest"]   # ...but every step ran
    calls.clear()
    monkeypatch.setattr(cli, "cmd_fetch", step("fetch", 0))
    monkeypatch.setattr(cli, "cmd_digest", step("digest", 0))
    assert cli.cmd_run() == 0
    assert calls == ["fetch", "classify", "digest"]   # second run of the day: no discovery
    assert signal_calls == [False, True]   # X searched only on the day's first run


def test_workflow_file():
    wf = yaml.safe_load(open(cli.PROJECT_ROOT / ".github/workflows/coldbrew.yml"))
    triggers = wf[True]   # YAML reads the bare key `on` as True
    # Plain UTC cron: the schedule never fired with a timezone: line.
    assert triggers["schedule"] == [{"cron": "23 13,18,23 * * *"}]
    assert wf["concurrency"] == {"group": "coldbrew", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}
    steps = wf["jobs"]["run"]["steps"]
    # A copy without secrets skips every real step instead of failing.
    for step in steps[2:]:
        if step.get("name", "").startswith(("Install", "Load", "Run")) or step.get("uses", "").startswith("actions/setup-python"):
            assert step["if"] == "env.SET_UP == 'true'", step
    save_step = next(s for s in steps if s.get("name", "").startswith("Save"))
    assert "DB_READY" in save_step["if"]          # never save over data we failed to load
    run_step = next(s for s in steps if s.get("name") == "Run Coldbrew")
    secrets = {k for k, v in run_step["env"].items() if "secrets." in str(v)}
    assert secrets == {"ANTHROPIC_API_KEY", "DIGEST_TO", "SHEET_ID", "GOOGLE_TOKEN_JSON"}
    assert run_step["env"]["PYTHONUNBUFFERED"] == "1"   # live logs on GitHub


def test_scheduled_classify_caps_jobs_per_run(conn, monkeypatch):
    cfg = load_config()
    cfg["classifier"]["run_max_jobs"] = 3
    for n in range(5):
        save(conn, n, filter_status="pass")
    sent = []

    def fake_classify(conn, cfg, client, jobs, budget_usd=None, on_progress=None):
        sent.extend(jobs)
        return pipeline.ClassifySummary(attempted=len(jobs))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-real")
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli.store, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(pipeline, "classify_pending", fake_classify)
    assert cli.classify_within_budget() == 0
    assert len(sent) == 3   # the other 2 wait for the next run
