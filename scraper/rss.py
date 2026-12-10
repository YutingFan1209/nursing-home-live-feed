"""
RSS feed scraper.
Fetches and parses RSS feeds, returns new articles not yet in DB.
"""

import re
import time
import logging
import threading
from datetime import datetime, timezone, timedelta
from typing import Optional
import feedparser
import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from config import get_config
from pipeline.run_health import health

logger = logging.getLogger(__name__)
config = get_config()

HEADERS = {
    "User-Agent": (
        "NursingHomeAcquisitionTracker/1.0 "
        "(health policy research; contact: research@yourorg.org)"
    )
}


def _http_get(url: str, timeout: int):
    """
    requests.get, retried with a Chrome-impersonating client on 403.

    McKnight's sits behind Cloudflare bot protection that 403s every plain
    HTTP client -- feed, homepage and articles, whatever the User-Agent --
    because it fingerprints the TLS handshake, not the headers. Its feed had
    never stored an article (found 2026-09-28). curl_cffi mimics a real
    Chrome handshake and gets through.
    """
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    if resp.status_code == 403:
        from curl_cffi import requests as cffi_requests
        logger.info(f"403 from {url}, retrying with browser impersonation")
        resp = cffi_requests.get(url, impersonate="chrome", timeout=timeout)
    resp.raise_for_status()
    return resp


def unwrap_google_redirect(url: str) -> str:
    """Google Alerts feed links are https://www.google.com/url?...&url=<real
    article>&...; fetching the wrapper never yields the article (all 51
    alert-feed articles from 2026-09 failed with "No article text"), and
    the wrapped URL also defeats URL dedup against the Gmail alert copy."""
    from urllib.parse import urlparse, parse_qs
    parsed = urlparse(url)
    if parsed.netloc.endswith("google.com") and parsed.path == "/url":
        target = parse_qs(parsed.query).get("url") or parse_qs(parsed.query).get("q")
        if target:
            return target[0]
    return url


def _strip_tags(text: str) -> str:
    import re
    import html
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


CATCH_UP_MAX_DAYS = 60     # furthest back a catch-up read goes
CATCH_UP_MAX_PAGES = 15


def fetch_feed(url: str, since: Optional[datetime] = None) -> list[dict]:
    """since: when this feed was last read. A feed lists only its latest
    items (~10), and runs aren't daily, so stories published between runs
    scrolled past unread: 80 Skilled Nursing News deal stories in a year
    (found 2026-11-30). Reads back to `since` (at most 60 days), paging a
    WordPress feed's older pages (?paged=N) when the first doesn't reach it."""
    default_cutoff = datetime.now(timezone.utc) - timedelta(days=config.max_article_age_days)
    cutoff = default_cutoff
    if since is not None:
        since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
        cutoff = min(default_cutoff, max(since - timedelta(days=1),
                                         datetime.now(timezone.utc) - timedelta(days=CATCH_UP_MAX_DAYS)))
    articles = _fetch_feed_page(url, cutoff)
    pageable = url.rstrip("/").endswith("/feed") and "google.com" not in url
    page = 2
    while pageable and cutoff < default_cutoff and page <= CATCH_UP_MAX_PAGES and _oldest_seen.get(url, cutoff) > cutoff:
        before = _oldest_seen.get(url)
        articles += _fetch_feed_page(f"{url}?paged={page}", cutoff, key=url)
        if _oldest_seen.get(url) == before:      # empty or missing page: the feed ends here
            break
        page += 1
    _oldest_seen.pop(url, None)
    logger.info(f"Found {len(articles)} acquisition-related articles in {url}"
                + (f" (read back to {cutoff:%Y-%m-%d}, {page - 1} page(s))" if cutoff < default_cutoff else ""))
    return articles


# url -> oldest entry date seen on the pages read so far
_oldest_seen: dict[str, datetime] = {}


def _fetch_feed_page(url: str, cutoff: datetime, key: Optional[str] = None) -> list[dict]:
    key = key or url
    logger.info(f"Fetching RSS feed: {url}")
    # Fetch with requests, not feedparser's own urllib fetch: urllib uses the
    # interpreter's CA store, which this Python install doesn't have, so every
    # direct feed failed CERTIFICATE_VERIFY_FAILED and feedparser swallowed it
    # as an empty feed (found 2026-09-23 -- no direct-feed article had ever
    # been stored; all news was arriving via Gmail alerts). requests uses certifi.
    try:
        resp = _http_get(url, timeout=30)
        feed = feedparser.parse(resp.content)
    except Exception as e:
        logger.error(f"Failed to fetch feed {url}: {e}")
        if key == url:   # an older page missing is the feed's end, not a failure
            health.source_failed(f"RSS feed {url}", e)
        return []
    if feed.bozo and not feed.entries:
        logger.error(f"Feed {url} returned no entries: {feed.get('bozo_exception')}")
        if key == url:   # an older page missing is the feed's end, not a failure
            health.source_failed(f"RSS feed {url}", feed.get("bozo_exception"))
        return []

    articles = []
    for entry in feed.entries:
        try:
            published_at = _parse_date(entry)
            if published_at and (key not in _oldest_seen or published_at < _oldest_seen[key]):
                _oldest_seen[key] = published_at
            if published_at and published_at < cutoff:
                continue
            article_url = unwrap_google_redirect(entry.get("link", "").strip())
            if not article_url:
                continue
            # Google Alerts titles carry <b> highlighting
            title = _strip_tags(entry.get("title", ""))
            summary = _strip_tags(entry.get("summary", ""))
            # Skip keyword filter for Google Alerts — Google already matched relevance
            is_google_alert = 'google.com/alerts' in url
            if not is_google_alert and not _is_acquisition_related(title + " " + summary):
                continue
            # Broad real-estate feeds (mostly offices, retail, new builds):
            # keep only items that also name a care setting in scope
            if any(d in url for d in BROAD_FEEDS) and not CARE_WORDS.search(title + " " + summary):
                continue
            articles.append({
                "url": article_url,
                "title": title,
                "published_at": published_at,
                "raw_text": None,
            })
        except Exception as e:
            logger.warning(f"Skipping entry in {url}: {e}")
            continue

    return articles


# main.py fetches articles from 8 threads at once. trafilatura shares one
# lxml HTML parser across calls, and parsing from several threads at once
# corrupts memory: the process dies with SIGABRT in lxml's _fixHtmlDictNames
# (crash 2026-09-23, the first run with enough articles to overlap). Downloads
# stay parallel; only the lxml parsing is serialized.
_LXML_LOCK = threading.Lock()


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    reraise=False,
)
def fetch_article_text(url: str) -> Optional[str]:
    return fetch_article(url)[0]


_SNIPPET_TITLE = re.compile(r"^([a-z]|\d+ [a-z])|\.\.\.$|…$")


def _slug_words(url: str) -> set:
    return set(re.findall(r"[a-z]{4,}", (url or "").rstrip("/").rsplit("/", 1)[-1].lower()))


def looks_like_snippet(title: str, url: str = "") -> bool:
    """Google Alert emails carry a text fragment, not the headline
    ("buyouts and ...", "the Ohio market, a press release noted"), and
    often a line that isn't this article's at all: "Charlotte-area nursing
    homes, bringing operations to 32 locations with more" on a story whose
    URL is temperature-check-financing-is-top-factor... (audit 2026-10-21).
    So a title sharing under a third of the URL slug's words counts too."""
    title = (title or "").strip()
    if not title or title == url or title.startswith("http") or _SNIPPET_TITLE.search(title):
        return True
    slug = _slug_words(url)
    return len(slug) >= 3 and len(slug & set(re.findall(r"[a-z]{4,}", title.lower()))) < len(slug) / 3


def _page_title(html: str) -> Optional[str]:
    try:
        import trafilatura
        with _LXML_LOCK:
            meta = trafilatura.extract_metadata(html)
        title = (meta.title if meta else "") or ""
        return title.strip() or None
    except Exception:
        return None


def fetch_article(url: str) -> tuple[Optional[str], Optional[str]]:
    """
    Fetch and parse full article text from URL, plus the page's headline.
    Uses trafilatura (actively maintained) instead of newspaper3k (abandoned).
    Falls back to requests + BeautifulSoup if trafilatura returns nothing.
    """
    title = None
    try:
        import trafilatura
        time.sleep(config.request_delay)
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            # trafilatura's own fetch fails on bot-protected sites (403)
            downloaded = _http_get(url, timeout=config.request_timeout).text
        if downloaded:
            title = _page_title(downloaded)
            with _LXML_LOCK:
                text = trafilatura.extract(downloaded, include_comments=False, include_tables=False)
            if text and len(text.split()) >= 50:
                return text.strip(), title
    except ImportError as e:
        # was a silent `pass` -- trafilatura was broken this way for months
        # (missing lxml_html_clean) without anyone noticing
        logger.warning(f"trafilatura unavailable ({e}), using BS4 fallback")
    except Exception as e:
        logger.warning(f"trafilatura failed for {url}: {e}")

    # Fallback: requests + BeautifulSoup
    try:
        time.sleep(config.request_delay)
        resp = _http_get(url, timeout=config.request_timeout)
        title = title or _page_title(resp.text)
        from bs4 import BeautifulSoup
        with _LXML_LOCK:
            soup = BeautifulSoup(resp.text, "lxml")
            # Remove nav, footer, scripts
            for tag in soup(["nav", "footer", "script", "style", "aside"]):
                tag.decompose()
            text = soup.get_text(separator="\n", strip=True)
        return (text[:config.article_max_chars] if text else None), title
    except Exception as e:
        logger.warning(f"Fallback fetch failed for {url}: {e}")
        return None, title


def _parse_date(entry) -> Optional[datetime]:
    """Extract published date from feed entry."""
    for field in ("published_parsed", "updated_parsed", "created_parsed"):
        val = getattr(entry, field, None)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                continue
    return None


# Keywords that suggest an article is about acquisitions/ownership changes
ACQUISITION_KEYWORDS = [
    "acqui", "purchas", "sold", "sale", "deal", "transaction",
    "portfolio", "operator", "ownership", "financ", "invest",
    "buys", "buyer", "seller", "closes", "closing",
]

# France Media trade sites carrying brokers' sale releases (added 2026-11-25);
# their feeds cover all real estate, so they also need a care word
BROAD_FEEDS = ("seniorshousingbusiness.com", "rebusinessonline.com")
CARE_WORDS = re.compile(r"nursing|skilled|\bsnf|assisted living|memory care|post-acute|post acute|"
                        r"hospice|rehab|care center|long-term care|ccrc|life plan|home health|home care|"
                        r"physical therap|occupational therap|outpatient", re.I)

def _is_acquisition_related(text: str) -> bool:
    """Heuristic filter — only process articles about acquisitions."""
    text_lower = text.lower()
    return any(kw in text_lower for kw in ACQUISITION_KEYWORDS)
