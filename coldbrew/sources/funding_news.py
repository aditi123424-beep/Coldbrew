"""Funding news from RSS feeds (Phase 9).

RSS is a list of a site's latest articles, published at a fixed address in a
standard XML format. Reading it is free and needs no account: we just check
the list for links we haven't seen.

We download with our own HTTP client (polite user agent, timeouts, retries)
and hand the bytes to feedparser, which smooths over the many small ways real
feeds differ (date formats, missing fields, RSS vs Atom).
Docs: https://feedparser.readthedocs.io/

Which feeds to read lives in config.yaml (signals.funding.feeds).
"""

from datetime import datetime, timezone

import feedparser

from coldbrew.models import Signal
from coldbrew.sources import http
from coldbrew.text import html_to_text


class FeedUnreadable(Exception):
    """The address answered, but not with a feed we can read."""


def parse_feed(content: bytes, feed_name: str) -> list[Signal]:
    """Feed XML -> Signals. Kept separate from the download so tests can feed it
    a saved sample instead of the internet."""
    feed = feedparser.parse(content)
    # bozo = "this wasn't perfectly valid XML". feedparser still recovers what it
    # can, so only give up if it found no articles at all. version is empty when
    # it isn't a feed at all, e.g. a blocked site's "Access denied" web page.
    if not feed.entries and (feed.bozo or not feed.version):
        raise FeedUnreadable(f"{feed_name}: not a readable feed ({feed.get('bozo_exception') or 'no articles found'})")

    signals = []
    for entry in feed.entries:
        link, title = entry.get("link"), entry.get("title")
        if not link or not title:
            continue
        # feedparser converts every date format into one UTC time tuple for us.
        parsed = entry.get("published_parsed") or entry.get("updated_parsed")
        published = datetime(*parsed[:6], tzinfo=timezone.utc) if parsed else None
        signals.append(Signal(
            kind="funding",
            source=feed_name,
            url=link,
            headline=html_to_text(title),
            # The short summary only. We don't scrape the full article: the
            # headline and summary say who raised what, which is all we need.
            text=html_to_text(entry.get("summary", "")),
            published_at=published,
        ))
    return signals


def fetch_feed(name: str, url: str) -> list[Signal]:
    return parse_feed(http.request("GET", url).content, name)
