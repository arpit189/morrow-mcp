# morrow-mcp

A local [MCP](https://modelcontextprotocol.io) server that lets an AI coding app (Claude Code, Codex,
Antigravity) apply to jobs through the [Morrow](https://github.com/GuptaSoujanya/Morrow) apply engine.

It drives a real Chrome window on your own machine, on these sites:

- Instahyre, Cutshort, Hirist, Wellfound and YC Work at a Startup
- company career pages (Greenhouse, Lever and other application forms Morrow can fill)

Nothing is hosted. Your sign-ins, answers and application history stay on your computer.

## How it behaves

- **Preview by default.** Every apply tool defaults to `mode="preview"`: it opens the job, checks it and
  stops before submitting. Only `mode="live"` submits.
- **Never sends the same job twice.** Each live run writes to Morrow's ledger before it clicks Submit. A
  job that was applied to, or whose submit may have gone through, is never sent again.
- **A cap per company.** Live runs respect Morrow's `MAX_PER_COMPANY`.
- **Asks instead of guessing.** Morrow runs in `ANSWER_MODE=ask`. A screening question it cannot answer
  from your saved answers is parked, and the job waits. Your AI app answers it from your facts file, or asks you
  first, then `retry_pending` re-runs the waiting jobs.
- **Answers written for one job stay with that job.** An answer saved with `per_job=True` (for example
  "Why do you want to join X?") is kept apart and used only on that job's own runs. It is never sent to
  another company.
- **One job at a time**, on a background worker. Every tool answers within a few seconds; long runs are
  polled with `job_status` / `batch_status`.

## Tools

| Tool | What it does |
|---|---|
| `apply` | Apply to one job URL (preview or live); returns a `job_id` |
| `job_status` | Progress and result of one job |
| `apply_batch` | Apply to a list of jobs, with pauses between live applications |
| `batch_status` | Progress of a batch |
| `pending_questions` | Questions Morrow could not answer, and the jobs waiting on them |
| `answer_question` | Save an approved answer (`per_job=True` for an answer written for one job) |
| `retry_pending` | Re-run the parked jobs whose questions are now all answered |
| `open_login` | Open a site's sign-in page in the right Chrome profile |
| `session_status` | Which sites are signed in, and whether a profile is busy |
| `applied_history` | Recent applications from Morrow's ledger |

Results use one set of statuses. Only `applied` and `likely_applied` mean an application went through.

## Requirements

- macOS or Linux, Python 3.12, Google Chrome
- Poppler (`pdftotext`), which Morrow uses to read your resume: `brew install poppler`
- An AI CLI that Morrow can use for answers (`LLM_BACKEND`, for example `claude-cli`)

## Install

```bash
# 1. Morrow, pinned to the version this server is tested with
git clone https://github.com/GuptaSoujanya/Morrow.git ~/tools/morrow
cd ~/tools/morrow && git checkout 929db736120bba7d8457ef4f2468020e4c222f44
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --require-hashes -r requirements.lock
uv pip install --python .venv/bin/python "mcp>=1.25,<2" pytest

# 2. This server, into the same venv
git clone <this repo> ~/tools/morrow-mcp
uv pip install --python ~/tools/morrow/.venv/bin/python -e ~/tools/morrow-mcp
```

Then set up Morrow itself (see its README): `.env`, `user/inputs/profile.yaml`,
`user/inputs/answers.txt` and your resume in `user/resume/`. Use `ANSWER_MODE=ask`.

## Register it with your AI app

Environment variables:

| Variable | Meaning |
|---|---|
| `MORROW_ROOT` | Morrow's folder (default `~/tools/morrow`) |
| `MORROW_FACTS_FILE` | Your answers sheet: the facts the AI app answers parked questions from |
| `LLM_BACKEND` | The AI backend Morrow uses, for example `claude-cli` |
| `PATH` | Must include the folder of that CLI and of `pdftotext` |

The server sets `MORROW_USER_DIR` to `$MORROW_ROOT/user` itself.

**Claude Code**

```bash
claude mcp add morrow -s user \
  -e MORROW_ROOT=$HOME/tools/morrow \
  -e MORROW_FACTS_FILE=/path/to/screening-answers.md \
  -e LLM_BACKEND=claude-cli \
  -e PATH=$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin \
  -- $HOME/tools/morrow/.venv/bin/python -m morrow_mcp
```

**Codex** (`~/.codex/config.toml`)

```toml
[mcp_servers.morrow]
command = "/Users/you/tools/morrow/.venv/bin/python"
args = ["-m", "morrow_mcp"]
startup_timeout_sec = 30
tool_timeout_sec = 600

[mcp_servers.morrow.env]
MORROW_ROOT = "/Users/you/tools/morrow"
MORROW_FACTS_FILE = "/path/to/screening-answers.md"
LLM_BACKEND = "claude-cli"
PATH = "/Users/you/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
```

**Antigravity**: add the same command, args and env under `mcpServers.morrow` in
`~/.gemini/config/mcp_config.json`.

## First use

1. `open_login("gmail")`, then `open_login` for each site, and sign in by hand.
2. `apply(url)` in preview mode and read the result.
3. Only then, `apply(url, mode="live")` on one job, and check the site to confirm it arrived.

Don't run Morrow's own bots or dashboard while this server is applying: they share the answers file
but don't take this server's lock.

## Tests

```bash
~/tools/morrow/.venv/bin/python -m pytest -q
```

- The suite runs against a fake Morrow, so it opens no browser and sends nothing.
- `tests/test_live_config.py` checks your real Morrow config. It runs only with `MORROW_LIVE_CONFIG=1`.
- `tests/test_privacy.py` makes sure no personal words are committed. It reads them from a private list
  kept outside the repo (`MORROW_PRIVATE_WORDS`, or `$MORROW_ROOT/user/mcp/private-words.txt`).

## Be careful

Job sites have their own terms, and some forbid automated access. Accounts that automate can be
limited or banned. Start with previews and low limits, and apply live only to jobs you have chosen.
You are responsible for what is sent in your name.

## License

MIT. Morrow is a separate project under its own MIT license.
