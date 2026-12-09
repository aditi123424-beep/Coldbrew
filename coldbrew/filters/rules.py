"""Rules filter: fast, free checks that sort each job into PASS, REJECT or REVIEW.

Guiding principle: only REJECT when sure. A wrong reject is a job you never see;
a wrong pass/review only costs a few cents of Claude time in Phase 4. So anything
ambiguous becomes REVIEW.

Five checks, each returning a CheckResult:
  location    (location text)
  category    (title)
  experience  (title + description)
  undergrad   (description)
  pay         (description: commission-only pay)
evaluate() combines them: any REJECT -> REJECT, else any REVIEW -> REVIEW, else PASS.
"""

import re
from dataclasses import dataclass, field

from coldbrew.config import load_config
from coldbrew.models import Job

PASS, REVIEW, REJECT = "pass", "review", "reject"


@dataclass
class CheckResult:
    check: str    # "location", "category", ...
    status: str   # PASS / REVIEW / REJECT
    detail: str   # human-readable reason, quoting evidence where possible


@dataclass
class Verdict:
    status: str
    reasons: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Matching helper used by every check
# ---------------------------------------------------------------------------

def find_term(text: str, term: str) -> re.Match | None:
    """Find `term` in `text` as a whole word, allowing a trailing 's'.

    Short ALL-CAPS terms ("NYC", "CA", "US") are case-sensitive so that "us" in
    "join us" doesn't count as the United States. Everything else ignores case.
    """
    flags = 0 if (term.isupper() and len(term) <= 3) else re.IGNORECASE
    # (?<!\w) and (?!\w) mean "no letter/digit right before/after", i.e. a whole
    # word. We use these instead of \b because \b misbehaves next to "." in "Sr.".
    pattern = rf"(?<!\w){re.escape(term)}s?(?!\w)"
    return re.search(pattern, text, flags)


def find_any(text: str, terms: list[str]) -> re.Match | None:
    for term in terms:
        match = find_term(text, term)
        if match:
            return match
    return None


# ---------------------------------------------------------------------------
# 1. Location
# ---------------------------------------------------------------------------

# Companies separate multiple locations in different ways:
# "SF, CA | New York, NY", "SF, CA • New York, NY", "Boston; Remote".
LOCATION_SPLIT = re.compile(r"\s*(?:\||•|;|\s/\s)\s*")


def _state_matches(piece: str, abbr: str, name: str) -> bool:
    # Abbreviation must sit in the "state slot": after a comma or alone,
    # e.g. "Atlanta, GA". Case-sensitive so "ca" inside a word never counts.
    if re.search(rf"(?:^|,\s*){abbr}(?!\w)", piece):
        return True
    return find_term(piece, name) is not None


def _classify_location_piece(piece: str, cfg: dict) -> str:
    loc = cfg["locations"]
    if find_any(piece, loc["non_us_hints"]):
        return REJECT
    if find_any(piece, loc["cities"]) or find_any(piece, loc["california_cities"]):
        return PASS
    if any(_state_matches(piece, abbr, name) for abbr, name in loc["states"].items()):
        return PASS
    is_remote = find_any(piece, loc["remote_words"]) is not None
    is_us = find_any(piece, loc["us_words"]) is not None
    if is_remote and is_us:
        return PASS            # "Remote - US", "Remote-Friendly, United States"
    if is_remote:
        return REVIEW          # bare "Remote": could be US-only or EU-only
    if is_us:
        return REVIEW          # bare "United States": city unknown
    if find_any(piece, loc["ambiguous_words"]):
        return REVIEW          # "Hybrid", "Multiple Locations"
    return REJECT              # a real place that isn't on the list (London, Seattle, PA)


def check_location(location: str, cfg: dict) -> CheckResult:
    pieces = [p for p in LOCATION_SPLIT.split(location or "") if p]
    if not pieces:
        return CheckResult("location", REVIEW, "no location listed")

    results = [(p, _classify_location_piece(p, cfg)) for p in pieces]
    # A job passes if ANY of its locations is allowed.
    for piece, status in results:
        if status == PASS:
            return CheckResult("location", PASS, piece)
    for piece, status in results:
        if status == REVIEW:
            return CheckResult("location", REVIEW, f"unclear location: '{piece}'")
    return CheckResult("location", REJECT, f"not an allowed location: '{location}'")


# ---------------------------------------------------------------------------
# 2. Category (from the title)
# ---------------------------------------------------------------------------

def check_category(title: str, cfg: dict) -> CheckResult:
    # Checked first: these beat include words ("Field Sales Manager" has "sales").
    never = find_any(title, cfg["categories"].get("never_titles", []))
    if never:
        return CheckResult("category", REJECT, f"'{never.group()}' role")
    include = find_any(title, cfg["categories"]["include"])
    exclude = find_any(title, cfg["categories"]["exclude"])
    if include and not exclude:
        return CheckResult("category", PASS, f"'{include.group()}' in title")
    if exclude and not include:
        return CheckResult("category", REJECT, f"'{exclude.group()}' role")
    if include and exclude:
        return CheckResult("category", REVIEW, f"mixed title: '{include.group()}' and '{exclude.group()}'")
    return CheckResult("category", REVIEW, "title doesn't match a known category")


def check_pay(description: str, cfg: dict) -> CheckResult:
    """Reject roles whose description says pay is all commission.
    Base-plus-commission roles pass here; Claude judges those."""
    phrase = find_any(description, cfg["categories"].get("never_phrases", []))
    if phrase:
        return CheckResult("pay", REJECT, f"'{phrase.group()}' in description")
    return CheckResult("pay", PASS, "no commission-only language")


# ---------------------------------------------------------------------------
# 3. Experience (title seniority + years required)
# ---------------------------------------------------------------------------

NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15,
}
NUM = r"(?:\d{1,2}|" + "|".join(NUMBER_WORDS) + r")"

# Matches "3+ years", "2-3 years", "3 to 5 years", "five (5) years", "4 or more years".
# (?P<low>...) captures the first number; that's the one we compare, so a range
# like "3-5 years" counts as 3.
YEARS = re.compile(
    # (?<![\w.]) stops "one" in "someone", "26" in "2026", or "5" in "1.5" matching.
    rf"(?<![\w.])(?P<low>{NUM})(?:\s*\(\d{{1,2}}\))?\s*\+?\s*"
    rf"(?:(?:-|–|—|to)\s*{NUM}(?:\s*\(\d{{1,2}}\))?\s*\+?\s*)?"
    rf"(?:or more\s+)?years?",
    re.IGNORECASE,
)

# Only count a years phrase if it's about experience, so "founded 10 years ago"
# or "grew 3x in 2 years" don't count. Either the sentence mentions experience,
# or the phrase is followed by "of", "in", "working"... ("5+ years in sales").
EXPERIENCE_CONTEXT = re.compile(r"experience|track record|background", re.IGNORECASE)
YEARS_FOLLOWED_BY = re.compile(
    # "of", "in", "spent", "across", or any -ing verb ("designing", "selling").
    r"\s*(?:'|’)?\s*(?:of|in|as|at|spent|across|professional|relevant|post|\w+ing)\b",
    re.IGNORECASE,
)

# A sentence is a preference only if the preference word comes BEFORE the years
# ("Ideally 5+ years...", "Bonus: 6+ years...") or ENDS the sentence ("5+ years of
# experience preferred"). "3+ years of sales experience, preferably in SaaS" is
# still a requirement: "preferably" is about SaaS, not the years.
PREFERRED_BEFORE = re.compile(
    r"preferred|preferably|nice[- ]to[- ]have|bonus|ideally|a plus|desired|desirable",
    re.IGNORECASE,
)
PREFERRED_AT_END = re.compile(
    r"(?:preferred|a plus|nice[- ]to[- ]have|desired|desirable|a bonus)\W*$",
    re.IGNORECASE,
)
# Section headings that switch everything below them to "preferred" or back to
# "required". Checked only on short lines, so normal sentences don't trigger them.
PREFERRED_HEADING = re.compile(
    r"preferred|nice[- ]to[- ]have|bonus|pluses|strong candidates may also|ideally|extra credit",
    re.IGNORECASE,
)
REQUIRED_HEADING = re.compile(
    r"required|requirements|minimum qualifications|basic qualifications|qualifications"
    r"|what you(?:'|’)?ll need|what you(?:'|’)?ll bring|what you bring|you may be a good fit"
    r"|about you|who you are|you have|you(?:'|’)?ll have|must have",
    re.IGNORECASE,
)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


@dataclass
class YearsMention:
    years: int
    preferred: bool
    snippet: str


def _to_int(token: str) -> int:
    return int(token) if token.isdigit() else NUMBER_WORDS[token.lower()]


def _is_heading(line: str) -> bool:
    return line.endswith(":") or len(line.split()) <= 6


def find_years_mentions(description: str) -> list[YearsMention]:
    """Every "N years of experience" phrase, tagged required or preferred."""
    mentions: list[YearsMention] = []
    in_preferred_section = False

    for line in description.split("\n"):
        # Track which section we're in from headings like "Nice to have:".
        if len(line) < 100 and _is_heading(line):
            if PREFERRED_HEADING.search(line):
                in_preferred_section = True
            elif REQUIRED_HEADING.search(line):
                in_preferred_section = False

        for sentence in SENTENCE_SPLIT.split(line):
            for match in YEARS.finditer(sentence):
                after = sentence[match.end():]
                about_experience = EXPERIENCE_CONTEXT.search(sentence) or YEARS_FOLLOWED_BY.match(after)
                if not about_experience:
                    continue
                preferred = (
                    in_preferred_section
                    or bool(PREFERRED_BEFORE.search(sentence[:match.start()]))
                    or bool(PREFERRED_AT_END.search(sentence))
                )
                mentions.append(YearsMention(_to_int(match.group("low")), preferred, sentence[:140]))
    return mentions


def has_early_career_signal(title: str, description: str, cfg: dict) -> re.Match | None:
    exp = cfg["experience"]
    return find_any(description, exp["early_career_phrases"]) or find_any(title, exp["early_career_title_words"])


def check_experience(title: str, description: str, cfg: dict) -> CheckResult:
    exp = cfg["experience"]
    max_years = exp["max_years"]
    early_in_description = find_any(description, exp["early_career_phrases"])

    # Senior title: rejected unless the description says early-career
    # (spec: "description wins over title").
    senior = find_any(title, exp["senior_title_words"])
    if senior and not early_in_description:
        return CheckResult("experience", REJECT, f"senior title ('{senior.group()}') and no early-career language")

    mentions = find_years_mentions(description)
    required = [m for m in mentions if not m.preferred]
    preferred = [m for m in mentions if m.preferred]

    if required:
        # The strictest requirement is the one that matters:
        # "2+ years of SQL" and "5+ years of sales" means you need 5.
        strictest = max(required, key=lambda m: m.years)
        if strictest.years > max_years:
            return CheckResult("experience", REJECT, f"requires {strictest.years}+ years: \"{strictest.snippet}\"")
        return CheckResult("experience", PASS, f"requires {strictest.years} years or less")

    if preferred:
        top = max(preferred, key=lambda m: m.years)
        if top.years > max_years:
            return CheckResult("experience", REVIEW, f"{top.years}+ years preferred, not required: \"{top.snippet}\"")
        return CheckResult("experience", PASS, f"only {top.years} years preferred")

    early = has_early_career_signal(title, description, cfg)
    if early:
        return CheckResult("experience", PASS, f"early-career signal: '{early.group()}'")
    return CheckResult("experience", REVIEW, "no experience requirement found")


# ---------------------------------------------------------------------------
# 4. Undergrad-only
# ---------------------------------------------------------------------------

def check_undergrad(description: str, cfg: dict) -> CheckResult:
    ug = cfg["undergrad"]
    only = find_any(description, ug["undergrad_only_phrases"])
    if not only:
        return CheckResult("undergrad", PASS, "not undergrad-only")
    open_to_grads = find_any(description, ug["open_to_grads_phrases"])
    if open_to_grads:
        return CheckResult("undergrad", PASS, f"mentions '{only.group()}' but also '{open_to_grads.group()}'")
    return CheckResult("undergrad", REJECT, f"undergrad-only: '{only.group()}'")


# ---------------------------------------------------------------------------
# Combine
# ---------------------------------------------------------------------------

def evaluate(job: Job, cfg: dict | None = None) -> Verdict:
    cfg = cfg or load_config()
    description = job.description or ""
    results = [
        check_location(job.location, cfg),
        check_category(job.title, cfg),
        check_experience(job.title, description, cfg),
        check_undergrad(description, cfg),
        check_pay(description, cfg),
    ]
    statuses = {r.status for r in results}
    status = REJECT if REJECT in statuses else REVIEW if REVIEW in statuses else PASS

    # Keep the reasons that explain the final verdict: for a reject, why it was
    # rejected; for a review, what was unclear; for a pass, everything.
    relevant = results if status == PASS else [r for r in results if r.status == status]
    return Verdict(status, [f"{r.check}: {r.detail}" for r in relevant])
