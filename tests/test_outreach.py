"""Phase 10: research agent, drafts and the approval gate. No network, no API
calls and no Gmail: fakes stand in for the agent, Claude and Google."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock

from coldbrew import cli, gmail
from coldbrew.config import load_config
from coldbrew.db import store
from coldbrew.filters.classifier import Usage
from coldbrew.models import Job
from coldbrew.outreach import profile as outreach_profile, research, writer
from coldbrew.outreach.research import Brief, CheckedBrief, Contact, Fact, Lead

CFG = load_config()

PROFILE = outreach_profile.Profile(
    first_name="Ada", intro="I'm Ada, a student.", credentials="I'm a creator.",
    proof_points=["My content has reached 20M+ organic views."],
    ask="I'm looking for a growth role and would love to work together to",
    work_link_text="www.ada.example", work_link_url="https://ada.example",
    call_line="Let me know if you're open to a quick call.",
    signature="Ada Lovelace\nada@example.com", rules=["No em dashes."])

PAGE = "Acme raised a $12 million Series A led by Big VC. Jane Doe, co-founder and CEO, said: “We’re hiring.”"
PAGES = {"https://acme.com/news": PAGE}


def fact(evidence="raised a $12 million Series A", url="https://acme.com/news/", **kw) -> Fact:
    return Fact(**{"kind": "milestone", "fact": "Acme raised a $12M Series A.", "date": None,
                   "source_url": url, "evidence": evidence, **kw})


def contact(**kw) -> Contact:
    return Contact(**{"name": "Jane Doe", "role": "co-founder and CEO", "email": None,
                      "source_url": "https://acme.com/news", "evidence": "Jane Doe, co-founder and CEO", **kw})


# --- The fact check ----------------------------------------------------------

def test_quote_found_despite_quotes_case_and_spacing():
    assert research.quote_on_page("We're   HIRING", "https://acme.com/news#top", PAGES) is None


@pytest.mark.parametrize("quote, url, problem", [
    ("raised a $12 million Series A", "https://other.com", "wasn't read"),
    ("raised a $20 million Series B", "https://acme.com/news", "isn't on the source page"),
    ("Acme", "https://acme.com/news", "too short"),
])
def test_quote_check_failures(quote, url, problem):
    assert problem in research.quote_on_page(quote, url, PAGES)


def test_check_brief_removes_unsupported_facts():
    brief = Brief(company="Acme", facts=[fact(), fact(evidence="raised $50 million last week")],
                  contact=contact(), not_found="no email")
    checked = research.check_brief(brief, PAGES)
    assert [f.evidence for f in checked.facts] == ["raised a $12 million Series A"]
    [(removed, why)] = checked.removed
    assert removed.evidence == "raised $50 million last week" and "isn't on the source page" in why
    assert checked.contact.name == "Jane Doe"


def test_contact_email_must_be_on_the_page():
    checked = research.check_brief(Brief(company="Acme", facts=[fact()], contact=contact(email="jane@acme.com"),
                                         not_found=""), PAGES)
    assert checked.contact.name == "Jane Doe" and checked.contact.email is None   # guessed email dropped
    assert "jane@acme.com" in checked.contact_note


def test_contact_not_named_on_page_is_dropped():
    checked = research.check_brief(Brief(company="Acme", facts=[fact()],
                                         contact=contact(name="John Smith"), not_found=""), PAGES)
    assert checked.contact is None and "John Smith" in checked.contact_note


# --- The read_page tool ------------------------------------------------------

def test_read_page_records_exact_text_and_limits():
    pages = {"lead": "x"}
    reader = research.make_page_reader(pages, max_pages=1, page_chars=10, fetch=lambda url: "0123456789ABCDEF")
    out = asyncio.run(reader({"url": "https://acme.com/about/"}))
    assert out["content"][0]["text"] == "0123456789"                 # cut to page_chars
    assert pages["https://acme.com/about"] == "0123456789"           # what Claude saw is what we check against
    assert asyncio.run(reader({"url": "https://acme.com/more"}))["is_error"]   # page limit
    assert asyncio.run(reader({"url": "file:///etc/passwd"}))["is_error"]       # web pages only


def test_page_code_is_removed_before_cutting():
    html = "<html><head><title>T</title></head><body><script>var x = 1;</script><style>p{}</style><p>Acme raised.</p></body></html>"
    response = NS(headers={"content-type": "text/html"}, text=html)
    from coldbrew.sources import http
    original = http.request
    http.request = lambda method, url: response
    try:
        assert research.fetch_page_text("https://acme.com") == "Acme raised."
    finally:
        http.request = original


def test_rereading_the_lead_keeps_its_text():
    pages = {"https://acme.com/jobs/1": "lead text"}
    asyncio.run(research.make_page_reader(pages, 5, 100, fetch=lambda url: "page text")({"url": "https://acme.com/jobs/1"}))
    assert pages["https://acme.com/jobs/1"] == "lead text\npage text"


def test_read_page_failure_is_reported_to_claude():
    def broken(url):
        raise ValueError("not a web page (application/pdf)")
    out = asyncio.run(research.make_page_reader({}, 5, 100, fetch=broken)({"url": "https://a.com/x.pdf"}))
    assert out["is_error"] and "application/pdf" in out["content"][0]["text"]


# --- The agent loop, with a fake agent ----------------------------------------

LEAD = Lead("job", 7, "Acme", "https://acme.com/jobs/1", "Growth Associate", "Acme raised a $12 million Series A.")


def fake_query(subtype="success", output=None):
    async def query_fn(prompt, options):
        assert options.tools == ["WebSearch"] and options.permission_mode == "dontAsk"
        assert options.setting_sources == [] and options.max_budget_usd == CFG["outreach"]["research"]["max_budget_usd"]
        yield AssistantMessage(content=[ToolUseBlock("1", "WebSearch", {"query": "Acme funding"}),
                                        ToolUseBlock("2", "mcp__coldbrew__read_page", {"url": "https://acme.com/jobs/1"})],
                               model="m")
        yield ResultMessage(subtype=subtype, duration_ms=1, duration_api_ms=1, is_error=subtype != "success",
                            num_turns=3, session_id="s", total_cost_usd=0.21, structured_output=output)
    return query_fn


def test_research_checks_the_agents_brief():
    output = Brief(company="Acme", facts=[fact(url="https://acme.com/jobs/1"), fact(evidence="made up quote here")],
                   contact=None, not_found="no founder named").model_dump()
    steps = []
    result = research.research(LEAD, CFG, on_step=steps.append, query_fn=fake_query(output=output))
    assert result.error is None and result.cost_usd == 0.21 and result.searches == ["Acme funding"]
    assert len(result.brief.facts) == 1 and len(result.brief.removed) == 1   # the lead's own text counts as read
    assert result.reads == ["https://acme.com/jobs/1"]   # counted even though it's the lead's own page
    assert steps == ["search: Acme funding", "read:   https://acme.com/jobs/1"]


def test_research_reports_budget_stop():
    result = research.research(LEAD, CFG, query_fn=fake_query(subtype="error_max_budget_usd"))
    assert result.error == "stopped at the cost limit" and result.brief is None


# --- Draft checks --------------------------------------------------------------

CHECKED = CheckedBrief("Acme", [fact()], [], contact(), None, "")


def test_check_draft_flags_problems():
    draft = writer.Draft(subject="Hello Acme", body="Hi [First name],\n\nCongrats on the $40M round — amazing.")
    warnings = writer.check_draft(draft, CHECKED, PROFILE, max_words=200)
    assert any("dash" in w for w in warnings)
    assert any("[First name]" in w for w in warnings)
    assert any("work link" in w for w in warnings)
    assert any("40" in w for w in warnings)


def test_check_draft_accepts_supported_numbers():
    draft = writer.Draft(subject="Hi", body="Hi Jane,\n\nCongrats on the $12M Series A! I've reached 20M+ views."
                                            "\n\nMy work is here: www.ada.example")
    assert writer.check_draft(draft, CHECKED, PROFILE, max_words=200) == []


def test_html_has_a_real_link_and_signature():
    draft = writer.Draft(subject="Hi", body="Hi Jane,\n\nMy work is here: www.ada.example")
    out = writer.full_html(draft, PROFILE)
    assert '<a href="https://ada.example">www.ada.example</a>' in out and "Ada Lovelace" in out
    assert writer.full_text(draft, PROFILE).endswith("Ada Lovelace\nada@example.com\n")


def test_writer_only_sees_checked_facts():
    removed = fact(evidence="secret unverified claim")
    brief = CheckedBrief("Acme", [fact()], [(removed, "not on page")], None, None, "")
    message = writer.build_message(LEAD, brief, PROFILE)
    assert "secret unverified claim" not in message and "(none found)" in message


# --- Gmail: drafts only, never send ----------------------------------------------

class FakeGmail:
    def __init__(self):
        self.created = []

    def users(self):
        return self

    def drafts(self):
        return NS(create=lambda userId, body: NS(execute=lambda: self.created.append(body) or {"id": "d1"}))

    def messages(self):
        raise AssertionError("outreach must never touch messages (that's where send lives)")


def test_create_draft_without_recipient():
    service = FakeGmail()
    message = gmail.build_draft(None, "Hi", "<p>hi</p>", "hi")
    assert "To" not in message
    assert gmail.create_draft(message, service=service) == "d1"
    assert "raw" in service.created[0]["message"]


def test_outreach_code_never_sends():
    from pathlib import Path
    for path in Path(research.__file__).parent.glob("*.py"):
        assert ".send(" not in path.read_text(), path


def test_cli_works_without_the_agent_sdk():
    # The cloud runs don't install it; importing the CLI must not need it.
    code = "import sys, coldbrew.cli; print('claude_agent_sdk' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=cli.PROJECT_ROOT)
    assert out.stdout.strip() == "False", out.stderr


# --- The approval gate --------------------------------------------------------------

@pytest.fixture
def gate(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "test.db")
    [job], _ = store.save_jobs(conn, [Job(source="greenhouse", source_job_id="1", company="Acme",
                                          title="Growth Associate", url="https://acme.com/jobs/1")])
    monkeypatch.setattr(store, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(outreach_profile, "load_profile", lambda: PROFILE)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(research, "research",
                        lambda lead, cfg, on_step=None: research.ResearchResult(brief=CHECKED, cost_usd=0.2, turns=3))
    calls = NS(written=[], created=[])

    def write(client, lead, brief, profile, cfg, previous=None, feedback=None):
        calls.written.append(feedback)
        body = "Hi Jane,\n\nShort." if feedback else "Hi Jane,\n\nLong."
        return writer.Draft(subject="Hello", body=body + "\n\nMy work is here: www.ada.example"), Usage(), None
    monkeypatch.setattr(writer, "write_draft", write)
    monkeypatch.setattr(gmail, "create_draft", lambda message: calls.created.append(message) or "gmail-1")
    return NS(conn=conn, job=job, calls=calls)


def answers(*replies):
    it = iter(replies)
    return lambda prompt="": next(it)


def test_revise_then_approve_creates_one_gmail_draft(gate):
    assert cli.cmd_draft("job", gate.job.id, ask=answers("r", "make it shorter", "a")) == 0
    assert gate.calls.written == [None, "make it shorter"]
    [message] = gate.calls.created
    assert message["To"] is None                                  # no published email: you add it in Gmail
    [row] = store.drafts_for_lead(gate.conn, "job", gate.job.id)
    assert row["status"] == "approved" and row["gmail_draft_id"] == "gmail-1" and "Short." in row["body"]


def test_discard_sends_nothing_to_gmail(gate):
    assert cli.cmd_draft("job", gate.job.id, ask=answers("d")) == 0
    assert gate.calls.created == []
    [row] = store.drafts_for_lead(gate.conn, "job", gate.job.id)
    assert row["status"] == "discarded" and row["gmail_draft_id"] is None


def test_already_drafted_needs_again(gate):
    cli.cmd_draft("job", gate.job.id, ask=answers("d"))
    assert cli.cmd_draft("job", gate.job.id, ask=answers()) == 0          # stops before researching
    assert len(store.drafts_for_lead(gate.conn, "job", gate.job.id)) == 1


def test_draft_refuses_to_run_unattended(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.cmd_draft("job", 1) == 1
