# tg-fetcher

Personal Telegram bot that turns each shared link into a private GitHub repo containing
scraped page context plus an LLM-generated monetization brainstorm.

## How it works

1. You send a URL in Telegram.
2. Bot fetches the page, drafts a monetization brief, and replies with a **preview**
   plus inline buttons: `Create | Edit name | Regen brief | Cancel`. Nothing is
   committed to GitHub until you press Create.
3. On Create the bot opens a **private** repo on your GitHub account named after the
   page title (kebab-case). README + MONETIZATION.md get committed in two commits.

Single-user: only the Telegram user ID set in `ALLOWED_TG_USER_ID` is accepted.

## Commands

- `/help` — usage
- `/list` — 10 most recently pushed private repos
- `/delete <name>` — delete a private repo (requires `delete_repo` scope on token; with confirm button)
- `/rename <old> <new>` — rename a repo
- `/regen <name>` — re-fetch the repo's source URL and rewrite `MONETIZATION.md`
- `/cancel` — clear any pending action (e.g. waiting for a new draft name)

## Stack

- Python 3.12, async
- `python-telegram-bot` (long polling, no webhook)
- `PyGithub` for repo creation
- `trafilatura` + `httpx` for page extraction
- OpenAI Python SDK pointed at OpenRouter
- Deployed on fly.io as a worker process

## Local dev

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # fill in the values
python -m app.bot
```

## Deploy

```bash
flyctl auth login
flyctl launch --no-deploy   # accept defaults; we ship a fly.toml already
flyctl secrets set \
  TELEGRAM_BOT_TOKEN=... \
  ALLOWED_TG_USER_ID=... \
  GITHUB_TOKEN=... \
  GITHUB_USERNAME=... \
  OPENROUTER_API_KEY=... \
  OPENROUTER_MODEL=openai/gpt-4o-mini
flyctl deploy
flyctl logs
```

## Required secrets

| Name | Where to get it |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | `@BotFather` in Telegram |
| `ALLOWED_TG_USER_ID` | `@userinfobot` in Telegram (your numeric user id) |
| `GITHUB_TOKEN` | Classic PAT with `repo` scope at https://github.com/settings/tokens |
| `GITHUB_USERNAME` | Your GitHub username (target account for new repos) |
| `OPENROUTER_API_KEY` | https://openrouter.ai/keys |
| `OPENROUTER_MODEL` | optional, default `openai/gpt-4o-mini` |

Never commit any of these. Use `flyctl secrets set` (production) and `.env` (local, gitignored).
