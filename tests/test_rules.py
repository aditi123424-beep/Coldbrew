"""Every rule from the Coldbrew spec, as a test.

Run with:  pytest
Each test is a real-world-style sentence and the verdict it should get. If you
edit config.yaml or rules.py and something breaks, these tell you exactly what.
"""

import pytest

from coldbrew.config import load_config
from coldbrew.filters.rules import (
    PASS, REJECT, REVIEW,
    check_category, check_experience, check_location, check_pay, check_undergrad, evaluate,
)
from coldbrew.models import Job
from coldbrew.text import html_to_text

CFG = load_config()


# --- Experience ------------------------------------------------------------
# parametrize runs the same test once per row, so each case reports separately.
@pytest.mark.parametrize("description, expected", [
    ("2-3 years of experience in marketing", PASS),
    ("3+ years of experience", PASS),                         # 3 is the floor
    ("3-5 years experience in B2B sales", PASS),              # lowest number counts
    ("0-2 years of relevant experience", PASS),
    ("1+ year of experience with HubSpot", PASS),
    ("4+ years of experience", REJECT),
    ("5-7 years of relevant experience", REJECT),
    ("At least four years of experience in operations", REJECT),
    ("Five (5) years of experience required", REJECT),
    ("4 or more years of experience", REJECT),
    ("6+ years in enterprise sales", REJECT),                 # no word "experience"
    ("2+ years with SQL. 5+ years of sales experience.", REJECT),  # strictest wins
    ("5+ years of experience preferred", REVIEW),             # preference, not requirement
    ("Bonus: 6+ years in fintech", REVIEW),
    ("Requirements:\n2+ years of experience\nNice to have:\n6+ years in fintech", PASS),
    ("We were founded 10 years ago and grew 3x in 2 years.", REVIEW),  # not about experience
    ("Someone 5 hours a week", REVIEW),                       # "one" inside "someone"
    ("You'll own campaigns end to end.", REVIEW),              # nothing stated
    ("This is a new grad role for recent graduates.", PASS),
    # Found while auditing real Anthropic postings:
    ("3+ years of enterprise B2B sales experience, preferably in SaaS", PASS),  # "preferably" is about SaaS
    ("7+ years of sales experience, preferably in SaaS", REJECT),
    ("Ideally 5+ years of sales experience", REVIEW),         # preference word before the years
    ("10+ years spent in corporate FX risk", REJECT),
    ("5+ years designing websites", REJECT),
    ("Nice to have:\n2+ years in fintech", PASS),             # a small preference is still fine
])
def test_experience_years(description, expected):
    assert check_experience("Marketing Manager", description, CFG).status == expected


@pytest.mark.parametrize("title, description, expected", [
    ("Director of Marketing", "Lead a team of 10.", REJECT),
    ("VP, Sales", "", REJECT),
    ("Head of Growth", "This role is designed for new grads.", PASS),   # description beats title
    ("Senior Account Executive", "", REJECT),
    ("Marketing Associate", "", PASS),                         # early-career title, nothing stated
    ("Program Manager", "", REVIEW),                           # Manager is not auto-senior
    ("Staff Accountant", "", REVIEW),                          # Staff is not auto-senior
])
def test_experience_titles(title, description, expected):
    assert check_experience(title, description, CFG).status == expected


# --- Undergrad-only --------------------------------------------------------
@pytest.mark.parametrize("description, expected", [
    ("Candidates must be pursuing a bachelor's degree.", REJECT),
    ("Open to rising juniors and seniors.", REJECT),
    ("For students in the Class of 2028.", REJECT),
    ("Pursuing a bachelor's or master's degree.", PASS),       # grad students welcome
    ("Rising seniors or recent graduates welcome.", PASS),
    ("Summer internship open to graduate students.", PASS),
    ("Full-time role starting May 2027.", PASS),
])
def test_undergrad(description, expected):
    assert check_undergrad(description, CFG).status == expected


# --- Commission and field sales ----------------------------------------------
@pytest.mark.parametrize("title, expected", [
    ("Field Sales Manager", REJECT),                           # beats the "sales" include word
    ("Outside Sales Representative", REJECT),
    ("Door-to-Door Sales Associate", REJECT),
    ("Canvasser", REJECT),
    ("Territory Sales Associate - Northeast Region", REJECT),
    ("Field Account Executive (Territory Manager) - Atlanta", REJECT),
    ("Sales Development Representative", PASS),                # inside sales stays
    ("Account Executive", PASS),
])
def test_never_titles(title, expected):
    assert check_category(title, CFG).status == expected


@pytest.mark.parametrize("description, expected", [
    ("This is a 100% commission role with unlimited earning potential.", REJECT),
    ("Compensation: commission-only.", REJECT),
    # Door to door is caught by the title; SDR postings list it as past experience.
    ("Outbound experience (SDR, door-to-door, recruiting) is helpful.", PASS),
    ("Base salary of $60,000 plus commission.", PASS),         # Claude judges these
    ("Competitive base with uncapped commission (OTE $90k).", PASS),
])
def test_pay(description, expected):
    assert check_pay(description, CFG).status == expected


# --- Location --------------------------------------------------------------
@pytest.mark.parametrize("location, expected", [
    ("New York, NY", PASS),
    ("New York City, NY", PASS),
    ("San Francisco, CA | London, UK", PASS),                  # any allowed location passes
    ("San Francisco, CA • New York, NY • United States", PASS),
    ("Palo Alto", PASS),
    ("Austin, TX", PASS),
    ("Chicago, IL", PASS),
    ("Washington, DC", PASS),
    ("Atlanta, GA", PASS),
    ("Miami, Florida", PASS),
    ("Remote - US", PASS),
    ("Remote-Friendly, United States", PASS),
    ("London, UK", REJECT),
    ("Pittsburgh, PA", REJECT),                                # PA explicitly excluded
    ("Dallas, TX", REJECT),                                    # Texas only via Austin
    ("Seattle, WA", REJECT),
    ("New Orleans, LA", REJECT),                               # LA = Louisiana here
    ("Toronto, ON, CA", REJECT),                               # CA = Canada here
    ("Tbilisi, Georgia", REJECT),                              # the country
    ("Remote - Canada", REJECT),
    ("Remote", REVIEW),
    ("United States", REVIEW),
    ("Hybrid", REVIEW),
    ("", REVIEW),
])
def test_location(location, expected):
    assert check_location(location, CFG).status == expected


# --- Category --------------------------------------------------------------
@pytest.mark.parametrize("title, expected", [
    ("Growth Marketing Associate", PASS),
    ("Customer Success Manager", PASS),
    ("Office Assistant", PASS),
    ("Strategic Account Executive, Manufacturing", PASS),
    ("Business Operations Analyst", PASS),
    ("Software Engineer", REJECT),
    ("Research Scientist", REJECT),
    ("Sales Engineer", REVIEW),                                # both include and exclude
    ("Workforce Transformation Program Manager", REVIEW),     # neither
])
def test_category(title, expected):
    assert check_category(title, CFG).status == expected


# --- Combining -------------------------------------------------------------
def make_job(**overrides) -> Job:
    fields = dict(source="test", source_job_id="1", company="acme",
                  title="Marketing Associate", location="New York, NY",
                  url="https://example.com/1", description="1+ years of experience")
    fields.update(overrides)
    return Job(**fields)


def test_clean_job_passes():
    assert evaluate(make_job(), CFG).status == PASS


def test_reject_beats_review():
    job = make_job(location="London, UK", title="Program Manager")
    verdict = evaluate(job, CFG)
    assert verdict.status == REJECT
    assert any("location" in r for r in verdict.reasons)


def test_review_when_only_unclear():
    assert evaluate(make_job(location="Remote"), CFG).status == REVIEW


# --- HTML to text ----------------------------------------------------------
def test_html_to_text_decodes_greenhouse_double_encoding():
    raw = "&lt;p&gt;Sales &amp;amp; Marketing&lt;/p&gt;&lt;ul&gt;&lt;li&gt;3+ years&lt;/li&gt;&lt;/ul&gt;"
    assert html_to_text(raw) == "Sales & Marketing\n3+ years"
