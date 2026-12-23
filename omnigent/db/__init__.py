from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

"""Database package — SQLAlchemy models and Alembic migrations."""


__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "ConversationBase",
    "OmnigentBase",
    "SqlAgent",
    "SqlConversation",
    "SqlConversationItem",
    "SqlFile",
    "SqlSessionPermission",
    "SqlUser",
    "current_query_name",
    "current_workspace_id",
    "query_name_scope",
    "workspace_scope",
]

if TYPE_CHECKING:
    from omnigent.db.db_models import DEFAULT_WORKSPACE_ID as DEFAULT_WORKSPACE_ID
    from omnigent.db.db_models import ConversationBase as ConversationBase
    from omnigent.db.db_models import OmnigentBase as OmnigentBase
    from omnigent.db.db_models import SqlAgent as SqlAgent
    from omnigent.db.db_models import SqlConversation as SqlConversation
    from omnigent.db.db_models import SqlConversationItem as SqlConversationItem
    from omnigent.db.db_models import SqlFile as SqlFile
    from omnigent.db.db_models import SqlSessionPermission as SqlSessionPermission
    from omnigent.db.db_models import SqlUser as SqlUser
    from omnigent.db.db_models import current_workspace_id as current_workspace_id
    from omnigent.db.db_models import workspace_scope as workspace_scope
    from omnigent.db.query_context import current_query_name as current_query_name
    from omnigent.db.query_context import query_name_scope as query_name_scope

_LAZY_EXPORTS = {
    "DEFAULT_WORKSPACE_ID": ("omnigent.protocol.workspace_context", "DEFAULT_WORKSPACE_ID"),
    "ConversationBase": ("omnigent.db.db_models", "ConversationBase"),
    "OmnigentBase": ("omnigent.db.db_models", "OmnigentBase"),
    "SqlAgent": ("omnigent.db.db_models", "SqlAgent"),
    "SqlConversation": ("omnigent.db.db_models", "SqlConversation"),
    "SqlConversationItem": ("omnigent.db.db_models", "SqlConversationItem"),
    "SqlFile": ("omnigent.db.db_models", "SqlFile"),
    "SqlSessionPermission": ("omnigent.db.db_models", "SqlSessionPermission"),
    "SqlUser": ("omnigent.db.db_models", "SqlUser"),
    "current_workspace_id": ("omnigent.protocol.workspace_context", "current_workspace_id"),
    "workspace_scope": ("omnigent.protocol.workspace_context", "workspace_scope"),
    "current_query_name": ("omnigent.db.query_context", "current_query_name"),
    "query_name_scope": ("omnigent.db.query_context", "query_name_scope"),
}


def __getattr__(name: str):
    if name not in _LAZY_EXPORTS:
        raise AttributeError(name)
    module, attribute = _LAZY_EXPORTS[name]
    value = getattr(importlib.import_module(module), attribute)
    globals()[name] = value
    return value
