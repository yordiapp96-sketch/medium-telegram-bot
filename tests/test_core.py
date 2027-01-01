"""Unit tests for URL normalization, RSS parsing, HTML formatting, and SQLite storage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import Database
from feeds import (
    clean_url,
    extract_excerpt,
    format_post_message,
    normalize_target,
    parse_feed,
)

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Stories by AI on Medium</title>
    <item>
      <title>Building &lt;Real-Time&gt; Bots</title>
      <link>https://medium.com/@alice/building-bots-123?source=rss-tag-ai</link>
      <guid isPermaLink="false">https://medium.com/p/123</guid>
      <dc:creator>Alice &amp; Bob</dc:creator>
      <pubDate>Fri, 01 Jan 2027 10:00:00 GMT</pubDate>
      <description><![CDATA[
        <p>First paragraph about <b>real-time</b> Medium feeds.</p>
        <figcaption>Image caption ignored</figcaption>
      ]]></description>
    </item>
  </channel>
</rss>
"""


class TestFeeds(unittest.TestCase):
    def test_normalize_tag(self) -> None:
        self.assertEqual(
            normalize_target("tag", "#Artificial Intelligence"),
            ("artificial-intelligence", "https://medium.com/feed/tag/artificial-intelligence"),
        )
        self.assertEqual(
            normalize_target("tag", "https://medium.com/tag/python"),
            ("python", "https://medium.com/feed/tag/python"),
        )

    def test_normalize_user(self) -> None:
        self.assertEqual(
            normalize_target("user", "@Medium"),
            ("@Medium", "https://medium.com/feed/@Medium"),
        )
        self.assertEqual(
            normalize_target("user", "https://medium.com/@jane.doe"),
            ("@jane.doe", "https://medium.com/feed/@jane.doe"),
        )

    def test_normalize_pub(self) -> None:
        self.assertEqual(
            normalize_target("pub", "towards-data-science"),
            ("towards-data-science", "https://medium.com/feed/towards-data-science"),
        )
        self.assertEqual(
            normalize_target("pub", "https://towardsdatascience.com/some-article"),
            ("towardsdatascience.com", "https://towardsdatascience.com/feed"),
        )

    def test_clean_url_strips_tracking(self) -> None:
        url = "https://medium.com/@a/post?source=rss-1&utm_source=feed&ref=ok"
        self.assertEqual(clean_url(url), "https://medium.com/@a/post?ref=ok")

    def test_parse_and_format_message(self) -> None:
        posts = parse_feed(SAMPLE_RSS)
        self.assertEqual(len(posts), 1)
        post = posts[0]
        self.assertEqual(post.post_id, "https://medium.com/p/123")
        self.assertEqual(post.link, "https://medium.com/@alice/building-bots-123")
        self.assertEqual(post.author, "Alice & Bob")
        self.assertIn("First paragraph", post.excerpt)
        self.assertNotIn("Image caption", post.excerpt)

        msg = format_post_message(post, "tag", "ai")
        self.assertIn("<b>Building &lt;Real-Time&gt; Bots</b>", msg)
        self.assertIn("<i>Alice &amp; Bob</i>", msg)
        self.assertIn("#ai", msg)
        self.assertIn('<a href="https://medium.com/@alice/building-bots-123">Read on Medium</a>', msg)

    def test_extract_excerpt_truncates_cleanly(self) -> None:
        long_html = "<p>" + ("word " * 100) + "</p>"
        excerpt = extract_excerpt(long_html, max_chars=50)
        self.assertTrue(excerpt.endswith("…"))
        self.assertLessEqual(len(excerpt), 51)


class TestDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_subscription_lifecycle_and_dedup(self) -> None:
        feed_url = "https://medium.com/feed/tag/python"
        created, sub = self.db.add_subscription(100, "tag", "python", feed_url)
        self.assertTrue(created)
        created_again, _ = self.db.add_subscription(100, "tag", "python", feed_url)
        self.assertFalse(created_again)

        # Second chat subscribes to same feed -> still only 1 active feed row
        self.db.add_subscription(200, "tag", "python", feed_url)
        self.assertEqual(len(self.db.get_active_feeds()), 1)

        # Seen posts deduplication
        self.assertEqual(
            self.db.filter_unseen_posts(feed_url, ["a", "b"]), ["a", "b"]
        )
        self.db.mark_posts_seen(feed_url, ["a"])
        self.assertEqual(
            self.db.filter_unseen_posts(feed_url, ["a", "b"]), ["b"]
        )

        # Pause hides chat from active subscribers
        self.db.set_paused(100, True)
        self.assertTrue(self.db.is_paused(100))
        self.assertEqual(
            [s.chat_id for s in self.db.get_subscribers_for_feed(feed_url)],
            [200],
        )

        # Remove cleans up orphaned feed
        self.assertTrue(self.db.remove_subscription(100, str(sub.id)))
        self.assertEqual(len(self.db.get_active_feeds()), 1)
        self.assertTrue(self.db.remove_subscription(200, "python"))
        self.assertEqual(len(self.db.get_active_feeds()), 0)


if __name__ == "__main__":
    unittest.main()
