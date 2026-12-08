"""Join the immutable Lingxiao and upstream v0.24 migration histories.

Both parent branches must be applied before the combined runtime starts. This
revision performs no schema or data changes; each parent owns its existing DDL.
An older runtime cannot read this revision: database rollback must use the formal
backup/migration procedure, not only an older application image.
"""

revision = "d408a11b0001"
down_revision = ("d319a11b0001", "47d3e8fc3e25")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Record that both independently versioned histories have been applied."""


def downgrade() -> None:
    """Split the version heads; parent downgrades own their schema changes."""
