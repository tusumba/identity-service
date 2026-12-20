import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Literal
from unittest.mock import Mock

import httpx
import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tusumba_common.testing import make_token
from tusumba_contracts import EventInvitationSent, parse_envelope

from app import invitations
from app.auth.tokens import issue_access_token
from app.events_client import EventsClient, get_events_client
from app.models import EventInvitation, FriendRequest, Friendship, OutboxMessage
from app.settings import Settings
from tests.conftest import SERVICE_TOKEN, Person, assert_error

INCOMING = "/v1/me/invitations"
EMPTY_PAGE = {"items": [], "total": 0, "page": 1, "size": 20}


def invitation_url(event_id: uuid.UUID) -> str:
    return f"/v1/events/{event_id}/invitations"


def available_event(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": request.url.path.split("/")[-1],
            "current_version_id": str(uuid.uuid4()),
            "status": "not_confirmed",
        },
    )


@pytest.fixture
async def events_http(app: FastAPI, settings: Settings) -> AsyncIterator[Mock]:
    handler = Mock(side_effect=available_event)
    client = EventsClient(settings.events_url, transport=httpx.MockTransport(handler))
    app.dependency_overrides[get_events_client] = lambda: client
    try:
        yield handler
    finally:
        await client.aclose()


@pytest.fixture
async def friends(
    people: tuple[Person, Person, Person], social_db: async_sessionmaker[AsyncSession]
) -> tuple[Person, Person, Person]:
    first, second, third = people
    async with social_db.begin() as db:
        db.add(Friendship(user_low_id=first.user.id, user_high_id=second.user.id))
    return first, second, third


async def invite(
    client: httpx2.AsyncClient,
    sender: Person,
    to_user_id: uuid.UUID,
    event_id: uuid.UUID,
    **extra: str,
) -> httpx2.Response:
    return await client.post(
        invitation_url(event_id),
        json={"to_user_id": str(to_user_id), **extra},
        headers=sender.headers,
    )


async def assert_no_invitation(db_factory: async_sessionmaker[AsyncSession]) -> None:
    async with db_factory() as db:
        assert await db.scalar(select(func.count()).select_from(EventInvitation)) == 0
        assert await db.scalar(select(func.count()).select_from(OutboxMessage)) == 0


@pytest.mark.parametrize("reverse", [False, True])
async def test_invitation_lifecycle(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    friends: tuple[Person, Person, Person],
    events_http: Mock,
    reverse: bool,
) -> None:
    first, second, stranger = friends
    sender, recipient = (second, first) if reverse else (first, second)
    event_id = uuid.uuid4()
    created = await invite(
        social_client, sender, recipient.user.id, event_id, from_user_id=str(stranger.user.id)
    )
    assert created.status_code == 201, created.text
    item = created.json()
    assert item == {
        "id": item["id"],
        "event_id": str(event_id),
        "from_user": sender.public,
        "to_user": recipient.public,
        "created_at": item["created_at"],
    }
    request = events_http.call_args.args[0]
    assert request.method == "GET"
    assert request.url.path == f"/internal/events/{event_id}"
    assert request.headers["X-Service-Token"] == SERVICE_TOKEN
    assert events_http.call_count == 1

    assert_error(
        await invite(social_client, sender, recipient.user.id, event_id),
        409,
        "invitation_already_exists",
    )
    for viewer in (sender, recipient, stranger):
        incoming = await social_client.get(
            INCOMING, headers=viewer.headers, params={"to_user_id": str(recipient.user.id)}
        )
        assert incoming.status_code == 200, incoming.text
        expected = (
            {**EMPTY_PAGE, "items": [item], "total": 1} if viewer == recipient else EMPTY_PAGE
        )
        assert incoming.json() == expected

    async with social_db() as db:
        row = (await db.scalars(select(EventInvitation))).one()
        assert row.id == uuid.UUID(item["id"])
        assert row.created_at == datetime.fromisoformat(item["created_at"])
        assert await db.scalar(select(func.count()).select_from(Friendship)) == 1
        assert await db.scalar(select(func.count()).select_from(FriendRequest)) == 0
        message = (await db.scalars(select(OutboxMessage))).one()
        assert message.published_at is None
        assert message.routing_key == EventInvitationSent.routing_key
        envelope = parse_envelope(message.payload)
        assert envelope.event_id == message.id
        assert envelope.payload == EventInvitationSent(
            invitation_id=row.id,
            event_id=event_id,
            from_user_id=sender.user.id,
            to_user_id=recipient.user.id,
        )


@pytest.mark.parametrize("status", ["missing", "self", "none", "pending", "declined"])
async def test_recipient_must_be_a_confirmed_friend(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    people: tuple[Person, Person, Person],
    settings: Settings,
    events_http: Mock,
    status: Literal["missing", "self", "none", "pending", "declined"],
) -> None:
    sender, recipient, _ = people
    token = issue_access_token(settings, sender.user.id, "moderator")
    sender = Person(sender.user, {"Authorization": f"Bearer {token}"})
    if status in {"pending", "declined"}:
        async with social_db.begin() as db:
            db.add(
                FriendRequest(
                    from_user_id=recipient.user.id, to_user_id=sender.user.id, status=status
                )
            )

    recipient_id = {"missing": uuid.uuid4(), "self": sender.user.id}.get(status, recipient.user.id)
    response = await invite(social_client, sender, recipient_id, uuid.uuid4())
    if status == "missing":
        assert_error(response, 404, "user_not_found")
    else:
        assert_error(response, 403, "not_friends")
    events_http.assert_not_called()
    await assert_no_invitation(social_db)


async def test_authentication_and_validation(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    settings: Settings,
    events_http: Mock,
) -> None:
    sender, recipient, _ = people
    path = invitation_url(uuid.uuid4())
    body = {"to_user_id": str(recipient.user.id)}
    assert_error(await social_client.post(path, json=body), 401, "not_authenticated")
    assert_error(await social_client.get(INCOMING), 401, "not_authenticated")
    token = make_token(settings.jwt_private_key.get_secret_value(), user_id="invalid")
    invalid = {"Authorization": f"Bearer {token}"}
    assert_error(await social_client.post(path, json=body, headers=invalid), 401, "invalid_token")
    assert_error(await social_client.get(INCOMING, headers=invalid), 401, "invalid_token")
    for response in (
        await social_client.post(path, json={"to_user_id": "bad"}, headers=sender.headers),
        await social_client.post("/v1/events/bad/invitations", json=body, headers=sender.headers),
        await social_client.get(INCOMING, params={"size": 101}, headers=sender.headers),
    ):
        assert_error(response, 422, "validation_error")
    events_http.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "http_status", "code"),
    [
        (httpx.Response(404), 404, "event_not_found"),
        (httpx.Response(403), 500, "internal_error"),
        (httpx.Response(500), 500, "internal_error"),
        (httpx.Response(200, content=b"not JSON"), 500, "internal_error"),
        (httpx.Response(200, json={"id": str(uuid.uuid4())}), 500, "internal_error"),
        (
            httpx.Response(
                200, json={"id": str(uuid.uuid4()), "current_version_id": str(uuid.uuid4())}
            ),
            500,
            "internal_error",
        ),
        (httpx.ConnectError("unavailable"), 500, "internal_error"),
        (httpx.ReadTimeout("timed out"), 500, "internal_error"),
    ],
)
async def test_events_failure_leaves_no_invitation(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    friends: tuple[Person, Person, Person],
    events_http: Mock,
    failure: httpx.Response | httpx.HTTPError,
    http_status: int,
    code: str,
) -> None:
    sender, recipient, _ = friends
    events_http.side_effect = failure if isinstance(failure, httpx.HTTPError) else None
    events_http.return_value = failure

    response = await invite(social_client, sender, recipient.user.id, uuid.uuid4())
    assert_error(response, http_status, code)
    await assert_no_invitation(social_db)


async def test_concurrent_invites_save_one_invitation_and_event(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    friends: tuple[Person, Person, Person],
    events_http: Mock,
) -> None:
    sender, recipient, _ = friends
    event_id = uuid.uuid4()
    barrier = asyncio.Barrier(2)

    async def respond_together(request: httpx.Request) -> httpx.Response:
        async with asyncio.timeout(5):
            await barrier.wait()
        return available_event(request)

    events_http.side_effect = respond_together
    responses = await asyncio.gather(
        invite(social_client, sender, recipient.user.id, event_id),
        invite(social_client, sender, recipient.user.id, event_id),
    )
    created, repeated = sorted(responses, key=lambda response: response.status_code)
    assert created.status_code == 201, created.text
    assert_error(repeated, 409, "invitation_already_exists")
    async with social_db() as db:
        row = (await db.scalars(select(EventInvitation))).one()
        assert str(row.id) == created.json()["id"]
        assert await db.scalar(select(func.count()).select_from(OutboxMessage)) == 1


async def test_friendship_is_rechecked_after_events_call(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    friends: tuple[Person, Person, Person],
    events_http: Mock,
) -> None:
    sender, recipient, _ = friends

    async def remove_friendship(request: httpx.Request) -> httpx.Response:
        async with social_db.begin() as db:
            await db.execute(
                delete(Friendship).where(
                    Friendship.user_low_id == sender.user.id,
                    Friendship.user_high_id == recipient.user.id,
                )
            )
        return available_event(request)

    events_http.side_effect = remove_friendship
    response = await invite(social_client, sender, recipient.user.id, uuid.uuid4())
    assert_error(response, 403, "not_friends")
    await assert_no_invitation(social_db)


async def test_outbox_failure_rolls_back_invitation(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    friends: tuple[Person, Person, Person],
    events_http: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender, recipient, _ = friends
    created = await invite(social_client, sender, recipient.user.id, uuid.uuid4())
    assert created.status_code == 201, created.text
    async with social_db() as db:
        message = (await db.scalars(select(OutboxMessage))).one()

    def duplicate_outbox_id(db: AsyncSession, event: EventInvitationSent) -> None:
        db.add(
            OutboxMessage(
                id=message.id,
                routing_key=event.routing_key,
                payload=event.envelope().model_dump(mode="json"),
            )
        )

    monkeypatch.setattr(invitations, "enqueue_event", duplicate_outbox_id)
    assert_error(
        await invite(social_client, sender, recipient.user.id, uuid.uuid4()), 500, "internal_error"
    )
    async with social_db() as db:
        assert str((await db.scalars(select(EventInvitation.id))).one()) == created.json()["id"]
        assert (await db.scalars(select(OutboxMessage.id))).one() == message.id


async def test_incoming_pagination_and_distinct_invitations(
    social_client: httpx2.AsyncClient,
    social_db: async_sessionmaker[AsyncSession],
    friends: tuple[Person, Person, Person],
    events_http: Mock,
) -> None:
    first, second, third = friends
    async with social_db.begin() as db:
        db.add_all(
            [
                Friendship(user_low_id=first.user.id, user_high_id=third.user.id),
                Friendship(user_low_id=second.user.id, user_high_id=third.user.id),
            ]
        )
    event_id = uuid.uuid4()
    expected = []
    for sender, recipient, event in (
        (first, second, event_id),
        (first, second, uuid.uuid4()),
        (third, second, event_id),
        (first, third, event_id),
        (second, first, event_id),
    ):
        result = await invite(social_client, sender, recipient.user.id, event)
        assert result.status_code == 201, result.text
        if recipient == second:
            expected.append(result.json())

    now = datetime.now(UTC)
    async with social_db.begin() as db:
        for item, created_at in zip(expected, (now, now, now - timedelta(days=1)), strict=True):
            await db.execute(
                update(EventInvitation)
                .where(EventInvitation.id == uuid.UUID(item["id"]))
                .values(created_at=created_at)
            )
            item["created_at"] = created_at.isoformat().replace("+00:00", "Z")
    expected.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True)
    for page, items in enumerate(([expected[0]], [expected[1]], [expected[2]], []), start=1):
        response = await social_client.get(
            INCOMING, params={"size": 1, "page": page}, headers=second.headers
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"items": items, "total": 3, "page": page, "size": 1}
