import os
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx2
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer
from tusumba_common.testing import generate_keypair

from app.auth.tokens import issue_access_token
from app.db import create_engine, create_sessionmaker, get_session
from app.main import create_app
from app.models import OutboxMessage, User
from app.settings import Settings

SERVICE_DIR = Path(__file__).resolve().parents[1]
POSTGRES_IMAGE = "postgres:16-alpine"


SERVICE_TOKEN = "test-service-token"  # noqa: S105 - тестовое значение, не секрет


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    # TEST_DATABASE_URL позволяет прогнать тесты без Docker на уже запущенном PostgreSQL.
    if existing := os.environ.get("TEST_DATABASE_URL"):
        yield existing
        return
    with PostgresContainer(POSTGRES_IMAGE, driver="asyncpg") as postgres:
        yield postgres.get_connection_url()


@pytest.fixture(scope="session")
def keypair() -> tuple[str, str]:
    return generate_keypair()


@pytest.fixture(autouse=True)
def common_env(keypair: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Переменные, которые tusumba-common читает из окружения процесса."""
    monkeypatch.setenv("JWT_PUBLIC_KEY", keypair[1])
    monkeypatch.setenv("SERVICE_TOKEN", SERVICE_TOKEN)


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> Config:
    config = Config(SERVICE_DIR / "alembic.ini")
    config.set_main_option("script_location", str(SERVICE_DIR / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url)
    config.attributes["configure_logger"] = False
    return config


@pytest.fixture(scope="session")
def migrated(alembic_config: Config) -> None:
    command.upgrade(alembic_config, "head")


@pytest.fixture
def settings(database_url: str, keypair: tuple[str, str], migrated: None) -> Settings:
    return Settings(
        service_name="identity",
        environment="test",
        database_url=database_url,
        jwt_private_key=keypair[0],
    )


@pytest.fixture
async def session(settings: Settings) -> AsyncIterator[AsyncSession]:
    engine = create_engine(settings)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as db_session:
            yield db_session
        await transaction.rollback()
    await engine.dispose()


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
async def client(app: FastAPI, session: AsyncSession) -> AsyncIterator[httpx2.AsyncClient]:
    async def test_session() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_session] = test_session
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as test_client:
        yield test_client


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


def assert_error(response: httpx2.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
