import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.todo.crud.tracking import log_activity
from app.modules.todo.services.user import upsert_user

logger = logging.getLogger(__name__)


async def upsert_user_with_log(
    session: AsyncSession,
    user_id: int,
    first_name: str,
    last_name: str | None = None,
    username: str | None = None,
) -> bool:
    """Return success only after the profile and activity have been committed."""
    try:
        async with session.begin():
            data = await upsert_user(session, user_id, first_name, last_name, username)
            await log_activity(session, success=True, user_id=user_id, **data)
    except Exception:
        logger.exception("Failed to register or update user %d", user_id)
        try:
            async with session.begin():
                # A rolled-back registration has no user row for the foreign key.
                await log_activity(session, "upsert_user", success=False)
        except Exception:
            logger.exception("Failed to record registration failure")
        return False
    return True
