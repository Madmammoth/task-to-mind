from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.todo.crud.task import get_stats_and_achievs_categories
from app.modules.todo.facade import task as facade
from app.modules.todo.ui.dialogs.task_actions.handlers import go_complete_yes


@pytest.mark.parametrize("failure", ["update", "archive", "commit", "both_logs", None])
async def test_completion_confirmation(monkeypatch, failure):
    session = MagicMock(spec=AsyncSession)
    callback = SimpleNamespace(from_user=SimpleNamespace(id=1), message=AsyncMock())
    manager = SimpleNamespace(
        middleware_data={"session": session},
        dialog_data={"task_id": 2, "selected_list_id": 3, "task_title": "Дело"},
        switch_to=AsyncMock(),
    )
    complete = AsyncMock(return_value={"task_id": 2, "owner_id": 5})
    log = AsyncMock()
    monkeypatch.setattr(facade, "complete_task", complete)
    monkeypatch.setattr(facade, "get_user_archive_list_id", AsyncMock(return_value=4))
    monkeypatch.setattr(facade, "change_list_for_task", AsyncMock(return_value=True))
    monkeypatch.setattr(
        facade, "update_users_stats_achievs_on_task_completed", AsyncMock()
    )
    monkeypatch.setattr(facade, "log_activity", log)
    if failure == "update":
        complete.side_effect = RuntimeError
    elif failure == "archive":
        facade.get_user_archive_list_id.return_value = None
    elif failure == "commit":
        session.begin.return_value.__aexit__.side_effect = [RuntimeError, False]
    elif failure == "both_logs":
        log.side_effect = RuntimeError

    await go_complete_yes(callback, MagicMock(), manager)

    callback.message.answer.assert_awaited_once()
    message = callback.message.answer.await_args.args[0]
    if failure:
        assert "успешно" not in message
        assert "Не удалось" in message
        assert log.await_args.kwargs["success"] is False
        assert session.begin.call_count == 2
    else:
        facade.get_user_archive_list_id.assert_awaited_once_with(session, 5, lock=True)
        assert log.await_args.kwargs["user_id"] == 1
        assert "успешно выполнена" in message
        session.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)
        assert log.await_args.kwargs["success"] is True


@pytest.mark.parametrize(
    "offset, expected", [(-1, "before"), (0, "after"), (1, "after")]
)
def test_deadline_uses_saved_completion_time(offset, expected):
    deadline = datetime(2020, 1, 1, tzinfo=UTC)
    categories = get_stats_and_achievs_categories(
        {"deadline": deadline, "completed_at": deadline + timedelta(seconds=offset)},
        "complete",
    )
    assert [category for category in categories if category.endswith("_deadline")] == [
        f"tasks_completed_{expected}_deadline"
    ]
