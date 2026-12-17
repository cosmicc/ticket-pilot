"""Share rolling sign-in request limits and account cooldowns across workers."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0031_login_throttles"
down_revision = "0030_project_task_targets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Start fresh rolling windows without changing existing lockouts."""

    op.create_table(
        "login_throttles",
        sa.Column("key_digest", sa.String(64), primary_key=True, comment="Scoped HMAC of the enforcement IP or normalized login name."),
        sa.Column("events", sa.JSON(), nullable=False, comment="Bounded UTC epoch seconds for admitted requests or failures by method."),
        sa.Column("expires_at_utc", sa.DateTime(timezone=True), nullable=False, comment="UTC time after which the idle row may be removed."),
    )
    op.create_index("ix_login_throttles_expires_at_utc", "login_throttles", ["expires_at_utc"])


def downgrade() -> None:
    """Discard only temporary windows when reverting to the previous login policy."""

    op.drop_table("login_throttles")
