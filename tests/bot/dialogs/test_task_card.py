from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import CallbackQuery, Chat, Message, User
from aiogram_dialog import ShowMode
from aiogram_dialog.api.entities import EVENT_CONTEXT_KEY, Stack
from aiogram_dialog.api.internal import CONTEXT_KEY, STACK_KEY, STORAGE_KEY
from aiogram_dialog.manager.manager import ManagerImpl
from aiogram_dialog.manager.message_manager import MessageManager

from app.core.utils.dialog_serialization import to_dialog_safe
from app.modules.todo.services import task as service
from app.modules.todo.ui.dialogs.lists_managment import getters as lists
from app.modules.todo.ui.dialogs.lists_managment.dialog import lists_management_dialog
from app.modules.todo.ui.dialogs.states import (
    ListsManagementDialogSG,
    TaskActionsDialogSG,
    TasksManagementDialogSG,
)
from app.modules.todo.ui.dialogs.task_actions import getters
from app.modules.todo.ui.dialogs.task_actions.dialog import task_actions_dialog
from app.modules.todo.ui.dialogs.tasks_management import getters as tasks
from app.modules.todo.ui.dialogs.tasks_management.dialog import tasks_management_dialog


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


async def test_unrelated_notification_error_propagates(card_manager):
    manager, _, _ = card_manager
    manager.event.answer.side_effect = TelegramBadRequest(
        method=AnswerCallbackQuery(callback_query_id="cb"),
        message="Bad Request: message is too long",
    )
    with pytest.raises(TelegramBadRequest, match="message is too long"):
        await task_actions_dialog.render(manager)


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


@pytest.mark.parametrize(
    ("custom_list", "cached"),
    [
        pytest.param(False, True, id="all"),
        pytest.param(True, True, id="custom"),
        pytest.param(True, False, id="custom-uncached"),
    ],
)
@pytest.mark.parametrize("expired", [False, True], ids=["valid", "expired"])
async def test_unavailable_task_callback(monkeypatch, custom_list, cached, expired):
    read = AsyncMock(return_value=[])
    if custom_list:
        parent = lists_management_dialog
        state = ListsManagementDialogSG.list_with_tasks
        monkeypatch.setattr(lists, "get_user_tasks_in_list", read)
        sublists = AsyncMock(return_value=[])
        monkeypatch.setattr(lists, "get_user_sub_lists_in_list", sublists)
    else:
        parent = tasks_management_dialog
        state = TasksManagementDialogSG.main_tasks_window
        monkeypatch.setattr(tasks, "get_user_tasks", read)

    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "get_task_for_user", lookup)
    stack = Stack()
    listing = stack.push(state, None)
    listing.dialog_data.update(
        to_dialog_safe(
            {
                "tasks": {42: "Старая задача"} if cached else {},
                "selected_list_id": 5,
                "lists": {5: "Дом"},
            }
        )
    )
    storage = AsyncMock()
    storage.load_context.return_value = listing
    registry = Mock()
    registry.find_dialog.side_effect = {
        state: parent,
        TaskActionsDialogSG.main_task_window: task_actions_dialog,
    }.__getitem__
    chat = Chat(id=7, type="private")
    user = User(id=7, first_name="Test", is_bot=False)
    message = Message(message_id=3, chat=chat, date=1, text="Старый список")
    callback = CallbackQuery(
        id="cb",
        from_user=user,
        chat_instance="chat",
        message=message,
        data="tasks_search:42:select_task",
    )
    bot = AsyncMock()
    bot.edit_message_text.return_value = message
    answer = AsyncMock()
    if expired:
        error = TelegramBadRequest(
            method=AnswerCallbackQuery(callback_query_id="cb"),
            message="Bad Request: query is too old and response timeout expired or query ID is invalid",
        )
        answer.side_effect = error
        bot.answer_callback_query.side_effect = error
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    manager = ManagerImpl(
        event=callback,
        message_manager=MessageManager(),
        media_id_storage=Mock(),
        registry=registry,
        router=Mock(),
        data={
            STACK_KEY: stack,
            CONTEXT_KEY: listing,
            STORAGE_KEY: storage,
            EVENT_CONTEXT_KEY: SimpleNamespace(
                chat=chat, thread_id=None, business_connection_id=None
            ),
            "session": object(),
            "bot": bot,
            "event_from_user": user,
            "event_chat": chat,
        },
    )
    manager.middleware_data["dialog_manager"] = manager

    await parent._callback_handler(callback, manager)

    assert manager.current_context() is listing
    assert stack.intents == [listing.id]
    lookup.assert_awaited_once_with(manager.middleware_data["session"], 7, 42)
    answer.assert_awaited_once_with("Задача недоступна.")
    read.assert_awaited_once()
    if custom_list:
        sublists.assert_awaited_once()
    bot.edit_message_text.assert_awaited_once()
    text = bot.edit_message_text.await_args.kwargs["text"]
    assert ("Задача недоступна." in text) == expired
