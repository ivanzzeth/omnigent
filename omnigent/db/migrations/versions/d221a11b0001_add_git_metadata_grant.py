"""Add creation-owned Git metadata authorization; old rows retain NULL."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import LONGTEXT

revision = "d221a11b0001"
down_revision = "b2e4f6a8c013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("omnigent_conversation_metadata") as batch_op:
        batch_op.add_column(
            sa.Column(
                "git_metadata_grant", sa.Text().with_variant(LONGTEXT(), "mysql"), nullable=True
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("omnigent_conversation_metadata") as batch_op:
        batch_op.drop_column("git_metadata_grant")
