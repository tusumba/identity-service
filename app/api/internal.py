"""Пути /internal для других сервисов с проверкой X-Service-Token."""

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from tusumba_common import require_service

from app.db import Session
from app.friends import service
from app.friends.schemas import UserPublic

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(require_service)])


class InternalFriendList(BaseModel):
    items: list[UserPublic]


@router.get("/users/{id}/friends", operation_id="getUserFriendsInternal")
async def list_user_friends(db: Session, id: uuid.UUID) -> InternalFriendList:
    return InternalFriendList(items=await service.list_friends_internal(db, id))
