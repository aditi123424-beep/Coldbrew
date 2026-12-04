"""Your details for outreach drafts, read from profile.yaml.

Kept out of config.yaml and out of git on purpose: it holds your phone number
and email. profile.example.yaml (committed) shows the shape.
"""

from pathlib import Path

import yaml
from pydantic import BaseModel

from coldbrew.db.store import PROJECT_ROOT

PROFILE_PATH = PROJECT_ROOT / "profile.yaml"


class ProfileMissing(Exception):
    pass


class Profile(BaseModel):
    first_name: str
    intro: str
    credentials: str
    proof_points: list[str] = []
    ask: str
    work_link_text: str
    work_link_url: str
    call_line: str
    signature: str
    rules: list[str] = []

    def as_text(self) -> str:
        """Everything Claude may say about you, in one block. Also used by the
        number check: a number in a draft must appear here or in the facts."""
        points = "\n".join(f"- {p}" for p in self.proof_points)
        rules = "\n".join(f"- {r}" for r in self.rules)
        return (f"Intro (part 2, word for word): {self.intro}\n"
                f"Credentials (part 3 opening, word for word): {self.credentials}\n"
                f"Proof points (pick the ONE that best fits, word for word):\n{points}\n"
                f"Ask (part 6, word for word, then finish the sentence with a company-specific goal): {self.ask}\n"
                f"Work link line (part 7): My work is here: {self.work_link_text}\n"
                f"Call line (part 7, word for word): {self.call_line}\n"
                f"Her extra rules:\n{rules}")


def load_profile(path: Path = PROFILE_PATH) -> Profile:
    if not path.exists():
        raise ProfileMissing(f"{path.name} not found. Copy profile.example.yaml to profile.yaml and fill it in.")
    return Profile.model_validate(yaml.safe_load(path.read_text()))
