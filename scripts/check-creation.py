"""Creation checks for the disposable smoke database only."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.core.db.session import engine, session_maker
from app.core.utils.dialog_serialization import from_dialog_safe, to_dialog_safe
from app.modules.todo.services.task import db_add_task
from app.modules.todo.crud.task_list import fetch_user_lists_raw
from app.modules.todo.facade import task as facade
from app.modules.todo.facade.user import upsert_user_with_log
from app.modules.todo.models.task import CancelledTaskCreation
from app.modules.todo.models import (
    AccessRoleEnum,
    ActivityLog,
    LevelEnum,
    ListAccess,
    SystemListTypeEnum,
    Task,
    TaskAccess,
    TaskInList,
    TaskStatusEnum,
    UserAchievement,
    UserStats,
)
from app.modules.todo.ui.dialogs.create_task.handlers import (
    go_save_yes,
    make_default_task_data,
)

OWNER = 801


def draft(number, **kwargs):
    data = make_default_task_data(number, "Creation smoke\nDescription")
    data.update(priority=LevelEnum.HIGH, **kwargs)
    return to_dialog_safe(data)


async def click(data, uid=OWNER, send=None, lost_commit=False):
    async with session_maker() as session:
        if lost_commit:

            def lose_reply(session):
                raise ConnectionError("simulated lost response after commit")

            event.listen(session.sync_session, "after_commit", lose_reply, once=True)
        bot = AsyncMock()
        if send:
            bot.send_message.side_effect = send
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(chat=SimpleNamespace(id=uid)),
            bot=bot,
        )
        manager = SimpleNamespace(
            middleware_data={"session": session},
            dialog_data=data,
            switch_to=AsyncMock(),
            done=AsyncMock(),
        )
        await go_save_yes(callback, None, manager)
        if lost_commit:
            assert manager.switch_to.await_args.args[0].state.endswith(
                ":verify_creation_window"
            )
            manager.done.assert_not_awaited()
            return None
        bot.send_message.assert_awaited_once()
        reply = bot.send_message.await_args.kwargs["text"]
        assert manager.done.await_count == int("Не удалось" not in reply), reply
        return reply


async def check_creation():
    async with session_maker() as session:
        assert await upsert_user_with_log(session, OWNER, "Creation")
        lists = await fetch_user_lists_raw(session, OWNER)
        ids = {row.system_type: row.list_id for row in lists}
        inbox = ids[SystemListTypeEnum.INBOX]
        archive = ids[SystemListTypeEnum.ARCHIVE]

    async def tasks(number):
        async with session_maker() as session:
            return (
                await session.scalars(select(Task).filter_by(message_id=number))
            ).all()

    async def logs():
        async with session_maker() as session:
            return (
                await session.scalars(
                    select(ActivityLog)
                    .filter_by(action="create_task", user_id=OWNER)
                    .order_by(ActivityLog.log_id)
                )
            ).all()

    async def verify_count(count):
        async with session_maker() as session:
            stats = await session.get(UserStats, OWNER)
            assert (
                stats.tasks_created
                == stats.high_priority_tasks_created
                == stats.low_urgency_tasks_created
                == count
            )
            award = await session.get(UserAchievement, (OWNER, 1))
            if count:
                assert award.is_completed and award.progress == 1 and award.unlocked_at
            else:
                assert not (
                    await session.scalars(
                        select(UserAchievement).filter_by(user_id=OWNER)
                    )
                ).all()
            assert len([log for log in await logs() if log.success]) == count

    async def verify_task(number, list_id):
        (task,) = await tasks(number)
        assert task.status == TaskStatusEnum.NEW and task.creation_id
        assert task.priority == LevelEnum.HIGH and task.urgency == LevelEnum.LOW
        async with session_maker() as session:
            link = (
                await session.scalars(
                    select(TaskInList).filter_by(task_id=task.task_id)
                )
            ).one()
            access = (
                await session.scalars(
                    select(TaskAccess).filter_by(task_id=task.task_id)
                )
            ).one()
            assert link.list_id == list_id
            assert (
                access.user_id == access.granted_by == OWNER
                and access.role == AccessRoleEnum.OWNER
            )
            (log,) = [log for log in await logs() if log.task_id == task.task_id]
            assert log.success and log.list_id == list_id

    data = draft(801)
    with patch.object(
        facade,
        "update_stats_achievs_on_task_added",
        side_effect=RuntimeError("stats failure"),
    ):
        failed = await click(data.copy())
    assert not await tasks(801), "Partial task after statistics failure"
    assert "Не удалось" in failed
    assert [log.success for log in await logs()] == [False]
    await verify_count(0)

    for number, lid in enumerate((archive, ids[SystemListTypeEnum.TRASH], -1), 802):
        assert "Список недоступен" in await click(draft(number, selected_list_id=lid))
        assert not await tasks(number)

    # Real flush error and an exception after stats and achievement writes.
    assert "Не удалось" in await click(draft(805, parent_task_id=-1))
    assert not await tasks(805)

    def break_awards(conn, cursor, statement, params, context, many):
        if statement.startswith("INSERT INTO user_achievements"):
            raise RuntimeError("achievement write failure")

    event.listen(engine.sync_engine, "before_cursor_execute", break_awards)
    try:
        assert "Не удалось" in await click(data.copy())
        assert not await tasks(801)
        await verify_count(0)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", break_awards)

    original = facade.log_activity

    async def break_log(session, **kwargs):
        if kwargs["success"]:
            kwargs["user_id"] = -1
        await original(session, **kwargs)

    with patch.object(facade, "log_activity", break_log):
        assert "Не удалось" in await click(data.copy())
    assert not await tasks(801)
    await verify_count(0)

    # Defer the rejection until PostgreSQL has accepted every INSERT.
    async with engine.begin() as conn:
        await conn.execute(
            text("""
        CREATE FUNCTION reject_creation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.action='create_task' AND NEW.success THEN
            RAISE EXCEPTION 'intentional creation rejection';
          END IF;
          RETURN NEW;
        END $$""")
        )
        await conn.execute(
            text("""
        CREATE CONSTRAINT TRIGGER reject_creation AFTER INSERT ON activity_logs
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_creation()""")
        )
    try:
        assert "Не удалось создать" in await click(data.copy())
        assert not await tasks(801)
        await verify_count(0)
        assert [log.success for log in await logs()] == [False] * 8
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER reject_creation ON activity_logs"))
            await conn.execute(text("DROP FUNCTION reject_creation()"))

    assert "успешно" in await click(data.copy())
    await verify_task(801, inbox)
    await verify_count(1)

    shared = draft(806, selected_list_id=ids[SystemListTypeEnum.NONE])
    inserted = asyncio.Event()
    second_pid = asyncio.get_running_loop().create_future()

    async def hold_first(session, uid, data):
        if inserted.is_set():
            second_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            return await db_add_task(session, uid, data)
        result = await db_add_task(session, uid, data)
        inserted.set()
        pid = await second_pid
        while not await session.scalar(
            text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}
        ):
            await asyncio.sleep(0.01)
        return result

    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        with patch.object(facade, "db_add_task", hold_first):
            first = group.create_task(click(shared.copy()))
            await inserted.wait()
            second = group.create_task(click(shared.copy()))
            replies = await asyncio.gather(first, second)
    assert (
        sum("успешно" in r for r in replies)
        == sum("уже была" in r for r in replies)
        == 1
    )
    await verify_task(806, ids[SystemListTypeEnum.NONE])
    await verify_count(2)

    lost = draft(807)
    assert await click(lost.copy(), lost_commit=True) is None
    await verify_task(807, inbox)
    assert "уже была" in await click(lost.copy())
    await verify_count(3)

    telegram = draft(808)
    try:
        await click(telegram.copy(), send=ConnectionError("Telegram offline"))
    except ConnectionError:
        pass
    else:
        raise AssertionError("Expected failed delivery")
    assert "уже была" in await click(telegram.copy())
    await verify_task(808, inbox)
    await verify_count(4)
    assert "успешно" in await click(draft(808))
    assert len(await tasks(808)) == 2
    await verify_count(5)

    # Hold the creation transaction after the access check and verify a role
    # change has to wait until the transaction releases its locks.
    lid = ids[SystemListTypeEnum.NONE]
    async with session_maker() as session:
        async with session.begin():
            await db_add_task(
                session, OWNER, from_dialog_safe(draft(811, selected_list_id=lid))
            )
            async with session_maker() as other:
                await other.execute(text("SET LOCAL lock_timeout = '300ms'"))
                try:
                    await other.execute(
                        update(ListAccess)
                        .filter_by(list_id=lid, user_id=OWNER)
                        .values(role=AccessRoleEnum.VIEWER)
                    )
                except DBAPIError as exc:
                    assert exc.orig.sqlstate == "55P03"
                else:
                    raise AssertionError("Creation did not hold the role lock")
            await session.rollback()
    assert not await tasks(811)

    # Downgrade the role before the waiting SELECT FOR SHARE can read it.
    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        async with session_maker.begin() as session:
            await session.execute(
                update(ListAccess)
                .filter_by(list_id=lid, user_id=OWNER)
                .values(role=AccessRoleEnum.VIEWER)
            )
            request = group.create_task(click(draft(809, selected_list_id=lid)))
            while not await session.scalar(
                text(
                    "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
            ):
                assert not request.done()
                await asyncio.sleep(0.01)
    assert "Список недоступен" in request.result()
    assert not await tasks(809)
    assert "уже была" in await click(shared.copy())
    await verify_count(5)
    editor = 810
    async with session_maker() as session:
        assert await upsert_user_with_log(session, editor, "Editor")
        async with session.begin():
            session.add(
                ListAccess(
                    user_id=editor,
                    list_id=inbox,
                    granted_by=OWNER,
                    role=AccessRoleEnum.EDITOR,
                    position=5,
                )
            )
    # A UUID collision with another owner's draft must not acknowledge success.
    assert "Не удалось" in await click(data.copy(), uid=editor)
    async with session_maker() as session:
        assert (
            await facade.cancel_task_creation(session, editor, data["creation_id"])
            is facade.CreationResult.UNKNOWN
        )
    assert "успешно" in await click(draft(810, selected_list_id=inbox), uid=editor)
    (created,) = await tasks(810)
    async with session_maker() as session:
        access = await session.get(TaskAccess, (created.task_id, editor))
        assert access.role == AccessRoleEnum.OWNER
        assert (await session.get(UserStats, editor)).tasks_created == 1
    await verify_count(5)
    print("Task creation checks passed")


async def check_save_cancel_race(cancel_first):
    uid = 841 if cancel_first else 842
    data = make_default_task_data(uid, f"Race {uid}")
    async with session_maker() as session:
        assert await upsert_user_with_log(session, uid, "Race")

    async def apply(session, cancel):
        if cancel:
            return await facade.cancel_task_creation(session, uid, data["creation_id"])
        return await facade.add_task_with_stats_achievs_log(session, uid, data)

    # Releasing the first savepoint keeps its transaction locks until we
    # have observed the other backend waiting on that exact connection.
    async with asyncio.timeout(8), engine.connect() as other:
        pid = await other.scalar(text("SELECT pg_backend_pid()"))
        await other.rollback()
        async with session_maker(bind=other) as second, asyncio.TaskGroup() as group:
            async with (
                engine.begin() as conn,
                session_maker(
                    bind=conn, join_transaction_mode="create_savepoint"
                ) as first,
            ):
                winner = await apply(first, cancel_first)
                request = group.create_task(apply(second, not cancel_first))
                while not await conn.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                    {"pid": pid},
                ):
                    assert not request.done(), "Opposite operation did not block"
                    await asyncio.sleep(0.01)
    if cancel_first:
        assert winner is request.result() is facade.CreationResult.CANCELLED
    else:
        assert winner is facade.CreationResult.CREATED
        assert request.result() is facade.CreationResult.ALREADY_CREATED

    async with session_maker() as session:
        expected = int(not cancel_first)
        assert (await session.get(UserStats, uid)).tasks_created == expected
        assert (
            await session.scalar(
                select(func.count()).select_from(Task).filter_by(message_id=uid)
            )
            == expected
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ActivityLog)
                .filter_by(user_id=uid, action="create_task", success=True)
            )
            == expected
        )
        assert await session.scalar(
            select(func.count())
            .select_from(CancelledTaskCreation)
            .filter_by(user_id=uid)
        ) == int(cancel_first)
    print("Save/cancel race passed, cancel first:", cancel_first)


async def check_reused_session():
    uid = 830
    data = make_default_task_data(830, "Defaults")
    del data["priority"], data["urgency"]
    async with session_maker() as session:
        assert await upsert_user_with_log(session, uid, "Reuse")
        async with session.begin():
            cached = await session.get(UserStats, uid)
            assert cached.tasks_created == 0
        assert (
            await facade.add_task_with_stats_achievs_log(session, uid, data)
            is facade.CreationResult.CREATED
        )
    async with session_maker() as session:
        task = (await session.scalars(select(Task).filter_by(message_id=830))).one()
        award = await session.get(UserAchievement, (uid, 1))
        stats = await session.get(UserStats, uid)
        actual = (
            task.priority,
            task.urgency,
            stats.low_priority_tasks_created,
            stats.low_urgency_tasks_created,
            award.progress,
            award.is_completed,
        )
        assert actual == (LevelEnum.LOW, LevelEnum.LOW, 1, 1, 1, True), actual


async def check_dialog():
    """Drive both entry points through real callback payloads and Redis."""
    from aiogram.methods import (
        AnswerCallbackQuery,
        DeleteMessage,
        EditMessageText,
        SendMessage,
    )
    from aiogram.types import Message, Update
    from app.main import build_bot

    bot, dispatcher = build_bot()
    uid = 820
    chat = dict(id=uid, type="private")
    user = dict(id=uid, is_bot=False, first_name="Dialog")
    window = None
    failures = []
    reject_reply = False
    replies = []
    number = 0

    async def transport(bot, method, **kwargs):
        nonlocal window
        if isinstance(method, (AnswerCallbackQuery, DeleteMessage)):
            return True
        assert isinstance(method, (SendMessage, EditMessageText)), type(method)
        if failures:
            raise failures.pop(0)(method=method, message="test delivery failure")
        if (
            reject_reply
            and isinstance(method, SendMessage)
            and method.reply_to_message_id
        ):
            from aiogram.exceptions import TelegramBadRequest

            raise TelegramBadRequest(
                method=method, message="message to be replied not found"
            )
        replies.append(method.text)
        message = Message(
            message_id=getattr(method, "message_id", 1000 + len(replies)),
            date=1700000000,
            chat=chat,
            text=method.text,
            reply_markup=method.reply_markup,
            from_user=dict(id=bot.id, is_bot=True, first_name="Bot"),
        ).as_(bot)
        if method.reply_markup:
            window = message
        return message

    async def feed(value, button=False, source=None):
        nonlocal number
        number += 1
        if button:
            source = source or window
            (key,) = [
                b
                for row in source.reply_markup.inline_keyboard
                for b in row
                if b.text.endswith(value)
            ]
            payload = dict(
                callback_query={
                    "from": user,
                    "id": str(number),
                    "chat_instance": "test",
                    "message": source,
                    "data": key.callback_data,
                }
            )
        else:
            entities = (
                [dict(type="bot_command", offset=0, length=6)]
                if value == "/start"
                else []
            )
            payload = dict(
                message={
                    "from": user,
                    "message_id": number,
                    "date": 1700000000,
                    "text": value,
                    "chat": chat,
                    "entities": entities,
                }
            )
        await dispatcher.feed_update(bot, Update(update_id=number, **payload))

    bot.session.make_request = transport
    try:
        # Smoke has two slots. Reserve one for Dishka's separate list getter pool.
        await dispatcher.storage.redis.set(f"user:{uid}:last_active", "1", ex=60)
        await feed("/start")
        await feed("Добавить задачу", True)
        await feed("Dialog smoke\nRemember me")
        for label in (
            "Список",
            "Работа",
            "Приоритет",
            "Высокий",
            "Назад",
            "Срочность",
            "Средняя",
            "Назад",
            "Сохранить",
        ):
            await feed(label, True)
        for part in ("Dialog smoke", "Remember me", "Работа", "Высокий", "Средняя"):
            assert part in window.text, window.text
        with patch.object(
            facade,
            "update_stats_achievs_on_task_added",
            side_effect=RuntimeError("retry"),
        ):
            await feed("Да", True)
        assert any("Не удалось создать" in r for r in replies)
        assert not any("успешно добавлена" in r for r in replies)
        await feed("Да", True)
        assert "пункт меню" in window.text
        await feed("From prediction")
        for label in ("Новая задача", "Сохранить", "Да"):
            await feed(label, True)
        assert "пункт меню" in window.text
        assert sum("успешно добавлена" in r for r in replies) == 2
        async with session_maker() as session:
            rows = (
                await session.execute(
                    text("""
              SELECT t.title,t.description,t.priority::text,t.urgency::text,l.title
              FROM tasks t JOIN task_accesses a USING(task_id)
              JOIN tasks_in_lists tl USING(task_id) JOIN lists l USING(list_id)
              WHERE a.user_id=820 ORDER BY t.task_id
            """)
                )
            ).all()
            assert rows == [
                ("Dialog smoke", "Remember me", "HIGH", "MEDIUM", "Работа"),
                ("From prediction", None, "LOW", "LOW", "Входящие"),
            ], rows
        from sqlalchemy.orm import Session

        def lost(session):
            raise ConnectionError("lost confirmation")

        await feed("Lost commit")
        await feed("Новая задача", True)
        await feed("Сохранить", True)
        confirmation = window
        event.listen(Session, "after_commit", lost, once=True)
        try:
            await feed("Да", True)
        finally:
            event.remove(Session, "after_commit", lost)
        keys = [b.text for row in window.reply_markup.inline_keyboard for b in row]
        assert keys == ["Проверить и сохранить"], keys
        await feed("Нет", True, source=confirmation)
        assert not any("было отменено" in r for r in replies)
        await feed("Проверить и сохранить", True)
        assert "пункт меню" in window.text
        assert any("уже была" in r for r in replies)
        async with session_maker() as session:
            assert (await session.get(UserStats, uid)).tasks_created == 3
            assert (
                await session.scalars(select(Task).filter_by(title="Lost commit"))
            ).one()
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM activity_logs WHERE user_id=820 AND action='create_task' AND success"
                    )
                )
                == 3
            )
        for predicted in (True, False):
            if not predicted:
                await feed("Добавить задачу", True)
            await feed("я" * 65 + "\nKeep description")
            if predicted:
                await feed("Новая задача", True)
            assert "64" in window.text
            await feed("я" * 64)
            assert "Keep description" in window.text
            await feed("Сохранить", True)
            reject_reply = True
            await feed("Да", True)
            reject_reply = False
            assert "пункт меню" in window.text
        async with session_maker() as session:
            assert (await session.get(UserStats, uid)).tasks_created == 5
            assert (
                len(
                    (
                        await session.scalars(
                            select(Task).filter_by(
                                title="я" * 64, description="Keep description"
                            )
                        )
                    ).all()
                )
                == 2
            )
        from aiogram.exceptions import (
            TelegramNetworkError,
            TelegramServerError,
        )

        async def open_save(title):
            await feed("/start")
            await feed(title)
            await feed("Новая задача", True)
            await feed("Сохранить", True)
            return window

        async def check_delivery(title, errors):
            confirmation = await open_save(title)
            failures.extend(errors)
            try:
                await feed("Да", True)
            except (TelegramServerError, TelegramNetworkError):
                pass
            assert not failures
            await feed("Нет", True, source=confirmation)
            assert [
                b.text for row in window.reply_markup.inline_keyboard for b in row
            ] == ["Проверить и сохранить"]
            assert not any("было отменено" in r for r in replies[-3:])
            await feed("Проверить и сохранить", True)
            assert "пункт меню" in window.text
            async with session_maker() as session:
                task = (
                    await session.scalars(select(Task).filter_by(title=title))
                ).one()
                assert (
                    await session.scalars(
                        select(ActivityLog).filter_by(
                            task_id=task.task_id, action="create_task", success=True
                        )
                    )
                ).one()

        async def check_owner_failure():
            confirmation = await open_save("Owner failure")
            event.listen(Session, "after_commit", lost, once=True)
            try:
                await feed("Да", True)
            finally:
                event.remove(Session, "after_commit", lost)
            with (
                patch.object(
                    facade, "db_add_task", side_effect=facade.CreationListUnavailable
                ),
                patch.object(
                    facade, "owns_created_task", side_effect=RuntimeError("unavailable")
                ),
            ):
                await feed("Проверить и сохранить", True)
            await feed("Нет", True, source=confirmation)
            assert "Проверить и сохранить" in [
                b.text for row in window.reply_markup.inline_keyboard for b in row
            ], window.text
            await feed("Проверить и сохранить", True)
            assert "пункт меню" in window.text

        async def check_cancel(prediction):
            nonlocal reject_reply
            await feed("/start")
            await feed("Deleted original")
            if not prediction:
                await feed("Новая задача", True)
                await feed("Отмена", True)
            reject_reply = True
            try:
                await feed("Отмена" if prediction else "Да", True)
            finally:
                reject_reply = False
            assert ("пункт меню" if prediction else "новый список") in window.text
            if not prediction:
                for label in ("Новая задача", "Сохранить", "Да"):
                    await feed(label, True)
                assert "успешно добавлена" in replies[-2]

        async def check_stale(save_first):
            confirmation = await open_save("Stale callback")
            await feed("Нет", True)
            await feed("Отмена", True)
            cancellation = window
            if save_first:
                await feed("Да", True, source=confirmation)
                assert "Точно отменить" in window.text, window.text
            else:
                await feed("Нет", True)
                await feed("Сохранить", True)
                await feed("Да", True, source=cancellation)
                assert "Всё верно" in window.text, window.text
            async with session_maker() as session:
                assert not await session.scalar(
                    select(Task).filter_by(title="Stale callback")
                )

        await check_delivery("Server failure", [TelegramServerError])
        await check_delivery(
            "Double failure", [TelegramNetworkError, TelegramNetworkError]
        )
        await check_owner_failure()
        await check_cancel(False)
        await check_cancel(True)
        await check_stale(True)
        await check_stale(False)

        # A failed cancellation check must never activate the save path.
        await open_save("Cancel lookup failure")
        await feed("Нет", True)
        await feed("Отмена", True)
        with patch.object(
            facade, "owns_created_task", side_effect=RuntimeError("unavailable")
        ):
            await feed("Да", True)
        assert "Не удалось подтвердить отмену" in window.text
        await feed("Проверить отмену", True)
        assert "было отменено" in replies[-2]
        assert "новый список" in window.text
        async with session_maker() as session:
            assert (await session.get(UserStats, uid)).tasks_created == 9
        print("Creation dialog checks passed")
    finally:
        await dispatcher.storage.close()
        await bot.session.close()


async def main():
    engine.echo = False
    try:
        await check_creation()
        await check_save_cancel_race(True)
        await check_save_cancel_race(False)
        await engine.dispose()
        await check_reused_session()
        # Synthetic updates open several contexts within one second. The
        # library has only 100 possible intent IDs per second. Keep unrelated
        # context collisions out of this check, leaving draft UUIDs untouched.
        with patch(
            "aiogram_dialog.api.entities.stack.new_id",
            side_effect=(f"dlg{i}" for i in range(100)),
        ):
            await check_dialog()
    finally:
        await engine.dispose()


asyncio.run(main())
