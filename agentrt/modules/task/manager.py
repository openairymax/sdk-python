# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Task Manager Implementation
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Task manager implementation for managing task lifecycle.

Gateway / sched_d 的真实契约是 POST / 的 JSON-RPC：
sched.schedule_task / sched.get_task / sched.cancel / sched.get_stats。
服务端不存在 REST /api/v1/tasks 资源路由，list/delete 显式拒绝。

Corresponds to Go SDK: modules/task/manager.go
"""

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ...client.client import APIClient
from ...exceptions import (
    AgentOSError,
    CODE_MISSING_PARAMETER,
    CODE_INVALID_PARAMETER,
    CODE_INVALID_RESPONSE,
    CODE_TASK_TIMEOUT,
    CODE_TASK_FAILED,
    CODE_NOT_SUPPORTED,
)
from ...types import Task, TaskResult, TaskStatus, ListOptions
from ...utils import (
    get_string, get_int, get_dict,
    validate_required_string, validate_non_empty_list,
)


def _norm_status(raw: Any) -> TaskStatus:
    value = str(raw or "").lower()
    if value == "pending":
        return TaskStatus.PENDING
    if value == "running":
        return TaskStatus.RUNNING
    if value == "completed":
        return TaskStatus.COMPLETED
    if value in ("canceled", "cancelled"):
        return TaskStatus.CANCELLED
    return TaskStatus.FAILED


def _ms_to_dt(raw: Any) -> Optional[datetime]:
    if isinstance(raw, (int, float)) and raw > 0:
        return datetime.fromtimestamp(raw / 1000.0)
    return None


class TaskManager:
    """
    任务管理器，管理任务完整生命周期。

    对应 Go SDK: modules/task/manager.go TaskManager
    """

    def __init__(self, api: APIClient, config: Optional[Dict[str, Any]] = None):
        self._api = api
        self._config = config or {}

    def submit(self, description: str) -> Task:
        """提交新的执行任务。"""
        return self.submit_with_options(description, 0)

    def submit_with_options(
        self,
        description: str,
        priority: int = 0,
        metadata: Optional[Dict[str, Any]] = None
    ) -> Task:
        """使用扩展选项提交任务（sched.schedule_task）。"""
        validate_required_string(description, "任务描述")
        task_payload = {"task_description": description, "priority": priority}
        data = self._api.rpc("sched.schedule_task", {"task": task_payload})
        if not isinstance(data, dict) or not get_string(data, "task_id"):
            raise AgentOSError("任务创建响应格式异常", error_code=CODE_INVALID_RESPONSE)

        now = datetime.now()
        return Task(
            id=get_string(data, "task_id"),
            description=description,
            status=TaskStatus.PENDING,
            priority=priority,
            metadata=metadata or {},
            created_at=now,
            updated_at=now,
        )

    def get(self, task_id: str) -> Task:
        """获取指定任务的详细信息（sched.get_task）。"""
        validate_required_string(task_id, "任务ID")
        data = self._api.rpc("sched.get_task", {"task_id": task_id})
        if not isinstance(data, dict):
            raise AgentOSError("任务详情响应格式异常", error_code=CODE_INVALID_RESPONSE)
        return self._parse_task(data, task_id)

    def query(self, task_id: str) -> TaskStatus:
        """查询任务的当前状态。"""
        return self.get(task_id).status

    def wait(self, task_id: str, timeout: float = 0) -> TaskResult:
        """阻塞等待任务到达终态。"""
        start = time.time()

        while True:
            task = self.get(task_id)
            if task.status.is_terminal():
                return TaskResult(
                    id=task.id,
                    status=task.status,
                    output=task.output,
                    error=task.error,
                    start_time=datetime.fromtimestamp(start),
                    end_time=datetime.now(),
                    duration=time.time() - start,
                )

            if timeout > 0 and (time.time() - start) > timeout:
                raise AgentOSError(
                    f"任务 {task_id} 超时",
                    error_code=CODE_TASK_TIMEOUT
                )
            time.sleep(0.5)

    def cancel(self, task_id: str) -> None:
        """取消正在执行的任务（sched.cancel）。"""
        validate_required_string(task_id, "任务ID")
        self._api.rpc("sched.cancel", {"task_id": task_id})

    def list(self, opts: Optional[ListOptions] = None) -> List[Task]:
        """列出任务：sched_d 不提供列表 RPC，显式拒绝而非伪造空列表。"""
        raise AgentOSError(
            "sched_d 不提供任务列表接口，请使用 get(task_id) 按 ID 查询",
            error_code=CODE_NOT_SUPPORTED,
        )

    def delete(self, task_id: str) -> None:
        """删除任务：sched_d 只有 cancel 语义，显式拒绝。"""
        raise AgentOSError(
            "sched_d 不提供任务删除接口，请使用 cancel",
            error_code=CODE_NOT_SUPPORTED,
        )

    def get_result(self, task_id: str) -> TaskResult:
        """获取已完成任务的结果。"""
        task = self.get(task_id)
        if not task.status.is_terminal():
            raise AgentOSError("任务尚未完成", error_code=CODE_INVALID_PARAMETER)
        return TaskResult(
            id=task.id,
            status=task.status,
            output=task.output,
            error=task.error,
            start_time=task.created_at,
            end_time=task.updated_at,
        )

    def batch_submit(self, descriptions: List[str]) -> List[Task]:
        """批量提交多个任务。"""
        return [self.submit(desc) for desc in descriptions]

    def count(self) -> int:
        """获取任务总数（sched.get_stats.total_tasks）。"""
        data = self._api.rpc("sched.get_stats", {})
        if not isinstance(data, dict):
            return 0
        return get_int(data, "total_tasks")

    def wait_for_any(
        self,
        task_ids: List[str],
        timeout: float = 0
    ) -> TaskResult:
        """并发等待任一任务完成。"""
        validate_non_empty_list(task_ids, "任务ID列表")

        with ThreadPoolExecutor(max_workers=len(task_ids)) as executor:
            futures = {
                executor.submit(self.wait, task_id, timeout): task_id
                for task_id in task_ids
            }
            for future in as_completed(futures):
                try:
                    return future.result()
                except AgentOSError:
                    continue

        raise AgentOSError("所有任务已完成但无结果", error_code=CODE_TASK_FAILED)

    def wait_for_all(
        self,
        task_ids: List[str],
        timeout: float = 0
    ) -> List[TaskResult]:
        """并发等待多个任务全部完成。"""
        if not task_ids:
            return []

        results: List[Optional[TaskResult]] = [None] * len(task_ids)
        errors: List[Tuple[int, Exception]] = []

        with ThreadPoolExecutor(max_workers=len(task_ids)) as executor:
            future_to_idx = {
                executor.submit(self.wait, task_id, timeout): idx
                for idx, task_id in enumerate(task_ids)
            }
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    results[idx] = future.result()
                except Exception as exc:
                    errors.append((idx, exc))

        if errors:
            first_idx, first_exc = errors[0]
            others = "; ".join(
                f"{task_ids[i]}: {type(exc).__name__}: {exc}"
                for i, exc in errors[1:]
            )
            detail = (
                f"{len(errors)} 个任务在等待期间失败；首个 "
                f"({task_ids[first_idx]}): {type(first_exc).__name__}: {first_exc}"
            )
            if others:
                detail += f"；其余: {others}"
            raise AgentOSError(detail, error_code=CODE_TASK_FAILED) from first_exc

        return [r for r in results if r is not None]

    def _parse_task(self, data: Dict[str, Any], fallback_id: str = "") -> Task:
        created = _ms_to_dt(data.get("created_at_ms")) or datetime.now()
        finished = _ms_to_dt(data.get("finished_at_ms")) or created
        return Task(
            id=get_string(data, "task_id") or fallback_id,
            description=get_string(data, "description"),
            status=_norm_status(data.get("status")),
            priority=get_int(data, "priority"),
            output=get_string(data, "output"),
            error=get_string(data, "error"),
            metadata=get_dict(data, "metadata") or {},
            created_at=created,
            updated_at=finished,
        )
