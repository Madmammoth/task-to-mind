import logging
from types import NoneType

from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager, ShowMode
from aiogram_dialog.api.entities import Data
from aiogram_dialog.widgets.kbd import Button

from app.modules.todo.ui.dialogs.states import TaskActionsDialogSG

logger = logging.getLogger(__name__)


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


async def open_task_card(manager: DialogManager, data: Data) -> None:
    listing_id = manager.current_context().id
    await manager.start(state=TaskActionsDialogSG.main_task_window, data=data)
    if manager.current_context().id == listing_id:
        # Карточка уже закрылась и показала список внутри start().
        # Пропускаем автоматический show() после обработки нажатия.
        manager.show_mode = ShowMode.NO_UPDATE
