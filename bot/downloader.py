from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yt_dlp

from bot.reddit import RedditPost, is_reddit_url, open_url, resolve_post

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# Soft hints for user-facing messages; yt-dlp decides actual support.
KNOWN_HOST_HINTS = (
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "fb.watch",
    "reddit.com",
    "v.redd.it",
    "vimeo.com",
    "twitch.tv",
    "streamable.com",
    "pinterest.com",
    "pin.it",
)

# These sites identify a post by its path alone.
PATH_ONLY_SITES = ("x.com", "twitter.com", "tiktok.com", "reddit.com", "redd.it")
SI_SITES = ("youtube.com", "youtu.be", "spotify.com", "spotify.link")
TRACKING_PARAMS = frozenset({"fbclid", "gclid", "igsh", "igshid", "avpt", "mibextid"})

# Telegram's cloud Bot API rejects uploads above ~50 MB; larger files are re-encoded.
TELEGRAM_UPLOAD_LIMIT = 49 * 1024 * 1024
SHRINK_TARGET = 45 * 1024 * 1024
# Above this, shrinking is slow and looks poor, so a kept original is enough.
SHRINK_SOURCE_LIMIT = 100 * 1024 * 1024
AUDIO_BITRATE_KBPS = 128

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav"}
MAX_IMAGES = 30
# Telegram rejects photos over 10 MB or with width + height above 10000.
TELEGRAM_PHOTO_LIMIT = 10 * 1000 * 1000
PHOTO_MAX_SIDE = 4096


@dataclass(frozen=True, slots=True)
class DownloadResult:
    path: Path
    title: str | None
    webpage_url: str | None
    media_type: Literal["video", "audio", "images"]
    audio_path: Path | None = None
    images: tuple[Path, ...] = ()
    # The full-size video, when path is a shrunken copy of it.
    original: Path | None = None
    too_large: bool = False

    @property
    def full_size(self) -> tuple[Path, ...]:
        return self.images or (self.original or self.path,)


LOGIN_HINTS = (
    "log in for access",
    "comfortable for some audiences",
    "login required",
    "sign in to confirm your age",
    "age-restricted",
    "inappropriate for some users",
    "use --cookies",
    "requires authentication",
)


# The site turned the server away; the post itself may be fine.
REFUSED = re.compile(
    r"HTTP Error (403|429)|'(403|429) |not a bot|rate.?limit", re.IGNORECASE
)
# gallery-dl gives a bare reason for posts X hides, e.g. 'Unavailable'.
X_HIDDEN = re.compile(r"\[twitter\]\[error\] '\w+'")
SITE_NAMES = {
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "x.com": "X",
    "twitter.com": "X",
    "instagram.com": "Instagram",
    "tiktok.com": "TikTok",
    "facebook.com": "Facebook",
    "reddit.com": "Reddit",
}


class DownloadError(Exception):
    """Raised when media cannot be downloaded or is too large."""


def extract_urls(text: str) -> list[str]:
    urls = URL_PATTERN.findall(text or "")
    # Strip common trailing punctuation from chat messages.
    cleaned: list[str] = []
    for url in urls:
        cleaned.append(url.rstrip(").,]}>\"'"))
    return cleaned


def _on_site(url: str, sites: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in sites)


def _refused_text(url: str) -> str:
    name = next((n for s, n in SITE_NAMES.items() if _on_site(url, (s,))), "That site")
    return (
        f"{name} is refusing the server right now. "
        "The link may be fine, so try again later."
    )


def clean_url(url: str) -> str:
    """Drop share tracking, so the same post always has the same link."""
    parts = urlparse(url)
    if _on_site(url, PATH_ONLY_SITES):
        return parts._replace(query="", fragment="").geturl()

    drop = TRACKING_PARAMS
    if _on_site(url, SI_SITES):
        drop = drop | {"si"}
    kept = [
        p
        for p in parts.query.split("&")
        if (name := p.split("=")[0].lower()) not in drop
        and not name.startswith("utm_")
    ]
    return parts._replace(query="&".join(kept)).geturl()


def looks_like_media_url(url: str) -> bool:
    lower = url.lower()
    return any(host in lower for host in KNOWN_HOST_HINTS) or lower.startswith(
        ("http://", "https://")
    )


def _build_options(
    *,
    outtmpl: str,
    audio_only: bool,
    max_filesize: int | None,
    proxy: str | None = None,
    cookies: Path | None = None,
    cookies_browser: str | None = None,
    prefer_combined: bool = False,
) -> dict:
    options: dict = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "restrictfilenames": True,
        "retries": 3,
        "fragment_retries": 3,
    }

    if max_filesize is not None:
        options["max_filesize"] = max_filesize

    if proxy:
        options["proxy"] = proxy

    if cookies:
        options["cookiefile"] = str(cookies)
    if cookies_browser:
        options["cookiesfrombrowser"] = (cookies_browser,)

    if audio_only:
        options.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )
    else:
        options.update(
            {
                "format": "b/bv*+ba" if prefer_combined else "bv*+ba/b",
                # Prefer the best format that already fits Telegram, so most
                # downloads skip the re-encode entirely.
                "format_sort": ["size:44M"],
                "merge_output_format": "mp4",
            }
        )

    return options


def _resolve_downloaded_path(info: dict, ydl: yt_dlp.YoutubeDL) -> Path:
    requested = info.get("requested_downloads") or []
    if requested:
        filepath = requested[0].get("filepath")
        if filepath and os.path.exists(filepath):
            return Path(filepath)

    prepared = Path(ydl.prepare_filename(info))
    if prepared.exists():
        return prepared

    # Audio post-process often rewrites extension to .mp3
    mp3 = prepared.with_suffix(".mp3")
    if mp3.exists():
        return mp3

    mp4 = prepared.with_suffix(".mp4")
    if mp4.exists():
        return mp4

    raise DownloadError("Download finished but the media file was not found.")


def _probe_duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1", str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()
        return float(out)
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _target_height(video_kbps: float) -> int:
    """Lower resolutions look better than starved high ones at small bitrates."""
    for min_kbps, height in ((2500, 1080), (1200, 720), (600, 480), (300, 360)):
        if video_kbps >= min_kbps:
            return height
    return 240


def _shrink_to_fit(path: Path, *, audio: bool) -> Path:
    """Re-encode media that is over Telegram's upload limit so it fits."""
    if path.stat().st_size <= TELEGRAM_UPLOAD_LIMIT:
        return path

    duration = _probe_duration(path)
    if not duration or duration <= 0:
        raise DownloadError("That file is too large to send and could not be shrunk.")

    total_kbps = SHRINK_TARGET * 8 / duration / 1000
    out = path.with_name(path.stem + "-small" + (".mp3" if audio else ".mp4"))
    passlog = path.with_name(path.stem + "-pass")

    for factor in (0.95, 0.85):
        budget = total_kbps * factor
        if audio:
            if budget < 32:
                break
            passes = [["-vn", "-c:a", "libmp3lame", "-b:a", f"{int(min(budget, 192))}k", str(out)]]
        else:
            video_kbps = budget - AUDIO_BITRATE_KBPS
            if video_kbps < 150:
                break
            video_args = [
                "-vf", f"scale=-2:min(ih\\,{_target_height(video_kbps)})",
                "-c:v", "libx264", "-preset", "veryfast",
                "-b:v", f"{int(video_kbps)}k",
                "-maxrate", f"{int(video_kbps * 1.4)}k",
                "-bufsize", f"{int(video_kbps * 2)}k",
                "-pix_fmt", "yuv420p", "-passlogfile", str(passlog),
            ]
            passes = [
                [*video_args, "-pass", "1", "-an", "-f", "null", os.devnull],
                [
                    *video_args, "-pass", "2", "-movflags", "+faststart",
                    "-c:a", "aac", "-b:a", f"{AUDIO_BITRATE_KBPS}k", str(out),
                ],
            ]
        try:
            for args in passes:
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), *args],
                    check=True,
                    timeout=900,
                )
        except (subprocess.SubprocessError, OSError):
            out.unlink(missing_ok=True)
            raise DownloadError(
                "That file is too large to send and could not be shrunk."
            ) from None
        if out.exists() and 0 < out.stat().st_size <= TELEGRAM_UPLOAD_LIMIT:
            return out

    out.unlink(missing_ok=True)
    raise DownloadError(
        "That file is too long to shrink under Telegram's 50 MB upload limit."
    )


def _extract_audio(video: Path, max_filesize: int | None) -> Path | None:
    out = video.with_suffix(".mp3")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
                "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out),
            ],
            check=True,
            timeout=300,
        )
    except (subprocess.SubprocessError, OSError):
        out.unlink(missing_ok=True)
        return None

    if not out.exists() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        return None
    if max_filesize is not None and out.stat().st_size > max_filesize:
        out.unlink(missing_ok=True)
        return None
    return out


def _download_images(
    url: str, temp_dir: str, proxy: str | None = None,
    cookies: Path | None = None,
    cookies_browser: str | None = None,
) -> tuple[Path, ...]:
    """Fetch photo posts (e.g. TikTok slideshows) with gallery-dl."""
    image_dir = Path(temp_dir) / "images"
    command = [sys.executable, "-m", "gallery_dl", "-q", "-D", str(image_dir)]
    if proxy:
        command += ["--proxy", proxy]
    if cookies:
        command += ["--cookies", str(cookies)]
    if cookies_browser:
        command += ["--cookies-from-browser", cookies_browser]
    try:
        subprocess.run(
            [*command, url],
            check=True,
            capture_output=True,
            timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        reason = exc.stderr.decode("utf-8", errors="replace").strip()
        logger.warning("No photos from %s: %s", url, reason[-300:])
        if X_HIDDEN.search(reason):
            raise DownloadError(
                "X doesn't show this post to the bot. It may be private, "
                "limited to logged-in accounts, or deleted. "
                + (
                    "The saved login can't see it either."
                    if cookies or cookies_browser
                    else "If you can open it, the bot needs an X login: "
                    "set COOKIES_FILE."
                )
            ) from exc
        if _on_site(url, ("x.com", "twitter.com")) and REFUSED.search(reason):
            raise DownloadError(_refused_text(url)) from exc
        return ()
    except (subprocess.SubprocessError, OSError):
        return ()

    if not image_dir.is_dir():
        return ()
    images = sorted(
        p
        for p in image_dir.iterdir()
        if p.suffix.lower() in IMAGE_EXTENSIONS and p.stat().st_size > 0
    )
    return tuple(images[:MAX_IMAGES])


def _fit_photo(path: Path) -> Path:
    try:
        size = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.strip()
        width, height = (int(n) for n in size.split(",")[:2])
        if path.stat().st_size <= TELEGRAM_PHOTO_LIMIT and width + height <= 10000:
            return path

        out = path.with_name(path.stem + "-small.jpg")
        side = PHOTO_MAX_SIDE
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-vf",
                f"scale=min(iw\\,{side}):min(ih\\,{side}):force_original_aspect_ratio=decrease",
                "-frames:v", "1", "-q:v", "3", str(out),
            ],
            check=True,
            timeout=120,
        )
    except (subprocess.SubprocessError, OSError, ValueError):
        raise DownloadError("One of that post's photos could not be read.") from None
    path.unlink()
    return out


def _read_url(url: str, proxy: str | None, max_filesize: int | None) -> bytes:
    with open_url(url, proxy) as response:
        return response.read(max_filesize + 1 if max_filesize else None)


def _download_reddit_images(
    post: RedditPost, temp_dir: str, proxy: str | None, max_filesize: int | None
) -> tuple[Path, ...]:
    image_dir = Path(temp_dir) / "images"
    image_dir.mkdir()
    images = []
    for n, url in enumerate(post.images[:MAX_IMAGES], 1):
        path = image_dir / f"{n:02}{Path(urlparse(url).path).suffix.lower()}"
        try:
            try:
                data = _read_url(url, proxy, max_filesize)
            except OSError:
                # Some photo sites refuse bots; Reddit keeps its own copy.
                if not post.image_copy:
                    raise
                data = _read_url(post.image_copy, proxy, max_filesize)
        except OSError as exc:
            raise DownloadError("Could not download that post's photos.") from exc
        if max_filesize and len(data) > max_filesize:
            raise DownloadError("That file is larger than the configured size limit.")
        path.write_bytes(data)
        images.append(_fit_photo(path))
    return tuple(images)


def _download_with_ytdlp(
    url: str,
    temp_dir: str,
    *,
    audio_only: bool,
    max_filesize: int | None,
    proxy: str | None = None,
    cookies: Path | None = None,
    cookies_browser: str | None = None,
) -> tuple[Path, dict]:
    outtmpl = str(Path(temp_dir) / "%(id)s.%(ext)s")
    options = _build_options(
        outtmpl=outtmpl,
        audio_only=audio_only,
        max_filesize=max_filesize,
        proxy=proxy,
        cookies=cookies,
        cookies_browser=cookies_browser,
        # Instagram's separate streams are VP9, which some phones can't play;
        # its combined files are H.264.
        prefer_combined=_on_site(url, ("instagram.com",)),
    )

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=True)
            if info is None:
                raise DownloadError("No media information returned for that URL.")

            # Playlists are disabled, but some extractors still nest entries.
            if "entries" in info:
                entries = [e for e in info["entries"] if e]
                if not entries:
                    raise DownloadError("No downloadable media found at that URL.")
                info = entries[0]

            path = _resolve_downloaded_path(info, ydl)
    except DownloadError:
        raise
    except yt_dlp.utils.DownloadError as exc:
        message = str(exc)
        if "File is larger than max-filesize" in message:
            raise DownloadError(
                "That file is larger than the configured size limit."
            ) from exc
        if "No video could be found in this tweet" in message:
            raise DownloadError(
                "I couldn't find a video or photos in that post."
            ) from exc
        if REFUSED.search(message):
            raise DownloadError(_refused_text(url)) from exc
        if any(hint in message.lower() for hint in LOGIN_HINTS):
            raise DownloadError(
                "That site only shows this post to logged-in accounts "
                "(often an age or sensitive-content flag). "
                + (
                    "The saved login was refused; the cookies may have expired."
                    if cookies or cookies_browser
                    else "Set COOKIES_FILE or COOKIES_FROM_BROWSER to download it."
                )
            ) from exc
        raise DownloadError(
            "Could not download that link. It may be private, geo-blocked, "
            "or unsupported."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - surface as user-facing download failure
        raise DownloadError(f"Unexpected download failure: {exc}") from exc

    if not path.exists() or path.stat().st_size == 0:
        raise DownloadError("Downloaded file is empty or missing.")

    if max_filesize is not None and path.stat().st_size > max_filesize:
        path.unlink(missing_ok=True)
        raise DownloadError("That file is larger than the configured size limit.")

    return path, info


def download_media(
    url: str,
    *,
    audio_only: bool = False,
    max_filesize: int | None = None,
    proxy: str | None = None,
    cookies: Path | None = None,
    cookies_browser: str | None = None,
    keep_large: bool = False,
) -> DownloadResult:
    """With keep_large, a video Telegram can't take is returned as too_large."""
    # Reddit's own API, which yt-dlp uses, needs a login.
    reddit = resolve_post(url, proxy) if is_reddit_url(url) else None
    if reddit and reddit.images and audio_only:
        raise DownloadError("That post only has photos, so there is no audio.")
    temp_dir = tempfile.mkdtemp(prefix="hoard-")

    try:
        if reddit and reddit.images:
            images = _download_reddit_images(
                reddit, temp_dir, proxy, max_filesize
            )
            return DownloadResult(
                path=images[0],
                title=reddit.title,
                webpage_url=url,
                media_type="images",
                images=images,
            )

        try:
            path, info = _download_with_ytdlp(
                reddit.video if reddit else url,
                temp_dir,
                audio_only=audio_only,
                max_filesize=max_filesize,
                proxy=proxy,
                cookies=cookies,
                cookies_browser=cookies_browser,
            )
        except DownloadError:
            images = () if audio_only else _download_images(url, temp_dir, proxy, cookies, cookies_browser)
            if not images:
                raise
            return DownloadResult(
                path=images[0],
                title=None,
                webpage_url=url,
                media_type="images",
                images=images,
            )

        title = info.get("title")
        webpage_url = info.get("webpage_url") or url
        if reddit:
            title, webpage_url = reddit.title, url

        # Photo slideshows come back from yt-dlp as audio only.
        if not audio_only and path.suffix.lower() in AUDIO_EXTENSIONS:
            images = _download_images(url, temp_dir, proxy, cookies, cookies_browser)
            if images:
                return DownloadResult(
                    path=images[0],
                    title=title,
                    webpage_url=webpage_url,
                    media_type="images",
                    audio_path=path,
                    images=images,
                )

        original = path
        too_large = DownloadResult(
            path=path,
            title=title,
            webpage_url=webpage_url,
            media_type="video",
            too_large=True,
        )
        keep_large = keep_large and not audio_only
        if keep_large and path.stat().st_size > SHRINK_SOURCE_LIMIT:
            return too_large
        try:
            path = _shrink_to_fit(path, audio=audio_only)
        except DownloadError:
            if keep_large:
                return too_large
            raise
        return DownloadResult(
            path=path,
            title=title,
            webpage_url=webpage_url,
            media_type="audio" if audio_only else "video",
            audio_path=None
            if audio_only
            else _extract_audio(path, TELEGRAM_UPLOAD_LIMIT),
            original=original,
        )
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def cleanup_download(result: DownloadResult | None) -> None:
    if result is None:
        return

    parent = result.path.parent
    if parent.name == "images":
        parent = parent.parent
    if parent.name.startswith("hoard-"):
        shutil.rmtree(parent, ignore_errors=True)
