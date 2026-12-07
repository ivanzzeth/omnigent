"""Nullable preparation columns upgrade existing SQLite sessions without backfill."""

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config


def test_preparation_metadata_upgrade_nullable_and_downgrade(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'preparation.db'}"
    config = _build_alembic_config(uri)
    command.upgrade(config, "d227a11b0001")
    engine = sa.create_engine(uri)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO omnigent_conversation_metadata "
                    "(workspace_id, id, kind, git_branch) "
                    "VALUES (0, :id, 1, 'main')"
                ),
                {"id": bytes.fromhex("a" * 32)},
            )
        command.upgrade(config, "head")
        columns = {
            c["name"]: c for c in sa.inspect(engine).get_columns("omnigent_conversation_metadata")
        }
        for name in ("preparation_binding", "preparation_result"):
            assert columns[name]["nullable"]
            assert isinstance(columns[name]["type"], sa.LargeBinary)
        with engine.connect() as connection:
            assert tuple(
                connection.execute(
                    sa.text(
                        "SELECT git_branch, preparation_binding, preparation_result "
                        "FROM omnigent_conversation_metadata"
                    )
                ).one()
            ) == ("main", None, None)
        command.downgrade(config, "d227a11b0001")
        assert "preparation_binding" not in {
            c["name"] for c in sa.inspect(engine).get_columns("omnigent_conversation_metadata")
        }
    finally:
        engine.dispose()
