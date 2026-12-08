import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from tusumba_common import CurrentUser, get_current_user

from app.db import Session
from app.friends import service
from app.friends.schemas import FriendItem, FriendRequestItem
from app.friends.service import RequestDirection

router = APIRouter(tags=["friends"])
AuthenticatedUser = Annotated[CurrentUser, Depends(get_current_user)]
Page = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]


class RecipientRequest(BaseModel):
    to_user_id: uuid.UUID


class FriendRequestList(BaseModel):
    items: list[FriendRequestItem]
    total: int
    page: int
    size: int


class FriendList(BaseModel):
    items: list[FriendItem]
    total: int
    page: int
    size: int


@router.post("/friend-requests", status_code=201, operation_id="createFriendRequest")
async def create_friend_request(
    db: Session, user: AuthenticatedUser, body: RecipientRequest
) -> FriendRequestItem:
    return await service.create_request(db, uuid.UUID(user.id), body.to_user_id)


@router.get("/friend-requests", operation_id="listFriendRequests")
async def list_friend_requests(
    db: Session,
    user: AuthenticatedUser,
    direction: RequestDirection = "incoming",
    page: Page = 1,
    size: PageSize = 20,
) -> FriendRequestList:
    items, total = await service.list_requests(db, uuid.UUID(user.id), direction, page, size)
    return FriendRequestList(items=items, total=total, page=page, size=size)


@router.post("/friend-requests/{id}/accept", operation_id="acceptFriendRequest")
async def accept_friend_request(
    db: Session, user: AuthenticatedUser, id: uuid.UUID
) -> FriendRequestItem:
    return await service.decide_request(db, uuid.UUID(user.id), id, "accepted")


@router.post("/friend-requests/{id}/decline", operation_id="declineFriendRequest")
async def decline_friend_request(
    db: Session, user: AuthenticatedUser, id: uuid.UUID
) -> FriendRequestItem:
    return await service.decide_request(db, uuid.UUID(user.id), id, "declined")


@router.get("/me/friends", operation_id="listMyFriends")
async def list_my_friends(
    db: Session, user: AuthenticatedUser, page: Page = 1, size: PageSize = 20
) -> FriendList:
    items, total = await service.list_friends(db, uuid.UUID(user.id), page, size)
    return FriendList(items=items, total=total, page=page, size=size)
