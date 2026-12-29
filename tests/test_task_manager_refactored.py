# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - TaskManager Refactored Contract Tests
# Version: 0.1.21
# Last updated: 2026-12-29

"""TaskManager 与真实 sched.* JSON-RPC 契约的回归用例。"""

from unittest.mock import MagicMock

import pytest

from agentrt.client.client import APIClient
from agentrt.exceptions import AgentOSError, CODE_INVALID_RESPONSE
from agentrt.types.common import TaskStatus
from agentrt.modules.task.manager import TaskManager


@pytest.fixture
def api():
    return MagicMock(spec=APIClient)


@pytest.fixture
def mgr(api):
    return TaskManager(api)


def test_submit_rpc_contract(mgr, api):
    api.rpc.return_value = {"task_id": "task-789"}
    task = mgr.submit("hello")
    assert task.id == "task-789"
    assert task.status == TaskStatus.PENDING
    api.rpc.assert_called_once_with(
        "sched.schedule_task",
        {"task": {"task_description": "hello", "priority": 0}},
    )


def test_submit_with_options_rpc_contract(mgr, api):
    api.rpc.return_value = {"task_id": "task-1"}
    task = mgr.submit_with_options("hello", priority=7)
    assert task.priority == 7
    assert api.rpc.call_args.args[1]["task"]["priority"] == 7


def test_submit_empty_description_raises(mgr):
    with pytest.raises(AgentOSError):
        mgr.submit("")


def test_submit_invalid_payload_raises(mgr, api):
    api.rpc.return_value = {"unexpected": True}
    with pytest.raises(AgentOSError) as exc:
        mgr.submit("hello")
    assert exc.value.error_code == CODE_INVALID_RESPONSE


def test_get_rpc_contract(mgr, api):
    api.rpc.return_value = {"task_id": "task-789", "status": "running"}
    task = mgr.get("task-789")
    assert task.status == TaskStatus.RUNNING
    api.rpc.assert_called_once_with("sched.get_task", {"task_id": "task-789"})


def test_cancel_rpc_contract(mgr, api):
    api.rpc.return_value = None
    mgr.cancel("task-789")
    api.rpc.assert_called_once_with("sched.cancel", {"task_id": "task-789"})


def test_list_and_delete_are_rejected(mgr, api):
    with pytest.raises(AgentOSError):
        mgr.list()
    with pytest.raises(AgentOSError):
        mgr.delete("task-789")
    api.rpc.assert_not_called()


def test_rpc_error_propagates(mgr, api):
    api.rpc.side_effect = AgentOSError("task not found", error_code="NOT_FOUND")
    with pytest.raises(AgentOSError):
        mgr.get("missing")
