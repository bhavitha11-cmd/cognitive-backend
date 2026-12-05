"""Track exact duration_seconds and active_segments on task work sessions."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e1f3a5b7c9d1"
down_revision: Union[str, Sequence[str], None] = "d9e2f4a6b8c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "task_work_sessions",
        sa.Column("duration_seconds", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "task_work_sessions",
        sa.Column("active_segments", sa.JSON(), nullable=True),
    )
    op.execute(
        "UPDATE task_work_sessions "
        "SET duration_seconds = COALESCE(duration_minutes, 0) * 60"
    )


def downgrade() -> None:
    op.drop_column("task_work_sessions", "active_segments")
    op.drop_column("task_work_sessions", "duration_seconds")
