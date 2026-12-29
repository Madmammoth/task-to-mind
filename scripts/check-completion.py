"""Run against the isolated, migrated smoke database with Telegram stubbed."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, func, select, text, update

from app.core.db.session import engine, session_maker
from app.modules.todo.crud.task_list import fetch_user_lists_raw
from app.modules.todo.facade import task as facade
from app.modules.todo.facade.user import upsert_user_with_log
from app.modules.todo.models import (
    AccessRoleEnum,
    ActivityLog,
    LevelEnum,
    ListAccess,
    SystemListTypeEnum,
    Task,
    TaskAccess,
    TaskInList,
    TaskList,
    TaskStatusEnum,
    UserAchievement,
    UserStats,
)
from app.modules.todo.services import task as service
from app.modules.todo.ui.dialogs.task_actions.handlers import go_complete_yes


async def wait_for_blocked_request(session, request):
    """Use the blocking connection itself so the two-connection smoke DB suffices."""
    async with asyncio.timeout(5):
        while not await session.scalar(
            text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
        ):
            assert not request.done(), "Request finished without waiting for the lock"
            await asyncio.sleep(0.01)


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

    async def make_task(reverse=False):
        async with session_maker.begin() as session:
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
            roles = [
                (owner, AccessRoleEnum.OWNER),
                (editor, AccessRoleEnum.EDITOR),
                (viewer, AccessRoleEnum.VIEWER),
            ]
            for uid, role in reversed(roles) if reverse else roles:
                session.add(
                    TaskAccess(task_id=tid, user_id=uid, role=role, granted_by=owner)
                )

            return tid

    tid = await make_task()

    async def click(uid=owner, list_id=inbox, task_id=tid):
        async with session_maker() as session:
            callback = SimpleNamespace(
                from_user=SimpleNamespace(id=uid), message=AsyncMock()
            )
            manager = SimpleNamespace(
                middleware_data={"session": session},
                dialog_data={
                    "task_id": task_id,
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
                assert logs[-1].user_id == editor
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

    # Revoke the editor role after the request has started waiting for the task.
    async with asyncio.TaskGroup() as group:
        async with session_maker.begin() as session:
            await session.get(Task, tid, with_for_update=True)
            pending = group.create_task(click(editor))
            await wait_for_blocked_request(session, pending)
            access = await session.get(TaskAccess, (tid, editor))
            access.role = AccessRoleEnum.VIEWER
    assert not pending.result(), "Revoked editor completed the task"
    await verify(False, 2)
    async with session_maker.begin() as session:
        access = await session.get(TaskAccess, (tid, editor))
        access.role = AccessRoleEnum.EDITOR

    # The editor's access row itself may already be locked by a revocation.
    async with asyncio.TaskGroup() as group:
        async with session_maker.begin() as session:
            await session.execute(
                delete(TaskAccess).filter_by(task_id=tid, user_id=editor)
            )
            pending = group.create_task(click(editor))
            await wait_for_blocked_request(session, pending)
    assert not pending.result()
    await verify(False, 2)
    async with session_maker.begin() as session:
        session.add(
            TaskAccess(
                task_id=tid,
                user_id=editor,
                role=AccessRoleEnum.EDITOR,
                granted_by=owner,
            )
        )

    # Change archive ownership while completion waits on the source link.
    failures = 2
    for remove in (False, True):
        async with asyncio.TaskGroup() as group:
            async with session_maker.begin() as session:
                await session.get(TaskInList, (inbox, tid), with_for_update=True)
                pending = group.create_task(click(editor))
                await wait_for_blocked_request(session, pending)
                access = await session.get(ListAccess, (archive, owner))
                position = access.position
                if remove:
                    await session.delete(access)
                else:
                    access.role = AccessRoleEnum.VIEWER
        assert not pending.result(), "Completed into an inaccessible archive"
        failures += 1
        await verify(False, failures)
        async with session_maker.begin() as session:
            if remove:
                session.add(
                    ListAccess(
                        list_id=archive,
                        user_id=owner,
                        granted_by=owner,
                        role=AccessRoleEnum.OWNER,
                        position=position,
                    )
                )
            else:
                access = await session.get(ListAccess, (archive, owner))
                access.role = AccessRoleEnum.OWNER

    async def try_write(statement):
        # Close without committing so every probe leaves the fixture intact.
        async with session_maker() as session:
            result = await session.execute(statement)
            assert result.rowcount == 1

    async def check_held_lock(statement):
        # Reverse direction: the writer must wait for the finishing transaction.
        blocked = False
        async with asyncio.TaskGroup() as group:

            async def probe(session, **kwargs):
                nonlocal blocked
                if kwargs["success"]:
                    writer = group.create_task(try_write(statement))
                    await wait_for_blocked_request(session, writer)
                    blocked = True
                    raise RuntimeError("Roll back after checking the lock")
                await log_activity(session, **kwargs)

            with patch.object(facade, "log_activity", probe):
                assert not await click(editor)
        # Assertions in the facade alone could be swallowed by its error handling.
        assert blocked, f"Completion did not block {statement}"

    for statement in (
        update(TaskAccess)
        .filter_by(task_id=tid, user_id=editor)
        .values(role=AccessRoleEnum.VIEWER),
        delete(ListAccess).filter_by(list_id=archive, user_id=owner),
        update(ListAccess)
        .filter_by(list_id=archive, user_id=owner)
        .values(role=AccessRoleEnum.VIEWER),
        update(TaskList)
        .filter_by(list_id=archive)
        .values(system_type=SystemListTypeEnum.NONE),
    ):
        await check_held_lock(statement)
        failures += 1
        await verify(False, failures)

    ambiguous_id = await make_task()
    async with session_maker.begin() as session:
        session.add(
            TaskInList(task_id=ambiguous_id, list_id=ids[SystemListTypeEnum.NONE])
        )
    assert not await click(task_id=ambiguous_id)
    async with session_maker() as session:
        assert (
            await session.get(Task, ambiguous_id)
        ).status == TaskStatusEnum.IN_PROGRESS
        assert await service.get_list_for_task(session, ambiguous_id) is None

    async def race(task_id, first, second, fail_first=False):
        # Hold the first transaction just before commit until the second waits.
        async with asyncio.TaskGroup() as group:

            async def delay_commit(session, **kwargs):
                nonlocal waiting
                if kwargs["success"] and kwargs["user_id"] == first:
                    request = group.create_task(click(second, task_id=task_id))
                    await wait_for_blocked_request(session, request)
                    waiting = request
                    if fail_first:
                        raise RuntimeError("Roll back the first completion")
                await log_activity(session, **kwargs)

            waiting = None
            with patch.object(facade, "log_activity", delay_commit):
                result = await click(first, task_id=task_id)
        assert waiting is not None
        assert (result, waiting.result()) == (not fail_first, fail_first)

    # Invalid ownership must never send a shared task to an arbitrary archive.
    for role in (AccessRoleEnum.EDITOR, AccessRoleEnum.OWNER):
        invalid_id = await make_task()
        async with session_maker.begin() as session:
            uid = owner if role == AccessRoleEnum.EDITOR else editor
            access = await session.get(TaskAccess, (invalid_id, uid))
            access.role = role
        assert not await click(editor, task_id=invalid_id)
        async with session_maker() as session:
            saved = await session.get(Task, invalid_id)
            assert saved.status == TaskStatusEnum.IN_PROGRESS
            assert await session.get(TaskInList, (inbox, invalid_id)) is not None

    await race(tid, editor, owner)
    timestamp = await verify(True, failures)
    assert not await click()
    assert await verify(True, failures) == timestamp

    retry_id = await make_task()
    await race(retry_id, owner, editor, fail_first=True)

    # The deadline falls between transaction start and release of the task lock.
    timed_id = await make_task()
    async with asyncio.TaskGroup() as group:
        async with session_maker.begin() as session:
            await session.get(Task, timed_id, with_for_update=True)
            pending = group.create_task(click(task_id=timed_id))
            await wait_for_blocked_request(session, pending)
            await session.execute(
                update(Task)
                .where(Task.task_id == timed_id)
                .values(deadline=func.clock_timestamp())
            )
    assert pending.result()
    async with session_maker() as session:
        timed = await session.get(Task, timed_id)
        assert timed.completed_at < timed.deadline
        for uid in (owner, editor):
            stats = await session.get(UserStats, uid)
            assert stats.tasks_completed_before_deadline == 1
            assert stats.tasks_completed_after_deadline == 0

    # Both transactions must start with the same participant even when task
    # access rows were inserted in opposite order.
    left, right = await make_task(), await make_task(reverse=True)
    upsert = service.upsert_user_stats_on_task_completed
    order = {}
    async with asyncio.TaskGroup() as group:

        async def hold_first_update(session, user_id, updates):
            nonlocal other
            order.setdefault(session, []).append(user_id)
            stats = await upsert(session, user_id, updates)
            if other is None:
                other = group.create_task(click(task_id=right))
                await wait_for_blocked_request(session, other)
            return stats

        other = None
        with patch.object(
            service, "upsert_user_stats_on_task_completed", hold_first_update
        ):
            assert await click(task_id=left)
            assert other is not None and await other
    assert list(order.values()) == [[owner, editor], [owner, editor]]
    async with session_maker() as session:
        for uid in (owner, editor):
            stats = await session.get(UserStats, uid)
            assert stats.tasks_completed == 5
        for task_id in (retry_id, left, right):
            assert (await session.get(Task, task_id)).status == TaskStatusEnum.DONE
            assert await session.get(TaskInList, (archive, task_id)) is not None
    print("Task completion checks passed")


async def main():
    try:
        await check_completion()
    finally:
        await engine.dispose()


asyncio.run(main())
