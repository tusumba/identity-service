import uuid
from typing import Annotated

from fastapi import APIRouter, Path
from pydantic import BaseModel

from app import invitations
from app.api.deps import CurrentUserId, Page, PageSize
from app.db import Session
from app.events_client import Events
from app.friends.schemas import RecipientRequest
from app.invitations import EventInvitationItem

router = APIRouter(tags=["invitations"])


class EventInvitationList(BaseModel):
    items: list[EventInvitationItem]
    total: int
    page: int
    size: int


@router.post("/events/{id}/invitations", status_code=201, operation_id="inviteFriendToEvent")
async def invite_friend_to_event(
    db: Session,
    user_id: CurrentUserId,
    events: Events,
    event_id: Annotated[uuid.UUID, Path(alias="id")],
    body: RecipientRequest,
) -> EventInvitationItem:
    return await invitations.create_invitation(db, events, event_id, user_id, body.to_user_id)


@router.get("/me/invitations", operation_id="listMyInvitations")
async def list_my_invitations(
    db: Session, user_id: CurrentUserId, page: Page = 1, size: PageSize = 20
) -> EventInvitationList:
    items, total = await invitations.list_incoming(db, user_id, page, size)
    return EventInvitationList(items=items, total=total, page=page, size=size)
