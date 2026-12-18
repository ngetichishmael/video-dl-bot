from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiohttp import web

from bot.api import create_api, fetch_older
from bot.config import load_settings
from bot.handlers import create_router
from bot.library import Library
from bot.store import Store


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )


async def run() -> None:
    settings = load_settings()
    bot = Bot(token=settings.bot_token)
    dp = Dispatcher()
    store = Store(settings.history_db)
    library = (
        Library(settings.media_dir, int(settings.media_max_gb * 1024**3))
        if settings.api_token
        else None
    )
    dp.include_router(create_router(settings, store, library))

    await bot.set_my_commands(
        [
            BotCommand(command="history", description="Last 10 downloads"),
            BotCommand(command="search", description="Search titles, notes, #tags"),
            BotCommand(command="get", description="Re-send a download by id"),
            BotCommand(command="note", description="Add a note to the latest download"),
            BotCommand(command="audio", description="Extract audio from a link"),
            BotCommand(command="delete", description="Remove an entry by id"),
            BotCommand(command="help", description="What I can do"),
        ]
    )

    logging.getLogger(__name__).info("Starting hoard polling...")
    if library is None:
        await dp.start_polling(bot)
        return

    api = web.AppRunner(
        create_api(
            store, library, token=settings.api_token, user_id=settings.api_user_id
        )
    )
    await api.setup()
    await web.TCPSite(api, settings.api_host, settings.api_port).start()
    older = asyncio.create_task(fetch_older(bot, store, library, settings))
    try:
        await dp.start_polling(bot)
    finally:
        older.cancel()
        await api.cleanup()


def main() -> None:
    configure_logging()
    asyncio.run(run())


if __name__ == "__main__":
    main()
