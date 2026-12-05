"""Track active segments for work sessions."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9e2f4a6b8c0"
down_revision: Union[str, Sequence[str], None] = (
    "b382bc5a8dd3",
    "cb9c86269157",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "task_work_sessions",
        sa.Column("active_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE task_work_sessions SET active_started_at = updated_at "
        "WHERE status = 'RUNNING'"
    )


def downgrade() -> None:
    op.drop_column("task_work_sessions", "active_started_at")
