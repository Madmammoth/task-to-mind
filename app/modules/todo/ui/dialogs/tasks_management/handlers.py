import logging
from typing import cast

from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager, SubManager
from aiogram_dialog.widgets.kbd import Button

from app.modules.todo.ui.dialogs.common.handlers import open_task_card

logger = logging.getLogger(__name__)


async def go_selected_task(
    callback: CallbackQuery,
    _widget: Button,
    dialog_manager: DialogManager,
) -> None:
    sub_manager = cast(SubManager, dialog_manager)
    task_id = int(sub_manager.item_id)
    logger.debug(
        "Пользователь id=%d выбрал задачу id=%d", callback.from_user.id, task_id
    )
    await open_task_card(sub_manager.manager, task_id)
