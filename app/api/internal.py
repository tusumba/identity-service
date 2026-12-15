"""Пути /internal для других сервисов с проверкой X-Service-Token."""

import uuid

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy import select
from tusumba_common import ApiError, require_service

from app.db import Session
from app.friends import service
from app.friends.schemas import UserPublic
from app.models import User

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(require_service)])


class InternalFriendList(BaseModel):
    items: list[UserPublic]


class InternalUserEmail(BaseModel):
    email: str


@router.get("/users/{id}/email", operation_id="getUserEmailInternal")
async def get_user_email(db: Session, id: uuid.UUID, response: Response) -> InternalUserEmail:
    email = await db.scalar(select(User.email).where(User.id == id))
    if email is None:
        raise ApiError(404, "user_not_found", "Пользователь не найден.")
    response.headers["Cache-Control"] = "no-store"
    return InternalUserEmail(email=email)


@router.get("/users/{id}/friends", operation_id="getUserFriendsInternal")
async def list_user_friends(db: Session, id: uuid.UUID) -> InternalFriendList:
    return InternalFriendList(items=await service.list_friends_internal(db, id))
