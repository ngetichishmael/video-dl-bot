"""Private HTTP API that lets the Status Saver app browse the downloads."""

from __future__ import annotations

import asyncio
import hmac
import logging
import mimetypes
import tempfile
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiohttp import web

from bot.downloader import IMAGE_EXTENSIONS
from bot.library import Library
from bot.store import Store

logger = logging.getLogger(__name__)

PAGE_SIZE = 30


def _mime(file: Path) -> str:
    fallback = "image/jpeg" if file.suffix in IMAGE_EXTENSIONS else "video/mp4"
    return mimetypes.guess_type(file.name, strict=False)[0] or fallback


def create_api(store: Store, library: Library, *, token: str, user_id: int) -> web.Application:
    @web.middleware
    async def authorize(request: web.Request, handler):
        given = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(given, f"Bearer {token}".encode()):
            raise web.HTTPUnauthorized
        return await handler(request)

    async def items(request: web.Request) -> web.Response:
        before = request.query.get("before", "")
        if before and not before.isdecimal():
            raise web.HTTPBadRequest
        entries = store.page(
            user_id,
            request.query.get("q", "").strip(),
            before=int(before) if before else None,
            limit=PAGE_SIZE,
        )
        return web.json_response(
            {
                "items": [
                    {
                        "path": f"{entry.id}/{file.name}",
                        "mime": _mime(file),
                        "title": entry.title or "",
                        "created": entry.created_at,
                    }
                    for entry in entries
                    for file in library.files(entry.id)
                ],
                "next": entries[-1].id if len(entries) == PAGE_SIZE else None,
            }
        )

    def find(request: web.Request) -> Path:
        download_id = int(request.match_info["id"])
        if store.get(download_id, user_id) is not None:
            for file in library.files(download_id):
                if file.name == request.match_info["name"]:
                    return file
        raise web.HTTPNotFound

    async def media(request: web.Request) -> web.FileResponse:
        file = find(request)
        return web.FileResponse(file, headers={"Content-Type": _mime(file)})

    async def thumbnail(request: web.Request) -> web.FileResponse:
        file = library.thumbnail(find(request))
        if not file.is_file():
            raise web.HTTPNotFound
        return web.FileResponse(file)

    app = web.Application(middlewares=[authorize])
    app.add_routes(
        [
            web.get("/items", items),
            web.get(r"/media/{id:\d{1,18}}/{name}", media),
            web.get(r"/thumb/{id:\d{1,18}}/{name}", thumbnail),
        ]
    )
    return app


async def fetch_older(bot: Bot, store: Store, library: Library, user_id: int) -> None:
    """Get downloads made before files were kept. Telegram allows up to 20 MB each."""
    for entry in store.videos(user_id):
        if library.known(entry.id):
            continue
        try:
            with tempfile.TemporaryDirectory(prefix="hoard-old-") as folder:
                path = Path(folder) / "video.mp4"
                await bot.download(entry.file_id, destination=path, timeout=300)
                await asyncio.to_thread(library.add, entry.id, (path,))
        except TelegramBadRequest as exc:
            logger.info("Telegram won't return #%s: %s", entry.id, exc.message)
            library.mark_unavailable(entry.id)
        except Exception:
            logger.exception("Could not fetch #%s; will retry at next start", entry.id)
