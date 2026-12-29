# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK - Manager Boundary & Error Path Tests
# Version: 0.1.21
# Last updated: 2026-12-29

"""边界条件与错误路径测试（真实 JSON-RPC 契约）。"""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest

from agentrt.client.client import APIClient
from agentrt.exceptions import (
    AgentOSError,
    CODE_INVALID_PARAMETER,
    CODE_TASK_TIMEOUT,
    NetworkError,
)
from agentrt.types.common import TaskStatus, MemoryLayer
from agentrt.modules.task.manager import TaskManager
from agentrt.modules.memory.manager import MemoryManager
from agentrt.modules.session.manager import SessionManager
from agentrt.modules.skill.manager import SkillManager


def _api():
    return Mock(spec=APIClient)


class TestTaskBoundaries:
    def test_long_and_unicode_description(self):
        api = _api()
        api.rpc.return_value = {"task_id": "t1"}
        mgr = TaskManager(api)
        text = "任务描述" * 200
        task = mgr.submit(text)
        assert task.description == text
        assert api.rpc.call_args.args[1]["task"]["task_description"] == text

    def test_none_description_rejected(self):
        mgr = TaskManager(_api())
        with pytest.raises(AgentOSError):
            mgr.submit(None)

    def test_none_id_rejected(self):
        mgr = TaskManager(_api())
        with pytest.raises(AgentOSError):
            mgr.get(None)
        with pytest.raises(AgentOSError):
            mgr.cancel(None)

    def test_concurrent_submissions(self):
        api = _api()
        counter = iter(range(20))
        api.rpc.side_effect = lambda m, p: {"task_id": f"t{next(counter)}"}
        mgr = TaskManager(api)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = [t.id for t in pool.map(mgr.submit, [f"d{i}" for i in range(20)])]
        assert len(set(ids)) == 20

    def test_rpc_error_propagates(self):
        api = _api()
        api.rpc.side_effect = NetworkError("connection refused")
        mgr = TaskManager(api)
        with pytest.raises(NetworkError):
            mgr.submit("t")

    def test_wait_timeout(self):
        api = _api()
        api.rpc.return_value = {"task_id": "t1", "status": "running"}
        mgr = TaskManager(api)
        with patch("agentrt.modules.task.manager.time.sleep"):
            with pytest.raises(AgentOSError) as exc:
                mgr.wait("t1", timeout=0.01)
        assert exc.value.error_code == CODE_TASK_TIMEOUT

    def test_unknown_status_maps_failed(self):
        api = _api()
        api.rpc.return_value = {"task_id": "t1", "status": "weird"}
        assert TaskManager(api).get("t1").status == TaskStatus.FAILED

    def test_get_empty_payload_raises(self):
        api = _api()
        api.rpc.return_value = None
        with pytest.raises(AgentOSError):
            TaskManager(api).get("t1")

    def test_count_non_dict_returns_zero(self):
        api = _api()
        api.rpc.return_value = None
        assert TaskManager(api).count() == 0


class TestMemoryBoundaries:
    def test_unicode_content_written(self):
        api = _api()
        api.rpc.return_value = {"record_id": "m1"}
        MemoryManager(api).write("记忆内容 🚀", MemoryLayer.L1)
        assert api.rpc.call_args.args[1]["data"] == "记忆内容 🚀"

    def test_batch_write_empty(self):
        api = _api()
        assert MemoryManager(api).batch_write([]) == []

    def test_search_special_characters(self):
        api = _api()
        api.rpc.return_value = {"results": [], "total": 0}
        result = MemoryManager(api).search('"quoted" % _ \\', top_k=10)
        assert result.memories == []
        assert api.rpc.call_args.args[1] == {"query": '"quoted" % _ \\', "limit": 10}

    def test_search_rpc_error_propagates(self):
        api = _api()
        api.rpc.side_effect = NetworkError("down")
        with pytest.raises(NetworkError):
            MemoryManager(api).search("q")

    def test_get_non_dict_raises(self):
        api = _api()
        api.rpc.return_value = []
        with pytest.raises(AgentOSError):
            MemoryManager(api).get("m1")

    def test_list_empty_records(self):
        api = _api()
        api.rpc.return_value = {"records": [], "total": 0}
        assert MemoryManager(api).list() == []

    def test_get_stats_non_dict_empty(self):
        api = _api()
        api.rpc.return_value = None
        assert MemoryManager(api).get_stats() == {}


class TestSessionBoundaries:
    def test_context_rejects_after_close(self):
        mgr = SessionManager(_api())
        s = mgr.create("u1")
        mgr.close(s.id)
        with pytest.raises(AgentOSError) as exc:
            mgr.set_context(s.id, "k", 1)
        assert exc.value.error_code == CODE_INVALID_PARAMETER

    def test_context_none_and_complex_values(self):
        mgr = SessionManager(_api())
        s = mgr.create("u1")
        mgr.set_context(s.id, "none", None)
        mgr.set_context(s.id, "obj", {"a": [1, 2]})
        assert mgr.get_context(s.id, "none") is None
        assert mgr.get_all_context(s.id)["obj"] == {"a": [1, 2]}

    def test_list_by_user_empty(self):
        mgr = SessionManager(_api())
        assert mgr.list_by_user("nobody") == []

    def test_get_missing_local_turns_error(self):
        api = _api()
        api.rpc.side_effect = NetworkError("down")
        mgr = SessionManager(api)
        with pytest.raises(NetworkError):
            mgr.get("sess_x")


class TestSkillBoundaries:
    def test_execute_complex_params(self):
        api = _api()
        api.rpc.return_value = {"success": True, "output": {"ok": [1, 2]}}
        result = SkillManager(api).execute("weather", {"city": "bj", "days": [1, 2]})
        assert result.output == {"ok": [1, 2]}

    def test_execute_error_without_details(self):
        api = _api()
        api.rpc.return_value = {"success": False}
        result = SkillManager(api).execute("weather", {})
        assert result.error == "工具执行失败"

    def test_empty_tool_list(self):
        api = _api()
        api.rpc.return_value = []
        mgr = SkillManager(api)
        assert mgr.count() == 0
        assert mgr.list() == []

    def test_batch_execute_empty(self):
        api = _api()
        assert SkillManager(api).batch_execute([]) == []
        api.rpc.assert_not_called()

    def test_get_info_error(self):
        api = _api()
        api.rpc.return_value = "bad"
        with pytest.raises(AgentOSError):
            SkillManager(api).get_info("weather")
