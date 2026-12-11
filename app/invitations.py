import uuid
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from tusumba_common import ApiError
from tusumba_contracts import EventInvitationSent

from app.events import enqueue_event
from app.events_client import EventsClient
from app.friends.schemas import UserPublic
from app.models import EventInvitation, Friendship, User


class EventInvitationItem(BaseModel):
    id: uuid.UUID
    event_id: uuid.UUID
    from_user: UserPublic
    to_user: UserPublic
    created_at: datetime


def _item(invitation: EventInvitation, from_nick: str, to_nick: str) -> EventInvitationItem:
    return EventInvitationItem(
        id=invitation.id,
        event_id=invitation.event_id,
        from_user=UserPublic(id=invitation.from_user_id, nickname=from_nick),
        to_user=UserPublic(id=invitation.to_user_id, nickname=to_nick),
        created_at=invitation.created_at,
    )


def _require_friends(users: int, friends: bool) -> None:
    if users != 2:
        raise ApiError(404, "user_not_found", "Пользователь не найден.")
    if not friends:
        raise ApiError(403, "not_friends", "Приглашать можно только друзей.")


async def create_invitation(
    db: AsyncSession,
    events: EventsClient,
    event_id: uuid.UUID,
    from_user_id: uuid.UUID,
    to_user_id: uuid.UUID,
) -> EventInvitationItem:
    if from_user_id == to_user_id:
        raise ApiError(403, "not_friends", "Приглашать можно только друзей.")

    low, high = sorted((from_user_id, to_user_id))
    users = User.id.in_((low, high))
    friendship = select(Friendship.user_low_id).where(
        Friendship.user_low_id == low, Friendship.user_high_id == high
    )
    async with db.begin():
        user_count = select(func.count()).select_from(User).where(users).scalar_subquery()
        count, are_friends = (await db.execute(select(user_count, friendship.exists()))).one()
        _require_friends(count, are_friends)

    # Не удерживаем соединение с БД во время HTTP-запроса к Events.
    await events.require_available(event_id)

    async with db.begin():
        # После вызова Events заново проверяем пару и защищаем её от удаления до коммита.
        people = await db.execute(
            select(User.id, User.nickname)
            .where(users)
            .order_by(User.id)
            .with_for_update(read=True, key_share=True)
        )
        nicknames = {user_id: nickname for user_id, nickname in people}
        friend = await db.scalar(friendship.with_for_update(read=True, key_share=True))
        _require_friends(len(nicknames), friend is not None)

        invitation = await db.scalar(
            insert(EventInvitation)
            .values(event_id=event_id, from_user_id=from_user_id, to_user_id=to_user_id)
            .on_conflict_do_nothing(
                index_elements=[
                    EventInvitation.event_id,
                    EventInvitation.from_user_id,
                    EventInvitation.to_user_id,
                ]
            )
            .returning(EventInvitation)
        )
        if invitation is None:
            raise ApiError(409, "invitation_already_exists", "Приглашение уже отправлено.")

        enqueue_event(
            db,
            EventInvitationSent(
                invitation_id=invitation.id,
                event_id=event_id,
                from_user_id=from_user_id,
                to_user_id=to_user_id,
            ),
        )
        result = _item(invitation, nicknames[from_user_id], nicknames[to_user_id])
    return result


async def list_incoming(
    db: AsyncSession, user_id: uuid.UUID, page: int, size: int
) -> tuple[list[EventInvitationItem], int]:
    incoming = EventInvitation.to_user_id == user_id
    total = await db.scalar(select(func.count()).select_from(EventInvitation).where(incoming)) or 0
    offset = (page - 1) * size
    if offset >= total:
        return [], total

    sender, recipient = aliased(User), aliased(User)
    rows = await db.execute(
        select(EventInvitation, sender.nickname, recipient.nickname)
        .join_from(EventInvitation, sender, sender.id == EventInvitation.from_user_id)
        .join_from(EventInvitation, recipient, recipient.id == EventInvitation.to_user_id)
        .where(incoming)
        .order_by(EventInvitation.created_at.desc(), EventInvitation.id.desc())
        .offset(offset)
        .limit(size)
    )
    return [_item(invitation, from_nick, to_nick) for invitation, from_nick, to_nick in rows], total
