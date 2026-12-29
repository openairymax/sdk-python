# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK Skill
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Skill class implementation for the AgentRT Python SDK.

与 tool_d 的 JSON-RPC 契约对齐：tool.get_tool / tool.execute_tool。
"""

from typing import Optional, Dict, Any

from .types import SkillInfo, SkillResult
from .exceptions import SkillError


def _parse_exec_result(data: Any) -> SkillResult:
    if not isinstance(data, dict):
        raise SkillError("技能执行响应格式异常")
    ok = data.get("success") is True or data.get("success") == 1
    error = ""
    if not ok:
        err = data.get("err")
        if isinstance(err, dict):
            error = err.get("diag") or err.get("class") or "工具执行失败"
        elif isinstance(data.get("error_code"), (int, float)):
            error = f"工具执行失败（错误码 {data.get('error_code')}）"
        else:
            error = "工具执行失败"
    return SkillResult(success=ok, output=data.get("output"), error=error)


class Skill:
    """Skill class for managing AgentRT skills."""

    def __init__(self, client, skill_name: str):
        self.client = client
        self.skill_name = skill_name

    def execute(self, parameters: Optional[Dict[str, Any]] = None) -> SkillResult:
        """Execute the skill with the given parameters（tool.execute_tool）。"""
        try:
            data = self.client.rpc(
                "tool.execute_tool",
                {"tool_id": self.skill_name, "params": parameters or {}},
            )
            return _parse_exec_result(data)
        except Exception as e:
            raise SkillError(f"Error executing skill: {str(e)}")

    async def execute_async(self, parameters: Optional[Dict[str, Any]] = None) -> SkillResult:
        """Execute the skill asynchronously with the given parameters。"""
        try:
            data = await self.client.rpc(
                "tool.execute_tool",
                {"tool_id": self.skill_name, "params": parameters or {}},
            )
            return _parse_exec_result(data)
        except Exception as e:
            raise SkillError(f"Error executing skill: {str(e)}")

    def get_info(self) -> SkillInfo:
        """Get information about the skill（tool.get_tool）。"""
        try:
            data = self.client.rpc("tool.get_tool", {"tool_id": self.skill_name})
            return _info_from_def(self.skill_name, data)
        except Exception as e:
            raise SkillError(f"Error getting skill information: {str(e)}")

    async def get_info_async(self) -> SkillInfo:
        """Get information about the skill asynchronously（tool.get_tool）。"""
        try:
            data = await self.client.rpc("tool.get_tool", {"tool_id": self.skill_name})
            return _info_from_def(self.skill_name, data)
        except Exception as e:
            raise SkillError(f"Error getting skill information: {str(e)}")


def _info_from_def(skill_name: str, data: Any) -> SkillInfo:
    if not isinstance(data, dict):
        raise SkillError("技能信息响应格式异常")
    params = data.get("input_schema")
    if not isinstance(params, dict):
        params = {}
    return SkillInfo(
        name=data.get("name") or skill_name,
        description=data.get("description", ""),
        version="1.0.0",
        parameters=params,
    )
