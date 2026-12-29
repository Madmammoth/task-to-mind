"""Exercise Telegram commands against the isolated smoke database and Redis."""

import asyncio
from unittest.mock import patch

from aiogram.methods import DeleteMessage, SendMessage
from aiogram.types import Message, Update
from sqlalchemy import text

from app.core.db.session import engine, session_maker
from app.main import build_bot
from app.modules.todo.facade import user as facade
from app.modules.todo.services import user


async def concurrent_upserts(first_name, second_name):
    """Hold the first write until PostgreSQL confirms the second is waiting."""
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with (
            engine.begin() as connection,
            session_maker(
                bind=connection, join_transaction_mode="create_savepoint"
            ) as first,
        ):
            # The facade releases its savepoint. The outer transaction still owns the locks.
            assert await facade.upsert_user_with_log(first, 333, first_name)
            second = tasks.create_task(save_profile(second_name))
            while not await connection.scalar(
                text(
                    "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
            ):
                assert not second.done(), "Second write did not wait for the first"
                await asyncio.sleep(0.01)
        # Committing the first write lets the second transaction finish.
    return second.result()


async def save_profile(name):
    async with session_maker() as session:
        return await facade.upsert_user_with_log(session, 333, name)


async def check_registration():
    bot, dispatcher = build_bot()
    sent = []

    async def transport(bot, method, **kwargs):
        if isinstance(method, DeleteMessage):
            return True
        assert isinstance(method, SendMessage), type(method)
        sent.append(method)
        return Message(
            message_id=100 + len(sent),
            date=1700000000,
            chat=dict(id=method.chat_id, type="private"),
            text=method.text,
            reply_markup=method.reply_markup,
        ).as_(bot)

    async def command(number, uid, name, command="/start"):
        sent.clear()
        message = {
            "message_id": number,
            "date": 1700000000,
            "chat": dict(id=uid, type="private"),
            "from": dict(id=uid, is_bot=False, first_name=name),
            "text": command,
            "entities": [dict(type="bot_command", offset=0, length=len(command))],
        }
        await dispatcher.feed_update(bot, Update(update_id=number, message=message))

    async def rows(query):
        async with engine.connect() as connection:
            return (await connection.execute(text(query))).all()

    async def check_data(name):
        assert await rows("SELECT first_name FROM users WHERE telegram_id = 111") == [
            (name,)
        ]
        lists = await rows(
            "SELECT list_id, title, user_id, role FROM lists "
            "LEFT JOIN list_accesses USING (list_id) ORDER BY list_id"
        )
        assert len(lists) == 5
        assert {row.title for row in lists} == {
            "Корзина",
            "Входящие",
            "Архив",
            "Работа",
            "Быт",
        }
        assert all(row.user_id == 111 and row.role == "OWNER" for row in lists)
        assert await rows("SELECT user_id FROM user_stats") == [(111,)]
        assert await rows("SELECT user_id, tag_id FROM user_tags ORDER BY tag_id") == [
            (111, tag_id) for tag_id in range(1, 14)
        ]
        return lists

    bot.session.make_request = transport
    try:
        for i, name in enumerate(("Alex", "Alex", "Sam"), 1):
            await command(i, 111, name)
            assert len(sent) == 2 and sent[0].text.startswith(f"Приветствую, {name}!")
            assert sent[1].reply_markup and "пункт меню" in sent[1].text
            lists = await check_data(name)
            if i == 1:
                original = lists
            else:
                assert lists == original

        logs = await rows(
            "SELECT action, success, extra FROM activity_logs WHERE user_id = 111 ORDER BY log_id"
        )
        assert logs == [
            ("new_user", True, None),
            ("update_user", True, None),
            ("update_user", True, {"first_name": {"old": "Alex", "new": "Sam"}}),
        ], logs

        for i, cmd in enumerate(("/start", "/help"), 4):
            with patch.object(
                user, "assign_default_tags", side_effect=RuntimeError("test rollback")
            ) as failure:
                await command(i, 222, "Failed", cmd)
                failure.assert_called_once()
            assert (
                len(sent) == 1
                and "повторить" in sent[0].text
                and not sent[0].reply_markup
            )
            assert not await rows("SELECT 1 FROM users WHERE telegram_id = 222")
            assert await check_data("Sam") == original

        # Force a real constraint violation at flush, after profile changes.
        log_activity = facade.log_activity

        async def invalid_log(session, *args, **kwargs):
            await log_activity(session, *args, task_id=-1, **kwargs)

        with patch.object(facade, "log_activity", side_effect=invalid_log) as log:
            await command(6, 111, "Uncommitted")
            assert log.await_count == 2
        assert len(sent) == 1 and "повторить" in sent[0].text
        assert await check_data("Sam") == original
        assert await rows("SELECT count(*) FROM activity_logs WHERE success") == [(3,)]
        assert await rows("SELECT user_id FROM activity_logs WHERE NOT success") == [
            (None,),
            (None,),
        ]

        registered = await concurrent_upserts("Ann", "Ann")
        updated = await concurrent_upserts("Carl", "Ben")
        history = await rows(
            "SELECT action, extra FROM activity_logs WHERE user_id = 333 ORDER BY log_id"
        )
        assert (
            registered
            and updated
            and history
            == [
                ("new_user", None),
                ("update_user", None),
                ("update_user", {"first_name": {"old": "Ann", "new": "Carl"}}),
                ("update_user", {"first_name": {"old": "Carl", "new": "Ben"}}),
            ]
        ), (registered, updated, history)
        assert await rows("SELECT first_name FROM users WHERE telegram_id = 333") == [
            ("Ben",)
        ]
        assert await rows(
            "SELECT count(*) FROM list_accesses WHERE user_id = 333 AND role = 'OWNER'"
        ) == [(5,)]
        assert await rows("SELECT count(*) FROM user_stats WHERE user_id = 333") == [
            (1,)
        ]
        assert await rows("SELECT count(*) FROM user_tags WHERE user_id = 333") == [
            (13,)
        ]
    finally:
        await dispatcher.storage.close()
        await bot.session.close()
        await engine.dispose()


asyncio.run(check_registration())
print("Registration checks passed")
