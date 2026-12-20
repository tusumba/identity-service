import asyncio
import logging
from datetime import UTC, datetime

from aio_pika.exceptions import PublishError
from faststream.rabbit import Channel, ExchangeType, RabbitBroker, RabbitExchange
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tusumba_contracts import EXCHANGE, BaseEvent

from app.models import OutboxMessage

EVENT_EXCHANGE = RabbitExchange(EXCHANGE, type=ExchangeType.TOPIC, durable=True)
logger = logging.getLogger(__name__)


def enqueue_event(db: AsyncSession, event: BaseEvent) -> None:
    envelope = event.envelope()
    db.add(
        OutboxMessage(
            id=envelope.event_id,
            routing_key=event.routing_key,
            payload=envelope.model_dump(mode="json"),
        )
    )


async def publish_pending(
    sessions: async_sessionmaker[AsyncSession], broker: RabbitBroker, *, limit: int = 100
) -> int:
    published = 0
    returned_routes: set[str] = set()
    for _ in range(limit):
        async with sessions.begin() as db:
            message = await db.scalar(
                select(OutboxMessage)
                .where(
                    OutboxMessage.published_at.is_(None),
                    OutboxMessage.routing_key.not_in(returned_routes),
                )
                .order_by(OutboxMessage.created_at, OutboxMessage.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if message is None:
                break
            try:
                async with asyncio.timeout(5):
                    await broker.publish(
                        message.payload,
                        exchange=EVENT_EXCHANGE,
                        routing_key=message.routing_key,
                        mandatory=True,
                        persist=True,
                        message_id=str(message.id),
                    )
            except PublishError:
                returned_routes.add(message.routing_key)
                logger.warning(
                    "RabbitMQ вернул событие из Outbox (routing_key=%s)", message.routing_key
                )
                continue
            message.published_at = datetime.now(UTC)
        published += 1
    return published


async def run_outbox(
    sessions: async_sessionmaker[AsyncSession], rabbitmq_url: str, poll_seconds: float
) -> None:
    broker = RabbitBroker(rabbitmq_url, timeout=5, default_channel=Channel(on_return_raises=True))
    try:
        while True:
            try:
                await broker.connect()
                await publish_pending(sessions, broker)
            except Exception as exc:
                logger.warning("Не удалось опубликовать событие из Outbox (%s)", type(exc).__name__)
            await asyncio.sleep(poll_seconds)
    finally:
        await broker.stop()
