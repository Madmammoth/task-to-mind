"""Run against the isolated, migrated smoke database with Telegram stubbed."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from app.core.db.session import engine, session_maker
from app.modules.todo.crud.task_list import fetch_user_lists_raw
from app.modules.todo.facade import task as facade
from app.modules.todo.facade.user import upsert_user_with_log
from app.modules.todo.models import (
    AccessRoleEnum,
    ActivityLog,
    LevelEnum,
    SystemListTypeEnum,
    Task,
    TaskAccess,
    TaskInList,
    TaskStatusEnum,
    UserAchievement,
    UserStats,
)
from app.modules.todo.ui.dialogs.task_actions.handlers import go_complete_yes


async def check_completion():
    owner, editor, viewer = 701, 702, 703
    async with session_maker() as session:
        for uid in (owner, editor, viewer):
            assert await upsert_user_with_log(session, uid, "Smoke")
        async with session.begin():
            lists = await fetch_user_lists_raw(session, owner)
            ids = {row.system_type: row.list_id for row in lists}
            inbox = ids[SystemListTypeEnum.INBOX]
            archive = ids[SystemListTypeEnum.ARCHIVE]
            task = Task(
                message_id=1,
                title="Smoke",
                priority=LevelEnum.HIGH,
                status=TaskStatusEnum.IN_PROGRESS,
                is_shared=True,
            )
            session.add(task)
            await session.flush()
            tid = task.task_id
            session.add(TaskInList(task_id=tid, list_id=inbox))
            for uid, role in [
                (owner, AccessRoleEnum.OWNER),
                (editor, AccessRoleEnum.EDITOR),
                (viewer, AccessRoleEnum.VIEWER),
            ]:
                session.add(
                    TaskAccess(task_id=tid, user_id=uid, role=role, granted_by=owner)
                )

    async def click(uid=owner, list_id=inbox):
        async with session_maker() as session:
            callback = SimpleNamespace(
                from_user=SimpleNamespace(id=uid), message=AsyncMock()
            )
            manager = SimpleNamespace(
                middleware_data={"session": session},
                dialog_data={
                    "task_id": tid,
                    "task_title": "Smoke",
                    "selected_list_id": list_id,
                    "priority": "low",
                    "urgency": "low",
                },
                switch_to=AsyncMock(),
            )
            await go_complete_yes(callback, None, manager)
            callback.message.answer.assert_awaited_once()
            return "успешно выполнена" in callback.message.answer.await_args.args[0]

    async def verify(done, failures):
        async with session_maker() as session:
            saved = await session.get(Task, tid)
            assert saved.status == (
                TaskStatusEnum.DONE if done else TaskStatusEnum.IN_PROGRESS
            )
            assert (saved.completed_at is not None) == done
            link = (
                await session.scalars(select(TaskInList).filter_by(task_id=tid))
            ).one()
            assert link.list_id == (archive if done else inbox)
            assert link.previous_list_id == (inbox if done else None)
            for uid in (owner, editor, viewer):
                count = int(done and uid != viewer)
                stats = await session.get(UserStats, uid)
                assert (
                    stats.tasks_completed
                    == stats.high_priority_tasks_completed
                    == count
                )
                assert (
                    stats.medium_urgency_tasks_completed
                    == stats.shared_tasks_completed
                    == count
                )
                award = await session.get(UserAchievement, (uid, 6))  # Первый успех
                if count:
                    assert (
                        award.is_completed and award.progress == 1 and award.unlocked_at
                    )
                else:
                    assert award is None
            logs = (
                await session.scalars(
                    select(ActivityLog)
                    .filter_by(task_id=tid, action="complete_task")
                    .order_by(ActivityLog.log_id)
                )
            ).all()
            assert [log.success for log in logs] == [False] * failures + [True] * int(
                done
            )
            if done:
                assert logs[-1].extra == {"old_list_id": inbox, "new_list_id": archive}
            return saved.completed_at

    assert not await click(viewer)
    await verify(False, 0)
    assert not await click(list_id=-1)
    await verify(False, 1)

    log_activity = facade.log_activity

    async def break_success_insert(session, **kwargs):
        if kwargs["success"]:
            kwargs["user_id"] = -1  # Foreign key violation during commit.
        await log_activity(session, **kwargs)

    with patch.object(facade, "log_activity", break_success_insert):
        assert not await click()
    await verify(False, 2)

    async with asyncio.timeout(10):
        assert sorted(await asyncio.gather(click(), click())) == [False, True]
    timestamp = await verify(True, 2)
    assert not await click()
    assert await verify(True, 2) == timestamp
    print("Task completion checks passed")


async def main():
    try:
        await check_completion()
    finally:
        await engine.dispose()


asyncio.run(main())
