"""Injected as sitecustomize only into the disposable default-command container."""

import sys

if sys.orig_argv[1:] == ["-m", "app.main"]:
    from aiogram import Bot, Dispatcher

    async def check_polling(dispatcher, bot, **kwargs):
        if isinstance(bot, Bot) and dispatcher.sub_routers:
            print("Polling reached")

    Dispatcher.start_polling = check_polling
