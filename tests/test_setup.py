"""Phase 11: the setup questions. Every answer is typed by a fake, and files
go to a temporary folder, so your real settings are never touched."""

import shutil

import pytest
import yaml

from coldbrew import cli, setup_wizard
from coldbrew.db.store import PROJECT_ROOT

ANSWERS = {
    "Roles you want": "growth and founder's-office roles: startups",
    "Most years": "2",
    "Cities": "Los Angeles, San Diego",
    "US states": "ca, WA",
    "Your time zone": "America/Los_Angeles",
    "Monthly Claude": "7",
    "Your full name": "Sam Rivera",
    "Your email": "sam@example.com",
    "Your phone": "",
    "One-line intro": "I'm Sam, and I'm finishing a BA in Economics at UCLA.",
    "One or two sentences": "I've run marketing for two student startups.",
    "The roles to name": "growth and marketing",
    "A link": "samrivera.com",
    "Email address for your daily digest": "",   # Enter: keep the default (their email)
}


def fake_ask(points=("I grew a newsletter to 5,000 readers.",)):
    queue = list(points) + [""]

    def ask(question, default):
        if "proof point" in question:
            return queue.pop(0)
        if "already exists" in question:
            return "y"
        for start, answer in ANSWERS.items():
            if question.startswith(start):
                return answer or default
        raise AssertionError(f"unexpected question: {question}")
    return ask


@pytest.fixture
def files(tmp_path):
    shutil.copy(PROJECT_ROOT / "config.yaml", tmp_path / "config.yaml")
    (tmp_path / ".env").write_text("# my notes\nSHEET_ID=abc\n")
    return tmp_path


def run(files, ask=None, secret="sk-ant-test"):
    setup_wizard.run(ask or fake_ask(), lambda q: secret, lambda text: None,
                     files / "config.yaml", files / "profile.yaml", files / ".env")


def test_setup_writes_all_three_files(files):
    run(files)
    cfg = yaml.safe_load((files / "config.yaml").read_text())
    assert cfg["candidate"]["looking_for"] == "growth and founder's-office roles: startups"
    assert cfg["experience"]["max_years"] == 2
    assert cfg["locations"]["cities"] == ["Los Angeles", "San Diego"]
    assert cfg["locations"]["states"] == {"CA": "California", "WA": "Washington"}
    assert cfg["digest"]["timezone"] == cfg["run"]["timezone"] == "America/Los_Angeles"
    assert cfg["costs"]["monthly_cap_usd"] == 7.0

    profile = yaml.safe_load((files / "profile.yaml").read_text())
    assert profile["first_name"] == "Sam"
    assert profile["proof_points"] == ["I grew a newsletter to 5,000 readers."]
    assert profile["work_link_url"] == "https://samrivera.com" and profile["work_link_text"] == "samrivera.com"
    assert profile["signature"] == "Sam Rivera\nsam@example.com\n"          # no phone given, none shown

    env = (files / ".env").read_text()
    assert "# my notes" in env and "SHEET_ID=abc" in env                     # untouched lines stay
    assert "ANTHROPIC_API_KEY=sk-ant-test" in env and "DIGEST_TO=sam@example.com" in env


def test_setup_keeps_the_explanations_in_config(files):
    before = (files / "config.yaml").read_text()
    run(files)
    after = (files / "config.yaml").read_text()
    assert after.count("#") == before.count("#")      # every comment survived
    assert "timezone: America/Los_Angeles  # for the date in the email" in after


def test_profile_from_setup_loads_for_drafts(files):
    from coldbrew.outreach import profile
    run(files)
    loaded = profile.load_profile(files / "profile.yaml")
    assert loaded.ask.startswith("I'm looking for a role in growth and marketing")


def test_unknown_state_is_asked_again(files):
    asked = []
    base = fake_ask()

    def ask(question, default):
        if question.startswith("US states"):
            asked.append(question)
            return "XX" if len(asked) == 1 else "NY"
        return base(question, default)
    run(files, ask=ask)
    assert len(asked) == 2
    assert yaml.safe_load((files / "config.yaml").read_text())["locations"]["states"] == {"NY": "New York"}


def test_quitting_halfway_changes_nothing(files):
    before = (files / "config.yaml").read_text()

    def ask(question, default):
        if question.startswith("Your full name"):
            raise KeyboardInterrupt
        return fake_ask()(question, default)
    with pytest.raises(KeyboardInterrupt):
        run(files, ask=ask)
    assert (files / "config.yaml").read_text() == before and not (files / "profile.yaml").exists()


def test_existing_key_is_kept(files):
    (files / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-old\n")
    run(files, secret="SHOULD-NOT-BE-ASKED")
    env = (files / ".env").read_text()
    assert "sk-ant-old" in env and "SHOULD-NOT" not in env


def test_unexpected_config_fails_loudly(files):
    (files / "config.yaml").write_text("experience:\n  max_years: 3\n")
    with pytest.raises(setup_wizard.SetupError):
        run(files)
