import uuid
from datetime import datetime

from pydantic import BaseModel

from app.models.friend_request import FriendRequestStatus


class UserPublic(BaseModel):
    id: uuid.UUID
    nickname: str


class RecipientRequest(BaseModel):
    to_user_id: uuid.UUID


class FriendRequestItem(BaseModel):
    id: uuid.UUID
    from_user: UserPublic
    to_user: UserPublic
    status: FriendRequestStatus
    created_at: datetime


class FriendItem(BaseModel):
    user: UserPublic
    since: datetime
