from __future__ import annotations

import html
import re
import urllib.error
import urllib.request
from urllib.parse import urlparse

# Reddit refuses requests that pretend to be a browser from a server.
USER_AGENT = "hoard-video-bot/1.0"
POST_PATH = re.compile(r"/comments/([a-z0-9]+)", re.IGNORECASE)
TITLE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.DOTALL)


def is_reddit_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "reddit.com" or host.endswith(".reddit.com")


def _open(url: str, proxy: str | None):
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return opener.open(request, timeout=15)


def _final_url(url: str, proxy: str | None) -> str:
    try:
        with _open(url, proxy) as response:
            return response.geturl()
    except urllib.error.HTTPError as exc:
        # The redirect was followed even if the post page itself is refused.
        return exc.geturl()


def resolve_video(url: str, proxy: str | None = None) -> tuple[str, str | None] | None:
    """Find a post's video and title on its embed page, which needs no login."""
    try:
        if not POST_PATH.search(url):
            # Share links (/r/<name>/s/<code>) redirect to the post.
            url = _final_url(url, proxy)
        match = POST_PATH.search(url)
        if not match:
            return None

        path = urlparse(url).path
        with _open(f"https://embed.reddit.com{path}", proxy) as response:
            page = html.unescape(response.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return None

    video = re.search(
        rf'"id":"t3_{match.group(1)}","url":"https://v\.redd\.it/(\w+)', page, re.IGNORECASE
    )
    if not video:
        return None
    title = TITLE.search(page)
    return (
        f"https://v.redd.it/{video.group(1)}/DASHPlaylist.mpd",
        title.group(1).strip() if title else None,
    )
