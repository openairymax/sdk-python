# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Memory Manager Implementation
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Memory manager implementation for managing memory lifecycle.

Gateway / mem_d 的真实契约是 POST / 的 JSON-RPC：
mem.write / mem.get / mem.search / mem.recent / mem.count / mem.delete /
mem.evolve / mem.get_stats。metadata 在 mem_d 是字符串字段，层级信息随
metadata 传递；没有 update/clear/按层过滤的服务端 RPC。

Corresponds to Go SDK: modules/memory/manager.go
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from ...client.client import APIClient
from ...exceptions import (
    AgentOSError,
    CODE_NOT_SUPPORTED,
    CODE_INVALID_RESPONSE,
)
from ...types import Memory, MemoryLayer, MemorySearchResult, ListOptions
from ...utils import (
    get_string, get_int, get_float, get_list,
    parse_time_from_map, validate_required_string,
)


@dataclass
class MemoryWriteItem:
    """批量写入时的单条记忆项。"""
    content: str
    layer: MemoryLayer
    metadata: Optional[Dict[str, Any]] = None


def _parse_metadata(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _parse_layer(raw: Any) -> MemoryLayer:
    try:
        return MemoryLayer(str(raw or "L1"))
    except ValueError:
        return MemoryLayer.L1


def _flatten_ints(value: Any, out: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    if out is None:
        out = {}
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(child, bool):
                continue
            if isinstance(child, int):
                out[key] = child
            elif isinstance(child, float) and child.is_integer():
                out[key] = int(child)
            elif isinstance(child, dict):
                _flatten_ints(child, out)
    return out


class MemoryManager:
    """记忆管理器，管理记忆完整生命周期（JSON-RPC 真实契约）。"""

    def __init__(self, api: APIClient, config: Optional[Dict[str, Any]] = None):
        self._api = api
        self._config = config or {}

    def write(self, content: str, layer: MemoryLayer) -> Memory:
        """写入一条新记忆到指定层级（mem.write）。"""
        return self.write_with_options(content, layer, None)

    def write_with_options(
        self,
        content: str,
        layer: MemoryLayer,
        metadata: Optional[Dict[str, Any]] = None
    ) -> Memory:
        """使用元数据选项写入新记忆（metadata 携带 layer）。"""
        validate_required_string(content, "记忆内容")
        meta = dict(metadata or {})
        meta["layer"] = layer.value
        data = self._api.rpc("mem.write", {"data": content, "metadata": meta})
        if not isinstance(data, dict) or not get_string(data, "record_id"):
            raise AgentOSError("记忆写入响应格式异常", error_code=CODE_INVALID_RESPONSE)

        now = datetime.now()
        return Memory(
            id=get_string(data, "record_id"),
            content=content,
            layer=layer,
            score=1.0,
            metadata=meta,
            created_at=now,
            updated_at=now,
        )

    def get(self, memory_id: str) -> Memory:
        """获取指定记忆的详细信息（mem.get）。"""
        validate_required_string(memory_id, "记忆ID")
        data = self._api.rpc("mem.get", {"record_id": memory_id})
        if not isinstance(data, dict):
            raise AgentOSError("记忆详情响应格式异常", error_code=CODE_INVALID_RESPONSE)
        return self._parse_memory(data, memory_id)

    def search(self, query: str, top_k: int = 10) -> MemorySearchResult:
        """搜索记忆，返回按相关度排序的结果（mem.search + 逐条 mem.get）。"""
        validate_required_string(query, "搜索查询")
        limit = 10 if top_k <= 0 else max(10, min(100, int(top_k)))
        data = self._api.rpc("mem.search", {"query": query, "limit": limit})
        if not isinstance(data, dict):
            raise AgentOSError("记忆搜索响应格式异常", error_code=CODE_INVALID_RESPONSE)

        memories: List[Memory] = []
        for hit in get_list(data, "results"):
            if not isinstance(hit, dict):
                continue
            record_id = get_string(hit, "record_id")
            if not record_id:
                continue
            try:
                record = self.get(record_id)
            except AgentOSError:
                continue
            record.score = get_float(hit, "score")
            memories.append(record)

        return MemorySearchResult(
            memories=memories,
            total=get_int(data, "total") or len(memories),
            query=query,
            top_k=limit,
        )

    def search_by_layer(
        self,
        query: str,
        layer: MemoryLayer,
        top_k: int = 10
    ) -> MemorySearchResult:
        """在指定层级内搜索记忆（检索后在客户端按 metadata.layer 过滤）。"""
        result = self.search(query, top_k)
        filtered = [m for m in result.memories if m.layer == layer]
        return MemorySearchResult(
            memories=filtered,
            total=result.total,
            query=query,
            top_k=result.top_k,
        )

    def update(self, memory_id: str, content: str) -> Memory:
        """更新记忆：mem_d 没有更新 RPC，显式拒绝而非假成功。"""
        raise AgentOSError(
            "mem_d 不提供记忆更新接口，请 delete 后重新 write",
            error_code=CODE_NOT_SUPPORTED,
        )

    def delete(self, memory_id: str) -> None:
        """删除指定记忆（mem.delete）。"""
        validate_required_string(memory_id, "记忆ID")
        self._api.rpc("mem.delete", {"record_id": memory_id})

    def list(self, opts: Optional[ListOptions] = None) -> List[Memory]:
        """列出最近记忆（mem.recent，默认 50 条）。"""
        limit = 50
        if opts and getattr(opts, "pagination", None) is not None:
            page_size = getattr(opts.pagination, "page_size", 0)
            if isinstance(page_size, int) and page_size > 0:
                limit = min(page_size, 1000)
        data = self._api.rpc("mem.recent", {"limit": limit})
        if not isinstance(data, dict):
            return []
        memories: List[Memory] = []
        for item in get_list(data, "records"):
            if isinstance(item, dict):
                memories.append(self._parse_memory(item, get_string(item, "record_id")))
        return memories

    def list_by_layer(
        self,
        layer: MemoryLayer,
        opts: Optional[ListOptions] = None
    ) -> List[Memory]:
        """按层级列出记忆（mem.recent 后按 metadata.layer 过滤）。"""
        return [m for m in self.list(opts) if m.layer == layer]

    def count(self) -> int:
        """获取记忆总数（mem.count）。"""
        data = self._api.rpc("mem.count", {})
        if not isinstance(data, dict):
            return 0
        return get_int(data, "count")

    def clear(self) -> None:
        """清空记忆：mem_d 没有批量清空 RPC，显式拒绝。"""
        raise AgentOSError(
            "mem_d 不提供批量清空接口，请逐条 delete",
            error_code=CODE_NOT_SUPPORTED,
        )

    def batch_write(self, memories: List[MemoryWriteItem]) -> List[Memory]:
        """批量写入多条记忆。"""
        return [
            self.write_with_options(item.content, item.layer, item.metadata)
            for item in memories
        ]

    def evolve(self) -> None:
        """触发记忆演化（取最近一条记录执行 mem.evolve）。"""
        data = self._api.rpc("mem.recent", {"limit": 1})
        records = get_list(data, "records") if isinstance(data, dict) else []
        if not records or not isinstance(records[0], dict):
            return
        record_id = get_string(records[0], "record_id")
        if record_id:
            self._api.rpc("mem.evolve", {"record_id": record_id})

    def get_stats(self) -> Dict[str, int]:
        """获取记忆统计数据（mem.get_stats，递归展平整型叶子）。"""
        data = self._api.rpc("mem.get_stats", {})
        if not isinstance(data, dict):
            return {}
        return _flatten_ints(data)

    def _parse_memory(self, data: Dict[str, Any], fallback_id: str = "") -> Memory:
        metadata = _parse_metadata(data.get("metadata"))
        created = parse_time_from_map(data, "created_at")
        updated = parse_time_from_map(data, "updated_at") or created
        return Memory(
            id=get_string(data, "record_id") or get_string(data, "memory_id") or fallback_id,
            content=get_string(data, "data") or get_string(data, "content"),
            layer=_parse_layer(metadata.get("layer")),
            score=get_float(data, "score", 1.0),
            metadata=metadata,
            created_at=created,
            updated_at=updated,
        )
