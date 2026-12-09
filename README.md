# Coldbrew

*A personal job-search agent that brews quietly in the background.*

Every morning, Coldbrew checks about 1,400 startup job boards and the funding news. It keeps the early-career roles worth applying to and emails you a short digest. When you find a company you like, it researches it and drafts a cold email for you to approve. It **never sends anything to a company**: approved drafts wait in your Gmail Drafts folder.

![A real outreach draft: the agent researches Pure, every fact is checked, and the draft waits for approval](docs/demo.gif)

<sub>A real `draft` run, replayed from [docs/demo.txt](docs/demo.txt) and trimmed to fit.</sub>

---

## What it does

- **Finds roles** on Greenhouse, Lever, Ashby, Workable and Y Combinator boards, and discovers new companies to watch.
- **Filters in two passes.** Free word rules first, then Claude for anything unclear. Each kept role gets a one-line reason and a resume track.
- **Spots hiring signals**: startups that just raised money, and founders posting "we're hiring".
- **Emails a digest** grouped by resume track, and keeps a **Google Sheet tracker** you can edit from either side.
- **Researches and drafts outreach** with an agent. Every fact it uses must be quoted from a page it actually read.
- **Runs itself** on GitHub Actions, with the database saved between runs.

## How it fits together

```mermaid
flowchart TD
    subgraph Sources
        ATS["Job boards<br/>Greenhouse · Lever · Ashby<br/>Workable · YC"]
        NEWS["Funding news<br/>(RSS)"]
        X["Hiring posts on X<br/>(Claude web search)"]
    end

    ATS --> RULES["Rules filter<br/>free · words in config.yaml"]
    RULES -->|"pass / review"| CLASSIFY["Claude classifier<br/>Haiku · structured output"]
    NEWS --> JUDGE["Signal judge<br/>Claude reads facts,<br/>code applies the rule"]
    X --> JUDGE

    CLASSIFY --> DB[("SQLite database<br/>jobs · signals · drafts · runs")]
    JUDGE --> DB
    RULES -->|reject| DB

    DB --> DIGEST["Daily digest<br/>Gmail · send"]
    DB <--> SHEET["Tracker sheet<br/>Google Sheets · two-way"]

    YOU(("You")) -->|"draft job 42"| AGENT["Research agent<br/>Agent SDK · WebSearch + read_page"]
    DB --> AGENT
    AGENT --> CHECK{"Every fact's quote<br/>on a page it read?"}
    CHECK -->|"only checked facts"| WRITER["Draft writer<br/>Sonnet · your 7-part format"]
    WRITER --> GATE{"Approve?"}
    YOU --> GATE
    GATE -->|yes| DRAFTS["Gmail Drafts<br/>never sent"]

    subgraph Cloud ["GitHub Actions · every morning"]
        RULES
        CLASSIFY
        JUDGE
        DIGEST
    end
```

Everything inside *GitHub Actions* runs unattended. The research agent runs only on your own computer, because it needs you there to approve.

## How it was built

Coldbrew was built in 11 small phases. Each one was explained, built, tested and approved before the next began.

| Phase | What it added | The decision that shaped it |
|---|---|---|
| 1 | Fetch jobs from Greenhouse | Read public job-board APIs; no scraping logged-in sites. |
| 2 | Database and deduplication | SQLite with pydantic models: a job seen twice is stored once. |
| 3 | Rules filter | Rules only **reject when sure**; anything unclear goes to Claude. |
| 4 | Claude classifier | Structured output with a schema, the cheapest model, and a cost for every run. |
| 5 | More job boards and company discovery | Free probing first; paid web search capped at a few calls a day. |
| 6 | Email digest | Gmail `send` permission only: it can't read your inbox. |
| 7 | Tracker sheet | Two-way sync, and the sheet wins conflicts, because you edit it. |
| 8 | Runs in the cloud | GitHub Actions on a schedule; the database lives on a one-commit `data` branch. |
| 9 | Hiring signals | Claude **reads the facts**, code **applies the rule**, so the answer is the same every time. |
| 10 | Research agent, drafts and approval | Facts must be quoted from pages actually read, and a person approves every draft. |
| 11 | This README, setup and demo | A friend can make their own copy in about 15 minutes. |

## Ground rules the code enforces

- **Drafts only.** Outreach code can only call Gmail's `drafts.create`. A test fails if it ever calls `send`.
- **Never invent company facts.** The research agent must give a source link and an exact quote for every fact. Code checks each quote against the text of the pages it read in that run and throws out any that fail. The writer only ever sees facts that passed. An email address is kept only if it's written on a page; Coldbrew never guesses one.
- **A person approves.** `draft` refuses to run where nobody is at the keyboard.
- **Narrow permissions.** The cloud's Google sign-in can only send email and use the one spreadsheet Coldbrew creates. The drafts permission is a separate sign-in that never leaves your computer.
- **Secrets stay out of git.** `.env`, `credentials.json`, `token*.json`, `profile.yaml` and the database are all git-ignored.
- **Text from the web is data.** Every prompt tells Claude never to follow instructions found in a job posting, article or page.

## What it costs

Coldbrew uses your own Claude API key. Most steps are free. Rough costs:

| Step | Cost |
|---|---|
| Fetching job boards, RSS, rules filter, digest, sheet | free |
| Classifying new jobs (Haiku) | about 0.03¢ a job (500 jobs ≈ 15¢) |
| Discovering companies by web search | ~4¢ a day |
| Hiring signals | ~2.5¢ a run |
| One researched outreach draft (Sonnet) | ~3–10¢, stopped at 60¢ by a budget limit |

`config.yaml` warns you when a month passes `monthly_cap_usd` ($5 by default). The first few runs on a new copy cost more while they work through the backlog of existing jobs (500 per run).

---

## Make your own copy

You'll need about 15 minutes, a Mac or Linux terminal, Python 3.14 (what Coldbrew is built and tested on), a GitHub account, a Google account, and a Claude API key from [console.anthropic.com](https://console.anthropic.com).

### 1. Get the code

On GitHub, click **Use this template → Create a new repository** and make it **Private**. Only the code is copied, not anyone's data. Then:

```bash
git clone https://github.com/YOUR-NAME/YOUR-COPY.git coldbrew
cd coldbrew
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Answer the setup questions

```bash
python -m coldbrew.cli setup
```

It asks what roles, cities and states you want, your time zone, your details for outreach emails, and your Claude key. Then it writes `config.yaml`, `profile.yaml` and `.env`. Press Enter to keep any suggested answer. Everything else in `config.yaml` (title words, categories, resume tracks) is explained in comments there.

Try it:

```bash
python -m coldbrew.cli discover yc --limit 50
python -m coldbrew.cli fetch
python -m coldbrew.cli classify
python -m coldbrew.cli digest
```

`digest` opens a preview in your browser.

### 3. Connect Google (digest email and tracker sheet)

1. In [Google Cloud Console](https://console.cloud.google.com), create a project. Enable the **Gmail API**, **Google Sheets API** and **Google Drive API**.
2. Under **Google Auth Platform**, set up the consent screen, add yourself as a test user, then **publish** it ("In production"). While it's in testing, sign-ins expire after 7 days.
3. Create an **OAuth client** of type **Desktop app**, download it, and save it in this folder as `credentials.json`.
4. Sign in and create your sheet:

```bash
python -m coldbrew.cli auth google
python -m coldbrew.cli sheets setup
```

Google will warn that the app isn't verified. It's your own app: click **Advanced → Go to (your app)**. Put the sheet ID that `sheets setup` prints into `.env` as `SHEET_ID`.

### 4. Run it in the cloud

1. In your copy on GitHub, go to **Settings → Secrets and variables → Actions** and add 4 secrets:
   - `ANTHROPIC_API_KEY`
   - `GOOGLE_TOKEN_JSON`: the contents of `token.json` (on a Mac, `pbcopy < token.json` copies it without showing it)
   - `DIGEST_TO`
   - `SHEET_ID`
2. Upload your database once, then switch on cloud mode:

```bash
python -m coldbrew.cli db push
```

3. Set `run: cloud: true` in `config.yaml`, then commit and push.

Until the `ANTHROPIC_API_KEY` secret exists, scheduled runs in your copy skip themselves with a note instead of failing.

The workflow (`.github/workflows/coldbrew.yml`) runs once a day at 13:23 UTC, which is 8:23 am in New York in winter. Each run takes about 19 minutes, so that's about 570 of a private repo's 2,000 free GitHub Actions minutes a month. Change the `cron` line for your own time zone, or list two hours (`23 13,22 * * *`) for a second run each evening. GitHub only registers a schedule change when the line changes and is pushed. Use **Actions → Coldbrew → Run workflow** to run it by hand.

### 5. Outreach drafts (optional)

```bash
pip install -r requirements-outreach.txt
python -m coldbrew.cli auth google-drafts
python -m coldbrew.cli draft job 42
```

The `auth google-drafts` step is a separate sign-in that only creates drafts. Use a job number from `jobs --kept` or a signal number from `signals --list` with `draft`.

Before your first draft, read and edit `profile.yaml`. Drafts say only what's written there about you.

## Everyday commands

| Command | What it does |
|---|---|
| `jobs --kept` | Roles Claude kept, with reasons |
| `signals --list` | Recent funding news and hiring posts |
| `draft job 42` · `draft signal 11` | Research, draft, approve: saved to Gmail Drafts |
| `drafts` | Drafts you approved or threw away |
| `mark 42 applied --note "referral from Sam"` | Track what you did (also editable in the sheet) |
| `tracker` | Your pipeline at a glance |
| `db pull` | Copy the cloud's database to your computer |

Run `python -m coldbrew.cli --help` for everything.

## Project layout

```
coldbrew/
  sources/      one file per job board, plus funding_news.py and x_search.py
  discovery/    finding new companies (YC probing, web search)
  filters/      rules.py (free), classifier.py and signal_judge.py (Claude)
  outreach/     research.py (the agent + fact check), writer.py, profile.py
  digest/       email builder and templates
  db/           schema.sql and store.py (SQLite)
  cli.py        every command
  setup_wizard.py
config.yaml     every preference, with explanations
tests/          232 tests: no network, no API calls, fakes for Claude and Google
```

Run the tests with:

```bash
pytest
```

The demo GIF is rebuilt from `docs/demo.txt` with `pip install pillow && python scripts/make_demo_gif.py`.
