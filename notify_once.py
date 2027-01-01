"""One-shot Medium RSS -> Telegram notifier designed for GitHub Actions.

Reads feeds from `feeds_config.json`, compares against `state/seen_posts.json`,
and sends any new posts to the configured Telegram chat.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import httpx

from feeds import fetch_feed, format_post_message, normalize_target

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("notify_once")

CONFIG_PATH = Path(os.getenv("FEEDS_CONFIG_PATH", "feeds_config.json"))
STATE_PATH = Path(os.getenv("STATE_PATH", "state/seen_posts.json"))
MAX_SEEN_PER_FEED = 200
MAX_NEW_PER_FEED_PER_RUN = int(os.getenv("MAX_NEW_PER_FEED_PER_RUN", "5"))


def load_feeds_config(path: Path) -> list[tuple[str, str, str]]:
    """Return list of (feed_type, normalized_target, feed_url)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    mapping = [
        ("tag", data.get("tags") or []),
        ("user", data.get("users") or []),
        ("pub", data.get("pubs") or []),
    ]
    result: list[tuple[str, str, str]] = []
    seen_urls: set[str] = set()
    for feed_type, items in mapping:
        for raw in items:
            raw_str = str(raw).strip()
            if not raw_str:
                continue
            target, feed_url = normalize_target(feed_type, raw_str)
            if feed_url not in seen_urls:
                seen_urls.add(feed_url)
                result.append((feed_type, target, feed_url))
    return result


def load_state(path: Path) -> dict[str, list[str]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k): [str(x) for x in v]
                for k, v in raw.items()
                if isinstance(v, list)
            }
    except json.JSONDecodeError:
        logger.warning("Corrupted state file at %s; starting fresh.", path)
    return {}


def save_state(path: Path, state: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


async def send_telegram_message(
    client: httpx.AsyncClient, token: str, chat_id: str, text: str
) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    response = await client.post(url, json=payload)
    if response.status_code == 429:
        retry_after = float(response.json().get("parameters", {}).get("retry_after", 3))
        logger.warning("Telegram rate limit; sleeping %.1fs", retry_after)
        await asyncio.sleep(retry_after + 0.5)
        response = await client.post(url, json=payload)
    if response.is_error:
        logger.error("Telegram API error %s: %s", response.status_code, response.text)
    response.raise_for_status()


async def run_once() -> int:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        logger.error("TELEGRAM_BOT_TOKEN is missing.")
        return 1
    if not chat_id:
        logger.error("TELEGRAM_CHAT_ID is missing.")
        return 1

    feeds = load_feeds_config(CONFIG_PATH)
    if not feeds:
        logger.warning("No feeds configured in %s.", CONFIG_PATH)
        return 0

    state = load_state(STATE_PATH)
    total_sent = 0
    state_changed = False

    async with httpx.AsyncClient(timeout=20.0) as client:
        for feed_type, target, feed_url in feeds:
            try:
                result = await fetch_feed(client, feed_url)
            except httpx.HTTPError as exc:
                logger.warning("Failed fetching %s: %s", feed_url, exc)
                continue

            if not result.posts:
                logger.info("No posts in %s", feed_url)
                continue

            known_list = state.get(feed_url, [])
            known_set = set(known_list)

            # First time seeing this feed: mark existing posts seen and send
            # only the single newest post as instant confirmation.
            if feed_url not in state:
                newest = result.posts[0]
                text = format_post_message(newest, feed_type, target)
                try:
                    await send_telegram_message(client, token, chat_id, text)
                    total_sent += 1
                    logger.info("Seeded %s and sent latest post: %s", target, newest.title)
                except httpx.HTTPError as exc:
                    logger.error("Telegram send failed for %s: %s", target, exc)
                    continue
                state[feed_url] = [p.post_id for p in result.posts[:MAX_SEEN_PER_FEED]]
                state_changed = True
                await asyncio.sleep(0.5)
                continue

            # Chronological order (oldest unseen first)
            unseen = [p for p in reversed(result.posts) if p.post_id not in known_set]
            if not unseen:
                logger.info("Up to date: %s", target)
                continue

            # If there is a sudden burst, skip oldest beyond cap so we don't spam.
            if len(unseen) > MAX_NEW_PER_FEED_PER_RUN:
                skipped = unseen[:-MAX_NEW_PER_FEED_PER_RUN]
                for post in skipped:
                    known_list.append(post.post_id)
                unseen = unseen[-MAX_NEW_PER_FEED_PER_RUN:]
                state_changed = True

            for post in unseen:
                text = format_post_message(post, feed_type, target)
                try:
                    await send_telegram_message(client, token, chat_id, text)
                except httpx.HTTPError as exc:
                    logger.error("Telegram send failed for %s: %s", post.title, exc)
                    break
                known_list.append(post.post_id)
                total_sent += 1
                state_changed = True
                logger.info("Sent [%s] %s", target, post.title)
                await asyncio.sleep(0.3)

            state[feed_url] = known_list[-MAX_SEEN_PER_FEED:]

    if state_changed:
        save_state(STATE_PATH, state)

    logger.info("Done. Sent %d new post(s).", total_sent)
    return 0


def main() -> None:
    sys.exit(asyncio.run(run_once()))


if __name__ == "__main__":
    main()
