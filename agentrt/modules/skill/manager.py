# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Skill Manager Implementation
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Skill manager implementation for managing skill lifecycle.

与服务端 tool_d 的真实 JSON-RPC 契约对齐（tool.list_tools / tool.get_tool /
tool.execute_tool）；服务端不存在 REST /api/v1/skills 资源路由，也没有
load/unload/update/delete/register 语义，不支持的能力显式拒绝。

Corresponds to Go SDK: modules/skill/manager.go
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ...client.client import APIClient
from ...exceptions import (
    AgentOSError,
    CODE_INVALID_RESPONSE,
    CODE_MISSING_PARAMETER,
    CODE_NOT_FOUND,
    CODE_NOT_SUPPORTED,
)
from ...types import Skill, SkillResult, SkillInfo, SkillStatus, ListOptions
from ...utils import get_string, get_list


@dataclass
class SkillExecuteRequest:
    """批量执行时的单条请求。"""
    skill_id: str
    parameters: Optional[Dict[str, Any]] = None


class SkillManager:
    """技能管理器，管理技能完整生命周期（tool_d 真实 RPC 契约）。"""

    def __init__(self, api: APIClient):
        self._api = api

    def load(self, skill_id: str) -> Skill:
        """读取工具定义并校验可用性（tool_d 无加载态，以 get 代替）。"""
        return self.get(skill_id)

    def get(self, skill_id: str) -> Skill:
        """获取指定技能的详细信息（tool.get_tool）。"""
        if not skill_id:
            raise AgentOSError("技能ID不能为空", error_code=CODE_MISSING_PARAMETER)
        data = self._api.rpc("tool.get_tool", {"tool_id": skill_id})
        if not isinstance(data, dict):
            raise AgentOSError("技能详情响应格式异常", error_code=CODE_INVALID_RESPONSE)
        return self._parse_skill(data, skill_id)

    def execute(
        self,
        skill_id: str,
        parameters: Optional[Dict[str, Any]]
    ) -> SkillResult:
        """执行指定技能（tool.execute_tool）。"""
        if not skill_id:
            raise AgentOSError("技能ID不能为空", error_code=CODE_MISSING_PARAMETER)
        data = self._api.rpc(
            "tool.execute_tool",
            {"tool_id": skill_id, "params": parameters or {}},
        )
        return self._parse_result(data)

    def execute_with_context(
        self,
        skill_id: str,
        parameters: Optional[Dict[str, Any]],
        session_id: str
    ) -> SkillResult:
        """在指定会话上下文中执行技能（tool.execute_tool 不接受 session_id）。"""
        if not session_id:
            raise AgentOSError("会话ID不能为空", error_code=CODE_MISSING_PARAMETER)
        return self.execute(skill_id, parameters)

    def unload(self, skill_id: str) -> None:
        """卸载技能：tool_d 没有卸载/注销 RPC，显式拒绝。"""
        raise AgentOSError("tool_d 不提供技能卸载接口", error_code=CODE_NOT_SUPPORTED)

    def list(self, opts: Optional[ListOptions] = None) -> List[Skill]:
        """列出技能（tool.list_tools 裸数组，本地切页）。"""
        skills = [self._parse_skill(d, "") for d in self._list_defs()]
        return _paginate(skills, opts)

    def list_loaded(self) -> List[Skill]:
        """列出当前可用技能（available != False）。"""
        return [
            self._parse_skill(d, "")
            for d in self._list_defs()
            if d.get("available") is not False
        ]

    def register(
        self,
        name: str,
        description: str,
        parameters: Optional[Dict[str, Any]]
    ) -> Skill:
        """注册技能：tool.register 需要 executable，SDK 签名未提供，显式拒绝。"""
        raise AgentOSError(
            'tool.register 需要 executable 路径，SDK 签名未提供；'
            '请使用 api.rpc("tool.register", { tool: {...} })',
            error_code=CODE_NOT_SUPPORTED,
        )

    def update(
        self,
        skill_id: str,
        description: str,
        parameters: Optional[Dict[str, Any]]
    ) -> Skill:
        """更新技能：tool_d 注册后定义不可变，显式拒绝。"""
        raise AgentOSError("tool_d 不提供技能更新接口", error_code=CODE_NOT_SUPPORTED)

    def delete(self, skill_id: str) -> None:
        """删除技能：tool_d 没有注销/删除 RPC，显式拒绝。"""
        raise AgentOSError("tool_d 不提供技能删除接口", error_code=CODE_NOT_SUPPORTED)

    def get_info(self, skill_id: str) -> SkillInfo:
        """获取指定技能的只读元信息（tool.get_tool）。"""
        if not skill_id:
            raise AgentOSError("技能ID不能为空", error_code=CODE_MISSING_PARAMETER)
        data = self._api.rpc("tool.get_tool", {"tool_id": skill_id})
        if not isinstance(data, dict):
            raise AgentOSError("技能信息响应格式异常", error_code=CODE_INVALID_RESPONSE)
        return SkillInfo(
            name=get_string(data, "name"),
            description=get_string(data, "description"),
            version="1.0.0",
            parameters=_extract_parameters(data) or {},
        )

    def validate(
        self,
        skill_id: str,
        parameters: Optional[Dict[str, Any]]
    ) -> Tuple[bool, List[str]]:
        """验证技能参数必填项（目录项 input_schema.required，与 tool_d 同源）。"""
        if not skill_id:
            raise AgentOSError("技能ID不能为空", error_code=CODE_MISSING_PARAMETER)
        found = next((d for d in self._list_defs() if d.get("id") == skill_id), None)
        if found is None:
            raise AgentOSError(f"技能不存在或不可见: {skill_id}", error_code=CODE_NOT_FOUND)

        errors: List[str] = []
        schema = found.get("input_schema")
        if isinstance(schema, dict):
            required = schema.get("required")
            if isinstance(required, list):
                params = parameters or {}
                for key in required:
                    if isinstance(key, str) and key not in params:
                        errors.append(f"缺少必填参数: {key}")
        return len(errors) == 0, errors

    def count(self) -> int:
        """获取技能总数（tool.list_tools 条目数）。"""
        return len(self._list_defs())

    def count_loaded(self) -> int:
        """获取可用技能数。"""
        return len([d for d in self._list_defs() if d.get("available") is not False])

    def search(self, query: str, top_k: int = 10) -> List[Skill]:
        """搜索技能（按名称/描述子串匹配，服务端无检索 RPC）。"""
        if not query:
            raise AgentOSError("搜索查询不能为空", error_code=CODE_MISSING_PARAMETER)
        if top_k <= 0:
            top_k = 10
        needle = query.lower()
        matched = []
        for d in self._list_defs():
            name = str(d.get("name") or "").lower()
            desc = str(d.get("description") or "").lower()
            if needle in name or needle in desc:
                matched.append(self._parse_skill(d, ""))
            if len(matched) >= top_k:
                break
        return matched

    def batch_execute(
        self,
        requests: List[SkillExecuteRequest]
    ) -> List[SkillResult]:
        """批量执行多个技能。"""
        return [self.execute(r.skill_id, r.parameters) for r in requests]

    def get_stats(self, skill_id: str) -> Dict[str, int]:
        """单技能统计：tool_d 只提供全局统计，显式拒绝。"""
        raise AgentOSError(
            "tool_d 只提供全局统计，不提供单技能统计",
            error_code=CODE_NOT_SUPPORTED,
        )

    def _list_defs(self) -> List[Dict[str, Any]]:
        tools = self._api.rpc("tool.list_tools", {})
        if not isinstance(tools, list):
            return []
        return [t for t in tools if isinstance(t, dict)]

    def _parse_skill(self, data: Dict[str, Any], fallback_id: str = "") -> Skill:
        skill_id = get_string(data, "id") or fallback_id
        denied = get_string(data, "denied_reason")
        return Skill(
            id=skill_id,
            name=get_string(data, "name") or skill_id,
            version="1.0.0",
            description=get_string(data, "description"),
            status=SkillStatus.INACTIVE if data.get("available") is False else SkillStatus.ACTIVE,
            parameters=_extract_parameters(data) or {},
            metadata={"deniedReason": denied} if denied else {},
            created_at=datetime.now(),
        )

    def _parse_result(self, data: Any) -> SkillResult:
        if not isinstance(data, dict):
            raise AgentOSError("技能执行响应格式异常", error_code=CODE_INVALID_RESPONSE)
        ok = data.get("success") is True or data.get("success") == 1
        error = ""
        if not ok:
            err = data.get("err")
            if isinstance(err, dict):
                error = get_string(err, "diag") or get_string(err, "class") or "工具执行失败"
            elif isinstance(data.get("error_code"), (int, float)):
                error = f"工具执行失败（错误码 {data.get('error_code')}）"
            else:
                error = "工具执行失败"
        return SkillResult(success=ok, output=data.get("output"), error=error)


def _extract_parameters(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    schema = data.get("input_schema")
    if isinstance(schema, dict):
        return schema
    params = data.get("params")
    if isinstance(params, list):
        out: Dict[str, Any] = {}
        for item in params:
            if isinstance(item, dict):
                name = get_string(item, "name")
                if name:
                    out[name] = item.get("schema")
        return out or None
    return None


def _paginate(skills: List[Skill], opts: Optional[ListOptions]) -> List[Skill]:
    page = 1
    page_size = 20
    if opts and opts.pagination:
        page = max(opts.pagination.page, 1)
        page_size = max(opts.pagination.page_size, 1)
    offset = (page - 1) * page_size
    return skills[offset:offset + page_size]
