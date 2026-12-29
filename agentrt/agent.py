# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK Client
# Version: 0.1.21
# Last updated: 2026-12-29

"""
AgentRT Python SDK Client implementation.

与 Gateway 真实 JSON-RPC 2.0 契约对齐（POST /）：
sched.schedule_task / sched.get_task / sched.cancel / mem.write / mem.get /
mem.search / mem.delete；agent_d 无会话 CRUD RPC，会话 ID 由 SDK 侧生成。
"""

import asyncio
import json
import logging
import os
import secrets
import time
from typing import Optional, Dict, Any, List

import requests
import aiohttp

from .client.client import rpc_error_code
from .exceptions import AgentOSError, NetworkError, AgentOSTimeoutError
from .task import Task
from .memory import Memory
from .session import Session
from .skill import Skill

logger = logging.getLogger(__name__)


def _new_session_id() -> str:
    return f"sess_{secrets.token_hex(8)}_{secrets.token_hex(2)}"


def _rpc_error(payload: Dict[str, Any], method: str) -> AgentOSError:
    err = payload.get("error")
    if isinstance(err, dict):
        code = err.get("code", 0)
        message = err.get("message") or f"JSON-RPC {method} 调用失败"
    else:
        code = 0
        message = f"JSON-RPC {method} 调用失败：{err}"
    return AgentOSError(message=message, error_code=rpc_error_code(code))


def _parse_meta(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _memory_from(data: Dict[str, Any], fallback_id: str = "") -> Memory:
    created = data.get("created_at")
    if isinstance(created, (int, float)) and created > 0:
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created / 1000.0))
    elif created is None:
        created = ""
    return Memory(
        memory_id=data.get("record_id") or data.get("memory_id") or fallback_id,
        content=data.get("data") or data.get("content") or "",
        created_at=str(created),
        metadata=_parse_meta(data.get("metadata")),
    )


class AgentRT:
    """AgentRT synchronous client."""

    def __init__(self, endpoint: str = None, timeout: int = 30, api_key: Optional[str] = None):
        if endpoint is None:
            endpoint = os.environ.get("AGENTRT_ENDPOINT", "http://127.0.0.1:2027")
        self.endpoint = endpoint.rstrip('/')
        self.timeout = timeout
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        if api_key:
            self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def _request(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """执行 HTTP 请求并返回 JSON 载荷。"""
        url = f"{self.endpoint}{path}"
        try:
            response = self._execute_http_method(method, url, data)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.Timeout:
            raise AgentOSTimeoutError(operation=f"HTTP request (timeout={self.timeout}s)")
        except requests.exceptions.RequestException as e:
            raise NetworkError(f"Network error: {str(e)}", cause=e)
        except json.JSONDecodeError:
            raise AgentOSError("Invalid JSON response from server")

    def _execute_http_method(self, method: str, url: str, data: Optional[Dict[str, Any]]) -> requests.Response:
        if method == "GET":
            return self.session.get(url, timeout=self.timeout)
        if method == "POST":
            return self.session.post(url, json=data, timeout=self.timeout)
        if method == "PUT":
            return self.session.put(url, json=data, timeout=self.timeout)
        if method == "DELETE":
            return self.session.delete(url, timeout=self.timeout)
        raise AgentOSError(f"Unsupported HTTP method: {method}")

    def rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """以 JSON-RPC 2.0 调用 daemon 方法（POST /）。"""
        envelope = {
            "jsonrpc": "2.0",
            "id": int(time.time() * 1000),
            "method": method,
            "params": params if params is not None else {},
        }
        payload = self._request("POST", "/", envelope)
        if not isinstance(payload, dict):
            raise AgentOSError("Invalid JSON-RPC response from server")
        if payload.get("error"):
            raise _rpc_error(payload, method)
        return payload.get("result")

    def submit_task(self, task_description: str) -> Task:
        """提交任务（sched.schedule_task）。"""
        result = self.rpc("sched.schedule_task", {
            "task": {"task_description": task_description, "priority": 0}
        })
        task_id = result.get("task_id") if isinstance(result, dict) else None
        if not task_id:
            raise AgentOSError("Invalid response from server: missing task_id")
        return Task(self, task_id)

    def write_memory(self, content: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        """写入记忆（mem.write），metadata 为 JSON 字符串字段。"""
        payload = json.dumps(metadata or {}, ensure_ascii=False)
        result = self.rpc("mem.write", {"data": content, "metadata": payload})
        memory_id = result.get("record_id") if isinstance(result, dict) else None
        if not memory_id:
            raise AgentOSError("Invalid response from server: missing record_id")
        return memory_id

    def search_memory(self, query: str, top_k: int = 5) -> List[Memory]:
        """检索记忆（mem.search 后逐条 mem.get 补正文）。"""
        limit = max(10, min(100, int(top_k)))
        result = self.rpc("mem.search", {"query": query, "limit": limit})
        hits = result.get("results") if isinstance(result, dict) else None
        memories: List[Memory] = []
        for hit in hits or []:
            if not isinstance(hit, dict):
                continue
            record_id = hit.get("record_id")
            if not record_id:
                continue
            try:
                record = self.rpc("mem.get", {"record_id": record_id})
            except AgentOSError:
                continue
            if isinstance(record, dict):
                memories.append(_memory_from(record, record_id))
        return memories

    def get_memory(self, memory_id: str) -> Memory:
        """读取单条记忆（mem.get）。"""
        result = self.rpc("mem.get", {"record_id": memory_id})
        if not isinstance(result, dict):
            raise AgentOSError("Invalid memory response from server")
        return _memory_from(result, memory_id)

    def delete_memory(self, memory_id: str) -> bool:
        """删除记忆（mem.delete）。"""
        self.rpc("mem.delete", {"record_id": memory_id})
        return True

    def create_session(self) -> Session:
        """创建会话（agent_d 无会话 RPC，SDK 侧生成会话 ID）。"""
        return Session(self, _new_session_id())

    def load_skill(self, skill_name: str) -> Skill:
        """绑定技能包装对象（执行时走 tool.execute_tool）。"""
        return Skill(self, skill_name)

    def close(self):
        self.session.close()


class AsyncAgentRT:
    """AgentRT asynchronous client."""

    def __init__(self, endpoint: str = None, timeout: int = 30, api_key: Optional[str] = None):
        if endpoint is None:
            endpoint = os.environ.get("AGENTRT_ENDPOINT", "http://127.0.0.1:2027")
        self.endpoint = endpoint.rstrip('/')
        self.timeout = timeout
        self.api_key = api_key
        self.session = None

    async def _request(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.endpoint}{path}"
        try:
            await self._ensure_session()
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            async with await self._execute_async_http_method(method, url, data, timeout) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise AgentOSError(message=f"HTTP {resp.status}: {body[:200]}")
                return await resp.json()
        except asyncio.TimeoutError:
            raise AgentOSTimeoutError(operation=f"HTTP request (timeout={self.timeout}s)")
        except aiohttp.ClientError as e:
            raise NetworkError(f"Network error: {str(e)}", cause=e)
        except json.JSONDecodeError:
            raise AgentOSError("Invalid JSON response from server")

    async def _ensure_session(self):
        if self.session is None:
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self.session = aiohttp.ClientSession(headers=headers)

    async def _execute_async_http_method(self, method: str, url: str, data: Optional[Dict[str, Any]], timeout) -> aiohttp.ClientResponse:
        if method == "GET":
            return self.session.get(url, timeout=timeout)
        if method == "POST":
            return self.session.post(url, json=data, timeout=timeout)
        if method == "PUT":
            return self.session.put(url, json=data, timeout=timeout)
        if method == "DELETE":
            return self.session.delete(url, timeout=timeout)
        raise AgentOSError(message=f"Unsupported HTTP method: {method}")

    async def rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """以 JSON-RPC 2.0 调用 daemon 方法（POST /）。"""
        envelope = {
            "jsonrpc": "2.0",
            "id": int(time.time() * 1000),
            "method": method,
            "params": params if params is not None else {},
        }
        payload = await self._request("POST", "/", envelope)
        if not isinstance(payload, dict):
            raise AgentOSError("Invalid JSON-RPC response from server")
        if payload.get("error"):
            raise _rpc_error(payload, method)
        return payload.get("result")

    async def submit_task(self, task_description: str) -> Task:
        """提交任务（sched.schedule_task）。"""
        result = await self.rpc("sched.schedule_task", {
            "task": {"task_description": task_description, "priority": 0}
        })
        task_id = result.get("task_id") if isinstance(result, dict) else None
        if not task_id:
            raise AgentOSError("Invalid response from server: missing task_id")
        return Task(self, task_id)

    async def write_memory(self, content: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        """写入记忆（mem.write）。"""
        payload = json.dumps(metadata or {}, ensure_ascii=False)
        result = await self.rpc("mem.write", {"data": content, "metadata": payload})
        memory_id = result.get("record_id") if isinstance(result, dict) else None
        if not memory_id:
            raise AgentOSError("Invalid response from server: missing record_id")
        return memory_id

    async def search_memory(self, query: str, top_k: int = 5) -> List[Memory]:
        """检索记忆（mem.search 后逐条 mem.get）。"""
        limit = max(10, min(100, int(top_k)))
        result = await self.rpc("mem.search", {"query": query, "limit": limit})
        hits = result.get("results") if isinstance(result, dict) else None
        memories: List[Memory] = []
        for hit in hits or []:
            if not isinstance(hit, dict):
                continue
            record_id = hit.get("record_id")
            if not record_id:
                continue
            try:
                record = await self.rpc("mem.get", {"record_id": record_id})
            except AgentOSError:
                continue
            if isinstance(record, dict):
                memories.append(_memory_from(record, record_id))
        return memories

    async def get_memory(self, memory_id: str) -> Memory:
        """读取单条记忆（mem.get）。"""
        result = await self.rpc("mem.get", {"record_id": memory_id})
        if not isinstance(result, dict):
            raise AgentOSError("Invalid memory response from server")
        return _memory_from(result, memory_id)

    async def delete_memory(self, memory_id: str) -> bool:
        """删除记忆（mem.delete）。"""
        await self.rpc("mem.delete", {"record_id": memory_id})
        return True

    async def create_session(self) -> Session:
        """创建会话（SDK 侧生成会话 ID）。"""
        return Session(self, _new_session_id())

    async def load_skill(self, skill_name: str) -> Skill:
        """绑定技能包装对象。"""
        return Skill(self, skill_name)

    async def close(self):
        if self.session:
            await self.session.close()
