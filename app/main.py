import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from tusumba_common import install_error_handlers

from app.api import health, internal, v1
from app.db import create_engine, create_sessionmaker
from app.events import run_outbox
from app.events_client import EventsClient
from app.logging import configure_logging
from app.middleware import RequestIdMiddleware
from app.settings import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.service_name, settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings)
        sessions = create_sessionmaker(engine)
        app.state.sessionmaker = sessions
        events = EventsClient(settings.events_url)
        app.state.events_client = events
        outbox = None
        if settings.rabbitmq_url is not None:
            outbox = asyncio.create_task(
                run_outbox(
                    sessions, settings.rabbitmq_url.get_secret_value(), settings.outbox_poll_seconds
                )
            )
        try:
            yield
        finally:
            try:
                if outbox is not None:
                    outbox.cancel()
                    with suppress(asyncio.CancelledError):
                        await outbox
            finally:
                try:
                    await events.aclose()
                finally:
                    await engine.dispose()

    app = FastAPI(title=settings.service_name, lifespan=lifespan)
    app.state.settings = settings
    install_error_handlers(app)
    app.add_middleware(RequestIdMiddleware)
    app.include_router(health.router)
    app.include_router(v1.router)
    app.include_router(internal.router)
    return app
