"""Preparation columns preserve existing sessions across the fork/upstream merge."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from omnigent.db.compression import encode
from omnigent.db.utils import _build_alembic_config
from omnigent.entities.conversation import GitMetadataGrant
from omnigent.runner.preparation_protocol import PreparationResult


@pytest.mark.parametrize("source_revision", ["d227a11b0001", "d319a11b0001", "47d3e8fc3e25"])
def test_preparation_metadata_upgrade_nullable_and_downgrade(
    tmp_path: Path, source_revision: str
) -> None:
    _check_preparation_migration(f"sqlite:///{tmp_path / 'preparation.db'}", source_revision)


def _check_preparation_migration(uri: str, source_revision: str) -> None:
    config = _build_alembic_config(uri)
    command.upgrade(config, source_revision)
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
        grant_bytes = None
        if "git_metadata_grant" in {
            c["name"] for c in sa.inspect(engine).get_columns("omnigent_conversation_metadata")
        }:
            grant = GitMetadataGrant(
                allow_metadata_write=True,
                source_workspace="/repo",
                worktree_workspace="/tree",
                host_id="2" * 32,
                branch="topic",
                permissions_profile="git",
            )
            grant_bytes = encode(grant.model_dump_json())
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "UPDATE omnigent_conversation_metadata SET git_metadata_grant = :grant"
                    ),
                    {"grant": grant_bytes},
                )
        preparation_bytes = None
        if source_revision == "d319a11b0001":
            observation = PreparationResult(
                schema_version=1, status="passed", session_id="migration-fixture"
            )
            preparation_bytes = encode(observation.model_dump_json())
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "UPDATE omnigent_conversation_metadata SET preparation_result = :result"
                    ),
                    {"result": preparation_bytes},
                )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalars().all() == ["d408a11b0001"]
            assert (
                connection.execute(
                    sa.text("SELECT git_metadata_grant FROM omnigent_conversation_metadata")
                ).scalar_one()
                == grant_bytes
            )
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
            ) == ("main", None, preparation_bytes)
        command.downgrade(config, "d227a11b0001")
        assert "preparation_binding" not in {
            c["name"] for c in sa.inspect(engine).get_columns("omnigent_conversation_metadata")
        }
    finally:
        engine.dispose()
