"""Preserve creation-owned grants across the published TEXT-to-binary correction."""

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects.mysql import LONGBLOB

from omnigent.db.compression import encode
from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from omnigent.entities.conversation import GitMetadataGrant
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_PREVIOUS = "d221a11b0001"
_REVISION = "d227a11b0001"
_TABLE = "omnigent_conversation_metadata"


def _migrate(engine: sa.Engine, revision: str, *, downgrade: bool = False) -> None:
    config = _build_alembic_config(engine.url.render_as_string(hide_password=False))
    with engine.connect() as connection:
        if engine.dialect.name == "postgresql":
            connection.exec_driver_sql("SET LOCAL bytea_output = 'escape'")
        config.attributes["connection"] = connection
        (command.downgrade if downgrade else command.upgrade)(config, revision)
        connection.commit()


def test_grant_binary_migration_preserves_authority_and_bytes(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    store = SqlAlchemyConversationStore(db_uri, db_uri)
    # The cached engine allows original d221 writes before explicitly migrating.
    legacy = store.create_conversation(title="legacy")
    grant = GitMetadataGrant(
        allow_metadata_write=True,
        source_workspace="/repo",
        worktree_workspace="/tree",
        host_id="2" * 32,
        branch="topic",
        permissions_profile="git",
    )
    created = store.create_conversation(
        host_id=grant.host_id,
        workspace="/tree",
        git_branch="topic",
    )
    _migrate(engine, _PREVIOUS, downgrade=True)
    framed = encode(grant.model_dump_json())
    # Seed the published legacy schema directly: current ORM mappings also
    # include later preparation/upstream columns that do not exist at d221.
    with engine.begin() as connection:
        connection.execute(
            sa.text(f"UPDATE {_TABLE} SET git_metadata_grant = :grant WHERE id = :id"),
            {
                "grant": "\\x" + framed.hex() if engine.dialect.name == "postgresql" else framed,
                "id": bytes.fromhex(created.id.replace("-", "")),
            },
        )
    raw_grant = sa.text(
        f"SELECT git_metadata_grant FROM {_TABLE} WHERE git_metadata_grant IS NOT NULL"
    )
    with engine.connect() as connection:
        before = connection.execute(raw_grant).scalar_one()
    if engine.dialect.name == "postgresql":
        assert before == "\\x" + framed.hex()
    else:
        assert before == framed
    _migrate(engine, "head")
    column = next(
        c for c in sa.inspect(engine).get_columns(_TABLE) if c["name"] == "git_metadata_grant"
    )
    assert isinstance(column["type"], (sa.LargeBinary, LONGBLOB)) and column["nullable"]
    assert column["default"] is None
    store.set_session_state(legacy.id, {"git_metadata_grant": grant.model_dump()})
    store.set_session_state(created.id, {"git_metadata_grant": None})
    assert store.get_conversation(legacy.id).git_metadata_grant is None
    assert store.get_conversation(legacy.id).title == "legacy"
    assert store.get_conversation(created.id).git_metadata_grant == grant
    new = store.create_conversation(git_metadata_grant=grant)
    assert store.get_conversation(new.id).git_metadata_grant == grant
    if engine.dialect.name == "mysql":
        with pytest.raises(RuntimeError, match="non-NULL Git grants"):
            _migrate(engine, _PREVIOUS, downgrade=True)
        return
    _migrate(engine, _PREVIOUS, downgrade=True)
    with engine.connect() as connection:
        values = (
            connection.execute(sa.text(f"SELECT git_metadata_grant FROM {_TABLE}")).scalars().all()
        )
    expected = "\\x" + framed.hex() if engine.dialect.name == "postgresql" else framed
    assert values.count(None) == 1 and values.count(expected) == 2
    _migrate(engine, "head")
    assert store.get_conversation(created.id).git_metadata_grant == grant
    assert store.get_conversation(new.id).git_metadata_grant == grant
