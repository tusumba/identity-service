import logging
import uuid
from typing import Annotated

import httpx
from fastapi import Depends, Request
from pydantic import BaseModel, ValidationError
from tusumba_common import ApiError, InternalClient

logger = logging.getLogger(__name__)


class _EventDetails(BaseModel):
    id: uuid.UUID
    current_version_id: uuid.UUID


class EventsClient:
    def __init__(self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base_url = base_url
        self._transport = transport
        self._http: InternalClient | None = None

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()

    async def require_available(self, event_id: uuid.UUID) -> None:
        try:
            if self._http is None:
                self._http = InternalClient(base_url=self._base_url, transport=self._transport)
            response = await self._http.get(f"/internal/events/{event_id}")
        except (RuntimeError, httpx.HTTPError, httpx.InvalidURL) as exc:
            logger.warning("Events не ответил на проверку мероприятия (%s)", type(exc).__name__)
            raise _events_error() from None

        # Events использует ту же выборку доступных мероприятий, что и публичная карточка.
        if response.status_code == 404:
            raise ApiError(404, "event_not_found", "Мероприятие недоступно.")
        if response.status_code != 200:
            logger.warning("Events вернул HTTP %s при проверке мероприятия", response.status_code)
            raise _events_error()

        try:
            event = _EventDetails.model_validate_json(response.content)
        except ValidationError:
            logger.warning("Events вернул некорректные данные мероприятия")
            raise _events_error() from None
        if event.id != event_id:
            logger.warning("Events вернул другое мероприятие")
            raise _events_error()


def _events_error() -> ApiError:
    return ApiError(500, "internal_error", "Не удалось отправить приглашение. Попробуйте позже.")


def get_events_client(request: Request) -> EventsClient:
    client: EventsClient = request.app.state.events_client
    return client


Events = Annotated[EventsClient, Depends(get_events_client)]
