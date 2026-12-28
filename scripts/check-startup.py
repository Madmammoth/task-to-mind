"""Run inside the application image after the real entrypoint has migrated the DB."""

import asyncio

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, text

from app.core.db.session import engine
from app.main import build_bot


def check_database(connection: Connection) -> None:
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    current = MigrationContext.configure(connection).get_current_revision()
    assert head and current == head, (current, head)

    tags = connection.execute(
        text("SELECT count(*), count(DISTINCT tag_title) FROM tags")
    ).one()
    achievements = connection.execute(
        text("SELECT count(*), count(DISTINCT achievement_name) FROM achievements")
    ).one()
    assert tags == (13, 13), tags
    assert achievements == (52, 52), achievements


async def check_startup() -> None:
    bot, dispatcher = build_bot()
    try:
        assert dispatcher.sub_routers
        async with engine.connect() as connection:
            await connection.run_sync(check_database)
    finally:
        await engine.dispose()
        await dispatcher.storage.close()
        await bot.session.close()


asyncio.run(check_startup())
print("Startup checks passed")
