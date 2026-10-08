"""add (thread_id, created_at) index on thread_messages

Revision ID: a1c4e7d92b35
Revises: 8fe907e3c3a8
Create Date: 2026-10-07 23:59:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a1c4e7d92b35'
down_revision: Union[str, None] = '8fe907e3c3a8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_thread_messages_thread_created", "thread_messages", ["thread_id", "created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_thread_messages_thread_created", table_name="thread_messages")
