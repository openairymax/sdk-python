# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK Tests
# Version: 0.1.21
# Last updated: 2026-12-29

import json
import unittest
from unittest.mock import Mock, patch

from agentrt import AgentRT, AsyncAgentRT
from agentrt.exceptions import AgentOSError


def _rpc_ok(result):
    response = Mock()
    response.status_code = 200
    response.json.return_value = {"jsonrpc": "2.0", "id": 1, "result": result}
    response.raise_for_status.return_value = None
    return response


class TestAgentRT(unittest.TestCase):
    """AgentRT 顶层客户端与 Gateway JSON-RPC 真实契约测试。"""

    def setUp(self):
        self.endpoint = "http://localhost:2027"

    @patch('agentrt.agent.requests.Session')
    def test_submit_task(self, mock_session):
        mock_session_instance = Mock()
        mock_session.return_value = mock_session_instance
        mock_session_instance.post.return_value = _rpc_ok({"task_id": "test-task-id"})

        client = AgentRT(endpoint=self.endpoint)
        task = client.submit_task("Test task")

        self.assertEqual(task.task_id, "test-task-id")
        url = mock_session_instance.post.call_args.args[0]
        body = mock_session_instance.post.call_args.kwargs["json"]
        self.assertEqual(url, "http://localhost:2027/")
        self.assertEqual(body["jsonrpc"], "2.0")
        self.assertEqual(body["method"], "sched.schedule_task")
        self.assertEqual(body["params"]["task"]["task_description"], "Test task")

    @patch('agentrt.agent.requests.Session')
    def test_write_memory(self, mock_session):
        mock_session_instance = Mock()
        mock_session.return_value = mock_session_instance
        mock_session_instance.post.return_value = _rpc_ok({"record_id": "test-memory-id"})

        client = AgentRT(endpoint=self.endpoint)
        memory_id = client.write_memory("Test memory", {"layer": "L1"})

        self.assertEqual(memory_id, "test-memory-id")
        body = mock_session_instance.post.call_args.kwargs["json"]
        self.assertEqual(body["method"], "mem.write")
        self.assertEqual(body["params"]["data"], "Test memory")
        self.assertEqual(json.loads(body["params"]["metadata"])["layer"], "L1")

    @patch('agentrt.agent.requests.Session')
    def test_search_memory(self, mock_session):
        mock_session_instance = Mock()
        mock_session.return_value = mock_session_instance
        mock_session_instance.post.side_effect = [
            _rpc_ok({"results": [{"record_id": "m1", "score": 0.7}], "total": 1}),
            _rpc_ok({"data": "Test memory", "length": 11, "metadata": "{\"layer\":\"L2\"}"}),
        ]

        client = AgentRT(endpoint=self.endpoint)
        memories = client.search_memory("test", top_k=3)

        self.assertEqual(len(memories), 1)
        self.assertEqual(memories[0].memory_id, "m1")
        self.assertEqual(memories[0].content, "Test memory")
        first = mock_session_instance.post.call_args_list[0].kwargs["json"]
        self.assertEqual(first["method"], "mem.search")
        self.assertEqual(first["params"], {"query": "test", "limit": 10})

    @patch('agentrt.agent.requests.Session')
    def test_get_memory(self, mock_session):
        mock_session_instance = Mock()
        mock_session.return_value = mock_session_instance
        mock_session_instance.post.return_value = _rpc_ok({
            "data": "Test memory",
            "length": 11,
            "metadata": "{}",
        })

        client = AgentRT(endpoint=self.endpoint)
        memory = client.get_memory("test-memory-id")

        self.assertEqual(memory.memory_id, "test-memory-id")
        self.assertEqual(memory.content, "Test memory")
        body = mock_session_instance.post.call_args.kwargs["json"]
        self.assertEqual(body["method"], "mem.get")
        self.assertEqual(body["params"], {"record_id": "test-memory-id"})

    @patch('agentrt.agent.requests.Session')
    def test_delete_memory(self, mock_session):
        mock_session_instance = Mock()
        mock_session.return_value = mock_session_instance
        mock_session_instance.post.return_value = _rpc_ok({"ok": True})

        client = AgentRT(endpoint=self.endpoint)
        result = client.delete_memory("test-memory-id")

        self.assertTrue(result)
        body = mock_session_instance.post.call_args.kwargs["json"]
        self.assertEqual(body["method"], "mem.delete")
        self.assertEqual(body["params"], {"record_id": "test-memory-id"})

    def test_create_session(self):
        client = AgentRT(endpoint=self.endpoint)
        session = client.create_session()
        self.assertTrue(session.session_id.startswith("sess_"))
        self.assertTrue(session.set_context("k", "v"))
        self.assertEqual(session.get_context("k"), "v")

    @patch('agentrt.agent.requests.Session')
    def test_rpc_error_raises(self, mock_session):
        mock_session_instance = Mock()
        mock_session.return_value = mock_session_instance
        response = Mock()
        response.status_code = 200
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": "method not found"},
        }
        mock_session_instance.post.return_value = response

        client = AgentRT(endpoint=self.endpoint)
        with self.assertRaises(AgentOSError):
            client.rpc("no.such_method", {})

    def test_load_skill(self):
        client = AgentRT(endpoint=self.endpoint)
        skill = client.load_skill("test-skill")
        self.assertEqual(skill.skill_name, "test-skill")


if __name__ == '__main__':
    unittest.main()
