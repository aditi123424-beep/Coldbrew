"""One shared HTTP client for every source, so politeness and error handling
live in one place instead of being copied into five files.

Being a polite crawler:
  - identify ourselves honestly (but without personal details)
  - time out instead of hanging
  - when a site says "slow down" (HTTP 429) or has a hiccup (5xx), wait and retry
  - the caller (fetch loop) also caps how many requests run at once
"""

import threading
import time

import httpx

USER_AGENT = "Coldbrew/0.5 (personal job-search tracker; low volume)"
TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 4          # 1 try + 3 retries
BACKOFF_SECONDS = 2.0     # waits 2s, 4s, 8s between retries (exponential backoff)
MAX_WAIT_SECONDS = 60.0   # never sleep longer than this for one retry


class BoardNotFound(Exception):
    """The slug doesn't exist on this job board (HTTP 404)."""


_client: httpx.Client | None = None
_lock = threading.Lock()


def client() -> httpx.Client:
    """One client reused for every request: it keeps connections open
    (much faster than reconnecting) and is safe to share between threads."""
    global _client
    with _lock:
        if _client is None:
            _client = httpx.Client(
                timeout=TIMEOUT_SECONDS,
                headers={"User-Agent": USER_AGENT},
                follow_redirects=True,
            )
        return _client


def request(method: str, url: str, **kwargs) -> httpx.Response:
    """Send a request, retrying on 429/5xx and network blips. Raises
    BoardNotFound on 404 and httpx.HTTPStatusError on other failures."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client().request(method, url, **kwargs)
        except httpx.TransportError:
            # Connection reset, DNS hiccup, timeout: worth one more try.
            if attempt == MAX_ATTEMPTS:
                raise
            time.sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
            continue

        if response.status_code == 404:
            raise BoardNotFound(url)
        if response.status_code == 429 or response.status_code >= 500:
            if attempt == MAX_ATTEMPTS:
                response.raise_for_status()
            # Retry-After is the server saying how long to wait. Some send "0",
            # which would mean hammering them again instantly, so we always wait
            # at least our own growing backoff (2s, 4s, 8s).
            retry_after = response.headers.get("retry-after", "")
            backoff = BACKOFF_SECONDS * 2 ** (attempt - 1)
            wait = max(float(retry_after), backoff) if retry_after.isdigit() else backoff
            time.sleep(min(wait, MAX_WAIT_SECONDS))
            continue

        response.raise_for_status()
        return response
    raise RuntimeError("unreachable")


def get_json(url: str, **kwargs):
    return request("GET", url, **kwargs).json()


def get_text(url: str, **kwargs) -> str:
    return request("GET", url, **kwargs).text
