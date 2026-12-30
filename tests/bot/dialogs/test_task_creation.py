from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils.dialog_serialization import to_dialog_safe
from app.modules.todo.facade import task as facade
from app.modules.todo.models import LevelEnum
from app.modules.todo.ui.dialogs.states import CreateTaskDialogSG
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
        switch_to=AsyncMock(),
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
    if failure == "commit":
        manager.switch_to.assert_awaited_once_with(
            CreateTaskDialogSG.verify_creation_window
        )
        callback.bot.send_message.assert_not_awaited()
        manager.done.assert_not_awaited()
        assert manager.dialog_data == draft
        return
    callback.bot.send_message.assert_awaited_once()
    reply = callback.bot.send_message.await_args.kwargs
    if failure:
        assert "Не удалось" in reply["text"]
        assert "успешно" not in reply["text"]
        manager.done.assert_not_awaited()
        assert manager.dialog_data == draft
        assert log.await_args.kwargs["success"] is False
        assert session.begin.call_count == 2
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
        switch_to=AsyncMock(),
        middleware_data={"session": object()},
        dialog_data={"message_id": 7},
    )
    manager.current_context.return_value.id = "context"
    for _ in range(2):
        await go_save_yes(callback, MagicMock(), manager)
    first, second = save.await_args_list
    assert (
        first.kwargs["task_data"]["creation_id"]
        == second.kwargs["task_data"]["creation_id"]
    )


@pytest.mark.parametrize("predicted", [True, False])
async def test_long_title_requires_correction(predicted):
    from app.modules.todo.ui.dialogs.create_task.handlers import correct_text_task_input
    from app.modules.todo.ui.dialogs.start.handlers import go_create_task

    text = "я" * 65 + "\nОписание"
    manager = AsyncMock(
        dialog_data={"message_id": 7, "text": text} if predicted else {}
    )
    if predicted:
        await go_create_task(None, None, manager)
        state = manager.start.await_args.kwargs["state"]
    else:
        await correct_text_task_input(
            SimpleNamespace(message_id=7, html_text=text), None, manager, text
        )
        state = manager.switch_to.await_args.kwargs["state"]
    assert state.state.endswith(":correct_title_window")


async def test_missing_original_message(monkeypatch):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage
    from app.modules.todo.ui.dialogs.create_task import handlers

    monkeypatch.setattr(
        handlers,
        "add_task_with_stats_achievs_log",
        AsyncMock(return_value=facade.CreationResult.CREATED),
    )
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=MagicMock(), bot=AsyncMock()
    )
    manager = AsyncMock(
        middleware_data={"session": object()},
        dialog_data=to_dialog_safe(make_default_task_data(2, "Дело")),
    )
    callback.bot.send_message.side_effect = [
        TelegramBadRequest(
            method=SendMessage(chat_id=1, text="ok"),
            message="message to be replied not found",
        ),
        None,
    ]
    await go_save_yes(callback, None, manager)
    assert "reply_to_message_id" not in callback.bot.send_message.await_args.kwargs
    manager.done.assert_awaited_once()


async def test_reopening_prediction_reuses_same_operation():
    from app.modules.todo.ui.dialogs.start.handlers import go_create_task

    manager = AsyncMock(dialog_data={"message_id": 1, "text": "Дело"})
    for _ in range(2):
        await go_create_task(None, None, manager)
    first, second = manager.start.await_args_list
    assert first.kwargs["data"]["creation_id"] == second.kwargs["data"]["creation_id"]


async def test_network_failure_does_not_offer_cancellation(monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage
    from app.modules.todo.ui.dialogs.create_task import handlers

    monkeypatch.setattr(
        handlers,
        "add_task_with_stats_achievs_log",
        AsyncMock(return_value=facade.CreationResult.CREATED),
    )
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=MagicMock(), bot=AsyncMock()
    )
    manager = AsyncMock(
        middleware_data={"session": object()},
        dialog_data=to_dialog_safe(make_default_task_data(2, "Дело")),
    )
    callback.bot.send_message.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=1, text="ok"), message="timeout"
    )
    await go_save_yes(callback, None, manager)
    manager.switch_to.assert_awaited_once_with(
        CreateTaskDialogSG.verify_creation_window
    )
    callback.bot.send_message.assert_awaited_once()
    manager.done.assert_not_awaited()


async def test_denied_list_cannot_hide_lookup_error(monkeypatch):
    session = MagicMock(spec=AsyncSession)
    data = make_default_task_data(2, "Дело")
    monkeypatch.setattr(
        facade, "db_add_task", AsyncMock(side_effect=facade.CreationListUnavailable)
    )
    monkeypatch.setattr(
        facade, "owns_created_task", AsyncMock(side_effect=RuntimeError)
    )
    assert (
        await facade.add_task_with_stats_achievs_log(session, 1, data)
        is facade.CreationResult.UNKNOWN
    )


@pytest.mark.parametrize(
    "failure", ["lock_creation", "creation_cancelled", "owns_created_task"]
)
async def test_failed_verification_is_not_a_failed_creation(monkeypatch, failure):
    session = MagicMock(spec=AsyncSession)
    insert = AsyncMock(return_value=(3, 4))
    log = AsyncMock()
    monkeypatch.setattr(facade, "creation_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(facade, failure, AsyncMock(side_effect=ConnectionError))
    monkeypatch.setattr(facade, "db_add_task", insert)
    monkeypatch.setattr(facade, "log_activity", log)
    result = await facade.add_task_with_stats_achievs_log(
        session, 1, make_default_task_data(2, "Дело"), verify_previous=True
    )
    assert result is facade.CreationResult.UNKNOWN
    insert.assert_not_awaited()
    log.assert_not_awaited()


@pytest.mark.parametrize("fail_insert", [True, False])
async def test_missing_task_after_verification_allows_new_attempt(
    monkeypatch, fail_insert
):
    session = MagicMock(spec=AsyncSession)
    log = AsyncMock()
    insert = AsyncMock(
        return_value=(3, 4), side_effect=RuntimeError if fail_insert else None
    )
    monkeypatch.setattr(facade, "creation_cancelled", AsyncMock(return_value=False))
    monkeypatch.setattr(facade, "owns_created_task", AsyncMock(return_value=None))
    monkeypatch.setattr(facade, "db_add_task", insert)
    monkeypatch.setattr(facade, "update_stats_achievs_on_task_added", AsyncMock())
    monkeypatch.setattr(facade, "log_activity", log)
    result = await facade.add_task_with_stats_achievs_log(
        session, 1, make_default_task_data(2, "Дело"), verify_previous=True
    )
    expected = (
        facade.CreationResult.FAILED if fail_insert else facade.CreationResult.CREATED
    )
    assert result is expected
    insert.assert_awaited_once()
    log.assert_awaited_once()
    assert log.await_args.kwargs["success"] is not fail_insert


async def test_cancel_after_save_cannot_report_cancellation(monkeypatch):
    from app.modules.todo.ui.dialogs.create_task.handlers import go_cancel_yes

    session = MagicMock(spec=AsyncSession)
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=MagicMock(), bot=AsyncMock()
    )
    manager = AsyncMock(
        middleware_data={"session": session},
        dialog_data=to_dialog_safe(make_default_task_data(2, "Дело")),
    )
    monkeypatch.setattr(facade, "owns_created_task", AsyncMock(return_value=True))
    await go_cancel_yes(callback, None, manager)
    assert "уже была" in callback.bot.send_message.await_args.kwargs["text"]
    manager.done.assert_awaited_once()


async def test_cancel_cannot_assume_missing_ownership_means_missing_task(monkeypatch):
    # The task still exists, but the actor no longer holds the owner role.
    session = MagicMock(spec=AsyncSession)
    monkeypatch.setattr(facade, "owns_created_task", AsyncMock(return_value=False))
    monkeypatch.setattr(facade, "creation_cancelled", AsyncMock(return_value=False))
    data = make_default_task_data(2, "Дело")
    result = await facade.cancel_task_creation(session, 1, data["creation_id"])
    assert result is facade.CreationResult.UNKNOWN
    session.add.assert_not_called()
