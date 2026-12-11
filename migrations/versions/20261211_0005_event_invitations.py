"""Приглашения друзей на мероприятия.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "identity"


def upgrade() -> None:
    op.create_table(
        "event_invitations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("from_user_id", sa.Uuid(), nullable=False),
        sa.Column("to_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "from_user_id <> to_user_id", name=op.f("ck_event_invitations_not_self")
        ),
        sa.ForeignKeyConstraint(
            ["from_user_id"],
            [f"{SCHEMA}.users.id"],
            name=op.f("fk_event_invitations_from_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["to_user_id"],
            [f"{SCHEMA}.users.id"],
            name=op.f("fk_event_invitations_to_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_invitations")),
        sa.UniqueConstraint(
            "event_id",
            "from_user_id",
            "to_user_id",
            name=op.f("uq_event_invitations_event_id_from_user_id_to_user_id"),
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_event_invitations_incoming",
        "event_invitations",
        ["to_user_id", "created_at", "id"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("event_invitations", schema=SCHEMA)
