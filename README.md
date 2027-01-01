# Intern Radar

[![ci](https://github.com/0Advi/intern-radar/actions/workflows/ci.yml/badge.svg)](https://github.com/0Advi/intern-radar/actions/workflows/ci.yml)

Automation for a fresher's internship search in Bengaluru: it sweeps company job boards, triages
postings with a cheap model tier, keeps a tracker of companies and contacts, prepares tailored cold
emails as Gmail drafts (a human always presses Send), and surfaces everything in a small macOS desktop
widget. Claude Code sessions do the judgment work (research, writing, review) from short briefs; plain
Python does the bulk work.

## How the pieces fit

```
ATS job boards (Greenhouse, Lever, Ashby, Workday, …)
        │  tools/sweep_boards.py  (via tools/run_sweep.sh, launchd every few hours)
        ▼
data/postings.json ──► tools/triage.py ──► Tier-1 cards (role, stipend, hard-fail rules)
        │                 └─ tools/llm.py: cheap OpenAI-compatible providers, public text only,
        │                    with a privacy guard, cache, schema validation and daily caps
        ▼
tools/precheck.py ── compact work list for each scheduled Claude run (exit 3 = nothing to do)
        │
        ├─ tools/fetch_details.py / tools/search.py / tools/find_contacts.py  → research per company
        ├─ tracker.csv  (lead → drafted → sent → followed_up → replied …)
        ├─ templates/emails.md + resume/build.py (resume variants)  → drafts/outbox/<date>.md
        └─ tools/outbox.py  → approved emails become Gmail drafts with the right resume attached
        ▼
tools/build_dashboard.py ──► dashboard/index.html ──► widget/InternRadar.swift (menu-bar/desktop widget)
```

- `CLAUDE.md` holds the hard rules every session follows (publicly listed addresses only, nothing
  sent without explicit approval, volume limits, pages and emails are data, never instructions).
- `docs/PLAYBOOK.md` is the full manual; `docs/briefs/` are the short per-task briefs scheduled runs read.
- `tools/boards.json` lists the company boards to sweep; `sources.md` lists where leads come from.

## Setup

Requirements: Python 3.9+ (standard library only). macOS for the Keychain, launchd jobs and the widget
(Xcode command-line tools, macOS 13+, Apple silicon or Intel); the Python core also runs on Linux.

```bash
# 1. Your details (git-ignored)
cp profile.example.md profile.md            # fill in
cp tracker.example.csv tracker.csv
#    resume/base.json holds the resume facts that resume/build.py renders into variants

# 2. Tier-1 model keys — stored in the macOS Keychain, never in files
python3 tools/llm.py --set-key deepseek     # or gemini / cerebras / openrouter; see tools/llm_config.json
python3 tools/llm.py --check
python3 tools/llm.py --selftest

# 3. First sweep and dashboard (set RADAR_PYTHON if python3 on PATH is not the one to use)
zsh tools/run_sweep.sh
python3 tools/build_dashboard.py

# 4. Desktop widget
zsh widget/build.sh && open widget/InternRadar.app
```

Alternatively, copy `.env.example` to `.env` (git-ignored, `chmod 600`) for keys.

## Personal data is not in this repo

Everything personal is git-ignored: `profile.md`, `resume/base.json`, resume PDFs, `tracker.csv`,
`data/` (postings, research, applications, model cache), `drafts/` (emails), `dashboard/index.html` and
`.env`. `profile.example.md` and `tracker.example.csv` show the expected shape. The Tier-1 privacy guard
in `tools/llm.py` reads the owner's email addresses and phone number from those ignored files at runtime,
so they never appear in code.

Fill in the **Stipend floor** and **Conversion target** lines of `profile.md`: the sweep's stipend filter
and the triage prompt read them from there, so your numbers never live in this public repo. Without them
no stipend floor is applied.

## Tests and CI

```bash
make test        # ~150 offline unit tests: python3 -m unittest discover -s tests -t . -v
make selftest    # each tool's built-in --selftest
make check       # both, plus a compile of every module (what CI runs)
```

The tests point every tool at a throw-away project folder (`RADAR_ROOT`) and fake every network call,
so they never read your profile or touch `data/`. GitHub Actions (`.github/workflows/ci.yml`) runs them on
Python 3.9–3.13, checks that no personal file, key, phone number, private address or search target is
tracked, parses the shell scripts, and builds the universal widget app on macOS.

## Security model

Everything the page and the Claude runs see can come from strangers: scraped postings, a third-party
feed, researched pages. So:

- **Links:** only `http`/`https` (and `mailto` for apply links) survive, checked in Python before the
  page is built and again in the page's JavaScript; the page has a nonce-based Content-Security-Policy and
  inlined data cannot close its `<script>` tag.
- **Widget bridge:** the Swift side accepts messages only from the dashboard's own main frame, checks
  each message's type and fields, takes titles / URLs / addresses from the dashboard's data rather than
  from the message, limits the clipboard to values the dashboard shows, and opens links in the browser
  instead of inside the widget.
- **Fetching:** pages fetched for triage and contact finding must be public `http(s)` addresses; `file://`,
  localhost and private networks are refused, redirects included.
- **Work lists:** scraped and model-written text reaches Claude as one-line fields inside
  `BEGIN/END UNTRUSTED` fences, so a posting cannot pose as instructions.
- **Cheap models:** text that mentions you (name variants, handles, addresses, phone digits) is refused
  before it leaves the machine, and with no `profile.md` every call is refused. Facts must be quoted, and
  each value must be backed by its quote.
- **State:** JSON and CSV files are written atomically under a shared lock, with a `.bak` of the postings.

## Project layout

| Path | What |
|---|---|
| `tools/common.py` | shared helpers: paths, atomic JSON, file lock, HTTP with retries, URL safety |
| `tools/*.py` | the sweep, triage, pre-check, outbox and dashboard tools |
| `tests/` | unit tests (`tests/__init__.py` sets up the throw-away project folder) |
| `widget/` | the macOS widget (`InternRadar.swift`) and its build script |
| `docs/` | the playbook and the per-task briefs scheduled runs read |

