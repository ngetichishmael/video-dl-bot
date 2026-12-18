# hoard

Telegram bot that downloads public videos from links (YouTube, TikTok, Instagram, X/Twitter, Facebook, Reddit, Pinterest, Spotify tracks (audio matched via YouTube), and other [yt-dlp](https://github.com/yt-dlp/yt-dlp)-supported sites).

## Requirements

- Python 3.11+
- [FFmpeg](https://ffmpeg.org/) (`brew install ffmpeg`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

## Setup

```bash
cd hoard
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env and set BOT_TOKEN and ALLOWED_USER_IDS
```

## Run

```bash
source .venv/bin/activate
python -m bot
```

Send any supported video URL in chat. Commands: `/start`, `/help`, `/audio <url>`.

### History and notes

Every download is recorded in a local SQLite file (`data/hoard.db`, override with `HISTORY_DB`).

- Add a note when you download: `<url> #recipes spicy chicken`
- Reply to any video/audio Hoard sent with text to attach a note, or use `/note <text>` for the latest one
- `/history` lists the last 10, `/search <text or #tag>` finds by title, note, link or site
- `/get <id>` re-sends a past download instantly (via Telegram's stored file), `/delete <id>` removes an entry
- Each video has buttons: **Add note** (asks, then saves to that download), **Source** (opens the original link), **Remove from history**
- Sending a link you've already downloaded re-sends it from cache instead of downloading again

### Phone app

With `API_TOKEN` set, Hoard keeps a copy of each photo and video (up to `MEDIA_MAX_GB`, oldest dropped first) and serves them to the Status Saver Android app on `API_HOST:API_PORT`. Put an HTTPS reverse proxy in front of it; don't expose the port directly. The app gets the full-size video even when Telegram got a shrunken copy. Videos too large for Telegram are kept for the app only, tagged `#large`; raise `MAX_FILE_SIZE_MB` to allow bigger ones. At startup the bot also fetches earlier videos back from Telegram, or from their link when they are over its 20 MB limit. Removing a download from history deletes its copy.

## Notes

- Private bot: only user IDs listed in `ALLOWED_USER_IDS` get a response; everyone else is ignored (and logged).
- Public media by default; does not bypass private accounts or DRM.
- Some sites hide posts from logged-out visitors: TikTok "sensitive" videos (often harmless ones), YouTube age-restricted videos, Instagram/X/Facebook login walls. To download those, give the bot logins for every site you need (throwaway accounts recommended):
  - `COOKIES_FILE=data/cookies.txt`: a Netscape-format file exported from a logged-in browser (e.g. the "Get cookies.txt LOCALLY" extension). Export while logged in to all the sites you want into one file. Cookies expire, so re-export when downloads start failing again.
  - `COOKIES_FROM_BROWSER=firefox` (or `chrome`, `safari`, `brave`, `edge`): reads cookies live from a browser on the same machine, so they stay fresh. Chrome on macOS will ask for Keychain access; Firefox doesn't.
  - Cookies apply to every link, but each site only receives its own.
- Telegram's cloud Bot API caps uploads at ~50MB. Sources up to `MAX_FILE_SIZE_MB` (default 100) are downloaded and re-encoded to fit; keeping originals above 50MB needs a local Bot API server.
