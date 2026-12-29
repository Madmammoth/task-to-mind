from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import CallbackQuery
from aiogram_dialog import ShowMode
from aiogram_dialog.api.entities import EVENT_CONTEXT_KEY, Stack
from aiogram_dialog.api.internal import CONTEXT_KEY, STACK_KEY, STORAGE_KEY
from aiogram_dialog.manager.manager import ManagerImpl

from app.modules.todo.services import task as service
from app.modules.todo.ui.dialogs.states import (
    TaskActionsDialogSG,
    TasksManagementDialogSG,
)
from app.modules.todo.ui.dialogs.task_actions import getters
from app.modules.todo.ui.dialogs.task_actions.dialog import task_actions_dialog


@pytest.fixture
def card_manager():
    stack = Stack()
    listing = stack.push(TasksManagementDialogSG.main_tasks_window, None)
    card = stack.push(TaskActionsDialogSG.main_task_window, None)
    card.dialog_data["task_title"] = "Старое название"
    storage = AsyncMock()
    storage.load_context.return_value = listing
    parent = AsyncMock()
    registry = Mock()
    registry.find_dialog.side_effect = {
        listing.state: parent,
        card.state: task_actions_dialog,
    }.__getitem__
    manager = ManagerImpl(
        event=Mock(spec=CallbackQuery, answer=AsyncMock(), message=None),
        message_manager=AsyncMock(),
        media_id_storage=Mock(),
        registry=registry,
        router=Mock(),
        data={
            STACK_KEY: stack,
            CONTEXT_KEY: card,
            STORAGE_KEY: storage,
            "session": object(),
            "bot": Mock(),
            "event_from_user": SimpleNamespace(id=7),
        },
    )
    return manager, listing, parent


@pytest.mark.parametrize("missing", ["task_id", "task", "list", "access"])
async def test_unavailable_task(monkeypatch, missing, card_manager):
    manager, listing, parent = card_manager
    if missing != "task_id":
        manager.dialog_data["task_id"] = 42

    for key, name in [
        ("task", "get_task_for_user"),
        ("list", "get_list_for_task"),
        ("access", "get_task_access"),
    ]:
        read = AsyncMock(return_value=None if key == missing else object())
        monkeypatch.setattr(service, name, read)
    mark = AsyncMock()
    monkeypatch.setattr(getters, "mark_task_in_process", mark)

    message = await task_actions_dialog.render(manager)

    manager.event.answer.assert_awaited_once_with("Задача недоступна.")
    assert manager.current_context() is listing
    assert manager.current_stack().intents == [listing.id]
    manager.message_manager.show_message.assert_not_awaited()
    assert manager.show_mode == ShowMode.AUTO
    parent.render.assert_awaited_once_with(manager)
    assert message is parent.render.return_value
    mark.assert_not_awaited()


async def test_available_task(monkeypatch, card_manager):
    manager, _, parent = card_manager
    manager.dialog_data["task_id"] = 42
    manager.middleware_data["dialog_manager"] = manager
    manager.middleware_data["event_chat"] = Mock()
    manager.middleware_data[EVENT_CONTEXT_KEY] = SimpleNamespace(
        thread_id=None, business_connection_id=None
    )
    read = AsyncMock(return_value=(object(), object(), object(), "UTC"))
    monkeypatch.setattr(getters, "get_full_task_info", read)
    data = {
        "task_title": "Купить хлеб",
        "selected_list_title": "Покупки",
        "priority_label": "Обычный",
        "urgency_label": "Обычная",
        "status_label": "В работе",
        "status": "in_process",
        "completed_at": None,
        "canceled_at": None,
        "deadline": None,
        "is_recurring": False,
        "remind": False,
    }
    monkeypatch.setattr(getters, "make_task_data_for_dialog", Mock(return_value=data))

    message = await task_actions_dialog.render(manager)

    assert message.text.startswith("Купить хлеб")
    assert message.reply_markup.inline_keyboard
    read.assert_awaited_once_with(manager.middleware_data["session"], 7, 42)
    manager.event.answer.assert_not_awaited()
    parent.render.assert_not_awaited()
