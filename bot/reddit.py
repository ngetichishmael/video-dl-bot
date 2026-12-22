from __future__ import annotations

import html
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

# Reddit refuses requests that pretend to be a browser from a server.
USER_AGENT = "hoard-video-bot/1.0"
POST_ID = re.compile(
    r"(?:/(?:comments|gallery)/|//redd\.it/)([a-z0-9]+)", re.IGNORECASE
)
SUBREDDIT = re.compile(r"/r/(\w+)/")
TITLE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.DOTALL)
GALLERY_IMAGE = re.compile(
    r"https://preview\.redd\.it/(?:[^\s\"'/?]*-v0-)?(\w+)\.(jpg|jpeg|png|webp)\?"
)
IMAGE_COPY = re.compile(
    r"https://(?:external-)?preview\.redd\.it/[^\s\"'<>,]*[?&]width=(\d+)[^\s\"'<>,]*"
)
IMAGE_PATH = re.compile(r"\.(jpg|jpeg|png|webp)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class RedditPost:
    title: str | None
    video: str | None = None
    images: tuple[str, ...] = ()
    # Reddit's own smaller copy of a single photo.
    image_copy: str | None = None


def is_reddit_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("reddit.com", "redd.it") or host.endswith(".reddit.com")


def open_url(url: str, proxy: str | None):
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return opener.open(request, timeout=15)


def _final_url(url: str, proxy: str | None) -> str:
    try:
        with open_url(url, proxy) as response:
            return response.geturl()
    except urllib.error.HTTPError as exc:
        # The redirect was followed even if the post page itself is refused.
        return exc.geturl()


def resolve_post(url: str, proxy: str | None = None) -> RedditPost | None:
    """Find a post's video or photos on its embed page, which needs no login."""
    try:
        if not POST_ID.search(url):
            # Share links (/r/<name>/s/<code>) redirect to the post.
            url = _final_url(url, proxy)
        match = POST_ID.search(url)
        if not match:
            return None

        # The page needs a subreddit in its address, but any real one works.
        subreddit = SUBREDDIT.search(url)
        name = subreddit.group(1) if subreddit else "pics"
        embed = f"https://embed.reddit.com/r/{name}/comments/{match.group(1)}/"
        with open_url(embed, proxy) as response:
            page = html.unescape(response.read().decode("utf-8", errors="replace"))

        start = page.find(f'{{"id":"t3_{match.group(1).lower()}"')
        if start < 0:
            return None
        post, _ = json.JSONDecoder().raw_decode(page, start)
    except (OSError, ValueError):
        return None

    link, kind = post.get("url") or "", post.get("type")
    heading = TITLE.search(page)
    title = heading.group(1).strip() if heading else None

    if link.startswith("https://v.redd.it/"):
        return RedditPost(title, video=f"{link.rstrip('/')}/DASHPlaylist.mpd")
    if kind == "gallery":
        # The page shows previews; the originals share their IDs.
        found = dict.fromkeys(GALLERY_IMAGE.findall(page))
        images = tuple(f"https://i.redd.it/{i}.{ext}" for i, ext in found)
        return RedditPost(title, images=images) if images else None
    if kind == "image" and IMAGE_PATH.search(urlparse(link).path):
        copies = {int(m.group(1)): m.group(0) for m in IMAGE_COPY.finditer(page)}
        copy = copies[max(copies)] if copies else None
        return RedditPost(title, images=(link,), image_copy=copy)
    return None
