import logging
from typing import Any, Callable, Awaitable, TypeVar

from aiogram.types import Message
from aiogram_dialog import DialogManager, ShowMode, Window
from aiogram_dialog.widgets.input import MessageInput, ManagedTextInput, TextInput
from aiogram_dialog.widgets.input.text import OnSuccess

from app.modules.todo.ui.dialogs.states import PredictSG

logger = logging.getLogger(__name__)

T = TypeVar("T")


async def default_text_input_handler(
    message: Message,
    _widget: ManagedTextInput[str],
    dialog_manager: DialogManager,
    _text: str,
) -> None:
    logger.debug("Переход к окну определения смысла сообщения пользователя")
    return_to = dialog_manager.current_context().state.state
    data = {
        "message_id": message.message_id,
        "text": message.html_text,
        "return_to": return_to,
    }
    await dialog_manager.start(
        state=PredictSG.predict_window,
        data=data,
        show_mode=ShowMode.DELETE_AND_SEND,
    )


async def default_not_text_input_handler(
    message: Message,
    _widget: MessageInput,
    dialog_manager: DialogManager,
) -> None:
    logger.debug("Реакция на нетекстовое сообщение пользователя")
    await message.answer("Пожалуйста, пользуйся кнопками 🙂")
    await dialog_manager.show(ShowMode.DELETE_AND_SEND)
    dialog_manager.show_mode = ShowMode.NO_UPDATE


class WindowWithInput(Window):
    def __init__(
        self,
        *widgets: Any,
        text_input_handler: OnSuccess[Any] = default_text_input_handler,
        not_text_input_handler: Callable[
            [Message, MessageInput, DialogManager], Awaitable[Any]
        ] = default_not_text_input_handler,
        **kwargs: Any,
    ) -> None:
        input_widgets = [
            TextInput(id="text_input", on_success=text_input_handler),
            MessageInput(not_text_input_handler),
        ]
        widgets = (*widgets, *input_widgets)
        super().__init__(*widgets, **kwargs)


class WindowWithoutInput(Window):
    def __init__(
        self,
        *widgets: Any,
        not_text_input_handler: Callable[
            ..., Awaitable[Any]
        ] = default_not_text_input_handler,
        **kwargs: Any,
    ) -> None:
        input_widget = MessageInput(not_text_input_handler)
        widgets = (*widgets, input_widget)
        super().__init__(*widgets, **kwargs)
