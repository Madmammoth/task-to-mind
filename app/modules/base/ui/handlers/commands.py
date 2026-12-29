import logging

from aiogram import Router
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, User
from aiogram_dialog import DialogManager, StartMode, ShowMode
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.todo.ui.dialogs.states import StartSG, HelpSG
from app.modules.todo.facade.user import upsert_user_with_log

logger = logging.getLogger(__name__)

commands_router = Router()


async def register_user(message: Message, session: AsyncSession) -> User | None:
    user = message.from_user
    if user is None:
        return None
    if await upsert_user_with_log(
        session,
        user_id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        username=user.username,
    ):
        return user
    await message.answer(
        "Не удалось сохранить профиль. Попробуйте повторить команду позже."
    )
    return None


@commands_router.message(CommandStart())
async def cmd_start(
    message: Message, dialog_manager: DialogManager, session: AsyncSession
) -> None:
    logger.debug("Сообщение попало в хэндлер %s", cmd_start.__name__)
    user = await register_user(message, session)
    if user is None:
        return
    await message.answer(
        f"Приветствую, {user.first_name}!\n\nЯ — бот, который со временем "
        "станет твоим удобным и надёжным планировщиком дел, "
        "умным каталогизатором всех твоих пересланных сообщений, "
        "твоей второй памятью и даже — твоим вторым мозгом!\n\n"
        "Но пока я могу следующее:\n1. Сохранить твою задачу."
    )
    await dialog_manager.start(
        state=StartSG.start_window,
        mode=StartMode.RESET_STACK,
        show_mode=ShowMode.DELETE_AND_SEND,
    )


@commands_router.message(Command("help"))
async def cmd_help(
    message: Message, dialog_manager: DialogManager, session: AsyncSession
) -> None:
    logger.debug("Сообщение попало в хэндлер %s", cmd_help.__name__)
    if await register_user(message, session) is None:
        return

    await dialog_manager.start(
        state=HelpSG.help_window,
        show_mode=ShowMode.DELETE_AND_SEND,
    )
