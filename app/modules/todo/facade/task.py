import logging
from enum import Enum, auto
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.todo.crud.task import (
    creation_cancelled,
    lock_creation,
    record_creation_cancellation,
    owns_created_task,
    complete_task,
    change_list_for_task,
    not_complete_task,
    cancel_task,
    not_cancel_task,
    db_delete_task,
)
from app.modules.todo.crud.task_list import (
    get_user_archive_list_id,
    get_previous_list_id,
    get_user_trash_list_id,
)
from app.modules.todo.crud.tracking import log_activity
from app.modules.todo.models import LevelEnum, TaskStatusEnum
from app.modules.todo.services.achievement import update_stats_achievs_on_task_added
from app.modules.todo.services.task import (
    CreationListUnavailable,
    db_add_task,
    update_users_stats_achievs_on_task_completed,
    update_users_stats_achievs_on_task_uncompleted,
    update_users_stats_achievs_on_task_canceled,
    update_users_stats_achievs_on_task_uncanceled,
)

logger = logging.getLogger(__name__)


class CreationResult(Enum):
    CREATED = auto()
    ALREADY_CREATED = auto()
    CANCELLED = auto()
    LIST_UNAVAILABLE = auto()
    FAILED = auto()
    UNKNOWN = auto()


async def cancel_task_creation(
    session: AsyncSession, user_id: int, creation_id: str
) -> CreationResult:
    """Resolve the draft without deleting or modifying a committed task."""
    try:
        key = UUID(creation_id)
        async with session.begin():
            await lock_creation(session, key, cancel=True)
            owned = await owns_created_task(session, user_id, key)
            if owned is not None:
                return (
                    CreationResult.ALREADY_CREATED if owned else CreationResult.UNKNOWN
                )
            if not await creation_cancelled(session, user_id, key):
                record_creation_cancellation(session, user_id, key)
    except Exception:
        logger.exception("Could not confirm cancellation for user %d", user_id)
        return CreationResult.UNKNOWN
    return CreationResult.CANCELLED


async def add_task_with_stats_achievs_log(
    session: AsyncSession,
    user_id: int,
    task_data: dict[str, Any],
    *,
    verify_previous: bool = False,
) -> CreationResult:
    if not task_data.get("creation_id"):
        return CreationResult.FAILED
    task_data = {"priority": LevelEnum.LOW, "urgency": LevelEnum.LOW, **task_data}
    committing = False
    checking_previous = verify_previous
    try:
        async with session.begin():
            key = UUID(task_data["creation_id"])
            await lock_creation(session, key, cancel=False)
            if await creation_cancelled(session, user_id, key):
                return CreationResult.CANCELLED
            if checking_previous:
                owned = await owns_created_task(session, user_id, key)
                if owned is not None:
                    return (
                        CreationResult.ALREADY_CREATED
                        if owned
                        else CreationResult.UNKNOWN
                    )
                # Only a missing task allows a fresh attempt and its failure log.
                checking_previous = False
            list_id, task_id = await db_add_task(session, user_id, task_data)
            await update_stats_achievs_on_task_added(session, user_id, task_data)
            await log_activity(
                session,
                action="create_task",
                success=True,
                user_id=user_id,
                list_id=list_id,
                task_id=task_id,
            )
            await session.flush()
            committing = True
    except Exception as exc:
        # A lost COMMIT response does not imply rollback. A server rejection
        # (e.g. a deferred constraint) does, even if all flushes succeeded.
        state = (
            getattr(exc.orig, "sqlstate", None) if isinstance(exc, DBAPIError) else None
        )
        if checking_previous or (
            committing and (not state or state.startswith("08") or state == "40003")
        ):
            logger.exception("Could not confirm task creation for user %d", user_id)
            return CreationResult.UNKNOWN

        denied = isinstance(exc, CreationListUnavailable)
        duplicate = (
            isinstance(exc, IntegrityError)
            and getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "uq_tasks_creation_id"
        )
        if not denied and not duplicate:
            logger.exception("Failed to create task for user %d", user_id)
        try:
            async with session.begin():
                # A concurrent insert waits on the unique index. After rollback
                # a fresh transaction can see the winner, even after list revocation.
                if (duplicate or denied) and await owns_created_task(
                    session, user_id, UUID(task_data["creation_id"])
                ):
                    return CreationResult.ALREADY_CREATED
                await log_activity(
                    session, action="create_task", success=False, user_id=user_id
                )
        except Exception:
            logger.exception(
                "Failed to check or record creation failure for user %d", user_id
            )
            if duplicate or denied:
                return CreationResult.UNKNOWN
        return CreationResult.LIST_UNAVAILABLE if denied else CreationResult.FAILED
    return CreationResult.CREATED


async def complete_task_with_stats_achievs_log(
    session: AsyncSession,
    user_id: int,
    task_data: dict[str, Any],
) -> bool:
    """Confirm completion only after all changes and the activity log commit."""
    task_id = task_data.get("task_id")
    list_id = task_data.get("selected_list_id")
    if not isinstance(task_id, int) or not isinstance(list_id, int):
        return False

    try:
        async with session.begin():
            completed = await complete_task(session, task_id, user_id)
            if completed is None:
                # A stale or unauthorized callback must not award progress.
                return False
            archive_id = await get_user_archive_list_id(
                session, completed["owner_id"], lock=True
            )
            if archive_id is None or archive_id == list_id:
                raise ValueError("No valid archive for task")
            if not await change_list_for_task(session, task_id, list_id, archive_id):
                raise ValueError("Task is no longer in the selected list")
            await update_users_stats_achievs_on_task_completed(session, completed)
            await log_activity(
                session,
                action="complete_task",
                success=True,
                user_id=user_id,
                task_id=task_id,
                extra={"old_list_id": list_id, "new_list_id": archive_id},
            )
    except Exception:
        logger.exception("Failed to complete task %d", task_id)
        try:
            async with session.begin():
                await log_activity(
                    session,
                    action="complete_task",
                    success=False,
                    user_id=user_id,
                    task_id=task_id,
                )
        except Exception:
            logger.exception("Failed to record completion failure for task %d", task_id)
        return False
    return True


async def not_complete_task_with_stats_achievs_log(
    session: AsyncSession,
    user_id: int,
    task_data: dict,
):
    """
    Обновляет базу данных при возвращении задачи в работу
    :param session: сессия СУБД
    :param user_id: ID пользователя,
    который возвращает задачу в работу
    :param task_data: параметры возвращаемой в работу задачи
    :return: None
    """
    task_id = task_data.get("task_id")
    logger.debug(
        "Обновление базы данных при возвращении пользователем id=%d в работу задачи id=%d",
        user_id,
        task_id,
    )
    try:
        await not_complete_task(session, task_id)
        list_id = task_data.get("selected_list_id")
        previous_list_id = await get_previous_list_id(session, task_id, list_id)
        await change_list_for_task(session, task_id, list_id, previous_list_id)
        await update_users_stats_achievs_on_task_uncompleted(session, task_data)
        await log_activity(
            session,
            action="not_complete_task",
            success=True,
            user_id=user_id,
            task_id=task_id,
        )
        logger.debug(
            "Обновлена база данных при возвращении "
            "пользователем id=%d в работу задачи id=%d",
            user_id,
            task_id,
        )
    except Exception as e:
        logger.exception(
            "Ошибка при обновлении базы данных при возвращении "
            "пользователем id=%d в работу задачи id=%d: %s",
            user_id,
            task_id,
            e,
        )
        await log_activity(
            session,
            action="not_complete_task",
            success=False,
            user_id=user_id,
            task_id=task_id,
        )


async def cancel_task_with_stats_achievs_log(
    session: AsyncSession,
    user_id: int,
    task_data: dict,
):
    """
    Обновляет базу данных при отмене задачи
    :param session: сессия СУБД
    :param user_id: ID пользователя, который отменяет задачу
    :param task_data: параметры отменяемой задачи
    :return: None
    """
    logger.debug(
        "Обновление базы данных при отмене пользователем id=%d задачи...", user_id
    )
    task_id = task_data.get("task_id")
    logger.debug("...id=%d", task_id)
    try:
        await cancel_task(session, task_id)
        list_id = task_data.get("selected_list_id")
        trash_list_id = await get_user_trash_list_id(session, user_id)
        await change_list_for_task(session, task_id, list_id, trash_list_id)
        await update_users_stats_achievs_on_task_canceled(session, task_data)
        await log_activity(
            session,
            action="cancel_task",
            success=True,
            user_id=user_id,
            task_id=task_id,
            old_value=task_data.get("status"),
            new_value=TaskStatusEnum.CANCELED,
            extra={"old_list_id": list_id, "new_list_id": trash_list_id},
        )
        logger.debug(
            "Обновлена база данных при отмене пользователем id=%d задачи id=%d",
            user_id,
            task_id,
        )
    except Exception as e:
        logger.exception(
            "Ошибка при обновлении базы данных при отмене "
            "пользователем id=%d задачи id=%d: %s",
            user_id,
            task_id,
            e,
        )
        await log_activity(
            session,
            action="cancel_task",
            success=False,
            user_id=user_id,
            task_id=task_id,
            old_value=task_data.get("status"),
            new_value=task_data.get("status"),
        )


async def not_cancel_task_with_stats_achievs_log(
    session: AsyncSession,
    user_id: int,
    task_data: dict,
):
    """
    Обновляет базу данных при возвращении задачи в работу после отмены
    :param session: сессия СУБД
    :param user_id: ID пользователя,
    который возвращает задачу в работу
    :param task_data: параметры возвращаемой в работу задачи
    :return: None
    """
    logger.debug(
        "Обновление базы данных при возвращении пользователем id=%d в работу задачи...",
        user_id,
    )
    task_id = task_data.get("task_id")
    logger.debug("...id=%d", task_id)
    try:
        await not_cancel_task(session, task_id)
        list_id = task_data.get("selected_list_id")
        previous_list_id = await get_previous_list_id(session, task_id, list_id)
        await change_list_for_task(session, task_id, list_id, previous_list_id)
        await update_users_stats_achievs_on_task_uncanceled(session, task_data)
        await log_activity(
            session,
            action="not_cancel_task",
            success=True,
            user_id=user_id,
            task_id=task_id,
            old_value=task_data.get("status"),
            new_value=TaskStatusEnum.IN_PROGRESS,
        )
        logger.debug(
            "Обновлена база данных при возвращении "
            "пользователем id=%d в работу задачи id=%d",
            user_id,
            task_id,
        )
    except Exception as e:
        logger.exception(
            "Ошибка при обновлении базы данных при возвращении "
            "пользователем id=%d в работу задачи id=%d: %s",
            user_id,
            task_id,
            e,
        )
        await log_activity(
            session,
            action="not_cancel_task",
            success=False,
            user_id=user_id,
            task_id=task_id,
            old_value=task_data.get("status"),
            new_value=task_data.get("status"),
        )


async def delete_task_with_log(
    session: AsyncSession,
    user_id: int,
    task_data: dict,
):
    """
    Обновляет базу данных при удалении задачи
    :param session: сессия СУБД
    :param user_id: ID пользователя, который удаляет задачу
    :param task_data: параметры удаляемой задачи
    :return: None
    """
    task_id = task_data.get("task_id")
    logger.debug(
        "Обновление базы данных при удалении пользователем id=%d задачи id=%d",
        user_id,
        task_id,
    )
    async with session.begin():
        await db_delete_task(session, task_id)
        await log_activity(
            session,
            action="delete_task",
            success=True,
            user_id=user_id,
        )
        logger.debug(
            "Обновлена база данных при удалении пользователем id=%d задачи id=%d",
            user_id,
            task_id,
        )


async def change_list_for_task_with_log(
    session: AsyncSession,
    user_id: int,
    task_id: int,
    old_list_id: int,
    new_list_id: int,
):
    logger.debug(
        "Обновление базы данны при изменении для пользователя id=%d "
        "у задачи id=%d списка с id=%d на id=%d",
        user_id,
        task_id,
        old_list_id,
        new_list_id,
    )
    try:
        await change_list_for_task(session, task_id, old_list_id, new_list_id)
        await log_activity(
            session,
            action="change_list_for_task",
            success=True,
            user_id=user_id,
            task_id=task_id,
            old_value=old_list_id,
            new_value=new_list_id,
        )
        logger.debug(
            "Обновлена база данных при изменении для пользователя id=%d "
            "у задачи id=%d списка с id=%d на id=%d",
            user_id,
            task_id,
            old_list_id,
            new_list_id,
        )
    except Exception as e:
        logger.exception(
            "Ошибка при обновлении базы данных при изменении для "
            "пользователя id=%d у задачи id=%d списка с id=%d на id=%d: %s",
            user_id,
            task_id,
            old_list_id,
            new_list_id,
            e,
        )
        await log_activity(
            session,
            action="change_list_for_task",
            success=False,
            user_id=user_id,
            task_id=task_id,
            list_id=old_list_id,
        )
