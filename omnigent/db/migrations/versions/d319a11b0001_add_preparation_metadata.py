"""Store complete preparation binding and observation in session metadata."""

import sqlalchemy as sa
from alembic import op

from omnigent.db.compression import CompressedText

revision = "d319a11b0001"
down_revision = "d227a11b0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("preparation_binding", "preparation_result"):
        op.add_column(
            "omnigent_conversation_metadata", sa.Column(name, CompressedText(), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("omnigent_conversation_metadata") as batch:
        batch.drop_column("preparation_result")
        batch.drop_column("preparation_binding")
