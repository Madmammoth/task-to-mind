import logging
from datetime import datetime, timezone
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import select, update, and_, exists, func, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.todo.models.task import CancelledTaskCreation
from app.modules.todo.models import (
    SystemListTypeEnum,
    TaskAccess,
    AccessRoleEnum,
    Task,
    TaskStatusEnum,
    TaskList,
    ListAccess,
    TaskInList,
    LevelEnum,
    User,
)

logger = logging.getLogger(__name__)


async def mark_task_in_process(
    session: AsyncSession, task_id: int, user_id: int
) -> None:
    """
    Смена статуса задачи при взаимодействии пользователя с задачей
    :param session: сессия СУБД
    :param task_id: ID задачи
    :param user_id: ID пользователя
    :return: None
    """
    access_exists = (
        select(TaskAccess)
        .where(
            TaskAccess.task_id == task_id,
            TaskAccess.user_id == user_id,
            TaskAccess.role.in_(
                [
                    AccessRoleEnum.OWNER,
                    AccessRoleEnum.EDITOR,
                ]
            ),
        )
        .exists()
    )
    stmt = (
        update(Task)
        .where(
            Task.task_id == task_id,
            Task.status == TaskStatusEnum.NEW,
            access_exists,
        )
        .values(status=TaskStatusEnum.IN_PROGRESS)
    )
    await session.execute(stmt)
    await session.commit()


async def creation_list_id(
    session: AsyncSession, user_id: int, list_id: int | None
) -> int | None:
    query = (
        select(TaskList.list_id)
        .join(ListAccess)
        .where(
            ListAccess.user_id == user_id,
            ListAccess.role.in_([AccessRoleEnum.OWNER, AccessRoleEnum.EDITOR]),
            TaskList.system_type.not_in(
                [SystemListTypeEnum.ARCHIVE, SystemListTypeEnum.TRASH]
            ),
        )
        .with_for_update(read=True)
    )
    if list_id is None:
        query = query.where(
            TaskList.system_type == SystemListTypeEnum.INBOX,
            ListAccess.role == AccessRoleEnum.OWNER,
        )
    else:
        query = query.where(TaskList.list_id == list_id)
    return (await session.execute(query)).scalar_one_or_none()


async def lock_creation(
    session: AsyncSession, creation_id: UUID, *, cancel: bool
) -> None:
    # Saves may race on the unique index. Cancellation must wait for all of
    # them. A 64-bit collision only causes unnecessary waiting, never a match.
    key = int.from_bytes(creation_id.bytes[:8], signed=True)
    lock = func.pg_advisory_xact_lock if cancel else func.pg_advisory_xact_lock_shared
    await session.execute(select(lock(key)))


async def creation_cancelled(
    session: AsyncSession, user_id: int, creation_id: UUID
) -> bool:
    # Separate statement after the lock wait for a fresh READ COMMITTED snapshot.
    query = select(
        exists().where(
            CancelledTaskCreation.user_id == user_id,
            CancelledTaskCreation.creation_id == creation_id,
        )
    )
    return await session.scalar(query) is True


def record_creation_cancellation(
    session: AsyncSession, user_id: int, creation_id: UUID
) -> None:
    session.add(CancelledTaskCreation(user_id=user_id, creation_id=creation_id))


async def owns_created_task(
    session: AsyncSession, user_id: int, creation_id: UUID
) -> bool | None:
    """Return None only if no task exists for this draft."""
    owned = exists().where(
        TaskAccess.task_id == Task.task_id,
        TaskAccess.user_id == user_id,
        TaskAccess.role == AccessRoleEnum.OWNER,
    )
    result: bool | None = await session.scalar(
        select(owned).select_from(Task).where(Task.creation_id == creation_id)
    )
    return result


async def create_task(
    session: AsyncSession,
    task_data: dict[str, Any],
) -> Task:
    task = Task(
        creation_id=UUID(task_data["creation_id"])
        if "creation_id" in task_data
        else None,
        title=task_data["task_title"],
        description=task_data["task_description"],
        message_id=task_data.get("message_id"),
        priority=task_data.get("priority"),
        urgency=task_data.get("urgency"),
        status=TaskStatusEnum.NEW,
        parent_task_id=task_data.get("parent_task_id"),
        deadline=task_data.get("deadline"),
        is_recurring=task_data.get("is_recurring", False),
        recurrence_rule_id=task_data.get("recurrence_rule_id"),
        duration=task_data.get("duration"),
        remind=task_data.get("remind", False),
    )
    session.add(task)
    await session.flush()

    return task


def create_list_task_link(
    session: AsyncSession,
    list_id: int,
    task_id: int,
) -> None:
    logger.debug(
        "Добавление в запрос создание связи между списком id=%d и задачей id=%d",
        list_id,
        task_id,
    )
    session.add(
        TaskInList(
            list_id=list_id,
            task_id=task_id,
        )
    )


def create_task_access(
    session: AsyncSession,
    user_id: int,
    task_id: int,
) -> None:
    logger.debug(
        "Добавление в запрос создание доступа уровня «Владелец» "
        "пользователю id=%d к задаче id=%d",
        user_id,
        task_id,
    )
    session.add(
        TaskAccess(
            task_id=task_id,
            user_id=user_id,
            role=AccessRoleEnum.OWNER,
            granted_by=user_id,
        )
    )


async def get_user_tasks(
    session: AsyncSession,
    user_id: int,
    mode: str,
) -> Sequence[Task]:
    """
    Запрос всех задач пользователя
    :param session: сессия СУБД
    :param user_id: ID пользователя
    :param mode: режим сортировки задач
    :return: список задач
    """
    logger.debug("Запрос задач пользователя id=%d", user_id)

    rule: Any = Task.updated_at
    if mode == "default":
        rule = Task.updated_at.desc()

    stmt = (
        select(Task)
        .where(
            and_(
                TaskAccess.task_id == Task.task_id,
                TaskAccess.user_id == user_id,
                Task.parent_task_id.is_(None),
                Task.completed_at.is_(None),
                Task.canceled_at.is_(None),
            )
        )
        .order_by(rule)
    )

    result = await session.scalars(stmt)
    tasks = result.all()

    if not tasks:
        return []

    logger.debug(
        "Получено задач: %d, пользователя id=%d",
        len(tasks),
        user_id,
    )
    return tasks


async def get_user_tasks_in_list(
    session: AsyncSession,
    user_id: int,
    list_id: int,
    mode: str,
) -> Sequence[Task]:
    """
    Запрос задач в списке задач
    :param session: сессия СУБД
    :param user_id: ID пользователя
    :param list_id: ID списка задач
    :param mode: режим сортировки задач
    :return: список задач
    """
    logger.debug(
        "Запрос задач в списке id=%d пользователя id=%d",
        list_id,
        user_id,
    )

    rule: Any = Task.updated_at
    if mode == "default":
        rule = Task.updated_at.desc()

    stmt = (
        select(Task)
        .join(TaskInList)
        .where(
            TaskInList.list_id == list_id,
            exists().where(
                and_(
                    TaskAccess.task_id == Task.task_id,
                    TaskAccess.user_id == user_id,
                )
            ),
        )
        .order_by(rule)
    )

    result = await session.scalars(stmt)
    tasks = result.all()

    if not tasks:
        logger.debug(
            "Задачи в списке id=%d не найдены или недоступны для пользователя id=%d",
            list_id,
            user_id,
        )
        return []

    logger.debug(
        "Получено задач: %d, списка id=%d, пользователя id=%d",
        len(tasks),
        list_id,
        user_id,
    )
    return tasks


async def get_task_for_user(
    session: AsyncSession,
    user_id: int,
    task_id: int,
) -> Task | None:
    logger.debug("Запрос задачи id=%d для пользователя id=%d", task_id, user_id)
    stmt = (
        select(Task)
        .join(TaskAccess, TaskAccess.task_id == Task.task_id)
        .where(TaskAccess.user_id == user_id, Task.task_id == task_id)
    )
    result = await session.execute(stmt)
    task = result.scalar_one_or_none()
    return task


async def get_list_for_task(
    session: AsyncSession,
    task_id: int,
) -> TaskList | None:
    stmt = (
        select(TaskList)
        .join(TaskInList, TaskInList.list_id == TaskList.list_id)
        .where(TaskInList.task_id == task_id)
    )
    lists = (await session.scalars(stmt.limit(2))).all()
    if len(lists) > 1:
        logger.error("Task %d belongs to multiple lists", task_id)
        return None
    return lists[0] if lists else None


async def get_task_access(
    session: AsyncSession,
    user_id: int,
    task_id: int,
) -> TaskAccess | None:
    stmt = select(TaskAccess).where(
        TaskAccess.task_id == task_id,
        TaskAccess.user_id == user_id,
    )
    result = await session.execute(stmt)
    task_access = result.scalar_one_or_none()
    return task_access


async def complete_task(
    session: AsyncSession,
    task_id: int,
    user_id: int,
) -> dict[str, Any] | None:
    """Only the request that changes the status receives data for statistics."""
    # Lock the task first. At READ COMMITTED the next statement sees role
    # changes committed while this request was waiting for the task.
    active_task = (
        select(Task.task_id)
        .where(
            Task.task_id == task_id,
            Task.status.in_([TaskStatusEnum.NEW, TaskStatusEnum.IN_PROGRESS]),
        )
        .with_for_update()
    )
    if await session.scalar(active_task) is None:
        return None

    # Keep membership stable until the archive move and all awards commit.
    access = (
        select(TaskAccess.user_id, TaskAccess.role)
        .where(TaskAccess.task_id == task_id)
        .order_by(TaskAccess.user_id)
        .with_for_update()
    )
    roles = dict((await session.execute(access)).tuples().all())
    if roles.get(user_id) not in (AccessRoleEnum.OWNER, AccessRoleEnum.EDITOR):
        return None
    owners = [uid for uid, role in roles.items() if role == AccessRoleEnum.OWNER]
    if len(owners) != 1:
        raise ValueError("Task must have exactly one owner")

    # Wait for the source link before checking archive ownership. The task
    # lock also prevents new links through the foreign key until commit.
    links = (
        select(TaskInList.list_id)
        .where(TaskInList.task_id == task_id)
        .order_by(TaskInList.list_id)
        .limit(2)
        .with_for_update()
    )
    if len((await session.scalars(links)).all()) != 1:
        raise ValueError("Task must belong to exactly one list")

    stmt = (
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            status=TaskStatusEnum.DONE,
            completed_at=func.now(),
            updated_at=func.now(),
        )
        .returning(
            Task.task_id,
            Task.priority,
            Task.urgency,
            Task.parent_task_id,
            Task.is_shared,
            Task.deadline,
            Task.completed_at,
        )
    )
    row = (await session.execute(stmt)).mappings().one()
    return {**row, "owner_id": owners[0]}


async def get_task_users(
    session: AsyncSession,
    task_id: int,
) -> Sequence[User]:
    logger.debug("Получение пользователей, связанных с задачей id=%d", task_id)
    stmt = (
        select(User)
        .join(TaskAccess, TaskAccess.user_id == User.telegram_id)
        .where(
            TaskAccess.task_id == task_id,
            TaskAccess.role.in_(
                [
                    AccessRoleEnum.OWNER,
                    AccessRoleEnum.EDITOR,
                ]
            ),
        )
        # Acquire statistics locks in the same order across shared tasks.
        .order_by(User.telegram_id)
    )

    result = await session.scalars(stmt)
    users = result.all()

    if not users:
        logger.debug("Связанные с задачей id=%d пользователей не найдены")
        return []

    logger.debug(
        "Получено пользователей: %d, задачи id=%d",
        len(users),
        task_id,
    )
    return users


def get_stats_and_achievs_categories(
    task_data: dict[str, Any], action: str
) -> list[str]:
    logger.debug("Определение категорий статистики и достижений по параметрам задачи")

    priority_level_enum = task_data.get("priority")
    if not priority_level_enum:
        logger.debug("В task_data нет данных о приоритете задачи")
        priority_level_enum = LevelEnum.LOW
    priority = priority_level_enum.value.lower()
    urgency_level_enum = task_data.get("urgency")
    if not urgency_level_enum:
        logger.debug("В task_data нет данных о срочности задачи")
        urgency_level_enum = LevelEnum.LOW
    urgency = urgency_level_enum.value.lower()

    categories = []
    if action == "create":
        categories.append("tasks_created")
        priority_category = f"{priority}_priority_tasks_created"
        urgency_category = f"{urgency}_urgency_tasks_created"
        categories.extend([priority_category, urgency_category])
        if task_data.get("parent_task_id"):
            categories.append("checked_tasks_created")
    elif action == "complete":
        categories.append("tasks_completed")
        priority_category = f"{priority}_priority_tasks_completed"
        urgency_category = f"{urgency}_urgency_tasks_completed"
        categories.extend([priority_category, urgency_category])
        if task_data.get("parent_task_id"):
            categories.append("checked_tasks_completed")
        if task_data.get("is_shared"):
            categories.append("shared_tasks_completed")
        if deadline := task_data.get("deadline"):
            completed_at = task_data["completed_at"]
            if isinstance(completed_at, str):
                # The legacy reopen flow still passes a formatted card date.
                completed_at = datetime.now(timezone.utc)
            if completed_at < deadline:
                categories.append("tasks_completed_before_deadline")
            else:
                categories.append("tasks_completed_after_deadline")
    elif action == "cancel":
        categories.append("tasks_canceled")
        if task_data.get("parent_task_id"):
            categories.append("checked_tasks_canceled")
        if task_data.get("is_shared"):
            categories.append("shared_tasks_canceled")
    elif action == "postpone":
        if task_data.get("postponed_count"):
            categories.append("postpones_per_task")
        else:
            categories.append("tasks_postponed")
            if task_data.get("is_shared"):
                categories.append("shared_tasks_postponed")
    elif action == "share":
        categories.append("tasks_shared")
    else:
        logger.debug("Неожиданный action=%s", action)
    logger.debug("Получен список категорий %s", categories)
    return categories


async def not_complete_task(
    session: AsyncSession,
    task_id: int,
) -> None:
    logger.debug("Установка статуса «В работе» у задачи id=%d", task_id)
    stmt = (
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            status=TaskStatusEnum.IN_PROGRESS,
            completed_at=None,
            updated_at=func.now(),
        )
    )
    await session.execute(stmt)
    logger.debug("Задача id=%d в работе", task_id)


async def change_list_for_task(
    session: AsyncSession,
    task_id: int,
    old_list_id: int,
    new_list_id: int,
) -> bool:
    logger.debug(
        "Изменение у задачи id=%d связи со списком id=%d на связь со списком id=%d",
        task_id,
        old_list_id,
        new_list_id,
    )

    stmt = (
        update(TaskInList)
        .where(
            TaskInList.task_id == task_id,
            TaskInList.list_id == old_list_id,
        )
        .values(
            list_id=new_list_id,
            previous_list_id=old_list_id,
            updated_at=func.now(),
        )
        .returning(TaskInList.task_id)
    )
    return await session.scalar(stmt) is not None


async def cancel_task(
    session: AsyncSession,
    task_id: int,
) -> None:
    logger.debug("Установка статуса «Отменена» у задачи id=%d", task_id)
    stmt = (
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            status=TaskStatusEnum.CANCELED,
            canceled_at=func.now(),
            updated_at=func.now(),
        )
    )
    await session.execute(stmt)
    logger.debug("Задача id=%d отменена", task_id)


async def not_cancel_task(
    session: AsyncSession,
    task_id: int,
) -> None:
    logger.debug("Установка статуса «В работе» у задачи id=%d", task_id)
    stmt = (
        update(Task)
        .where(Task.task_id == task_id)
        .values(
            status=TaskStatusEnum.IN_PROGRESS,
            canceled_at=None,
            updated_at=func.now(),
        )
    )
    await session.execute(stmt)
    logger.debug("Задача id=%d в работе", task_id)


async def db_delete_task(
    session: AsyncSession,
    task_id: int,
) -> None:
    logger.debug("Удаление задачи id=%d", task_id)
    stmt = delete(Task).where(Task.task_id == task_id)
    await session.execute(stmt)
    logger.debug("Удалена задача id=%d", task_id)
