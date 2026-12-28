"""Store the single deployment's non-secret cleanup options separately from user preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0032_cleanup_settings"
down_revision = "0031_login_throttles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Use application defaults until the administrator saves the first configuration."""
    op.create_table(
        "cleanup_settings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("options", sa.JSON, nullable=False),
    )


def downgrade() -> None:
    """Discard only the deployment's cleanup options."""
    op.drop_table("cleanup_settings")
