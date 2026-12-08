import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import Select, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from tusumba_common import ApiError
from tusumba_contracts import FriendRequested

from app.events import enqueue_event
from app.friends.schemas import FriendItem, FriendRequestItem, UserPublic
from app.models import FriendRequest, Friendship, User

RequestDirection = Literal["incoming", "outgoing"]
RequestDecision = Literal["accepted", "declined"]

sender = aliased(User)
recipient = aliased(User)


def _request_details() -> Select[FriendRequest, str, str]:
    return (
        select(FriendRequest, sender.nickname, recipient.nickname)
        .select_from(FriendRequest)
        .join(sender, sender.id == FriendRequest.from_user_id)
        .join(recipient, recipient.id == FriendRequest.to_user_id)
    )


def _request_item(request: FriendRequest, from_nick: str, to_nick: str) -> FriendRequestItem:
    return FriendRequestItem(
        id=request.id,
        from_user=UserPublic(id=request.from_user_id, nickname=from_nick),
        to_user=UserPublic(id=request.to_user_id, nickname=to_nick),
        status=request.status,
        created_at=request.created_at,
    )


def _user_not_found() -> ApiError:
    return ApiError(404, "user_not_found", "Пользователь не найден.")


async def create_request(
    db: AsyncSession, from_user_id: uuid.UUID, to_user_id: uuid.UUID
) -> FriendRequestItem:
    if from_user_id == to_user_id:
        raise ApiError(422, "cannot_friend_self", "Нельзя добавить в друзья самого себя.")

    low, high = sorted((from_user_id, to_user_id))
    async with db.begin():
        # Обе стороны блокируются в одном порядке для повторных и встречных отправок.
        # FOR NO KEY UPDATE совместим с блокировками FK при создании дружбы.
        users = await db.execute(
            select(User.id, User.nickname)
            .where(User.id.in_((low, high)))
            .order_by(User.id)
            .with_for_update(key_share=True)
        )
        nicknames = {user_id: nickname for user_id, nickname in users}
        if len(nicknames) != 2:
            raise _user_not_found()

        # При конкурентном принятии один снимок видит либо pending, либо дружбу.
        already_friends, pending = (
            await db.execute(
                select(
                    exists().where(Friendship.user_low_id == low, Friendship.user_high_id == high),
                    exists().where(
                        FriendRequest.status == "pending",
                        func.least(FriendRequest.from_user_id, FriendRequest.to_user_id) == low,
                        func.greatest(FriendRequest.from_user_id, FriendRequest.to_user_id) == high,
                    ),
                )
            )
        ).one()
        if already_friends:
            raise ApiError(409, "already_friends", "Пользователь уже у вас в друзьях.")
        if pending:
            raise ApiError(409, "friend_request_already_exists", "Запрос в друзья уже отправлен.")

        request = FriendRequest(from_user_id=from_user_id, to_user_id=to_user_id)
        db.add(request)
        await db.flush()
        enqueue_event(
            db,
            FriendRequested(
                friend_request_id=request.id, from_user_id=from_user_id, to_user_id=to_user_id
            ),
        )
        item = _request_item(request, nicknames[from_user_id], nicknames[to_user_id])
    return item


async def decide_request(
    db: AsyncSession, user_id: uuid.UUID, request_id: uuid.UUID, decision: RequestDecision
) -> FriendRequestItem:
    async with db.begin():
        row = (
            await db.execute(
                _request_details()
                .where(FriendRequest.id == request_id, FriendRequest.to_user_id == user_id)
                .with_for_update(of=FriendRequest)
            )
        ).one_or_none()
        if row is None:
            raise ApiError(404, "friend_request_not_found", "Запрос в друзья не найден.")
        request, from_nick, to_nick = row
        if request.status != "pending":
            raise ApiError(409, "friend_request_not_pending", "Запрос уже обработан.")

        if decision == "accepted":
            low, high = sorted((request.from_user_id, request.to_user_id))
            db.add(Friendship(user_low_id=low, user_high_id=high))
        request.status = decision
        item = _request_item(request, from_nick, to_nick)
    return item


async def list_requests(
    db: AsyncSession, user_id: uuid.UUID, direction: RequestDirection, page: int, size: int
) -> tuple[list[FriendRequestItem], int]:
    conditions = (
        (FriendRequest.to_user_id == user_id, FriendRequest.status == "pending")
        if direction == "incoming"
        else (FriendRequest.from_user_id == user_id,)
    )
    total = await db.scalar(select(func.count()).select_from(FriendRequest).where(*conditions)) or 0
    offset = (page - 1) * size
    if offset >= total:
        return [], total

    rows = await db.execute(
        _request_details()
        .where(*conditions)
        .order_by(FriendRequest.created_at.desc(), FriendRequest.id.desc())
        .offset(offset)
        .limit(size)
    )
    items = [_request_item(request, from_nick, to_nick) for request, from_nick, to_nick in rows]
    return items, total


def _friendships_for(user_id: uuid.UUID) -> Select[uuid.UUID, str, datetime]:
    other_id = case(
        (Friendship.user_low_id == user_id, Friendship.user_high_id),
        else_=Friendship.user_low_id,
    )
    return (
        select(User.id, User.nickname, Friendship.created_at)
        .join_from(Friendship, User, User.id == other_id)
        .where(or_(Friendship.user_low_id == user_id, Friendship.user_high_id == user_id))
        .order_by(Friendship.created_at.desc(), User.id)
    )


async def list_friends(
    db: AsyncSession, user_id: uuid.UUID, page: int, size: int
) -> tuple[list[FriendItem], int]:
    total = (
        await db.scalar(
            select(func.count())
            .select_from(Friendship)
            .where(or_(Friendship.user_low_id == user_id, Friendship.user_high_id == user_id))
        )
        or 0
    )
    offset = (page - 1) * size
    if offset >= total:
        return [], total

    rows = await db.execute(_friendships_for(user_id).offset(offset).limit(size))
    items = [
        FriendItem(user=UserPublic(id=friend_id, nickname=nickname), since=since)
        for friend_id, nickname, since in rows
    ]
    return items, total


async def list_friends_internal(db: AsyncSession, user_id: uuid.UUID) -> list[UserPublic]:
    if await db.scalar(select(User.id).where(User.id == user_id)) is None:
        raise _user_not_found()

    rows = await db.execute(_friendships_for(user_id))
    return [UserPublic(id=friend_id, nickname=nickname) for friend_id, nickname, _ in rows]
