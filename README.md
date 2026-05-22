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
| `OPENROUTER_MODEL` | optional, default `openai/gpt-4o-mini` (used for non-IG links) |
| `IG_MODEL` | optional, default `google/gemini-2.5-flash`. Multimodal model on OpenRouter; must accept text + image + audio input in one chat-completions call. |
| `SUMMARY_MODEL` | optional, default `google/gemini-2.0-flash-exp:free`. Cheap text model used to rewrite the raw IG extraction into a clean user-facing description. Falls back to `IG_MODEL` on failure. |
| `IG_SESSIONID` | optional but recommended: open instagram.com in a browser logged into a (throwaway) account, copy the `sessionid` cookie value |
| `IG_USERNAME` | optional, the handle that owns the sessionid |
| `WEB_UI_USER` | username for HTTP basic auth on the web UI |
| `WEB_UI_PASSWORD` | password for HTTP basic auth on the web UI |

Never commit any of these. Use `flyctl secrets set` (production) and `.env` (local, gitignored).

## Instagram posts & reels

Instagram URLs (`/p/...`, `/reel/...`, `/tv/...`) go through a richer pipeline:

1. `instaloader` fetches metadata (caption, owner, like/comment counts) using your
   `IG_SESSIONID` cookie for auth.
2. For videos, the `.mp4` is downloaded from Instagram's CDN.
3. `ffmpeg` samples ~6 keyframes (so the LLM can read on-screen code/URLs) and
   extracts mono 16 kHz mp3 audio.
4. A single multimodal call to `IG_MODEL` (Gemini 2.5 Flash by default) is made
   via OpenRouter's `/chat/completions` API. The request bundles the caption,
   the audio (as a base64 `input_audio` content part), and the keyframes (as
   base64 `image_url` parts). The model transcribes the audio, reads any
   on-screen text, and returns rich JSON in one shot — no separate Whisper key
   is needed because OpenRouter routes audio input through the multimodal model.
5. The JSON populates `title`, `tags`, plus a tight set of `extra` fields:
   `summary_long`, `key_takeaways`, `urls_mentioned`, `ig_transcript`,
   `ig_owner`, `ig_likes`, `ig_comments`, `ig_taken_at`, `ig_video_duration_s`,
   `ig_shortcode`. Everything else from the model is dropped.
6. A second LLM call (`SUMMARY_MODEL`, a cheap/free model on OpenRouter) takes
   that raw extraction and rewrites it into a scannable user-facing
   `description` — hook line, bulleted key points, and a `Links:` section. This
   description is what shows up in `/show`, the web UI, and search results;
   think of saved entries as a personal, durable replacement for Telegram's
   "Saved Messages".
7. Image / carousel posts skip the audio step and go straight to the multimodal
   call with the downloaded stills.

If `IG_SESSIONID` is missing, anonymous fetch is attempted (often blocked by IG).
If `ffmpeg` is missing on the host, keyframes and audio are skipped and only the
caption is used.
