# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Session Manager Implementation
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Session manager implementation for managing session lifecycle.

契约说明：agent_d 没有会话 CRUD RPC。运行时以调用方传入的 session_id 关联
agent.run / mem 账本，agent.turns 提供运行中回合快照，agent.cancel 可按
session_id 取消在途运行。因此会话 ID 与上下文由 SDK 侧注册表维护；
get() 在本地缺失时向 agent.turns 核实；close() 尽力调用 agent.cancel。
会话上下文不跨进程持久化，这是服务端能力边界。

Corresponds to Go SDK: modules/session/manager.go
"""

import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from ...client.client import APIClient
from ...exceptions import (
    AgentOSError,
    CODE_NOT_FOUND,
    CODE_MISSING_PARAMETER,
    CODE_INVALID_PARAMETER,
)
from ...types import Session, SessionStatus, ListOptions
from ...utils import get_string, get_list, validate_required_string

SESSION_TTL = timedelta(hours=24)


class SessionManager:
    """会话管理器，管理会话完整生命周期（SDK 注册表 + 运行时核实）。"""

    def __init__(self, api: APIClient):
        self._api = api
        self._sessions: Dict[str, Session] = {}

    def create(self, user_id: str) -> Session:
        """创建新的用户会话。"""
        return self.create_with_options(user_id, None)

    def create_with_options(
        self,
        user_id: str,
        metadata: Optional[Dict[str, Any]] = None
    ) -> Session:
        """使用元数据选项创建新会话。"""
        validate_required_string(user_id, "用户ID")
        now = datetime.now()
        session = Session(
            id=_generate_session_id(),
            user_id=user_id,
            status=SessionStatus.ACTIVE,
            context={},
            metadata=dict(metadata or {}),
            created_at=now,
            last_activity=now,
        )
        self._sessions[session.id] = session
        return _clone(session)

    def get(self, session_id: str) -> Session:
        """获取指定会话的详细信息，本地缺失时向 agent.turns 核实。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)

        local = self._sessions.get(session_id)
        if local:
            return _clone(local)

        payload = self._api.rpc("agent.turns", {})
        turns = get_list(payload, "turns") if isinstance(payload, dict) else []
        matched = [
            t for t in turns
            if isinstance(t, dict) and get_string(t, "session_id") == session_id
        ]
        if not matched:
            raise AgentOSError(f"会话 {session_id} 不存在", error_code=CODE_NOT_FOUND)

        now = datetime.now()
        session = Session(
            id=session_id,
            user_id="",
            status=SessionStatus.ACTIVE,
            context={},
            metadata={"turns": len(matched)},
            created_at=now,
            last_activity=now,
        )
        self._sessions[session_id] = session
        return _clone(session)

    def set_context(self, session_id: str, key: str, value: Any) -> None:
        """设置会话上下文中的指定键值对。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        if not key:
            raise AgentOSError("上下文键不能为空", error_code=CODE_MISSING_PARAMETER)

        session = self._ensure(session_id)
        _require_open(session)
        session.context[key] = value
        session.last_activity = datetime.now()

    def get_context(self, session_id: str, key: str) -> Optional[Any]:
        """获取会话上下文中指定键的值。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        return self._ensure(session_id).context.get(key)

    def get_all_context(self, session_id: str) -> Dict[str, Any]:
        """获取会话的全部上下文数据。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        return dict(self._ensure(session_id).context)

    def delete_context(self, session_id: str, key: str) -> None:
        """删除会话上下文中的指定键。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        if not key:
            raise AgentOSError("上下文键不能为空", error_code=CODE_MISSING_PARAMETER)

        session = self._ensure(session_id)
        _require_open(session)
        session.context.pop(key, None)
        session.last_activity = datetime.now()

    def close(self, session_id: str) -> None:
        """关闭指定会话：尽力取消在途运行，并把本地会话标记为非活跃。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)

        session = self._ensure(session_id)
        try:
            self._api.rpc("agent.cancel", {"session_id": session_id})
        except AgentOSError:
            pass
        session.status = SessionStatus.INACTIVE
        session.last_activity = datetime.now()

    def list(self, opts: Optional[ListOptions] = None) -> List[Session]:
        """列出会话，支持分页。"""
        return _paginate(self._snapshot(), opts)

    def list_by_user(
        self,
        user_id: str,
        opts: Optional[ListOptions] = None
    ) -> List[Session]:
        """列出指定用户的所有会话。"""
        validate_required_string(user_id, "用户ID")
        return _paginate([s for s in self._snapshot() if s.user_id == user_id], opts)

    def list_active(self) -> List[Session]:
        """列出当前所有活跃会话。"""
        return [s for s in self._snapshot() if s.status == SessionStatus.ACTIVE]

    def update(self, session_id: str, metadata: Dict[str, Any]) -> Session:
        """更新会话的元数据。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        session = self._ensure(session_id)
        session.metadata = dict(metadata or {})
        session.last_activity = datetime.now()
        return _clone(session)

    def refresh(self, session_id: str) -> None:
        """刷新会话的活跃时间，防止过期。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        self._ensure(session_id).last_activity = datetime.now()

    def is_expired(self, session_id: str) -> bool:
        """检查指定会话是否已过期（24 小时空闲 TTL）。"""
        session = self._ensure(session_id)
        if session.status == SessionStatus.EXPIRED:
            return True
        last = session.last_activity or session.created_at or datetime.now()
        if datetime.now() - last > SESSION_TTL:
            session.status = SessionStatus.EXPIRED
            return True
        return False

    def count(self) -> int:
        """获取会话总数。"""
        return len(self._sessions)

    def count_active(self) -> int:
        """获取活跃会话数。"""
        return len(self.list_active())

    def clean_expired(self) -> int:
        """清理所有已过期的会话，返回清理数量。"""
        now = datetime.now()
        stale = [
            sid for sid, s in self._sessions.items()
            if s.status == SessionStatus.EXPIRED
            or now - (s.last_activity or s.created_at or now) > SESSION_TTL
        ]
        for sid in stale:
            del self._sessions[sid]
        return len(stale)

    def _ensure(self, session_id: str) -> Session:
        local = self._sessions.get(session_id)
        if local:
            return local
        self.get(session_id)
        created = self._sessions.get(session_id)
        if created is None:
            raise AgentOSError(f"会话 {session_id} 不存在", error_code=CODE_NOT_FOUND)
        return created

    def _snapshot(self) -> List[Session]:
        epoch = datetime.min
        ordered = sorted(
            self._sessions.values(),
            key=lambda s: s.last_activity or epoch,
            reverse=True,
        )
        return [_clone(s) for s in ordered]


def _require_open(session: Session) -> None:
    if session.status == SessionStatus.INACTIVE:
        raise AgentOSError("会话已关闭，不能修改上下文", error_code=CODE_INVALID_PARAMETER)


def _generate_session_id() -> str:
    return f"sess_{secrets.token_hex(8)}_{secrets.token_hex(2)}"


def _clone(session: Session) -> Session:
    return Session(
        id=session.id,
        user_id=session.user_id,
        status=session.status,
        context=dict(session.context),
        metadata=dict(session.metadata),
        created_at=session.created_at,
        last_activity=session.last_activity,
    )


def _paginate(sessions: List[Session], opts: Optional[ListOptions]) -> List[Session]:
    page = 1
    page_size = 20
    if opts and opts.pagination:
        page = max(opts.pagination.page, 1)
        page_size = max(opts.pagination.page_size, 1)
    offset = (page - 1) * page_size
    return sessions[offset:offset + page_size]
