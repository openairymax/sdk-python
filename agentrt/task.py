# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK Task
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Task class implementation for the AgentRT Python SDK.

通过 Gateway JSON-RPC 真实契约操作任务：
sched.schedule_task / sched.get_task / sched.cancel。
"""

from typing import Any, Dict, Optional

from .types import TaskStatus, TaskResult
from .exceptions import TaskError, AgentOSTimeoutError

_STATUS_MAP = {
    "pending": TaskStatus.PENDING,
    "running": TaskStatus.RUNNING,
    "completed": TaskStatus.COMPLETED,
    "failed": TaskStatus.FAILED,
    "canceled": TaskStatus.CANCELLED,
    "cancelled": TaskStatus.CANCELLED,
}


def _parse_status(data: Any) -> TaskStatus:
    status_str = data.get("status") if isinstance(data, dict) else None
    if not status_str:
        raise TaskError("Invalid response from server: missing status")
    status = _STATUS_MAP.get(str(status_str).lower())
    if status is None:
        raise TaskError(f"Invalid task status: {status_str}")
    return status


def _parse_result(task_id: str, status: TaskStatus, data: Dict[str, Any]) -> TaskResult:
    return TaskResult(
        id=task_id,
        status=status,
        output=data.get("output", data.get("result", "")),
        error=data.get("error", ""),
    )


class Task:
    """Task class for managing AgentRT tasks."""

    def __init__(self, client, task_id: str):
        self.client = client
        self.task_id = task_id

    def query(self) -> TaskStatus:
        """Query the task status（sched.get_task）。"""
        try:
            data = self.client.rpc("sched.get_task", {"task_id": self.task_id})
            return _parse_status(data)
        except Exception as e:
            raise TaskError(f"Error querying task status: {str(e)}")

    async def query_async(self) -> TaskStatus:
        """Query the task status asynchronously（sched.get_task）。"""
        try:
            data = await self.client.rpc("sched.get_task", {"task_id": self.task_id})
            return _parse_status(data)
        except Exception as e:
            raise TaskError(f"Error querying task status: {str(e)}")

    def wait(self, timeout: Optional[int] = None) -> TaskResult:
        """Wait for the task to complete."""
        import time as time_module

        start_time = time_module.time()
        while True:
            status = self.query()
            if status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                data = self.client.rpc("sched.get_task", {"task_id": self.task_id})
                return _parse_result(self.task_id, status, data or {})

            if timeout and time_module.time() - start_time > timeout:
                raise AgentOSTimeoutError(operation=f"task wait (timeout={timeout}s)")

            time_module.sleep(0.5)

    async def wait_async(self, timeout: Optional[int] = None) -> TaskResult:
        """Wait for the task to complete asynchronously."""
        import asyncio
        import time as time_module

        start_time = time_module.time()
        while True:
            status = await self.query_async()
            if status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
                data = await self.client.rpc("sched.get_task", {"task_id": self.task_id})
                return _parse_result(self.task_id, status, data or {})

            if timeout and time_module.time() - start_time > timeout:
                raise AgentOSTimeoutError(operation=f"task wait (timeout={timeout}s)")

            await asyncio.sleep(0.5)

    def cancel(self) -> bool:
        """Cancel the task（sched.cancel）。"""
        try:
            self.client.rpc("sched.cancel", {"task_id": self.task_id})
            return True
        except Exception as e:
            raise TaskError(f"Error cancelling task: {str(e)}")

    async def cancel_async(self) -> bool:
        """Cancel the task asynchronously（sched.cancel）。"""
        try:
            await self.client.rpc("sched.cancel", {"task_id": self.task_id})
            return True
        except Exception as e:
            raise TaskError(f"Error cancelling task: {str(e)}")
