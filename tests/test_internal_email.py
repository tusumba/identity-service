from uuid import uuid4

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User
from tests.conftest import SERVICE_TOKEN


async def test_user_email_requires_service_token(
    client: httpx2.AsyncClient, session: AsyncSession
) -> None:
    user = User(email="buyer@example.test", nickname="buyer", password_hash="-")  # noqa: S106
    session.add(user)
    await session.flush()

    path = f"/internal/users/{user.id}/email"
    assert (await client.get(path)).status_code == 403
    headers = {"X-Service-Token": SERVICE_TOKEN}
    response = await client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"email": user.email}
    assert response.headers["Cache-Control"] == "no-store"
    missing = await client.get(f"/internal/users/{uuid4()}/email", headers=headers)
    assert missing.status_code == 404
