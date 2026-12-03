"""Classifier tests. These never call the real API (free, fast, no key needed):
a FakeClient stands in for anthropic.Anthropic and returns canned responses."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from coldbrew import costs
from coldbrew.config import load_config
from coldbrew.filters import classifier
from coldbrew.models import Job

CFG = load_config()
SCHEMA = classifier.build_schema(CFG)
PROMPT = classifier.build_system_prompt(CFG)


def make_job(**overrides) -> Job:
    fields = dict(id=7, source="test", source_job_id="1", company="acme",
                  title="Growth Associate", location="New York, NY",
                  url="https://example.com/1", description="Entry-level growth role.",
                  filter_status="review", filter_reasons=["experience: no experience requirement found"])
    fields.update(overrides)
    return Job(**fields)


class FakeClient:
    """Mimics client.messages.parse(...) and records what it was sent."""

    def __init__(self, parsed=None, stop_reason="end_turn"):
        self.calls = []
        self.messages = self
        self._parsed, self._stop_reason = parsed, stop_reason

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200,
                                cache_creation_input_tokens=0, cache_read_input_tokens=900)
        return SimpleNamespace(parsed_output=self._parsed, stop_reason=self._stop_reason, usage=usage)


def good_output(**overrides):
    fields = dict(keep=True, reason="Entry-level growth role in NYC.", detected_experience="not stated",
                  timing_tag="Full-time", fit="high", category="growth")
    fields.update(overrides)
    return SCHEMA(**fields)


# --- Prompt built from config --------------------------------------------
def test_prompt_uses_config_values():
    assert f"0-{CFG['experience']['max_years']} years" in PROMPT
    assert "Chicago" in PROMPT and "Georgia (GA)" in PROMPT
    for track in CFG["resume_tracks"]:
        assert track in PROMPT


def test_prompt_has_no_per_job_content():
    # Anything that varies per job would break prompt caching.
    assert "acme" not in PROMPT and "Growth Associate" not in PROMPT


def test_user_message_includes_rules_notes_for_review_jobs():
    msg = classifier.build_user_message(make_job())
    assert "<title>Growth Associate</title>" in msg
    assert "no experience requirement found" in msg


# --- Schema --------------------------------------------------------------
def test_schema_rejects_unknown_category():
    with pytest.raises(ValidationError):
        good_output(category="astronaut")


def test_schema_rejects_unknown_timing_tag():
    with pytest.raises(ValidationError):
        good_output(timing_tag="Someday")


def test_every_category_maps_to_one_track():
    mapping = classifier.category_to_track(CFG)
    all_listed = [c for cats in CFG["resume_tracks"].values() for c in cats]
    assert len(all_listed) == len(set(all_listed)), "a category is listed under two tracks"
    assert set(mapping) == set(all_listed)


# --- classify_job --------------------------------------------------------
def test_classify_job_success_adds_track_and_usage():
    client = FakeClient(parsed=good_output(category="sales"))
    result = classifier.classify_job(client, make_job(), CFG, SCHEMA, PROMPT)
    assert result.error is None
    assert result.classification["resume_track"] == "GTM & Sales"
    assert result.usage.cache_read_tokens == 900


def test_classify_job_sends_cacheable_system_prompt_and_effort():
    client = FakeClient(parsed=good_output())
    classifier.classify_job(client, make_job(), CFG, SCHEMA, PROMPT)
    sent = client.calls[0]
    assert sent["model"] == CFG["classifier"]["model"]
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent["output_config"] == {"effort": CFG["classifier"]["effort"]}
    assert sent["output_format"] is SCHEMA


def test_classify_job_refusal_is_an_error_not_a_crash():
    result = classifier.classify_job(FakeClient(parsed=None, stop_reason="refusal"), make_job(), CFG, SCHEMA, PROMPT)
    assert result.classification is None and "declined" in result.error


def test_classify_job_truncated_output_is_an_error():
    result = classifier.classify_job(FakeClient(parsed=None, stop_reason="max_tokens"), make_job(), CFG, SCHEMA, PROMPT)
    assert result.classification is None and "max_tokens" in result.error


# --- Costs ---------------------------------------------------------------
def test_cost_math():
    usage = classifier.Usage(input_tokens=1_000_000, output_tokens=1_000_000,
                             cache_write_tokens=1_000_000, cache_read_tokens=1_000_000)
    p = CFG["costs"]["prices_per_million"]["claude-haiku-5-5"]
    expected = p["input"] + p["output"] + p["cache_write"] + p["cache_read"]
    assert costs.cost_usd(usage, "claude-haiku-5-5", CFG) == pytest.approx(expected)
