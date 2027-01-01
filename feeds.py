"""Medium RSS URL normalization, fetching, parsing, and Telegram formatting."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import httpx
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = (
    "MediumRealtimeTelegramBot/1.0 (+https://github.com/; RSS poller)"
)


@dataclass(frozen=True)
class MediumPost:
    post_id: str
    title: str
    link: str
    author: str
    published: str
    excerpt: str


@dataclass(frozen=True)
class FetchResult:
    status: str  # "ok", "not_modified"
    posts: list[MediumPost]
    etag: str | None
    last_modified: str | None


def normalize_target(feed_type: str, raw: str) -> tuple[str, str]:
    """Normalize a tag, author username, or publication into (target, feed_url).

    Accepts plain slugs (e.g. `artificial-intelligence`, `@username`,
    `towards-data-science`) as well as full Medium URLs.
    """
    value = raw.strip()
    if not value:
        raise ValueError("Please provide a non-empty value.")

    if feed_type == "tag":
        if value.startswith(("http://", "https://")):
            parsed = urlparse(value)
            match = re.search(r"/tag/([^/?#]+)", parsed.path)
            if not match:
                raise ValueError(
                    "Could not extract a tag from that URL. "
                    "Use a tag slug like `artificial-intelligence`."
                )
            slug = match.group(1)
        else:
            slug = value.lstrip("#")
        slug = re.sub(r"\s+", "-", slug.strip().lower())
        slug = re.sub(r"[^a-z0-9\-]", "", slug).strip("-")
        if not slug:
            raise ValueError("Invalid tag name. Example: `/add_tag programming`")
        return slug, f"https://medium.com/feed/tag/{slug}"

    if feed_type == "user":
        if value.startswith(("http://", "https://")):
            parsed = urlparse(value)
            match = re.search(r"/@([^/?#]+)", parsed.path)
            if not match:
                raise ValueError(
                    "Could not extract a username from that URL. "
                    "Use `@username` or a Medium profile URL."
                )
            username = match.group(1)
        else:
            username = value.lstrip("@").strip("/")
        if not re.fullmatch(r"[A-Za-z0-9._\-]+", username):
            raise ValueError("Invalid Medium username. Example: `/add_user @Medium`")
        return f"@{username}", f"https://medium.com/feed/@{username}"

    if feed_type == "pub":
        if value.startswith(("http://", "https://")):
            parsed = urlparse(value)
            host = parsed.netloc.lower()
            path = parsed.path.strip("/")
            if host in ("medium.com", "www.medium.com"):
                slug = path.split("/")[0] if path else ""
                if slug == "feed" and len(path.split("/")) > 1:
                    slug = path.split("/")[1]
                if not slug or slug.startswith("@"):
                    raise ValueError(
                        "Provide a publication slug like `towards-data-science`."
                    )
                return slug.lower(), f"https://medium.com/feed/{slug.lower()}"
            # Custom-domain Medium publication (e.g. https://towardsdatascience.com)
            return host, f"https://{host}/feed"
        slug = value.strip("/").lower()
        if not re.fullmatch(r"[a-z0-9.\-_]+", slug):
            raise ValueError(
                "Invalid publication slug. Example: `/add_pub towards-data-science`"
            )
        return slug, f"https://medium.com/feed/{slug}"

    raise ValueError(f"Unsupported feed type: {feed_type}")


def clean_url(url: str) -> str:
    """Strip tracking query parameters like `source=...` from Medium URLs."""
    if not url:
        return url
    parsed = urlparse(url)
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.startswith("utm_") and k != "source"
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered), fragment=""))


def extract_excerpt(raw_html: str, max_chars: int = 220) -> str:
    """Convert HTML feed content into a short plain-text preview."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    # Remove tracking pixels and figure captions if they clutter the preview
    for tag in soup.find_all(["script", "style", "figcaption"]):
        tag.decompose()
    text = " ".join(soup.get_text(" ", strip=True).split())
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{truncated}…"


def format_published(entry: dict) -> str:
    """Format an RSS entry timestamp into a readable UTC string."""
    parsed_time = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_time:
        dt = datetime(*parsed_time[:6], tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    return str(entry.get("published") or "").strip()


def parse_feed(xml_text: str) -> list[MediumPost]:
    """Parse Medium RSS XML into a list of MediumPost objects (newest first)."""
    parsed = feedparser.parse(xml_text)
    posts: list[MediumPost] = []
    for entry in parsed.entries:
        raw_link = str(entry.get("link") or "").strip()
        link = clean_url(raw_link)
        post_id = str(entry.get("id") or link or entry.get("title") or "").strip()
        if not post_id or not link:
            continue

        title = " ".join(str(entry.get("title") or "Untitled").split())
        author = " ".join(str(entry.get("author") or "Unknown author").split())
        published = format_published(entry)

        raw_content = ""
        if entry.get("content"):
            raw_content = str(entry["content"][0].get("value") or "")
        if not raw_content:
            raw_content = str(entry.get("summary") or "")
        excerpt = extract_excerpt(raw_content)

        posts.append(
            MediumPost(
                post_id=post_id,
                title=title,
                link=link,
                author=author,
                published=published,
                excerpt=excerpt,
            )
        )
    return posts


async def fetch_feed(
    client: httpx.AsyncClient,
    feed_url: str,
    etag: str | None = None,
    last_modified: str | None = None,
) -> FetchResult:
    """Fetch and parse a Medium RSS feed with conditional HTTP caching."""
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    response = await client.get(feed_url, headers=headers, follow_redirects=True)
    if response.status_code == 304:
        return FetchResult(
            status="not_modified",
            posts=[],
            etag=response.headers.get("ETag") or etag,
            last_modified=response.headers.get("Last-Modified") or last_modified,
        )

    response.raise_for_status()
    posts = parse_feed(response.text)
    return FetchResult(
        status="ok",
        posts=posts,
        etag=response.headers.get("ETag"),
        last_modified=response.headers.get("Last-Modified"),
    )


def format_post_message(post: MediumPost, feed_type: str, target: str) -> str:
    """Format a MediumPost as safe Telegram HTML."""
    badge_map = {
        "tag": f"#{target}",
        "user": target,
        "pub": target,
    }
    badge = html.escape(badge_map.get(feed_type, target))
    title = html.escape(post.title)
    author = html.escape(post.author)
    link = html.escape(post.link, quote=True)

    lines = [
        f"<b>{title}</b>",
        f"By <i>{author}</i> · {badge}",
    ]
    if post.published:
        lines.append(f"Published: {html.escape(post.published)}")
    if post.excerpt:
        lines.append("")
        lines.append(html.escape(post.excerpt))
    lines.append("")
    lines.append(f'<a href="{link}">Read on Medium</a>')
    return "\n".join(lines)
