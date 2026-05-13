# tg-fetcher

Personal Telegram bot that captures every shared link into a Neon Postgres database
with LLM-extracted, normalized metadata. Includes a small web UI on the same fly.io
app for browsing and searching saved entries.

## How it works

1. You send a URL in Telegram (GitHub, Instagram, YouTube, articles - anything).
2. Bot detects source platform, fetches the page, runs an LLM to produce structured
   fields (`title`, `author`, `description`, `tags`, `language`, `extra` JSON), and
   replies with a **preview** plus inline buttons: `Save | Re-parse | Edit description | Cancel`.
   Nothing is written to the DB until you press Save.
3. If the URL was already saved, the bot refuses and points you at the existing entry.
4. On Save the row is inserted into the Neon `links` table.
5. Browse everything via the web UI at `https://<your-fly-app>.fly.dev/` (HTTP basic auth).

Single-user: only the Telegram user ID set in `ALLOWED_TG_USER_ID` is accepted.

## Commands

- `/help` - usage
- `/list [n]` - recent saved entries (default 10, max 50)
- `/show <id>` - full details for one entry
- `/find <query>` - search title / description / author / domain / tags
- `/delete <id>` - delete an entry (with confirm)
- `/cancel` - clear pending action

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
python -m app.main
```

Then open http://localhost:8080/ for the web UI (basic auth with the values you set).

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
| `DATABASE_URL` | Neon pooled connection string from https://console.neon.tech/ |
| `OPENROUTER_API_KEY` | https://openrouter.ai/keys |
| `OPENROUTER_MODEL` | optional, default `openai/gpt-4o-mini` |
| `WEB_UI_USER` | username for HTTP basic auth on the web UI |
| `WEB_UI_PASSWORD` | password for HTTP basic auth on the web UI |

Never commit any of these. Use `flyctl secrets set` (production) and `.env` (local, gitignored).
