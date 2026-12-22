from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LinkPreviewOptions,
    Message,
)

from bot.downloader import (
    URL_PATTERN,
    DownloadError,
    clean_url,
    cleanup_download,
    download_media,
    extract_urls,
)
from bot.spotify import is_spotify_url, resolve_track
from bot.store import Download, Store

if TYPE_CHECKING:
    from pathlib import Path

    from bot.config import Settings
    from bot.library import Library

logger = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

HELP_TEXT = (
    "Send a public video link and I'll download it.\n\n"
    "Works with YouTube, TikTok, Instagram, X/Twitter, Facebook, Reddit, Pinterest, "
    "Spotify tracks, and other sites supported by yt-dlp.\n\n"
    "Label things so you can find them later:\n"
    "- Add text after the link: <url> #recipes spicy chicken\n"
    "- Or reply to any video/audio I sent with a note\n"
    "- /note <text> — note on the latest download\n\n"
    "Commands:\n"
    "/audio <url> — extract audio (mp3)\n"
    "/history — last 10 downloads\n"
    "/search <text> — search titles, notes, links, #tags\n"
    "/get <id> — send a past download again\n"
    "/delete <id> — remove an entry from history\n"
    "/help — this message\n"
)


def _site(url: str) -> str:
    if is_spotify_url(url):
        return "spotify"
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _media_host_url(url: str) -> str:
    # Spotify tracks are fetched from YouTube, so they use YouTube's proxy rule.
    return "https://www.youtube.com/" if is_spotify_url(url) else url


def _large_note(note: str | None) -> str:
    return f"{note or ''} #large".strip()


def _in_app_text(download_id: int, title: str | None, size_bytes: int) -> str:
    return (
        f"{_label(download_id, title)}\n\n"
        f"Too large for Telegram ({size_bytes / (1024 * 1024):.0f} MB), so I kept "
        "the full video for you. Open Status Saver, Telegram tab, to watch, save "
        "or share it. Search #large to find these."
    )


def _note_from_text(text: str) -> str | None:
    note = URL_PATTERN.sub("", text or "").strip(" \n\t-:")
    return note[:500] or None


def _keyboard(download_id: int, url: str) -> InlineKeyboardMarkup:
    top = [
        InlineKeyboardButton(text="Add note", callback_data=f"note:{download_id}")
    ]
    if url.lower().startswith(("http://", "https://")):
        top.append(InlineKeyboardButton(text="Source", url=url))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            top,
            [
                InlineKeyboardButton(
                    text="Remove from history", callback_data=f"del:{download_id}"
                )
            ],
        ]
    )


def _label(download_id: int, title: str | None) -> str:
    text = f"#{download_id} · {title or 'Downloaded media'}"
    return text if len(text) <= 900 else text[:897] + "..."


def _local(created_at: str, tz: ZoneInfo) -> str:
    """History times are stored in UTC; show them in the configured timezone."""
    utc = datetime.strptime(created_at, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return utc.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _format_entries(entries: list[Download], tz: ZoneInfo) -> str:
    lines: list[str] = []
    for d in entries:
        title = (d.title or "Untitled").replace("\n", " ")
        if len(title) > 60:
            title = title[:57] + "..."
        when = _local(d.created_at, tz)
        lines.append(f"#{d.id} · {when} · {d.site or '?'} · {title}")
        if d.note:
            lines.append(f"    note: {d.note}")
        lines.append(f"    {d.url}")
    return "\n".join(lines)


PROMPTS = {
    "note": ("What should the note say?", "Note for your latest download"),
    "search": ("What do you want to search for?", "Text or #tag"),
    "get": ("Which download id? (see /history)", "Id, e.g. 12"),
    "delete": ("Which download id should I remove?", "Id, e.g. 12"),
    "audio": ("Send the link to extract audio from.", "https://..."),
}


def create_router(
    settings: Settings, store: Store, library: Library | None
) -> Router:
    router = Router(name="hoard")
    tz = ZoneInfo(settings.timezone)
    # Tapping a command in Telegram's menu sends it with no text, so we ask for
    # the missing part and use the user's next message as the argument.
    pending: dict[int, tuple[str, int | None]] = {}

    def forget(download_id: int, user_id: int) -> bool:
        removed = store.delete(download_id, user_id)
        if removed and library is not None:
            library.remove(download_id)
        return removed

    def save_note(entry: Download, user_id: int, text: str) -> None:
        in_app_only = entry.media_type == "video" and entry.file_id is None
        if in_app_only and "#large" not in text:
            text = _large_note(text[:490])
        store.set_note(entry.id, user_id, text[:500])

    async def ask(
        message: Message,
        action: str,
        *,
        user_id: int | None = None,
        target: int | None = None,
        prompt: str | None = None,
    ) -> None:
        pending[user_id or message.from_user.id] = (action, target)
        default_prompt, placeholder = PROMPTS[action]
        prompt = prompt or default_prompt
        await message.answer(
            prompt,
            reply_markup=ForceReply(
                input_field_placeholder=placeholder, selective=True
            ),
        )

    @router.message.outer_middleware()
    async def allow_listed_only(handler, event: Message, data):
        user_id = event.from_user.id if event.from_user else None
        if user_id not in settings.allowed_user_ids:
            logger.warning("Ignored message from unauthorized user id=%s", user_id)
            return None
        return await handler(event, data)

    @router.callback_query.outer_middleware()
    async def allow_listed_callbacks(handler, event: CallbackQuery, data):
        if event.from_user.id not in settings.allowed_user_ids:
            logger.warning("Ignored callback from unauthorized user id=%s", event.from_user.id)
            return None
        return await handler(event, data)

    @router.callback_query(F.data.startswith("note:"))
    async def note_button(query: CallbackQuery) -> None:
        download_id = int(query.data.split(":", 1)[1])
        entry = store.get(download_id, query.from_user.id)
        await query.answer()
        if entry is None or query.message is None:
            return
        await ask(
            query.message,
            "note",
            user_id=query.from_user.id,
            target=download_id,
            prompt=f"What should the note for #{download_id} say?",
        )

    @router.callback_query(F.data.startswith("del:"))
    async def delete_button(query: CallbackQuery) -> None:
        download_id = int(query.data.split(":", 1)[1])
        removed = forget(download_id, query.from_user.id)
        await query.answer(
            f"Removed #{download_id} from history." if removed else "Already removed."
        )
        if query.message is not None:
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                logger.debug("Could not clear buttons for #%s", download_id)

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        await message.answer(
            "Send me a video link from TikTok, Instagram, YouTube, X, or "
            "similar sites and I'll send the media back.\n\n"
            "Add a note after the link to find it later, e.g. "
            "<url> #recipes. /help lists everything."
        )

    @router.message(Command("help"))
    async def help_cmd(message: Message) -> None:
        await message.answer(HELP_TEXT)

    async def run_audio(message: Message, args: str) -> None:
        urls = extract_urls(args)
        if not urls and message.reply_to_message:
            urls = extract_urls(message.reply_to_message.text or "")

        if not urls:
            await message.answer("I need a link. Try /audio again with a URL.")
            return

        await _process_url(
            message,
            urls[0],
            store=store,
            tz=tz,
            audio_only=True,
            max_filesize=settings.max_file_size_bytes,
            proxy=settings.proxy_for(_media_host_url(urls[0])),
            cookies=settings.cookies_file,
            cookies_browser=settings.cookies_browser,
            note=_note_from_text(args),
        )

    @router.message(Command("audio"))
    async def audio_cmd(message: Message, command: CommandObject) -> None:
        pending.pop(message.from_user.id, None)
        args = command.args or ""
        if not extract_urls(args) and not (
            message.reply_to_message
            and extract_urls(message.reply_to_message.text or "")
        ):
            await ask(message, "audio")
            return
        await run_audio(message, args)

    @router.message(Command("history"))
    async def history_cmd(message: Message) -> None:
        pending.pop(message.from_user.id, None)
        entries = store.history(message.from_user.id)
        if not entries:
            await message.answer("No downloads yet.")
            return
        await message.answer(_format_entries(entries, tz), link_preview_options=NO_PREVIEW)

    async def run_search(message: Message, query: str) -> None:
        entries = store.search(message.from_user.id, query)
        if not entries:
            await message.answer(f"Nothing found for: {query}")
            return
        await message.answer(_format_entries(entries, tz), link_preview_options=NO_PREVIEW)

    @router.message(Command("search"))
    async def search_cmd(message: Message, command: CommandObject) -> None:
        pending.pop(message.from_user.id, None)
        query = (command.args or "").strip()
        if not query:
            await ask(message, "search")
            return
        await run_search(message, query)

    async def run_note(
        message: Message, text: str, target: int | None = None
    ) -> None:
        latest = (
            store.get(target, message.from_user.id)
            if target is not None
            else store.latest(message.from_user.id)
        )
        if latest is None:
            await message.answer("No downloads yet.")
            return
        save_note(latest, message.from_user.id, text)
        await message.answer(f"Note saved on #{latest.id}.")

    @router.message(Command("note"))
    async def note_cmd(message: Message, command: CommandObject) -> None:
        pending.pop(message.from_user.id, None)
        text = (command.args or "").strip()
        if not text:
            await ask(message, "note")
            return
        await run_note(message, text)

    async def run_get(message: Message, arg: str) -> None:
        arg = arg.strip().lstrip("#")
        if not arg.isdigit():
            await message.answer("That isn't an id. Ids are listed in /history.")
            return
        entry = store.get(int(arg), message.from_user.id)
        if entry is None:
            await message.answer("No download with that id.")
            return
        if not entry.file_id and library is not None and library.files(entry.id):
            await message.answer(
                "That one is in Status Saver, in the Telegram tab. "
                f"Original link: {entry.url}",
                link_preview_options=NO_PREVIEW,
            )
            return
        if not entry.file_id:
            await message.answer(
                "That one wasn't saved for re-sending (photo albums aren't). "
                f"Original link: {entry.url}",
                link_preview_options=NO_PREVIEW,
            )
            return
        sent = await _send_cached(message, entry)
        store.map_messages(message.chat.id, entry.id, sent)

    @router.message(Command("get"))
    async def get_cmd(message: Message, command: CommandObject) -> None:
        pending.pop(message.from_user.id, None)
        arg = (command.args or "").strip()
        if not arg:
            await ask(message, "get")
            return
        await run_get(message, arg)

    async def run_delete(message: Message, arg: str) -> None:
        arg = arg.strip().lstrip("#")
        if not arg.isdigit():
            await message.answer("That isn't an id. Ids are listed in /history.")
            return
        removed = forget(int(arg), message.from_user.id)
        await message.answer(
            f"Removed #{arg} from history." if removed else "No download with that id."
        )

    @router.message(Command("delete"))
    async def delete_cmd(message: Message, command: CommandObject) -> None:
        pending.pop(message.from_user.id, None)
        arg = (command.args or "").strip()
        if not arg:
            await ask(message, "delete")
            return
        await run_delete(message, arg)

    @router.message(F.text)
    async def handle_text(message: Message) -> None:
        text = message.text or ""

        action, target = pending.pop(message.from_user.id, (None, None))
        if action is not None and (action == "audio" or not extract_urls(text)):
            if action == "note":
                await run_note(message, text.strip()[:500], target)
                return
            handlers = {
                "note": run_note,
                "search": run_search,
                "get": run_get,
                "delete": run_delete,
                "audio": run_audio,
            }
            await handlers[action](message, text.strip())
            return

        urls = extract_urls(text)

        if not urls:
            if message.reply_to_message:
                entry = store.by_message(
                    message.chat.id, message.reply_to_message.message_id
                )
                if entry is not None:
                    save_note(entry, message.from_user.id, text.strip())
                    await message.answer(f"Note saved on #{entry.id}.")
                    return
            await message.answer(
                "Send a video URL, or use /help for supported commands."
            )
            return

        await _process_url(
            message,
            urls[0],
            store=store,
            tz=tz,
            audio_only=False,
            max_filesize=settings.max_file_size_bytes,
            proxy=settings.proxy_for(_media_host_url(urls[0])),
            cookies=settings.cookies_file,
            cookies_browser=settings.cookies_browser,
            note=_note_from_text(text),
            library=library,
        )

    return router


async def _send_cached(message: Message, entry: Download) -> list[int]:
    """Re-send a past download using Telegram's stored file ids."""
    caption = _label(entry.id, entry.title)
    sent: list[Message] = []
    if entry.media_type == "audio":
        sent.append(
            await message.answer_audio(
                audio=entry.file_id,
                caption=caption,
                reply_markup=_keyboard(entry.id, entry.url),
            )
        )
    else:
        sent.append(
            await message.answer_video(
                video=entry.file_id,
                caption=caption,
                supports_streaming=True,
                reply_markup=_keyboard(entry.id, entry.url),
            )
        )
        if entry.audio_file_id:
            sent.append(
                await message.answer_audio(
                    audio=entry.audio_file_id, title=_label(entry.id, entry.title)
                )
            )
    return [m.message_id for m in sent]


async def _process_url(
    message: Message,
    url: str,
    *,
    store: Store,
    tz: ZoneInfo,
    audio_only: bool,
    max_filesize: int,
    proxy: str | None = None,
    cookies: Path | None = None,
    cookies_browser: str | None = None,
    note: str | None = None,
    library: Library | None = None,
) -> None:
    user_id = message.from_user.id if message.from_user else 0
    # Older history entries kept the link exactly as it was sent.
    sent_url, url = url, clean_url(url)
    spotify = is_spotify_url(url)
    audio_only = audio_only or spotify
    mode = "audio" if audio_only else "video"
    logger.info("Request user=%s mode=%s url=%s", user_id, mode, url)

    cached = store.find_cached(user_id, url, mode) or store.find_cached(
        user_id, sent_url, mode
    )
    if cached is not None:
        try:
            sent = await _send_cached(message, cached)
        except Exception:
            logger.warning("Cached send failed for #%s; re-downloading", cached.id)
        else:
            store.map_messages(message.chat.id, cached.id, sent)
            if note:
                store.set_note(cached.id, user_id, note)
            await message.answer(
                f"Already downloaded as #{cached.id} on "
                f"{_local(cached.created_at, tz)[:10]}; "
                "sent again from cache."
            )
            logger.info("Cached user=%s url=%s id=%s", user_id, url, cached.id)
            return

    if library is not None and not audio_only:
        kept = store.find_unsent(user_id, url) or store.find_unsent(user_id, sent_url)
        if kept is not None and library.files(kept.id):
            if note:
                store.set_note(kept.id, user_id, _large_note(note))
            sent = await message.answer(
                _in_app_text(kept.id, kept.title, kept.size_bytes),
                reply_markup=_keyboard(kept.id, url),
            )
            store.map_messages(message.chat.id, kept.id, [sent.message_id])
            return

    status = await message.answer(
        "Extracting audio..." if audio_only else "Downloading..."
    )
    result = None

    try:
        source, display_title = url, None
        if spotify:
            track = await asyncio.to_thread(resolve_track, url)
            source, display_title = track.search_query, track.display

        result = await asyncio.to_thread(
            download_media,
            source,
            audio_only=audio_only,
            max_filesize=max_filesize,
            proxy=proxy,
            cookies=cookies,
            cookies_browser=cookies_browser,
            keep_large=library is not None,
        )
        if display_title:
            result = replace(result, title=display_title)

        size_bytes = sum(p.stat().st_size for p in (result.images or (result.path,)))
        download_id = store.reserve(
            user_id=user_id,
            url=url,
            mode=mode,
            title=result.title,
            site=_site(url),
            media_type=result.media_type,
            size_bytes=size_bytes,
            has_audio=result.audio_path is not None,
        )

        if result.too_large:
            try:
                await status.edit_text("Too large for Telegram, keeping it...")
                await asyncio.to_thread(library.add, download_id, result.full_size)
            except BaseException:
                store.delete(download_id, user_id)
                raise
            store.set_note(download_id, user_id, _large_note(note))
            sent = await message.answer(
                _in_app_text(download_id, result.title, size_bytes),
                reply_markup=_keyboard(download_id, url),
            )
            store.map_messages(message.chat.id, download_id, [sent.message_id])
            logger.info("Kept user=%s id=%s url=%s", user_id, download_id, url)
            await status.delete()
            return

        try:
            await status.edit_text("Uploading...")
            file = FSInputFile(result.path)
            caption = _label(download_id, result.title)

            sent_ids: list[int] = []
            file_id: str | None = None
            audio_file_id: str | None = None

            if result.media_type == "images":
                for i in range(0, len(result.images), 10):
                    group = [
                        InputMediaPhoto(
                            media=FSInputFile(img),
                            caption=caption if i == 0 and n == 0 else None,
                        )
                        for n, img in enumerate(result.images[i : i + 10])
                    ]
                    sent_ids += [
                        m.message_id for m in await message.answer_media_group(group)
                    ]
                if result.audio_path is not None:
                    audio_msg = await message.answer_audio(
                        audio=FSInputFile(result.audio_path), title=caption
                    )
                    sent_ids.append(audio_msg.message_id)
            elif audio_only or result.media_type == "audio":
                sent = await message.answer_audio(
                    audio=file,
                    caption=caption,
                    reply_markup=_keyboard(download_id, url),
                )
                sent_ids.append(sent.message_id)
                file_id = sent.audio.file_id if sent.audio else None
            else:
                sent = await message.answer_video(
                    video=file,
                    caption=caption,
                    supports_streaming=True,
                    reply_markup=_keyboard(download_id, url),
                )
                sent_ids.append(sent.message_id)
                file_id = sent.video.file_id if sent.video else None
                if result.audio_path is not None:
                    audio_msg = await message.answer_audio(
                        audio=FSInputFile(result.audio_path),
                        title=caption,
                    )
                    sent_ids.append(audio_msg.message_id)
                    audio_file_id = audio_msg.audio.file_id if audio_msg.audio else None
        except BaseException:
            store.delete(download_id, user_id)
            raise

        try:
            store.finalize(
                download_id,
                file_id=file_id,
                audio_file_id=audio_file_id,
                chat_id=message.chat.id,
                message_ids=sent_ids,
            )
            if note:
                store.set_note(download_id, user_id, note)
        except Exception:
            logger.exception("Could not record download for %s", url)

        logger.info(
            "Sent user=%s id=%s url=%s size_mb=%.1f audio=%s",
            user_id,
            download_id,
            url,
            size_bytes / (1024 * 1024),
            result.audio_path is not None,
        )
        await status.delete()

        if library is not None and result.media_type != "audio":
            try:
                await asyncio.to_thread(
                    library.add, download_id, result.full_size
                )
            except Exception:
                logger.exception("Could not keep the files of #%s", download_id)
    except DownloadError as exc:
        await status.edit_text(str(exc))
        logger.info("Failed user=%s url=%s reason=%s", user_id, url, exc)
    except Exception:
        logger.exception("Error user=%s url=%s", user_id, url)
        await status.edit_text(
            "Something went wrong while processing that link. Try again later."
        )
    finally:
        cleanup_download(result)
