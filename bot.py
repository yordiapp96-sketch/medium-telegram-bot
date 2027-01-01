"""24/7 near-real-time Medium RSS -> Telegram Bot.

Commands:
    /start                Show welcome message and quick start
    /help                 Show all commands
    /add_tag <tag>        Subscribe to a Medium tag (e.g. /add_tag artificial-intelligence)
    /add_user <@user>     Subscribe to an author (e.g. /add_user @Medium)
    /add_pub <pub>        Subscribe to a publication (e.g. /add_pub towards-data-science)
    /list                 List your active subscriptions
    /remove <id|target>   Unsubscribe by ID or target name
    /latest <tag|user|pub> <target>  Preview the latest post from a feed right now
    /pause                Pause notifications without deleting subscriptions
    /resume               Resume notifications
    /status               Show bot status and subscription stats
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
from dataclasses import dataclass

import httpx
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

from db import Database
from feeds import fetch_feed, format_post_message, normalize_target

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("medium_bot")

# Quiet down noisy HTTP request logs
logging.getLogger("httpx").setLevel(logging.WARNING)


@dataclass(frozen=True)
class Config:
    token: str
    poll_interval_seconds: int
    db_path: str
    allowed_chat_ids: frozenset[int]
    default_tags: tuple[str, ...]
    request_timeout_seconds: float
    max_posts_per_poll_per_feed: int


def load_config() -> Config:
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set. Create a bot with @BotFather "
            "and set TELEGRAM_BOT_TOKEN in your environment or .env file."
        )

    poll_interval = max(20, int(os.getenv("POLL_INTERVAL_SECONDS", "60")))
    db_path = os.getenv("DB_PATH", "./data/bot.db").strip() or "./data/bot.db"

    raw_allowed = os.getenv("ALLOWED_CHAT_IDS", "").strip()
    allowed: set[int] = set()
    if raw_allowed:
        for item in raw_allowed.split(","):
            item = item.strip()
            if item:
                allowed.add(int(item))

    raw_tags = os.getenv("DEFAULT_TAGS", "").strip()
    default_tags = tuple(t.strip() for t in raw_tags.split(",") if t.strip())

    timeout = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "15"))
    max_posts = max(1, int(os.getenv("MAX_POSTS_PER_POLL_PER_FEED", "10")))

    return Config(
        token=token,
        poll_interval_seconds=poll_interval,
        db_path=db_path,
        allowed_chat_ids=frozenset(allowed),
        default_tags=default_tags,
        request_timeout_seconds=timeout,
        max_posts_per_poll_per_feed=max_posts,
    )


def is_authorized(config: Config, chat_id: int) -> bool:
    return not config.allowed_chat_ids or chat_id in config.allowed_chat_ids


async def ensure_authorized(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    chat = update.effective_chat
    if chat is None:
        return False
    config: Config = context.bot_data["config"]
    if not is_authorized(config, chat.id):
        if update.message:
            await update.message.reply_text("Sorry, this bot is private.")
        return False
    return True


async def send_safe_html(
    bot,
    chat_id: int,
    text: str,
    disable_web_page_preview: bool = False,
) -> bool:
    """Send an HTML message while respecting Telegram rate limits.

    Returns False if the user has blocked the bot / chat is forbidden.
    """
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except RetryAfter as exc:
        wait_seconds = float(exc.retry_after) + 1.0
        logger.warning("Telegram flood control: waiting %.1fs", wait_seconds)
        await asyncio.sleep(wait_seconds)
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except Forbidden:
        logger.warning("Bot was blocked by chat_id=%s; pausing chat.", chat_id)
        return False
    except TelegramError as exc:
        logger.error("Failed sending message to chat_id=%s: %s", chat_id, exc)
        return True


# -- Commands --------------------------------------------------------------


HELP_TEXT = (
    "<b>Medium Real-Time RSS Bot</b>\n\n"
    "Medium does not offer a global firehose for every post on the platform, "
    "so this bot polls Medium RSS feeds every few dozen seconds and pushes "
    "new stories straight to Telegram — even when your phone is offline.\n\n"
    "<b>Commands</b>\n"
    "/add_tag <code>&lt;tag&gt;</code> — Follow a tag (e.g. <code>/add_tag artificial-intelligence</code>)\n"
    "/add_user <code>&lt;@username&gt;</code> — Follow an author (e.g. <code>/add_user @Medium</code>)\n"
    "/add_pub <code>&lt;publication&gt;</code> — Follow a publication (e.g. <code>/add_pub towards-data-science</code>)\n"
    "/list — Show your subscriptions\n"
    "/remove <code>&lt;id or name&gt;</code> — Unsubscribe\n"
    "/latest <code>&lt;tag|user|pub&gt; &lt;target&gt;</code> — Preview the newest post right now\n"
    "/pause — Pause delivery\n"
    "/resume — Resume delivery\n"
    "/status — Check bot health and stats\n"
    "/help — Show this message"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    db: Database = context.bot_data["db"]
    config: Config = context.bot_data["config"]
    http: httpx.AsyncClient = context.bot_data["http"]

    await update.message.reply_text(
        HELP_TEXT, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )

    if config.default_tags and not db.list_subscriptions(update.effective_chat.id):
        added = []
        for raw_tag in config.default_tags:
            try:
                target, feed_url = normalize_target("tag", raw_tag)
                created, _ = db.add_subscription(
                    update.effective_chat.id, "tag", target, feed_url
                )
                if created:
                    added.append(f"#{target}")
                    await _seed_feed_if_needed(db, http, feed_url)
            except ValueError:
                continue
        if added:
            await update.message.reply_text(
                "Starter tags added: " + ", ".join(added)
            )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.message
    await update.message.reply_text(
        HELP_TEXT, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def _seed_feed_if_needed(
    db: Database, http: httpx.AsyncClient, feed_url: str
) -> tuple[bool, str]:
    """Validate a newly added feed URL and mark existing posts as seen.

    Returns (ok, status_detail).
    """
    try:
        result = await fetch_feed(http, feed_url)
    except httpx.HTTPStatusError as exc:
        return False, f"Medium returned HTTP {exc.response.status_code} for {feed_url}"
    except httpx.RequestError as exc:
        return False, f"Network error fetching {feed_url}: {exc}"

    db.record_feed_success(feed_url, result.etag, result.last_modified)
    if result.posts:
        db.mark_posts_seen(feed_url, [p.post_id for p in result.posts])
        return True, f"Tracking {len(result.posts)} existing posts (only new ones will alert)."
    return True, "Feed is reachable, waiting for new posts."


async def _handle_add(
    update: Update, context: ContextTypes.DEFAULT_TYPE, feed_type: str
) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    if not context.args:
        examples = {
            "tag": "/add_tag artificial-intelligence",
            "user": "/add_user @Medium",
            "pub": "/add_pub towards-data-science",
        }
        await update.message.reply_text(f"Usage: {examples[feed_type]}")
        return

    raw = " ".join(context.args)
    try:
        target, feed_url = normalize_target(feed_type, raw)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return

    db: Database = context.bot_data["db"]
    http: httpx.AsyncClient = context.bot_data["http"]

    # Validate with a single request before persisting so typos don't pollute the DB.
    status_msg = await update.message.reply_text(f"Checking {feed_url}…")
    try:
        result = await fetch_feed(http, feed_url)
    except httpx.HTTPStatusError as exc:
        await status_msg.edit_text(
            f"Could not subscribe to {target}.\n"
            f"Medium returned HTTP {exc.response.status_code} for {feed_url}\n\n"
            "Double-check the tag, username, or publication slug."
        )
        return
    except httpx.RequestError as exc:
        await status_msg.edit_text(
            f"Could not subscribe to {target}.\n"
            f"Network error fetching {feed_url}: {exc}"
        )
        return

    created, sub = db.add_subscription(
        update.effective_chat.id, feed_type, target, feed_url
    )
    if not created:
        await status_msg.edit_text(
            f"You are already subscribed to {target} (ID {sub.id})."
        )
        return

    db.record_feed_success(feed_url, result.etag, result.last_modified)
    if result.posts:
        db.mark_posts_seen(feed_url, [p.post_id for p in result.posts])
        detail = f"Tracking {len(result.posts)} existing posts (only new ones will alert)."
    else:
        detail = "Feed is reachable, waiting for new posts."

    await status_msg.edit_text(
        f"Subscribed to {feed_type} <b>{html.escape(target)}</b> (ID {sub.id}).\n"
        f"{html.escape(detail)}\n"
        f"Tip: run <code>/latest {feed_type} {html.escape(target)}</code> to preview the newest post.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_add_tag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _handle_add(update, context, "tag")


async def cmd_add_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _handle_add(update, context, "user")


async def cmd_add_pub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _handle_add(update, context, "pub")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    db: Database = context.bot_data["db"]
    subs = db.list_subscriptions(update.effective_chat.id)
    if not subs:
        await update.message.reply_text(
            "You have no subscriptions yet.\n"
            "Try <code>/add_tag programming</code> or <code>/add_pub towards-data-science</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    paused = db.is_paused(update.effective_chat.id)
    header = "<b>Your Medium Subscriptions</b>"
    if paused:
        header += " (PAUSED)"
    lines = [header, ""]
    for sub in subs:
        lines.append(
            f"• <code>{sub.id}</code> — [{sub.feed_type}] <b>{html.escape(sub.target)}</b>"
        )
    lines.append("")
    lines.append("Remove one with <code>/remove &lt;id&gt;</code>.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    if not context.args:
        await update.message.reply_text("Usage: /remove <id or target>")
        return
    db: Database = context.bot_data["db"]
    identifier = " ".join(context.args).strip()
    if db.remove_subscription(update.effective_chat.id, identifier):
        await update.message.reply_text(f"Removed subscription: {identifier}")
    else:
        await update.message.reply_text(
            f"No subscription matched '{identifier}'. Run /list to see IDs."
        )


async def cmd_latest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    if len(context.args) < 2 or context.args[0].lower() not in ("tag", "user", "pub"):
        await update.message.reply_text(
            "Usage: /latest <tag|user|pub> <target>\n"
            "Example: /latest tag programming"
        )
        return

    feed_type = context.args[0].lower()
    raw_target = " ".join(context.args[1:])
    try:
        target, feed_url = normalize_target(feed_type, raw_target)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return

    http: httpx.AsyncClient = context.bot_data["http"]
    try:
        result = await fetch_feed(http, feed_url)
    except httpx.HTTPError as exc:
        await update.message.reply_text(f"Failed to fetch feed: {exc}")
        return

    if not result.posts:
        await update.message.reply_text(f"No posts found in {feed_url}.")
        return

    await update.message.reply_text(
        format_post_message(result.posts[0], feed_type, target),
        parse_mode=ParseMode.HTML,
    )


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    db: Database = context.bot_data["db"]
    db.set_paused(update.effective_chat.id, True)
    await update.message.reply_text(
        "Notifications paused. Your subscriptions are saved — use /resume anytime."
    )


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    db: Database = context.bot_data["db"]
    db.set_paused(update.effective_chat.id, False)
    await update.message.reply_text("Notifications resumed.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_authorized(update, context):
        return
    assert update.effective_chat and update.message
    db: Database = context.bot_data["db"]
    config: Config = context.bot_data["config"]
    stats = db.count_stats(update.effective_chat.id)
    paused = db.is_paused(update.effective_chat.id)
    state = "Paused" if paused else "Active"
    await update.message.reply_text(
        f"<b>Bot Status</b>\n"
        f"State: {state}\n"
        f"Your subscriptions: {stats['subscriptions']}\n"
        f"Tracked feeds: {stats['active_feeds']}\n"
        f"Seen posts cached: {stats['seen_posts']}\n"
        f"Poll interval: {config.poll_interval_seconds}s",
        parse_mode=ParseMode.HTML,
    )


# -- Background poller -----------------------------------------------------


async def poll_feeds_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.bot_data["db"]
    http: httpx.AsyncClient = context.bot_data["http"]
    config: Config = context.bot_data["config"]

    feeds = db.get_active_feeds()
    if not feeds:
        return

    for feed in feeds:
        try:
            result = await fetch_feed(
                http,
                feed.feed_url,
                etag=feed.etag,
                last_modified=feed.last_modified,
            )
            db.record_feed_success(feed.feed_url, result.etag, result.last_modified)
        except httpx.HTTPStatusError as exc:
            errors = db.record_feed_error(feed.feed_url)
            logger.warning(
                "HTTP %s for %s (consecutive errors: %d)",
                exc.response.status_code,
                feed.feed_url,
                errors,
            )
            if exc.response.status_code == 429:
                await asyncio.sleep(5)
            continue
        except httpx.RequestError as exc:
            errors = db.record_feed_error(feed.feed_url)
            logger.warning(
                "Network error for %s: %s (consecutive errors: %d)",
                feed.feed_url,
                exc,
                errors,
            )
            continue

        if result.status == "not_modified" or not result.posts:
            continue

        # Oldest-first so posts arrive in chronological order.
        ordered_posts = list(reversed(result.posts))
        unseen_ids = set(
            db.filter_unseen_posts(feed.feed_url, [p.post_id for p in ordered_posts])
        )
        if not unseen_ids:
            continue

        new_posts = [p for p in ordered_posts if p.post_id in unseen_ids]
        # Cap burst size to avoid flooding Telegram if a feed reorders old items.
        if len(new_posts) > config.max_posts_per_poll_per_feed:
            skipped = new_posts[: -config.max_posts_per_poll_per_feed]
            db.mark_posts_seen(feed.feed_url, [p.post_id for p in skipped])
            new_posts = new_posts[-config.max_posts_per_poll_per_feed :]

        subscribers = db.get_subscribers_for_feed(feed.feed_url)
        for post in new_posts:
            for sub in subscribers:
                text = format_post_message(post, sub.feed_type, sub.target)
                ok = await send_safe_html(context.bot, sub.chat_id, text)
                if not ok:
                    db.set_paused(sub.chat_id, True)
                await asyncio.sleep(0.1)
            db.mark_posts_seen(feed.feed_url, [post.post_id])

        # Gentle pacing between Medium feed requests to stay well under rate limits.
        await asyncio.sleep(0.5)


async def prune_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.bot_data["db"]
    removed = db.prune_seen_posts(max_age_days=30)
    if removed:
        logger.info("Pruned %d old seen_posts entries.", removed)


async def post_init(application: Application) -> None:
    config: Config = application.bot_data["config"]
    application.bot_data["db"] = Database(config.db_path)
    application.bot_data["http"] = httpx.AsyncClient(
        timeout=config.request_timeout_seconds
    )
    logger.info(
        "Bot initialized (db=%s, poll_interval=%ds).",
        config.db_path,
        config.poll_interval_seconds,
    )


async def post_shutdown(application: Application) -> None:
    http: httpx.AsyncClient | None = application.bot_data.get("http")
    if http is not None:
        await http.aclose()
    db: Database | None = application.bot_data.get("db")
    if db is not None:
        db.close()
    logger.info("Bot shut down cleanly.")


def main() -> None:
    config = load_config()
    application = (
        Application.builder()
        .token(config.token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["config"] = config

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("add_tag", cmd_add_tag))
    application.add_handler(CommandHandler("add_user", cmd_add_user))
    application.add_handler(CommandHandler("add_pub", cmd_add_pub))
    application.add_handler(CommandHandler("list", cmd_list))
    application.add_handler(CommandHandler("remove", cmd_remove))
    application.add_handler(CommandHandler("latest", cmd_latest))
    application.add_handler(CommandHandler("pause", cmd_pause))
    application.add_handler(CommandHandler("resume", cmd_resume))
    application.add_handler(CommandHandler("status", cmd_status))

    assert application.job_queue is not None
    application.job_queue.run_repeating(
        poll_feeds_job,
        interval=config.poll_interval_seconds,
        first=5,
        name="poll_medium_feeds",
    )
    application.job_queue.run_repeating(
        prune_job,
        interval=86400,
        first=3600,
        name="prune_seen_posts",
    )

    logger.info("Starting Telegram bot polling...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
