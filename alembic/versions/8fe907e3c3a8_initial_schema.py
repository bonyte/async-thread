"""initial schema

Revision ID: 8fe907e3c3a8
Revises: 
Create Date: 2026-10-07 23:21:02.397801

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8fe907e3c3a8'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "threads",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("participant_hash", sa.String(length=64), nullable=False),
        # sa.func.now() renders now() on Postgres and CURRENT_TIMESTAMP on SQLite, like the model's server_default.
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    # unique=True + index=True in the model: uniqueness is enforced by this unique index, as create_all did.
    op.create_index("ix_threads_participant_hash", "threads", ["participant_hash"], unique=True)

    op.create_table(
        "thread_messages",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("thread_id", sa.String(length=36), nullable=False),
        sa.Column("sender_id", sa.String(length=36), nullable=False),
        sa.Column("body", sa.String(length=2000), nullable=False),
        sa.Column("is_deleted_by_sender", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["thread_id"], ["threads.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_thread_messages_sender_id", "thread_messages", ["sender_id"], unique=False)
    op.create_index("ix_thread_messages_thread_id", "thread_messages", ["thread_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_thread_messages_thread_id", table_name="thread_messages")
    op.drop_index("ix_thread_messages_sender_id", table_name="thread_messages")
    op.drop_table("thread_messages")
    op.drop_index("ix_threads_participant_hash", table_name="threads")
    op.drop_table("threads")
