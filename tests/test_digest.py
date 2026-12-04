"""The digest: which jobs go in, how they're laid out, and that nothing is
marked as emailed unless Gmail actually accepted it. No network, no Gmail."""

import base64
import email
from datetime import datetime, timedelta, timezone

import pytest

from coldbrew import cli, gmail
from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.digest import builder
from coldbrew.models import Job

NOW = datetime.now(timezone.utc)


@pytest.fixture
def conn(tmp_path):
    return store.connect(tmp_path / "test.db")


def add_job(conn, n, keep=True, fit="high", track="GTM & Sales", status="pass", days_old=1,
            approx=False, title=None, url=None):
    job = Job(source="yc" if approx else "ashby", source_job_id=str(n), company=f"Co {n}",
              title=title or f"Job {n}", location="New York, NY", url=url or f"https://example.com/{n}",
              posted_at=NOW - timedelta(days=days_old), posted_approx=approx)
    new, _ = store.save_jobs(conn, [job])
    job_id = new[0].id
    with conn:
        conn.execute(
            """UPDATE jobs SET filter_status = ?, ai_keep = ?, ai_fit = ?, ai_track = ?, ai_reason = 'Fits.',
               ai_timing = 'Full-time', ai_experience = 'not stated', classified_at = ? WHERE id = ?""",
            (status, int(keep), fit, track, NOW.isoformat(), job_id))
    return job_id


def test_only_new_recent_kept_jobs(conn):
    keep = add_job(conn, 1)
    add_job(conn, 2, keep=False)                 # Claude said no
    add_job(conn, 3, status="reject")            # rules later rejected it
    add_job(conn, 4, days_old=60)                # too old
    emailed = add_job(conn, 5)
    store.mark_digested(conn, [emailed])         # already sent
    yc_job = add_job(conn, 6, approx=True, days_old=60)  # fuzzy "2 months" date, but found today
    assert {j.id for j in store.jobs_for_digest(conn, 21)} == {keep, yc_job}


def test_ranking_grouping_and_limit(conn):
    cfg = load_config()
    cfg = {**cfg, "digest": {**cfg["digest"], "max_jobs": 3}}
    add_job(conn, 1, fit="medium", track="Operations", days_old=0)
    add_job(conn, 2, fit="high", track="Growth & Marketing", days_old=2)
    add_job(conn, 3, fit="high", track="Operations", days_old=1)
    add_job(conn, 4, fit="medium", track="GTM & Sales", days_old=5)  # lowest rank: held back
    digest = builder.build_digest(conn, cfg, NOW)
    assert digest.held_back == 1 and len(digest.job_ids) == 3
    assert digest.subject == "Coldbrew: 3 new jobs (2 high fit)"
    # Sections follow config order; inside a section, high fit comes first.
    html = digest.html
    assert html.index("Growth &amp; Marketing") < html.index("Operations")
    assert html.index("Job 3") < html.index("Job 1")
    assert "Job 4" not in html and "1 more kept job, saved" in html


def test_job_text_is_escaped(conn):
    add_job(conn, 1, title='Growth <script>alert("x")</script>', url="javascript:alert(1)")
    digest = builder.build_digest(conn, load_config(), NOW)
    assert "<script>" not in digest.html and "&lt;script&gt;" in digest.html
    assert 'href="#"' in digest.html            # unsafe link isn't clickable
    assert '<script>alert("x")</script>' in digest.text  # plain text shows it as-is


def test_empty_digest(conn):
    digest = builder.build_digest(conn, load_config(), NOW)
    assert digest.is_empty and digest.subject == "Coldbrew: no new jobs today"


@pytest.mark.parametrize("kwargs, expected", [
    ({"posted_at": NOW - timedelta(hours=5)}, "5h ago"),
    ({"posted_at": NOW - timedelta(days=3)}, "3d ago"),
    ({"posted_at": NOW - timedelta(days=7), "posted_approx": True}, "~7d ago"),
    ({"first_seen_at": NOW - timedelta(days=2)}, "found 2d ago"),
    ({}, "date unknown"),
])
def test_age_label(kwargs, expected):
    job = Job(source="x", source_job_id="1", company="C", title="T", url="https://x", **kwargs)
    assert builder.age_label(job, NOW) == expected


def test_message_has_html_and_text():
    msg = gmail.build_message("me@example.com", "Subject", "<p>Hi</p>", "Hi")
    assert msg["To"] == msg["From"] == "me@example.com"
    assert msg.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in msg.iter_parts()] == ["text/plain", "text/html"]


class FakeGmail:
    """Mimics service.users().messages().send(...).execute()."""

    def __init__(self, fail=False):
        self.fail, self.sent = fail, []

    def users(self):
        return self

    def messages(self):
        return self

    def send(self, userId, body):
        self.sent.append((userId, body))
        return self

    def execute(self):
        if self.fail:
            raise RuntimeError("Gmail is down")
        return {"id": "abc123"}


def test_send_encodes_base64url():
    fake = FakeGmail()
    msg = gmail.build_message("me@example.com", "Hello", "<p>Hi</p>", "Hi")
    assert gmail.send(msg, service=fake) == "abc123"
    user, body = fake.sent[0]
    decoded = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
    assert user == "me" and decoded["Subject"] == "Hello"


@pytest.mark.parametrize("fail", [False, True])
def test_jobs_marked_only_after_gmail_accepts(conn, monkeypatch, fail):
    job_id = add_job(conn, 1)
    fake = FakeGmail(fail=fail)
    monkeypatch.setattr(cli.store, "connect", lambda: conn)
    real_send = gmail.send
    monkeypatch.setattr(cli.gmail, "send", lambda message: real_send(message, service=fake))
    monkeypatch.setenv("DIGEST_TO", "me@example.com")
    assert cli.cmd_digest(send=True) == (1 if fail else 0)
    digested = conn.execute("SELECT digested_at FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]
    assert (digested is None) == fail
