# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Manager Classes Unit Tests
# Version: 0.1.21
# Last updated: 2026-12-29

"""
Unit tests for AgentRT Manager classes against the real Gateway JSON-RPC contract.

覆盖 TaskManager / MemoryManager / SessionManager / SkillManager 的真实方法名、
参数、返回解析、不支持能力显式报错与边界条件；不再 mock 不存在的 REST 路由。
"""

import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from agentrt.client.client import APIClient
from agentrt.exceptions import (
    AgentOSError,
    CODE_NOT_SUPPORTED,
    CODE_INVALID_RESPONSE,
    CODE_NOT_FOUND,
)
from agentrt.types.common import (
    TaskStatus, SessionStatus, MemoryLayer,
    ListOptions, PaginationOptions,
)
from agentrt.modules.task.manager import TaskManager
from agentrt.modules.session.manager import SessionManager, SESSION_TTL
from agentrt.modules.memory.manager import MemoryManager, MemoryWriteItem
from agentrt.modules.skill.manager import SkillManager, SkillExecuteRequest


def _mgr(cls, *args):
    api = Mock(spec=APIClient)
    return cls(api, *args), api


class TestTaskManager:
    def test_submit_uses_schedule_task(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {"task_id": "task_123"}
        task = mgr.submit("test task")
        assert task.id == "task_123"
        assert task.status == TaskStatus.PENDING
        api.rpc.assert_called_once_with(
            "sched.schedule_task",
            {"task": {"task_description": "test task", "priority": 0}},
        )

    def test_submit_with_options_keeps_priority(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {"task_id": "task_456"}
        task = mgr.submit_with_options("t", priority=10, metadata={"src": "x"})
        assert task.priority == 10
        assert task.metadata == {"src": "x"}
        assert api.rpc.call_args.args[1]["task"]["priority"] == 10

    def test_submit_empty_description_raises(self):
        mgr, _ = _mgr(TaskManager)
        with pytest.raises(AgentOSError):
            mgr.submit("")

    def test_submit_missing_task_id_raises(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {}
        with pytest.raises(AgentOSError) as exc:
            mgr.submit("t")
        assert exc.value.error_code == CODE_INVALID_RESPONSE

    def test_get_parses_server_payload(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {
            "task_id": "task_123",
            "status": "running",
            "priority": 3,
            "output": "partial",
            "error": "",
            "created_at_ms": 1700000000000,
            "finished_at_ms": 1700000005000,
        }
        task = mgr.get("task_123")
        assert task.status == TaskStatus.RUNNING
        assert task.priority == 3
        assert task.output == "partial"
        api.rpc.assert_called_once_with("sched.get_task", {"task_id": "task_123"})

    def test_get_canceled_maps_to_cancelled(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {"task_id": "t1", "status": "canceled"}
        assert mgr.get("t1").status == TaskStatus.CANCELLED

    def test_query_returns_status(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {"task_id": "t1", "status": "completed"}
        assert mgr.query("t1") == TaskStatus.COMPLETED

    def test_wait_returns_result(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {
            "task_id": "t1", "status": "completed", "output": "done"
        }
        result = mgr.wait("t1", timeout=5)
        assert result.status == TaskStatus.COMPLETED
        assert result.output == "done"

    def test_cancel_uses_cancel_rpc(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = None
        mgr.cancel("t1")
        api.rpc.assert_called_once_with("sched.cancel", {"task_id": "t1"})

    def test_list_is_not_supported(self):
        mgr, api = _mgr(TaskManager)
        with pytest.raises(AgentOSError) as exc:
            mgr.list()
        assert exc.value.error_code == CODE_NOT_SUPPORTED
        api.rpc.assert_not_called()

    def test_delete_is_not_supported(self):
        mgr, api = _mgr(TaskManager)
        with pytest.raises(AgentOSError) as exc:
            mgr.delete("t1")
        assert exc.value.error_code == CODE_NOT_SUPPORTED

    def test_count_uses_total_tasks(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.return_value = {"total_tasks": 9}
        assert mgr.count() == 9
        api.rpc.assert_called_once_with("sched.get_stats", {})

    def test_batch_submit_preserves_order(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.side_effect = [{"task_id": "a"}, {"task_id": "b"}]
        tasks = mgr.batch_submit(["x", "y"])
        assert [t.id for t in tasks] == ["a", "b"]

    def test_wait_for_all_failure_reports_detail(self):
        mgr, api = _mgr(TaskManager)
        api.rpc.side_effect = [
            {"task_id": "t1", "status": "failed", "error": "boom"},
            AgentOSError("rpc down"),
        ]
        with pytest.raises(AgentOSError):
            mgr.wait_for_all(["t1", "t2"], timeout=1)


class TestMemoryManager:
    def test_write_sends_data_and_metadata_json(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"record_id": "m1"}
        mem = mgr.write("hello", MemoryLayer.L2)
        assert mem.id == "m1"
        method, params = api.rpc.call_args.args
        assert method == "mem.write"
        assert params["data"] == "hello"
        assert isinstance(params["metadata"], dict)
        assert params["metadata"]["layer"] == "L2"

    def test_write_empty_content_raises(self):
        mgr, _ = _mgr(MemoryManager)
        with pytest.raises(AgentOSError):
            mgr.write("", MemoryLayer.L1)

    def test_write_missing_record_id_raises(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {}
        with pytest.raises(AgentOSError) as exc:
            mgr.write("x", MemoryLayer.L1)
        assert exc.value.error_code == CODE_INVALID_RESPONSE

    def test_get_parses_metadata_string(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {
            "data": "body", "length": 4, "metadata": json.dumps({"layer": "L2"})
        }
        mem = mgr.get("m1")
        assert mem.content == "body"
        assert mem.layer == MemoryLayer.L2
        api.rpc.assert_called_once_with("mem.get", {"record_id": "m1"})

    def test_get_invalid_layer_defaults_l1(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"data": "b", "metadata": json.dumps({"layer": "L9"})}
        assert mgr.get("m1").layer == MemoryLayer.L1

    def test_search_clamps_limit_and_hydrates(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.side_effect = [
            {"results": [{"record_id": "m1", "score": 0.9}], "total": 1},
            {"data": "body", "metadata": json.dumps({"layer": "L1"})},
        ]
        result = mgr.search("q", top_k=3)
        assert result.memories[0].score == 0.9
        assert api.rpc.call_args_list[0].args == (
            "mem.search", {"query": "q", "limit": 10}
        )

    def test_search_skips_failed_hydration(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.side_effect = [
            {"results": [
                {"record_id": "m1", "score": 0.9},
                {"record_id": "m2", "score": 0.5},
            ], "total": 2},
            AgentOSError("gone"),
            {"data": "b2", "metadata": "{}"},
        ]
        result = mgr.search("q", top_k=200)
        assert [m.id for m in result.memories] == ["m2"]
        assert api.rpc.call_args_list[0].args[1]["limit"] == 100

    def test_search_by_layer_filters(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.side_effect = [
            {"results": [{"record_id": "m1", "score": 1}, {"record_id": "m2", "score": 0.5}], "total": 2},
            {"data": "a", "metadata": json.dumps({"layer": "L1"})},
            {"data": "b", "metadata": json.dumps({"layer": "L3"})},
        ]
        result = mgr.search_by_layer("q", MemoryLayer.L3, top_k=10)
        assert [m.id for m in result.memories] == ["m2"]

    def test_update_and_clear_not_supported(self):
        mgr, api = _mgr(MemoryManager)
        with pytest.raises(AgentOSError) as e1:
            mgr.update("m1", "x")
        with pytest.raises(AgentOSError) as e2:
            mgr.clear()
        assert e1.value.error_code == CODE_NOT_SUPPORTED
        assert e2.value.error_code == CODE_NOT_SUPPORTED

    def test_delete_uses_record_id(self):
        mgr, api = _mgr(MemoryManager)
        mgr.delete("m1")
        api.rpc.assert_called_once_with("mem.delete", {"record_id": "m1"})

    def test_list_uses_recent_and_pagination(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"records": [
            {"record_id": "m1", "data": "a", "metadata": "{}"}
        ], "total": 1}
        opts = ListOptions(pagination=PaginationOptions(page=1, page_size=10))
        items = mgr.list(opts)
        assert [m.id for m in items] == ["m1"]
        api.rpc.assert_called_once_with("mem.recent", {"limit": 10})

    def test_list_by_layer_filters(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"records": [
            {"record_id": "m1", "data": "a", "metadata": json.dumps({"layer": "L1"})},
            {"record_id": "m2", "data": "b", "metadata": json.dumps({"layer": "L4"})},
        ]}
        items = mgr.list_by_layer(MemoryLayer.L4)
        assert [m.id for m in items] == ["m2"]

    def test_count_uses_count_field(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"count": 7}
        assert mgr.count() == 7

    def test_batch_write_empty(self):
        mgr, api = _mgr(MemoryManager)
        assert mgr.batch_write([]) == []
        api.rpc.assert_not_called()

    def test_batch_write_writes_each(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.side_effect = [{"record_id": "a"}, {"record_id": "b"}]
        items = mgr.batch_write([
            MemoryWriteItem("x", MemoryLayer.L1), MemoryWriteItem("y", MemoryLayer.L2)
        ])
        assert [m.id for m in items] == ["a", "b"]

    def test_evolve_without_records_is_noop(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"records": []}
        mgr.evolve()
        api.rpc.assert_called_once_with("mem.recent", {"limit": 1})

    def test_evolve_uses_latest_record(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.side_effect = [{"records": [{"record_id": "m1"}]}, None]
        mgr.evolve()
        assert api.rpc.call_args_list[1].args == ("mem.evolve", {"record_id": "m1"})

    def test_get_stats_flattens_int_leaves(self):
        mgr, api = _mgr(MemoryManager)
        api.rpc.return_value = {"total": 3, "layers": {"l1_count": 2, "ratio": 0.5}}
        stats = mgr.get_stats()
        assert stats == {"total": 3, "l1_count": 2}


class TestSessionManager:
    def test_create_generates_id_and_registers(self):
        mgr, api = _mgr(SessionManager)
        session = mgr.create("u1")
        assert session.id.startswith("sess_")
        assert session.status == SessionStatus.ACTIVE
        assert mgr.count() == 1
        assert mgr.count_active() == 1
        api.rpc.assert_not_called()

    def test_create_empty_user_id_raises(self):
        mgr, _ = _mgr(SessionManager)
        with pytest.raises(AgentOSError):
            mgr.create("")

    def test_context_crud(self):
        mgr, _ = _mgr(SessionManager)
        s = mgr.create("u1")
        mgr.set_context(s.id, "k", {"a": 1})
        assert mgr.get_context(s.id, "k") == {"a": 1}
        assert mgr.get_all_context(s.id) == {"k": {"a": 1}}
        mgr.delete_context(s.id, "k")
        assert mgr.get_context(s.id, "k") is None

    def test_set_context_empty_key_raises(self):
        mgr, _ = _mgr(SessionManager)
        s = mgr.create("u1")
        with pytest.raises(AgentOSError):
            mgr.set_context(s.id, "", 1)

    def test_get_missing_local_consults_turns(self):
        mgr, api = _mgr(SessionManager)
        api.rpc.return_value = {"turns": [
            {"session_id": "sess_x", "id": "t1"},
            {"session_id": "sess_x", "id": "t2"},
        ]}
        session = mgr.get("sess_x")
        assert session.metadata == {"turns": 2}
        api.rpc.assert_called_once_with("agent.turns", {})

    def test_get_unknown_session_raises_not_found(self):
        mgr, api = _mgr(SessionManager)
        api.rpc.return_value = {"turns": []}
        with pytest.raises(AgentOSError) as exc:
            mgr.get("sess_missing")
        assert exc.value.error_code == CODE_NOT_FOUND

    def test_close_cancels_and_marks_inactive(self):
        mgr, api = _mgr(SessionManager)
        s = mgr.create("u1")
        mgr.close(s.id)
        assert mgr.get(s.id).status == SessionStatus.INACTIVE
        api.rpc.assert_called_once_with("agent.cancel", {"session_id": s.id})

    def test_close_tolerates_cancel_error(self):
        mgr, api = _mgr(SessionManager)
        s = mgr.create("u1")
        api.rpc.side_effect = AgentOSError("not running")
        mgr.close(s.id)
        assert mgr.get(s.id).status == SessionStatus.INACTIVE

    def test_list_and_pagination(self):
        mgr, _ = _mgr(SessionManager)
        created = [mgr.create(f"u{i}") for i in range(3)]
        opts = ListOptions(pagination=PaginationOptions(page=1, page_size=2))
        assert len(mgr.list(opts)) == 2
        assert len(mgr.list_by_user("u1")) == 1

    def test_update_and_refresh(self):
        mgr, _ = _mgr(SessionManager)
        s = mgr.create("u1")
        updated = mgr.update(s.id, {"role": "admin"})
        assert updated.metadata == {"role": "admin"}
        mgr.refresh(s.id)
        assert mgr.is_expired(s.id) is False

    def test_expired_detection_and_cleanup(self):
        mgr, _ = _mgr(SessionManager)
        s = mgr.create("u1")
        mgr._sessions[s.id].last_activity = datetime.now() - SESSION_TTL - timedelta(seconds=1)
        assert mgr.is_expired(s.id) is True
        assert mgr.clean_expired() == 1
        assert mgr.count() == 0


class TestSkillManager:
    def _tools(self):
        return [
            {
                "id": "weather", "name": "weather", "description": "get weather",
                "available": True,
                "input_schema": {"required": ["city"]},
            },
            {
                "id": "hidden", "name": "hidden", "description": "denied",
                "available": False, "denied_reason": "policy",
            },
        ]

    def test_get_uses_get_tool(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()[0]
        skill = mgr.get("weather")
        assert skill.name == "weather"
        assert skill.parameters == {"required": ["city"]}
        api.rpc.assert_called_once_with("tool.get_tool", {"tool_id": "weather"})

    def test_get_empty_id_raises(self):
        mgr, _ = _mgr(SkillManager)
        with pytest.raises(AgentOSError):
            mgr.get("")

    def test_get_invalid_payload_raises(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = []
        with pytest.raises(AgentOSError) as exc:
            mgr.get("weather")
        assert exc.value.error_code == CODE_INVALID_RESPONSE

    def test_load_is_get_alias(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()[0]
        assert mgr.load("weather").name == "weather"

    def test_execute_success_and_failure(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = {"success": True, "output": "sunny"}
        ok = mgr.execute("weather", {"city": "bj"})
        assert ok.success is True
        assert ok.output == "sunny"
        api.rpc.return_value = {"success": False, "err": {"diag": "bad city"}}
        bad = mgr.execute("weather", {})
        assert bad.success is False
        assert bad.error == "bad city"

    def test_execute_with_context_requires_session(self):
        mgr, _ = _mgr(SkillManager)
        with pytest.raises(AgentOSError):
            mgr.execute_with_context("weather", {}, "")
        ok_mgr, api = _mgr(SkillManager)
        api.rpc.return_value = {"success": True, "output": "x"}
        assert ok_mgr.execute_with_context("weather", {}, "s1").success is True

    def test_list_and_list_loaded(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()
        assert len(mgr.list()) == 2
        assert [s.id for s in mgr.list_loaded()] == ["weather"]
        assert mgr.count() == 2
        assert mgr.count_loaded() == 1

    def test_unsupported_mutations(self):
        mgr, api = _mgr(SkillManager)
        with pytest.raises(AgentOSError) as e1:
            mgr.unload("weather")
        with pytest.raises(AgentOSError) as e2:
            mgr.register("x", "d", None)
        with pytest.raises(AgentOSError) as e3:
            mgr.update("weather", "d", None)
        with pytest.raises(AgentOSError) as e4:
            mgr.delete("weather")
        with pytest.raises(AgentOSError) as e5:
            mgr.get_stats("weather")
        for exc in (e1, e2, e3, e4, e5):
            assert exc.value.error_code == CODE_NOT_SUPPORTED
        api.rpc.assert_not_called()

    def test_get_info(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()[0]
        info = mgr.get_info("weather")
        assert info.name == "weather"
        assert info.parameters == {"required": ["city"]}

    def test_validate_missing_required(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()
        ok, errors = mgr.validate("weather", {})
        assert ok is False and "city" in errors[0]
        ok2, errors2 = mgr.validate("weather", {"city": "bj"})
        assert ok2 is True and errors2 == []

    def test_validate_unknown_skill(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()
        with pytest.raises(AgentOSError) as exc:
            mgr.validate("missing", {})
        assert exc.value.error_code == CODE_NOT_FOUND

    def test_search_matches_and_limits(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.return_value = self._tools()
        assert [s.id for s in mgr.search("WEATHER")] == ["weather"]
        assert mgr.search("denied", top_k=5)[0].id == "hidden"

    def test_batch_execute(self):
        mgr, api = _mgr(SkillManager)
        api.rpc.side_effect = [{"success": True}, {"success": False, "error_code": 7}]
        results = mgr.batch_execute([
            SkillExecuteRequest("weather", {}), SkillExecuteRequest("weather", {})
        ])
        assert results[0].success is True
        assert results[1].success is False
        assert "7" in results[1].error
