# Medium Real-Time RSS → Telegram Bot

A lightweight, 24/7 cloud-ready Telegram bot that monitors **Medium RSS feeds** (tags, authors, and publications) and pushes new articles to your Telegram chat within ~1 minute of publishing — **even when your phone or computer is offline**.

> **Important note about Medium:** Medium does not provide a public API or global firehose for *every single post* published across the entire platform. Polling Medium's RSS feeds with `ETag` / `Last-Modified` conditional caching and deduplication is the most reliable near-real-time approach available.

## Features

- **Dynamic subscriptions right inside Telegram** (`/add_tag`, `/add_user`, `/add_pub`, `/remove`, `/list`)
- **Accepts plain names or full URLs** (including custom-domain Medium publications like `https://towardsdatascience.com`)
- **Near-real-time polling** (default every 60 seconds, configurable down to 20s)
- **Smart HTTP caching** (`ETag` / `If-Modified-Since`) so unchanged feeds return `304 Not Modified`
- **Zero spam on subscribe** — existing posts are marked as seen when you add a feed; use `/latest` to preview immediately
- **Persistent SQLite database** with WAL mode and automatic 30-day pruning
- **Runs 24/7 online** via Docker on Railway, Fly.io, Render, or any VPS

## Telegram Commands

| Command | Description |
| --- | --- |
| `/start` | Welcome message & quick start (adds `DEFAULT_TAGS` if configured) |
| `/add_tag <tag>` | Follow a tag, e.g. `/add_tag artificial-intelligence` |
| `/add_user <@user>` | Follow an author, e.g. `/add_user @Medium` |
| `/add_pub <pub>` | Follow a publication, e.g. `/add_pub towards-data-science` |
| `/list` | Show your active subscriptions with IDs |
| `/remove <id or name>` | Unsubscribe |
| `/latest <tag\|user\|pub> <target>` | Preview the newest post from a feed right now |
| `/pause` / `/resume` | Pause or resume alerts without losing subscriptions |
| `/status` | View bot health, feed count, and poll interval |

## Step 1: Create Your Telegram Bot Token

1. Open Telegram and message **@BotFather**.
2. Send `/newbot`, choose a name and username, and copy the **HTTP API token**.
3. *(Optional, recommended for private use)* Message **@userinfobot** to get your numeric chat ID so you can set `ALLOWED_CHAT_IDS`.

## Step 2: Host It Online 24/7 (Works When Your Phone Is Offline)

Because Telegram stores messages on its servers, as long as the bot runs on a cloud host, it keeps watching Medium and sending you posts 24/7.

### Option A: Railway (easiest)

1. Push this folder to a GitHub repository.
2. Create a new project on [Railway](https://railway.app/) → **Deploy from GitHub repo**.
3. Railway automatically detects the `Dockerfile`.
4. Add a **Volume** mounted at `/app/data` so your subscriptions persist across redeploys.
5. Set environment variables:
   - `TELEGRAM_BOT_TOKEN` = your BotFather token
   - `DB_PATH` = `/app/data/bot.db`
   - `POLL_INTERVAL_SECONDS` = `60`
   - `ALLOWED_CHAT_IDS` = *(optional)* your Telegram chat ID

### Option B: Fly.io

```bash
fly launch --no-deploy
fly volumes create bot_data --size 1
fly secrets set TELEGRAM_BOT_TOKEN="your-token-here"
# Set DB_PATH=/app/data/bot.db and mount bot_data at /app/data in fly.toml
fly deploy
```

### Option C: Any VPS with Docker Compose (cheapest 24/7 option)

```bash
cp .env.example .env
# Edit .env and set TELEGRAM_BOT_TOKEN
docker compose up -d --build
docker compose logs -f
```

## Run Locally (for testing)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your TELEGRAM_BOT_TOKEN
python bot.py
```

## Run Tests

```bash
python3 -m unittest discover -s tests -v
```
