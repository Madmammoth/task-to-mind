import logging
from dataclasses import replace
from types import NoneType

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.state import State
from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager, ShowMode
from aiogram_dialog.api.internal import STORAGE_KEY
from aiogram_dialog.widgets.kbd import Button

from app.modules.todo.ui.dialogs.states import TaskActionsDialogSG

logger = logging.getLogger(__name__)


async def save_dialog_context(
    manager: DialogManager, *, fallback: State | None = None
) -> None:
    """Persist before rendering or answering a callback can interrupt the normal save."""
    storage = manager.middleware_data.get(STORAGE_KEY)
    if storage is None:  # Standalone handler calls have no dialog storage.
        return
    context = manager.current_context()
    if fallback is not None:
        context = replace(context, state=fallback)
    await storage.save_context(context)


async def reply_to_input(
    callback: CallbackQuery, message_id: int | None, text: str
) -> None:
    if callback.message is None or callback.bot is None:
        raise ValueError("Missing chat for dialog reply")
    chat_id = callback.message.chat.id
    try:
        await callback.bot.send_message(
            chat_id=chat_id, text=text, reply_to_message_id=message_id
        )
    except TelegramBadRequest as exc:
        reason = exc.message.lower()
        if not message_id or not any(
            marker in reason
            for marker in (
                "message to be replied not found",
                "reply message not found",
            )
        ):
            raise
        await callback.bot.send_message(chat_id=chat_id, text=text)


async def update_dialog_data_from_start(
    start_data: dict,
    dialog_manager: DialogManager,
):
    logger.debug("Передача в новый диалог start_data=%s", start_data)

    if type(start_data) not in (dict, NoneType):
        raise ValueError("Incorrect start_data type: %s", type(start_data))

    if start_data is None:
        return
    dialog_manager.dialog_data.update(start_data)


async def go_pass(
    callback: CallbackQuery, _widget: Button, _dialog_manager: DialogManager
):
    logger.debug("Функция-заглушка")
    await callback.answer("Эта кнопка пока не работает")


async def update_dialog_data_from_result(
    _start_data, result: dict, dialog_manager: DialogManager
):
    logger.debug("Выполнение действий при закрытии предыдущего диалога")
    logger.debug("result=%s", result)
    if not result:
        return
    dialog_manager.dialog_data.update(result)


async def open_task_card(manager: DialogManager, task_id: int) -> None:
    listing_id = manager.current_context().id
    await manager.start(
        state=TaskActionsDialogSG.main_task_window, data={"task_id": task_id}
    )
    if manager.current_context().id == listing_id:
        # Карточка уже закрылась и показала список внутри start().
        # Пропускаем автоматический show() после обработки нажатия.
        manager.show_mode = ShowMode.NO_UPDATE
