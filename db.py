"""SQLite persistence layer for subscriptions, feed cache headers, and seen posts."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class Subscription:
    id: int
    chat_id: int
    feed_type: str  # "tag", "user", or "pub"
    target: str
    feed_url: str
    created_at: int


@dataclass(frozen=True)
class FeedCache:
    feed_url: str
    etag: str | None
    last_modified: str | None
    last_checked_at: int | None
    consecutive_errors: int


class Database:
    """Thread-safe-enough SQLite wrapper for a single-process async Telegram bot."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS feeds (
                feed_url TEXT PRIMARY KEY,
                etag TEXT,
                last_modified TEXT,
                last_checked_at INTEGER,
                consecutive_errors INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                feed_type TEXT NOT NULL CHECK (feed_type IN ('tag', 'user', 'pub')),
                target TEXT NOT NULL,
                feed_url TEXT NOT NULL REFERENCES feeds(feed_url) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                UNIQUE (chat_id, feed_url)
            );

            CREATE TABLE IF NOT EXISTS seen_posts (
                feed_url TEXT NOT NULL REFERENCES feeds(feed_url) ON DELETE CASCADE,
                post_id TEXT NOT NULL,
                seen_at INTEGER NOT NULL,
                PRIMARY KEY (feed_url, post_id)
            );

            CREATE TABLE IF NOT EXISTS chat_settings (
                chat_id INTEGER PRIMARY KEY,
                paused INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_subscriptions_feed_url
                ON subscriptions(feed_url);

            CREATE INDEX IF NOT EXISTS idx_seen_posts_seen_at
                ON seen_posts(seen_at);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- Subscriptions -----------------------------------------------------

    def add_subscription(
        self, chat_id: int, feed_type: str, target: str, feed_url: str
    ) -> tuple[bool, Subscription]:
        """Add a subscription if it does not already exist.

        Returns (created, subscription).
        """
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO feeds (feed_url) VALUES (?)",
                (feed_url,),
            )
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO subscriptions
                    (chat_id, feed_type, target, feed_url, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (chat_id, feed_type, target, feed_url, now),
            )
            created = cursor.rowcount > 0
            row = self._conn.execute(
                """
                SELECT id, chat_id, feed_type, target, feed_url, created_at
                FROM subscriptions
                WHERE chat_id = ? AND feed_url = ?
                """,
                (chat_id, feed_url),
            ).fetchone()
        assert row is not None
        return created, Subscription(**dict(row))

    def remove_subscription(self, chat_id: int, identifier: str) -> bool:
        """Remove a subscription by numeric ID or target name."""
        with self._conn:
            if identifier.isdigit():
                cursor = self._conn.execute(
                    "DELETE FROM subscriptions WHERE chat_id = ? AND id = ?",
                    (chat_id, int(identifier)),
                )
            else:
                normalized = identifier.strip().lstrip("@").lower()
                cursor = self._conn.execute(
                    """
                    DELETE FROM subscriptions
                    WHERE chat_id = ? AND (LOWER(target) = ? OR LOWER(feed_url) = ?)
                    """,
                    (chat_id, normalized, identifier.strip().lower()),
                )
            removed = cursor.rowcount > 0
            if removed:
                # Garbage-collect feeds that no chat subscribes to anymore.
                self._conn.execute(
                    """
                    DELETE FROM feeds
                    WHERE feed_url NOT IN (SELECT DISTINCT feed_url FROM subscriptions)
                    """
                )
        return removed

    def list_subscriptions(self, chat_id: int) -> list[Subscription]:
        rows = self._conn.execute(
            """
            SELECT id, chat_id, feed_type, target, feed_url, created_at
            FROM subscriptions
            WHERE chat_id = ?
            ORDER BY feed_type, target
            """,
            (chat_id,),
        ).fetchall()
        return [Subscription(**dict(r)) for r in rows]

    def get_active_feeds(self) -> list[FeedCache]:
        """Return feeds that have at least one non-paused subscriber."""
        rows = self._conn.execute(
            """
            SELECT DISTINCT f.feed_url, f.etag, f.last_modified,
                            f.last_checked_at, f.consecutive_errors
            FROM feeds f
            JOIN subscriptions s ON s.feed_url = f.feed_url
            LEFT JOIN chat_settings c ON c.chat_id = s.chat_id
            WHERE COALESCE(c.paused, 0) = 0
            ORDER BY f.feed_url
            """
        ).fetchall()
        return [FeedCache(**dict(r)) for r in rows]

    def get_subscribers_for_feed(self, feed_url: str) -> list[Subscription]:
        """Return non-paused subscriptions for a feed URL."""
        rows = self._conn.execute(
            """
            SELECT s.id, s.chat_id, s.feed_type, s.target, s.feed_url, s.created_at
            FROM subscriptions s
            LEFT JOIN chat_settings c ON c.chat_id = s.chat_id
            WHERE s.feed_url = ? AND COALESCE(c.paused, 0) = 0
            """,
            (feed_url,),
        ).fetchall()
        return [Subscription(**dict(r)) for r in rows]

    # -- Feed cache & error tracking ---------------------------------------

    def record_feed_success(
        self, feed_url: str, etag: str | None, last_modified: str | None
    ) -> None:
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                UPDATE feeds
                SET etag = ?, last_modified = ?, last_checked_at = ?, consecutive_errors = 0
                WHERE feed_url = ?
                """,
                (etag, last_modified, now, feed_url),
            )

    def record_feed_error(self, feed_url: str) -> int:
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                UPDATE feeds
                SET last_checked_at = ?, consecutive_errors = consecutive_errors + 1
                WHERE feed_url = ?
                """,
                (now, feed_url),
            )
            row = self._conn.execute(
                "SELECT consecutive_errors FROM feeds WHERE feed_url = ?",
                (feed_url,),
            ).fetchone()
        return int(row["consecutive_errors"]) if row else 0

    # -- Deduplication -----------------------------------------------------

    def filter_unseen_posts(self, feed_url: str, post_ids: Iterable[str]) -> list[str]:
        """Return post IDs from the iterable that have not been seen yet."""
        ids = list(post_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            f"""
            SELECT post_id FROM seen_posts
            WHERE feed_url = ? AND post_id IN ({placeholders})
            """,
            (feed_url, *ids),
        ).fetchall()
        seen = {str(r["post_id"]) for r in rows}
        return [pid for pid in ids if pid not in seen]

    def mark_posts_seen(self, feed_url: str, post_ids: Iterable[str]) -> None:
        now = int(time.time())
        rows = [(feed_url, pid, now) for pid in post_ids]
        if not rows:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO seen_posts (feed_url, post_id, seen_at)
                VALUES (?, ?, ?)
                """,
                rows,
            )

    def prune_seen_posts(self, max_age_days: int = 30) -> int:
        cutoff = int(time.time()) - max_age_days * 86400
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM seen_posts WHERE seen_at < ?",
                (cutoff,),
            )
        return cursor.rowcount

    # -- Chat settings -----------------------------------------------------

    def set_paused(self, chat_id: int, paused: bool) -> None:
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO chat_settings (chat_id, paused, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    paused = excluded.paused,
                    updated_at = excluded.updated_at
                """,
                (chat_id, int(paused), now),
            )

    def is_paused(self, chat_id: int) -> bool:
        row = self._conn.execute(
            "SELECT paused FROM chat_settings WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return bool(row["paused"]) if row else False

    def count_stats(self, chat_id: int) -> dict[str, int]:
        subs = self._conn.execute(
            "SELECT COUNT(*) AS n FROM subscriptions WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()["n"]
        total_feeds = self._conn.execute(
            "SELECT COUNT(*) AS n FROM feeds"
        ).fetchone()["n"]
        total_seen = self._conn.execute(
            "SELECT COUNT(*) AS n FROM seen_posts"
        ).fetchone()["n"]
        return {
            "subscriptions": int(subs),
            "active_feeds": int(total_feeds),
            "seen_posts": int(total_seen),
        }
