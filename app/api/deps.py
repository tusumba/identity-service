import uuid
from typing import Annotated

from fastapi import Depends, Query
from tusumba_common import ApiError, CurrentUser, get_current_user

AuthenticatedUser = Annotated[CurrentUser, Depends(get_current_user)]
Page = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]


async def get_current_user_id(user: AuthenticatedUser) -> uuid.UUID:
    try:
        return uuid.UUID(user.id)
    except ValueError:
        raise ApiError(
            401, "invalid_token", "Недействительный токен", headers={"WWW-Authenticate": "Bearer"}
        ) from None


CurrentUserId = Annotated[uuid.UUID, Depends(get_current_user_id)]
