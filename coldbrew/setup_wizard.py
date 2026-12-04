"""`python -m coldbrew.cli setup`: make Coldbrew yours by answering questions.

For someone starting from their own copy of the repo. It asks in plain
language and writes three files:
  config.yaml    what to look for: roles, cities, states, years of experience,
                 time zone, monthly spending cap
  profile.yaml   your details for outreach drafts (git-ignored)
  .env           your Claude key and the address your digest goes to (git-ignored)

config.yaml is edited line by line instead of being rewritten, so all of its
comments (the explanations next to each setting) survive. After editing, we
load the file again and check every answer landed where it should.

Nothing here touches the internet. Google sign-in and the GitHub setup are
separate steps that need you in a browser; setup prints them at the end.
"""

import re
from pathlib import Path

import yaml

from coldbrew.db.store import PROJECT_ROOT

CONFIG_PATH = PROJECT_ROOT / "config.yaml"
PROFILE_PATH = PROJECT_ROOT / "profile.yaml"
ENV_PATH = PROJECT_ROOT / ".env"

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}


class SetupError(Exception):
    pass


# --- config.yaml ---------------------------------------------------------------

def _yaml_str(value: str) -> str:
    """A value written so YAML reads it back as exactly this string
    (handles apostrophes, colons and the like)."""
    return yaml.safe_dump(value, default_flow_style=True, width=10_000).strip().removesuffix("\n...").strip()


def _replace_line(text: str, pattern: str, new_line: str, expected: int = 1) -> str:
    """Replace whole lines matching `pattern`, insisting on exactly how many
    there should be, so an unexpected file fails loudly instead of quietly
    editing the wrong setting."""
    regex = re.compile(pattern, re.MULTILINE)
    count = len(regex.findall(text))
    if count != expected:
        raise SetupError(f"config.yaml: expected {expected} line(s) matching {pattern!r}, found {count}")
    def keep_comment(m: re.Match) -> str:
        comment = re.search(r"\s+#.*$", m.group(0))   # an explanation after the value stays
        return new_line + (comment.group(0) if comment else "")
    return regex.sub(keep_comment, text)


def _replace_block(text: str, header: str, new_items: list[str]) -> str:
    """Swap the indented list or mapping under `header` (e.g. "  cities:")."""
    regex = re.compile(rf"^{re.escape(header)}\n(?:    .*\n)*", re.MULTILINE)
    if len(regex.findall(text)) != 1:
        raise SetupError(f"config.yaml: couldn't find the {header.strip()} section")
    return regex.sub(lambda m: header + "\n" + "".join(f"    {item}\n" for item in new_items), text)


def edit_config(text: str, answers: dict) -> str:
    text = _replace_line(text, r"^  looking_for: .*$", f"  looking_for: {_yaml_str(answers['looking_for'])}")
    text = _replace_line(text, r"^  max_years: .*$", f"  max_years: {int(answers['max_years'])}")
    text = _replace_block(text, "  cities:", [f"- {_yaml_str(c)}" for c in answers["cities"]])
    text = _replace_block(text, "  states:", [f"{code}: {US_STATES[code]}" for code in answers["states"]])
    text = _replace_line(text, r"^  monthly_cap_usd: .*$", f"  monthly_cap_usd: {float(answers['monthly_cap_usd']):.2f}")
    # Two settings share this name (the digest's date, and the "first run of
    # the day" for scheduled runs); both should be your time zone.
    text = _replace_line(text, r"^  timezone: .*$", f"  timezone: {answers['timezone']}", expected=2)
    check_config(yaml.safe_load(text), answers)
    return text


def check_config(cfg: dict, answers: dict) -> None:
    """Read the edited file back and confirm each answer is really there."""
    checks = {
        "looking_for": cfg["candidate"]["looking_for"] == answers["looking_for"],
        "max_years": cfg["experience"]["max_years"] == int(answers["max_years"]),
        "cities": cfg["locations"]["cities"] == answers["cities"],
        "states": list(cfg["locations"]["states"]) == answers["states"],
        "monthly_cap_usd": cfg["costs"]["monthly_cap_usd"] == float(answers["monthly_cap_usd"]),
        "timezone": cfg["digest"]["timezone"] == cfg["run"]["timezone"] == answers["timezone"],
    }
    wrong = [name for name, ok in checks.items() if not ok]
    if wrong:
        raise SetupError(f"config.yaml didn't take these answers: {', '.join(wrong)}")


# --- profile.yaml and .env -------------------------------------------------------

def profile_yaml(a: dict) -> str:
    signature = a["full_name"] + "\n" + " | ".join(x for x in (a["email"], a.get("phone")) if x)
    data = {
        "first_name": a["full_name"].split()[0],
        "intro": a["intro"],
        "credentials": a["credentials"],
        "proof_points": a["proof_points"],
        "ask": f"I'm looking for a role in {a['ask_roles']}, and I would love to explore an opportunity to work together to",
        "work_link_text": a["work_link"].removeprefix("https://").removeprefix("http://"),
        "work_link_url": a["work_link"] if a["work_link"].startswith("http") else "https://" + a["work_link"],
        "call_line": "Please let me know if you're open to a quick call. I'm happy to work with your schedule.",
        "signature": signature + "\n",
        "rules": ["No em dashes. Plain, human language.", "Each part is 1-2 sentences.",
                  "Never offer free or unpaid work."],
    }
    header = ("# Your details for outreach drafts, written by `setup`. Git-ignored: stays on this computer.\n"
              "# Claude only says about you what's written here. Edit freely.\n\n")
    return header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


def update_env(text: str, values: dict[str, str]) -> str:
    """Set KEY=value lines, keeping every other line (and comment) as it was."""
    lines = text.splitlines()
    for key, value in values.items():
        for i, line in enumerate(lines):
            if line.startswith(f"{key}="):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


# --- The questions -------------------------------------------------------------------

def _list(answer: str) -> list[str]:
    return [x.strip() for x in answer.split(",") if x.strip()]


def run(ask, ask_secret, say, config_path: Path = CONFIG_PATH, profile_path: Path = PROFILE_PATH,
        env_path: Path = ENV_PATH) -> None:
    """ask(question, default) -> str; ask_secret(question) -> str (hidden);
    say(text) prints. Passed in so tests can answer for you."""
    cfg = yaml.safe_load(config_path.read_text())
    try:   # the current values become the defaults, so Enter keeps them
        for path in (("candidate", "looking_for"), ("experience", "max_years"), ("locations", "cities"),
                     ("locations", "states"), ("run", "timezone"), ("costs", "monthly_cap_usd")):
            cfg[path[0]][path[1]]
    except (KeyError, TypeError) as e:
        raise SetupError(f"config.yaml is missing the setting {e}; is it Coldbrew's config file?") from e
    a = {}

    say("[bold]1. What you're looking for[/bold] (goes in config.yaml)")
    a["looking_for"] = ask("Roles you want, in a phrase", cfg["candidate"]["looking_for"])
    a["max_years"] = ask("Most years of experience a job can ask for", str(cfg["experience"]["max_years"]))
    a["cities"] = _list(ask("Cities, separated by commas", ", ".join(cfg["locations"]["cities"])))
    while True:
        states = [s.upper() for s in _list(ask("US states where any city is fine (2-letter codes, commas)",
                                                ", ".join(cfg["locations"]["states"])))]
        unknown = [s for s in states if s not in US_STATES]
        if not unknown:
            break
        say(f"[yellow]Not a US state code: {', '.join(unknown)}[/yellow]")
    a["states"] = states
    a["timezone"] = ask("Your time zone (e.g. America/New_York, America/Chicago, America/Los_Angeles)",
                        cfg["run"]["timezone"])
    a["monthly_cap_usd"] = ask("Monthly Claude spending warning, in dollars", f"{cfg['costs']['monthly_cap_usd']:.2f}")

    say("\n[bold]2. About you[/bold] (for outreach drafts; goes in profile.yaml, which never leaves this computer)")
    write_profile = True
    if profile_path.exists():
        write_profile = ask("profile.yaml already exists. Replace it? (y/n)", "n").lower().startswith("y")
    if write_profile:
        a["full_name"] = ask("Your full name", "")
        a["email"] = ask("Your email (for the signature)", "")
        a["phone"] = ask("Your phone for the signature (Enter to leave it out)", "")
        a["intro"] = ask("One-line intro, e.g. I'm Sam, and I'm finishing a BA in Economics at UCLA.", "")
        a["credentials"] = ask("One or two sentences on your background", "")
        say("Proof points: specific things you've done. One per line, Enter on an empty line to finish.")
        a["proof_points"] = []
        while point := ask(f"  proof point {len(a['proof_points']) + 1}", ""):
            a["proof_points"].append(point)
        a["ask_roles"] = ask("The roles to name in your emails", a["looking_for"])
        a["work_link"] = ask("A link to your work or LinkedIn", "")

    say("\n[bold]3. Keys[/bold] (go in .env, which never leaves this computer)")
    env_text = env_path.read_text() if env_path.exists() else ""
    env = {}
    if "ANTHROPIC_API_KEY=sk-" in env_text:
        say("[dim]Claude key already set; keeping it.[/dim]")
    else:
        key = ask_secret("Your Claude API key (from console.anthropic.com; typing is hidden)").strip()
        if key:
            env["ANTHROPIC_API_KEY"] = key
    env["DIGEST_TO"] = ask("Email address for your daily digest", a.get("email", ""))

    # Write only after every question is answered, so quitting halfway changes nothing.
    config_path.write_text(edit_config(config_path.read_text(), a))
    if write_profile:
        profile_path.write_text(profile_yaml(a))
    env_path.write_text(update_env(env_text, {k: v for k, v in env.items() if v}))
    say("\n[green]Saved[/green] config.yaml" + (", profile.yaml" if write_profile else "") + " and .env.")
