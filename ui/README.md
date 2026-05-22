# tg-fetcher UI

Read-only Flask app to browse the tg-fetcher `links` table on Neon. A
single-page UI with filters (source, language, tag), full-text search,
and a side drawer for per-link details (description, tags, extracted
content, extra JSON from the LLM).

The bot itself ships its own minimal admin UI in `app/web.py`; this
sibling app is a standalone richer browser modelled on the Rezumator UI
and can be deployed independently to fly.io.

## Run locally

```bash
cd ui
pip install -r requirements.txt
DATABASE_URL='postgresql://...neon...' ./run.sh
# open http://127.0.0.1:5000
```

`run.sh` will auto-load `../.env` if `DATABASE_URL` is not set.

## Run with Docker

```bash
cd ui
docker build -t tg-fetcher-ui .
docker run --rm -p 8080:8080 \
  -e DATABASE_URL='postgresql://...neon...' \
  -e UI_PASSWORD='change-me' \
  tg-fetcher-ui
# open http://127.0.0.1:8080
```

## Environment variables

| Var            | Required             | Notes                                          |
| -------------- | -------------------- | ---------------------------------------------- |
| `DATABASE_URL` | yes                  | Neon pooled connection string.                 |
| `UI_USERNAME`  | no (default `admin`) | HTTP basic-auth user. Falls back to `WEB_UI_USER`. |
| `UI_PASSWORD`  | no (default: no auth) | If unset, app is open. Falls back to `WEB_UI_PASSWORD`. Set this in production. |
| `PORT`         | no (default `8080`)  | Container port.                                |

`/health` is always public for Fly health probes.

## Deploy to fly.io

```bash
cd ui
flyctl launch --no-deploy --copy-config   # uses bundled fly.toml
flyctl secrets set DATABASE_URL='...' UI_PASSWORD='...'
flyctl deploy
```
