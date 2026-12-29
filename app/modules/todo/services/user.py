from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.todo.crud.task_list import create_default_lists_for_user
from app.modules.todo.crud.user import (
    lock_user_profile,
    upsert_user_row,
    create_user_stats,
    assign_default_tags,
)
from app.modules.todo.models import User


async def upsert_user(
    session: AsyncSession,
    telegram_id: int,
    first_name: str,
    last_name: str | None = None,
    username: str | None = None,
) -> dict[str, Any]:
    """Prepare registration and its activity details in the caller's transaction."""
    # At READ COMMITTED the separate SELECT sees the previous writer’s commit.
    await lock_user_profile(session, telegram_id)
    old_user = await session.get(User, telegram_id, populate_existing=True)
    profile = {"first_name": first_name, "last_name": last_name, "username": username}
    changes = {}
    if old_user is not None:
        changes = {
            field: {"old": getattr(old_user, field), "new": value}
            for field, value in profile.items()
            if getattr(old_user, field) != value
        }

    await upsert_user_row(session, telegram_id, first_name, last_name, username)
    if old_user is None:
        await create_default_lists_for_user(session, telegram_id)
        create_user_stats(session, telegram_id)
        assign_default_tags(session, telegram_id)
        return {"action": "new_user"}

    if changes:
        return {"action": "update_user", "extra": changes}
    return {"action": "update_user"}
