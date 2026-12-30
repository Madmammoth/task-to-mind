from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.dialog_serialization import to_dialog_safe
from app.modules.todo.facade import task as facade
from app.modules.todo.models import LevelEnum
from app.modules.todo.ui.dialogs.create_task.handlers import (
    go_save_yes,
    make_default_task_data,
)


@pytest.mark.parametrize(
    "failure", ["insert", "stats", "log", "commit", "both_logs", None]
)
async def test_creation_confirmation(monkeypatch, failure):
    session = MagicMock(spec=AsyncSession)
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=MagicMock(), bot=AsyncMock()
    )
    draft = to_dialog_safe(make_default_task_data(2, "Дело\nОписание"))
    manager = SimpleNamespace(
        middleware_data={"session": session},
        dialog_data=draft.copy(),
        done=AsyncMock(),
    )
    insert = AsyncMock(return_value=(3, 4))
    stats = AsyncMock()
    log = AsyncMock()
    monkeypatch.setattr(facade, "db_add_task", insert)
    monkeypatch.setattr(facade, "update_stats_achievs_on_task_added", stats)
    monkeypatch.setattr(facade, "log_activity", log)
    if failure == "insert":
        insert.side_effect = RuntimeError
    elif failure == "stats":
        stats.side_effect = RuntimeError
    elif failure == "log":
        log.side_effect = [RuntimeError, None]
    elif failure == "both_logs":
        log.side_effect = RuntimeError
    elif failure == "commit":
        session.begin.return_value.__aexit__.side_effect = [RuntimeError, False]

    await go_save_yes(callback, MagicMock(), manager)
    callback.bot.send_message.assert_awaited_once()
    reply = callback.bot.send_message.await_args.kwargs
    if failure:
        assert "Не удалось" in reply["text"]
        assert "успешно" not in reply["text"]
        manager.done.assert_not_awaited()
        assert manager.dialog_data == draft
        if failure != "commit":
            assert log.await_args.kwargs["success"] is False
            assert session.begin.call_count == 2
        else:
            assert "подтвердить" in reply["text"]
    else:
        assert reply["reply_to_message_id"] == 2
        assert "успешно" in reply["text"]
        manager.done.assert_awaited_once()
        session.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)
        assert log.await_args.kwargs == dict(
            action="create_task", success=True, user_id=1, list_id=3, task_id=4
        )


@pytest.mark.parametrize("priority", list(LevelEnum))
@pytest.mark.parametrize("urgency", list(LevelEnum))
async def test_creation_counters(priority, urgency):
    session = MagicMock(spec=AsyncSession)
    session.execute.return_value = MagicMock()
    session.execute.return_value.scalars.return_value.all.return_value = []
    await facade.update_stats_achievs_on_task_added(
        session, 1, {"priority": priority, "urgency": urgency}
    )
    query = session.execute.await_args_list[0].args[0]
    assert query.compile().params[priority.value + "_priority_tasks_created"] == 1
    assert query.compile().params[urgency.value + "_urgency_tasks_created"] == 1
    session.commit.assert_not_awaited()


def test_distinct_drafts_for_identical_messages():
    first = make_default_task_data(1, "Дело")
    second = make_default_task_data(1, "Дело")
    assert first.get("creation_id") != second.get("creation_id")


async def test_legacy_task_fixture_without_dialog_id():
    """The standalone completion check builds its own task outside a dialog."""
    from app.modules.todo.crud.task import create_task

    session = MagicMock(spec=AsyncSession)
    task = await create_task(
        session,
        dict(
            message_id=7,
            task_title="Fixture",
            task_description=None,
            priority=LevelEnum.HIGH,
        ),
    )
    assert task.creation_id is None
    session.flush.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_facade_requires_draft_identity():
    session = MagicMock(spec=AsyncSession)
    result = await facade.add_task_with_stats_achievs_log(session, 1, {})
    assert result is facade.CreationResult.FAILED
    session.begin.assert_not_called()


async def test_legacy_dialog_retries_reuse_identity(monkeypatch):
    from app.modules.todo.ui.dialogs.create_task import handlers

    save = AsyncMock(return_value=facade.CreationResult.UNKNOWN)
    monkeypatch.setattr(handlers, "add_task_with_stats_achievs_log", save)
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=MagicMock(), bot=AsyncMock()
    )
    manager = MagicMock(
        middleware_data={"session": object()}, dialog_data={"message_id": 7}
    )
    manager.current_context.return_value.id = "context"
    for _ in range(2):
        await go_save_yes(callback, MagicMock(), manager)
    first, second = save.await_args_list
    assert (
        first.kwargs["task_data"]["creation_id"]
        == second.kwargs["task_data"]["creation_id"]
    )
