"""Trusted project policy augments the existing paged query, never ownership."""

import pytest
from sqlalchemy import update

from omnigent.db.db_models import SqlConversation, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import StaleCursorError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


@pytest.mark.parametrize("split", [False, True], ids=["single-db", "split-db"])
def test_project_scope_preserves_acl_exact_membership_and_pagination(tmp_path, split):
    metadata_uri = f"sqlite:///{tmp_path / 'meta.db'}"
    conversation_uri = f"sqlite:///{tmp_path / 'conv.db'}" if split else metadata_uri
    store = SqlAlchemyConversationStore(metadata_uri, conversation_uri)
    permissions = SqlAlchemyPermissionStore(metadata_uri)
    projects = SqlAlchemyProjectStore(metadata_uri)
    visible_id, hidden_id, private_id = "1" * 32, "2" * 32, "3" * 32
    projects.create(visible_id, "dev", None)
    projects.create(hidden_id, "hidden", None)
    projects.create(private_id, "dev", "other")
    visible = store.create_conversation(title="issue 310", project_id=visible_id)
    hidden = store.create_conversation(title="hidden", project_id=hidden_id)
    private = store.create_conversation(title="private", project_id=private_id)
    personal = store.create_conversation(title="personal")
    shared = store.create_conversation(title="shared")
    hidden_child = store.create_conversation(
        title="hidden child", parent_conversation_id=hidden.id
    )
    visible_child = store.create_conversation(
        title="visible child", parent_conversation_id=visible.id
    )
    permissions.grant("viewer", hidden_child.id, 4)
    permissions.grant("viewer", personal.id, 4)
    permissions.grant("viewer", shared.id, 1)
    permissions.grant("viewer", hidden.id, 4)  # stale grant must not undo Core revocation
    with get_or_create_engine(conversation_uri).begin() as conn:
        for timestamp, conversation in enumerate([personal, shared, visible, private, hidden], 1):
            conn.execute(
                update(SqlConversation)
                .where(SqlConversation.id == conversation.id)
                .values(created_at=timestamp)
            )
    scope = {
        "accessible_by": "viewer",
        "accessible_project_ids": (visible_id,),
        "excluded_project_ids": (hidden_id,),
    }
    page = store.list_conversations(limit=1, **scope)
    assert [c.id for c in page.data] == [visible.id]
    assert page.has_more
    second = store.list_conversations(limit=1, after=page.last_id, **scope)
    assert [c.id for c in second.data] == [shared.id]
    assert {c.id for c in store.list_conversations(**scope).data} == {
        visible.id,
        shared.id,
        personal.id,
    }
    # Hidden/revoked cursors disclose no position, even with a stale ACL.
    for cursor in (hidden.id, hidden_child.id, private.id):
        with pytest.raises(StaleCursorError):
            store.list_conversations(after=cursor, **scope)
    with pytest.raises(StaleCursorError):
        store.list_conversations(
            after=visible.id,
            accessible_by="viewer",
            excluded_project_ids=(visible_id,),
        )
    for narrower in ({"owned_by": "viewer"}, {"shared_only": True}):
        with pytest.raises(StaleCursorError):
            store.list_conversations(after=visible.id, **scope, **narrower)
    folder = store.list_conversations(project="dev", project_ids=(visible_id,), **scope)
    assert [c.id for c in folder.data] == [visible.id]
    assert [c.id for c in store.list_conversations(search_query="310", **scope).data] == [
        visible.id
    ]
    assert store.list_conversations(project_ids=(), **scope).data == []
    assert [c.id for c in store.list_conversations(owned_by="viewer", **scope).data] == [
        personal.id
    ]
    assert [c.id for c in store.list_conversations(shared_only=True, **scope).data] == [shared.id]
    assert (
        store.list_conversations(
            accessible_by="viewer",
            excluded_project_ids=(hidden_id, visible_id),
            project_ids=(visible_id,),
        ).data
        == []
    )
    all_kinds = {c.id for c in store.list_conversations(kind=None, **scope).data}
    assert hidden_child.id not in all_kinds
    assert visible_child.id in all_kinds
    store.update_conversation(visible.id, archived=True)
    assert visible.id not in {c.id for c in store.list_conversations(**scope).data}
    assert visible.id in {
        c.id for c in store.list_conversations(include_archived=True, **scope).data
    }
    with workspace_scope("f" * 32):
        assert store.list_conversations(**scope).data == []
