# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK Session
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Session class implementation for the AgentRT Python SDK.

agent_d 没有会话 CRUD/上下文 RPC：会话 ID 由 SDK 侧生成，上下文保存在
本会话对象内；close() 尽力调用 agent.cancel 终止在途运行。
"""

from typing import Optional, Dict, Any

from .exceptions import SessionError


class Session:
    """Session class for managing AgentRT sessions."""

    def __init__(self, client, session_id: str):
        self.client = client
        self.session_id = session_id
        self._context: Dict[str, Any] = {}

    def set_context(self, key: str, value: Any) -> bool:
        """Set a context value for the session（本地注册表）。"""
        self._context[key] = value
        return True

    async def set_context_async(self, key: str, value: Any) -> bool:
        """Set a context value for the session asynchronously."""
        self._context[key] = value
        return True

    def get_context(self, key: str) -> Optional[Any]:
        """Get a context value from the session."""
        return self._context.get(key)

    async def get_context_async(self, key: str) -> Optional[Any]:
        """Get a context value from the session asynchronously."""
        return self._context.get(key)

    def close(self) -> bool:
        """Close the session（尽力取消该会话在途运行）。"""
        try:
            self.client.rpc("agent.cancel", {"session_id": self.session_id})
        except Exception:
            pass
        return True

    async def close_async(self) -> bool:
        """Close the session asynchronously."""
        try:
            await self.client.rpc("agent.cancel", {"session_id": self.session_id})
        except Exception:
            pass
        return True
