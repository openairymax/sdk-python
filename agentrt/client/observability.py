# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

"""Gateway /health and /metrics response contract.

Field table shared by the Python, Go, Rust and TypeScript SDKs:
  /health  : status, healthy, service, version, build, epoch, detail
  /metrics : status, uptime_seconds, runtime.*, evolution.available,
             evolution.source|reason, evolution.metrics,
             gateway.requests_total/requests_failed/bytes_received/bytes_sent
Missing or mistyped fields are protocol errors, never zero-filled.
"""

import time
from dataclasses import dataclass, field
from typing import Any, Dict

from ..exceptions import InvalidResponseError


@dataclass
class HealthStatus:
    """健康检查返回状态（字段对齐网关 /health）"""
    status: str
    healthy: bool
    service: str
    version: str
    build: str
    epoch: int
    detail: str
    timestamp: float = field(default_factory=time.time)


@dataclass
class RuntimeMetrics:
    """运行时计数（字段对齐 /metrics 的 runtime 对象）"""
    total_tasks: int
    active_tasks: int
    queued_tasks: int
    active_sessions: int
    registered_agents: int
    memory_records: int
    sched_available: bool
    mem_available: bool


@dataclass
class EvolutionMetrics:
    """演化回路快照（字段对齐 /metrics 的 evolution 对象）"""
    available: bool
    source: str = ""
    reason: str = ""
    metrics: Dict[str, float] = field(default_factory=dict)


@dataclass
class GatewayMetrics:
    """网关入口计数（字段对齐 /metrics 的 gateway 对象）"""
    requests_total: int
    requests_failed: int
    bytes_received: int
    bytes_sent: int
    avg_time_ms: float = 0.0
    min_time_ms: float = 0.0
    max_time_ms: float = 0.0
    current_concurrent: int = 0
    peak_concurrent: int = 0


@dataclass
class Metrics:
    """系统运行指标快照（字段对齐网关 /metrics）"""
    status: str
    uptime_seconds: int
    runtime: RuntimeMetrics
    evolution: EvolutionMetrics
    gateway: GatewayMetrics


def _obj(parent: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise InvalidResponseError(f"协议字段缺失或类型错误: {key}")
    return value


def _str(parent: Dict[str, Any], key: str) -> str:
    value = parent.get(key)
    if not isinstance(value, str):
        raise InvalidResponseError(f"协议字段缺失或类型错误: {key}")
    return value


def _bool(parent: Dict[str, Any], key: str) -> bool:
    value = parent.get(key)
    if not isinstance(value, bool):
        raise InvalidResponseError(f"协议字段缺失或类型错误: {key}")
    return value


def _num(parent: Dict[str, Any], key: str) -> float:
    value = parent.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidResponseError(f"协议字段缺失或类型错误: {key}")
    return float(value)


def _int(parent: Dict[str, Any], key: str) -> int:
    value = parent.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidResponseError(f"协议字段缺失或类型错误: {key}")
    return int(value)


def parse_health(data: Any) -> HealthStatus:
    """解析真实 /health 响应；旧结构缺新字段时抛 InvalidResponseError"""
    if not isinstance(data, dict):
        raise InvalidResponseError("健康检查响应格式异常")
    return HealthStatus(
        status=_str(data, "status"),
        healthy=_bool(data, "healthy"),
        service=_str(data, "service"),
        version=_str(data, "version"),
        build=_str(data, "build"),
        epoch=_int(data, "epoch"),
        detail=_str(data, "detail"),
        timestamp=time.time(),
    )


def _parse_runtime(root: Dict[str, Any]) -> RuntimeMetrics:
    runtime = _obj(root, "runtime")
    return RuntimeMetrics(
        total_tasks=_int(runtime, "total_tasks"),
        active_tasks=_int(runtime, "active_tasks"),
        queued_tasks=_int(runtime, "queued_tasks"),
        active_sessions=_int(runtime, "active_sessions"),
        registered_agents=_int(runtime, "registered_agents"),
        memory_records=_int(runtime, "memory_records"),
        sched_available=_bool(runtime, "sched_available"),
        mem_available=_bool(runtime, "mem_available"),
    )


def _parse_evo(root: Dict[str, Any]) -> EvolutionMetrics:
    evolution = _obj(root, "evolution")
    available = _bool(evolution, "available")
    if available:
        source = _str(evolution, "source")
        raw_metrics = _obj(evolution, "metrics")
        items: Dict[str, float] = {}
        for key, value in raw_metrics.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidResponseError(f"协议字段类型错误: evolution.metrics.{key}")
            items[key] = float(value)
        return EvolutionMetrics(available=True, source=source, metrics=items)
    reason = _str(evolution, "reason")
    return EvolutionMetrics(available=False, reason=reason)


def _parse_gateway(root: Dict[str, Any]) -> GatewayMetrics:
    gateway = _obj(root, "gateway")
    out = GatewayMetrics(
        requests_total=_int(gateway, "requests_total"),
        requests_failed=_int(gateway, "requests_failed"),
        bytes_received=_int(gateway, "bytes_received"),
        bytes_sent=_int(gateway, "bytes_sent"),
    )
    for key in ("avg_time_ms", "min_time_ms", "max_time_ms"):
        if key in gateway:
            setattr(out, key, _num(gateway, key))
    for key in ("current_concurrent", "peak_concurrent"):
        if key in gateway:
            setattr(out, key, _int(gateway, key))
    return out


def parse_metrics(data: Any) -> Metrics:
    """解析真实 /metrics 响应；旧扁平结构缺新字段时抛 InvalidResponseError"""
    if not isinstance(data, dict):
        raise InvalidResponseError("指标响应格式异常")
    return Metrics(
        status=_str(data, "status"),
        uptime_seconds=_int(data, "uptime_seconds"),
        runtime=_parse_runtime(data),
        evolution=_parse_evo(data),
        gateway=_parse_gateway(data),
    )
