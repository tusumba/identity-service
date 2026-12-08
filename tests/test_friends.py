import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import FastAPI
from faststream.rabbit import RabbitBroker, RabbitQueue
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy
from tusumba_contracts import FriendRequested, parse_envelope

from app.auth.tokens import issue_access_token
from app.db import create_engine, create_sessionmaker
from app.events import EVENT_EXCHANGE, logger, publish_pending
from app.friends import service
from app.main import create_app
from app.models import FriendRequest, Friendship, OutboxMessage, User
from app.settings import Settings
from tests.conftest import SERVICE_TOKEN

REQUESTS = "/v1/friend-requests"
FRIENDS = "/v1/me/friends"
SERVICE_HEADERS = {"X-Service-Token": SERVICE_TOKEN}


@pytest.fixture(scope="session")
def rabbitmq_url() -> Iterator[str]:
    if existing := os.environ.get("TEST_RABBITMQ_URL"):
        yield existing
        return
    rabbitmq = (
        DockerContainer("rabbitmq:3.13-alpine")
        .with_exposed_ports(5672)
        .waiting_for(LogMessageWaitStrategy("Server startup complete"))
    )
    with rabbitmq:
        yield (
            f"amqp://guest:guest@{rabbitmq.get_container_host_ip()}:"
            f"{rabbitmq.get_exposed_port(5672)}/"
        )


@dataclass(frozen=True)
class Person:
    user: User
    headers: dict[str, str]

    @property
    def public(self) -> dict[str, str]:
        return {"id": str(self.user.id), "nickname": self.user.nickname}


@pytest.fixture
async def social_db(
    settings: Settings, app: FastAPI
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(settings)
    sessions = create_sessionmaker(engine)
    app.state.sessionmaker = sessions
    try:
        yield sessions
    finally:
        await engine.dispose()


@pytest.fixture
async def people(
    social_db: async_sessionmaker[AsyncSession], settings: Settings
) -> AsyncIterator[tuple[Person, Person, Person]]:
    user_ids = sorted(uuid.uuid4() for _ in range(3))
    users = [
        User(
            id=user_id,
            email=f"{user_id}@example.com",
            nickname=f"social_{user_id.hex[:24]}",
            password_hash="-",  # noqa: S106
        )
        for user_id in user_ids
    ]
    async with social_db.begin() as db:
        db.add_all(users)
    first, second, third = (
        Person(
            user,
            {"Authorization": f"Bearer {issue_access_token(settings, user.id, user.global_role)}"},
        )
        for user in users
    )
    try:
        yield first, second, third
    finally:
        async with social_db.begin() as db:
            await db.execute(
                delete(OutboxMessage).where(
                    OutboxMessage.payload["payload"]["from_user_id"].astext.in_(
                        [str(user_id) for user_id in user_ids]
                    )
                )
            )
            await db.execute(delete(User).where(User.id.in_(user_ids)))


@pytest.fixture
async def social_client(
    app: FastAPI, social_db: async_sessionmaker[AsyncSession]
) -> AsyncIterator[httpx2.AsyncClient]:
    transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def send(client: httpx2.AsyncClient, sender: Person, to: Person) -> httpx2.Response:
    return await client.post(REQUESTS, json={"to_user_id": str(to.user.id)}, headers=sender.headers)


async def get(
    client: httpx2.AsyncClient, path: str, person: Person, **params: Any
) -> dict[str, Any]:
    response = await client.get(path, headers=person.headers, params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def assert_error(response: httpx2.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


async def test_accept_lifecycle(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
) -> None:
    client = social_client
    sender, recipient, stranger = people
    created = await send(client, sender, recipient)
    assert created.status_code == 201, created.text
    request = created.json()
    assert request["status"] == "pending"
    assert request["from_user"] == sender.public
    assert request["to_user"] == recipient.public
    assert (await get(client, REQUESTS, recipient))["items"] == [request]
    assert (await get(client, REQUESTS, sender, direction="outgoing"))["items"] == [request]
    assert (await get(client, REQUESTS, stranger))["items"] == []
    assert await get(client, FRIENDS, recipient) == {"items": [], "total": 0, "page": 1, "size": 20}

    for person, other, status in (
        (sender, recipient, "request_sent"),
        (recipient, sender, "request_received"),
    ):
        items = (await get(client, "/v1/users", person, query=other.user.nickname))["items"]
        assert items == [
            {**other.public, "friendship_status": status, "friend_request_id": request["id"]}
        ]

    accept = f"{REQUESTS}/{request['id']}/accept"
    decline = f"{REQUESTS}/{request['id']}/decline"
    missing = await client.post(f"{REQUESTS}/{uuid.uuid4()}/accept", headers=recipient.headers)
    assert_error(missing, 404, "friend_request_not_found")
    for path in (accept, decline):
        for person in (sender, stranger):
            hidden = await client.post(path, headers=person.headers)
            assert hidden.status_code == 404
            assert hidden.json() == missing.json()

    accepted = await client.post(accept, headers=recipient.headers)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json() == {**request, "status": "accepted"}
    for path in (accept, decline):
        assert_error(
            await client.post(path, headers=recipient.headers), 409, "friend_request_not_pending"
        )
    assert_error(await send(client, sender, recipient), 409, "already_friends")
    assert (await get(client, REQUESTS, recipient))["items"] == []
    assert (await get(client, REQUESTS, sender, direction="outgoing"))["items"] == [accepted.json()]

    async with social_db() as db:
        pairs = (await db.scalars(select(Friendship))).all()
        assert len(pairs) == 1
        assert (pairs[0].user_low_id, pairs[0].user_high_id) == (sender.user.id, recipient.user.id)
        since = pairs[0].created_at
        assert since > datetime.fromisoformat(request["created_at"])

    for person, other in ((sender, recipient), (recipient, sender)):
        friends = await get(client, FRIENDS, person)
        assert friends["total"] == 1
        assert friends["items"][0]["user"] == other.public
        assert datetime.fromisoformat(friends["items"][0]["since"]) == since
        items = (await get(client, "/v1/users", person, query=other.user.nickname))["items"]
        assert items == [
            {**other.public, "friendship_status": "friends", "friend_request_id": None}
        ]
        internal = await client.get(
            f"/internal/users/{person.user.id}/friends", headers=SERVICE_HEADERS
        )
        assert internal.status_code == 200
        assert internal.json() == {"items": [other.public]}


async def test_decline_and_resend(
    social_client: httpx2.AsyncClient, people: tuple[Person, Person, Person]
) -> None:
    client = social_client
    sender, recipient, _ = people
    created = await send(client, sender, recipient)
    assert created.status_code == 201, created.text
    request_id = created.json()["id"]

    decline = f"{REQUESTS}/{request_id}/decline"
    response = await client.post(decline, headers=recipient.headers)
    assert response.status_code == 200
    assert response.json()["status"] == "declined"
    for action in ("accept", "decline"):
        repeat = await client.post(f"{REQUESTS}/{request_id}/{action}", headers=recipient.headers)
        assert_error(repeat, 409, "friend_request_not_pending")
    assert (await get(client, REQUESTS, recipient))["items"] == []
    assert (await get(client, REQUESTS, sender, direction="outgoing"))["items"] == [response.json()]
    items = (await get(client, "/v1/users", sender, query=recipient.user.nickname))["items"]
    assert items == [{**recipient.public, "friendship_status": "none", "friend_request_id": None}]

    resent = await send(client, sender, recipient)
    assert resent.status_code == 201
    assert resent.json()["id"] != request_id
    assert resent.json()["status"] == "pending"
    assert (await get(client, FRIENDS, sender))["items"] == []
    assert (await get(client, FRIENDS, recipient))["items"] == []
    internal = await client.get(
        f"/internal/users/{sender.user.id}/friends", headers=SERVICE_HEADERS
    )
    assert internal.json() == {"items": []}


async def test_request_pages(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
) -> None:
    first, second, third = people
    now = datetime.now(UTC)
    early = FriendRequest(
        from_user_id=first.user.id,
        to_user_id=second.user.id,
        created_at=now - timedelta(days=1),
        status="declined",
    )
    late = FriendRequest(
        from_user_id=first.user.id,
        to_user_id=second.user.id,
        created_at=now,
        status="pending",
    )
    other = FriendRequest(
        from_user_id=third.user.id,
        to_user_id=second.user.id,
        created_at=now + timedelta(seconds=1),
        status="pending",
    )
    async with social_db.begin() as db:
        db.add_all([early, late, other])

    for person, direction, expected in (
        (first, "outgoing", (late, early)),
        (second, "incoming", (other, late)),
    ):
        for page, item in enumerate(expected, start=1):
            body = await get(
                social_client, REQUESTS, person, direction=direction, size=1, page=page
            )
            assert (body["total"], body["page"], body["size"]) == (2, page, 1)
            assert [request["id"] for request in body["items"]] == [str(item.id)]
        beyond = await get(social_client, REQUESTS, person, direction=direction, size=1, page=3)
        assert beyond == {"items": [], "total": 2, "page": 3, "size": 1}


@pytest.mark.parametrize("same_time", [True, False])
async def test_friend_pages(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
    same_time: bool,
) -> None:
    first, middle, third = people
    first_since = datetime.now(UTC)
    third_since = first_since if same_time else first_since + timedelta(days=1)
    async with social_db.begin() as db:
        db.add_all(
            [
                Friendship(
                    user_low_id=first.user.id, user_high_id=middle.user.id, created_at=first_since
                ),
                Friendship(
                    user_low_id=middle.user.id, user_high_id=third.user.id, created_at=third_since
                ),
            ]
        )
    expected = [(first, first_since), (third, third_since)]
    if not same_time:
        expected.reverse()
    for page, (person, since) in enumerate(expected, start=1):
        body = await get(social_client, FRIENDS, middle, size=1, page=page)
        assert (body["total"], body["page"], body["size"]) == (2, page, 1)
        assert [item["user"] for item in body["items"]] == [person.public]
        assert datetime.fromisoformat(body["items"][0]["since"]) == since
    assert (await get(social_client, FRIENDS, middle, size=1, page=3))["items"] == []


@pytest.mark.parametrize("opposite", [False, True])
async def test_concurrent_sends(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
    opposite: bool,
) -> None:
    sender, recipient, _ = people
    second_sender, second_recipient = (recipient, sender) if opposite else (sender, recipient)
    results = await asyncio.gather(
        send(social_client, sender, recipient),
        send(social_client, second_sender, second_recipient),
    )
    created, conflict = sorted(results, key=lambda response: response.status_code)
    assert created.status_code == 201, created.text
    assert_error(conflict, 409, "friend_request_already_exists")

    async with social_db() as db:
        assert await db.scalar(select(func.count()).select_from(FriendRequest)) == 1
        message = (await db.scalars(select(OutboxMessage))).one()
        envelope = parse_envelope(message.payload)
        assert message.published_at is None
        assert message.id == envelope.event_id
        assert message.routing_key == FriendRequested.routing_key
        assert envelope.payload.model_dump(mode="json") == {
            "friend_request_id": created.json()["id"],
            "from_user_id": created.json()["from_user"]["id"],
            "to_user_id": created.json()["to_user"]["id"],
        }


@pytest.mark.parametrize("second_action", ["accept", "decline"])
async def test_concurrent_decisions(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
    second_action: str,
) -> None:
    sender, recipient, _ = people
    sent = await send(social_client, sender, recipient)
    assert sent.status_code == 201
    path = f"{REQUESTS}/{sent.json()['id']}"
    results = await asyncio.gather(
        social_client.post(f"{path}/accept", headers=recipient.headers),
        social_client.post(f"{path}/{second_action}", headers=recipient.headers),
    )
    recorded, conflict = sorted(results, key=lambda response: response.status_code)
    assert recorded.status_code == 200, recorded.text
    assert_error(conflict, 409, "friend_request_not_pending")
    status = recorded.json()["status"]
    if second_action == "accept":
        assert status == "accepted"
    history = await get(social_client, REQUESTS, sender, direction="outgoing")
    assert history["items"] == [recorded.json()]
    async with social_db() as db:
        assert await db.scalar(select(func.count()).select_from(Friendship)) == int(
            status == "accepted"
        )


async def test_concurrent_accept_and_send(
    social_client: httpx2.AsyncClient, people: tuple[Person, Person, Person]
) -> None:
    sender, recipient, _ = people
    sent = await send(social_client, sender, recipient)
    assert sent.status_code == 201
    accepted, repeated = await asyncio.gather(
        social_client.post(f"{REQUESTS}/{sent.json()['id']}/accept", headers=recipient.headers),
        send(social_client, recipient, sender),
    )
    assert accepted.status_code == 200, accepted.text
    assert repeated.status_code == 409
    assert repeated.json()["error"]["code"] in {"already_friends", "friend_request_already_exists"}
    assert (await get(social_client, REQUESTS, recipient, direction="outgoing"))["total"] == 0


async def test_outbox_failure_rolls_back_request(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender, recipient, third = people
    assert (await send(social_client, sender, recipient)).status_code == 201
    async with social_db() as db:
        message = (await db.scalars(select(OutboxMessage))).one()

    def duplicate_outbox_id(db: AsyncSession, event: FriendRequested) -> None:
        db.add(
            OutboxMessage(
                id=message.id,
                routing_key=event.routing_key,
                payload=event.envelope().model_dump(mode="json"),
            )
        )

    monkeypatch.setattr(service, "enqueue_event", duplicate_outbox_id)
    assert_error(await send(social_client, sender, third), 500, "internal_error")
    assert (await get(social_client, REQUESTS, third))["total"] == 0
    async with social_db() as db:
        assert (await db.scalars(select(OutboxMessage.id))).one() == message.id


async def test_friendship_failure_rolls_back_accept(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
) -> None:
    sender, recipient, _ = people
    sent = await send(social_client, sender, recipient)
    assert sent.status_code == 201
    async with social_db.begin() as db:
        db.add(Friendship(user_low_id=sender.user.id, user_high_id=recipient.user.id))
    failed = await social_client.post(
        f"{REQUESTS}/{sent.json()['id']}/accept", headers=recipient.headers
    )
    assert_error(failed, 500, "internal_error")
    assert (await get(social_client, REQUESTS, recipient))["items"] == [sent.json()]


async def test_outbox_retries_using_same_envelope(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
) -> None:
    sender, recipient, _ = people
    assert (await send(social_client, sender, recipient)).status_code == 201
    broker = AsyncMock(spec=RabbitBroker)
    broker.publish.side_effect = OSError("broker disconnected")
    with pytest.raises(OSError):
        await publish_pending(social_db, broker)
    async with social_db() as db:
        message = (await db.scalars(select(OutboxMessage))).one()
        assert message.published_at is None
    assert (await get(social_client, REQUESTS, recipient))["items"][0]["status"] == "pending"

    broker.publish.side_effect = None
    assert await publish_pending(social_db, broker) == 1
    assert await publish_pending(social_db, broker) == 0
    async with social_db() as db:
        published = await db.get(OutboxMessage, message.id)
        assert published is not None and published.published_at is not None
    assert broker.publish.await_count == 2
    assert broker.publish.await_args_list[0] == broker.publish.await_args_list[1]
    broker.publish.assert_awaited_with(
        message.payload,
        exchange=EVENT_EXCHANGE,
        routing_key=FriendRequested.routing_key,
        mandatory=True,
        persist=True,
        message_id=str(message.id),
    )


async def test_running_app_retries_unroutable_event(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    social_db: async_sessionmaker[AsyncSession],
    settings: Settings,
    rabbitmq_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender, recipient, _ = people
    rejected = asyncio.Event()

    def observe_warning(message: str, error_type: str) -> None:
        if error_type == "PublishError":
            rejected.set()

    monkeypatch.setattr(logger, "warning", observe_warning)
    publisher = create_app(
        settings.model_copy(
            update={"rabbitmq_url": SecretStr(rabbitmq_url), "outbox_poll_seconds": 0.05}
        )
    )
    async with RabbitBroker(rabbitmq_url) as receiver:
        exchange = await receiver.declare_exchange(EVENT_EXCHANGE)
        async with publisher.router.lifespan_context(publisher):
            sent = await send(social_client, sender, recipient)
            assert sent.status_code == 201
            await asyncio.wait_for(rejected.wait(), timeout=10)
            async with social_db() as db:
                outbox = (await db.scalars(select(OutboxMessage))).one()
                assert outbox.published_at is None

            queue = await receiver.declare_queue(
                RabbitQueue(f"identity.test.{outbox.id}", exclusive=True)
            )
            await queue.bind(exchange, FriendRequested.routing_key)
            async with asyncio.timeout(10), queue.iterator() as deliveries:
                delivered = await anext(deliveries)
                async with delivered.process():
                    assert delivered.message_id == str(outbox.id)
                    assert delivered.routing_key == FriendRequested.routing_key
                    assert json.loads(delivered.body) == outbox.payload

            async with asyncio.timeout(10):
                while True:
                    async with social_db() as db:
                        published_at = await db.scalar(
                            select(OutboxMessage.published_at).where(OutboxMessage.id == outbox.id)
                        )
                    if published_at is not None:
                        break
                    await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("GET", REQUESTS, {"params": {"direction": "all"}}),
        ("GET", FRIENDS, {"params": {"page": 0}}),
        ("GET", FRIENDS, {"params": {"size": 101}}),
        ("POST", REQUESTS, {"json": {"to_user_id": "invalid"}}),
        ("POST", f"{REQUESTS}/invalid/accept", {}),
    ],
)
async def test_public_auth_and_validation(
    social_client: httpx2.AsyncClient,
    people: tuple[Person, Person, Person],
    method: str,
    path: str,
    kwargs: dict[str, Any],
) -> None:
    assert_error(await social_client.request(method, path, **kwargs), 401, "not_authenticated")
    response = await social_client.request(method, path, headers=people[0].headers, **kwargs)
    assert_error(response, 422, "validation_error")


async def test_invalid_recipients_and_service_access(
    social_client: httpx2.AsyncClient, people: tuple[Person, Person, Person]
) -> None:
    client = social_client
    sender, _, _ = people
    assert_error(await send(client, sender, sender), 422, "cannot_friend_self")
    missing_id = uuid.uuid4()
    missing = await client.post(
        REQUESTS, json={"to_user_id": str(missing_id)}, headers=sender.headers
    )
    assert_error(missing, 404, "user_not_found")

    path = f"/internal/users/{sender.user.id}/friends"
    for headers in ({}, {"X-Service-Token": "wrong"}, sender.headers):
        assert_error(await client.get(path, headers=headers), 403, "forbidden")
    for user_id, status, code in (
        (missing_id, 404, "user_not_found"),
        ("invalid", 422, "validation_error"),
    ):
        response = await client.get(f"/internal/users/{user_id}/friends", headers=SERVICE_HEADERS)
        assert_error(response, status, code)
