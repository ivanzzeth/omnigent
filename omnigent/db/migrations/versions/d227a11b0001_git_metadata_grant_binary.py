"""Match Git grants to CompressedText without rewriting published d221.

Stop writers before this ALTER TYPE: PostgreSQL may rewrite the table under
AccessExclusiveLock. Downgrade restores d221's hex TEXT and its readback bug;
rolling back farther drops grants. MySQL non-NULL grants forbid downgrade.
"""

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import LONGBLOB, LONGTEXT

revision = "d227a11b0001"
down_revision = "d221a11b0001"
branch_labels = None
depends_on = None
_TABLE = "omnigent_conversation_metadata"
_COLUMN = "git_metadata_grant"


def _convert(to_binary: bool) -> None:
    dialect = op.get_bind().dialect.name
    text_type = sa.Text().with_variant(LONGTEXT(), "mysql")
    binary_type = sa.LargeBinary().with_variant(LONGBLOB(), "mysql")
    old_type, new_type = (text_type, binary_type) if to_binary else (binary_type, text_type)
    if dialect == "mysql" and not to_binary:
        populated = (
            op.get_bind()
            .execute(sa.text(f"SELECT 1 FROM {_TABLE} WHERE {_COLUMN} IS NOT NULL LIMIT 1"))
            .first()
        )
        if populated:
            raise RuntimeError("Cannot downgrade non-NULL Git grants to MySQL LONGTEXT")
    # SQLite already stored framed bytes in its dynamically typed TEXT column.
    # Reflect the target type to prevent batch's affinity-changing CAST to TEXT.
    reflect_args = (
        (sa.Column[Any](_COLUMN, new_type, nullable=True),) if dialect == "sqlite" else ()
    )
    with op.batch_alter_table(
        _TABLE, recreate="always" if dialect == "sqlite" else "auto", reflect_args=reflect_args
    ) as batch:
        batch.alter_column(
            _COLUMN,
            existing_type=old_type,
            type_=new_type,
            existing_nullable=True,
            # PG d221 stored bytea's hex TEXT. UTF8-encoding that text loses the frame.
            postgresql_using=f"{_COLUMN}::bytea"
            if to_binary
            else rf"E'\\x' || encode({_COLUMN}, 'hex')",
        )


def upgrade() -> None:
    _convert(True)


def downgrade() -> None:
    _convert(False)
