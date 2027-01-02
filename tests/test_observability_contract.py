# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

"""网关 /health 与 /metrics 响应契约测试。"""

import unittest

from agentrt.client.client import Client
from agentrt.exceptions import InvalidResponseError

REAL_HEALTH = {
    "status": "healthy",
    "healthy": True,
    "service": "gateway",
    "version": "0.1.21",
    "build": "b1",
    "epoch": 7,
    "detail": "ok",
}

REAL_METRICS = {
    "status": "operational",
    "uptime_seconds": 12,
    "runtime": {
        "total_tasks": 5,
        "active_tasks": 2,
        "queued_tasks": 1,
        "active_sessions": 3,
        "registered_agents": 4,
        "memory_records": 6,
        "sched_available": True,
        "mem_available": True,
    },
    "evolution": {"available": True, "source": "monit", "metrics": {"step": 2}},
    "gateway": {
        "requests_total": 10,
        "requests_failed": 1,
        "bytes_received": 100,
        "bytes_sent": 200,
        "avg_time_ms": 1.5,
        "min_time_ms": 1,
        "max_time_ms": 2,
        "current_concurrent": 1,
        "peak_concurrent": 2,
    },
}


def _client_with(payload):
    client = Client()
    client._request_json = lambda *args, **kwargs: payload
    return client


class ObservabilityContractTest(unittest.TestCase):
    def test_real_health_shape(self):
        health = _client_with(REAL_HEALTH).health()
        self.assertTrue(health.healthy)
        self.assertEqual(health.service, "gateway")
        self.assertEqual(health.version, "0.1.21")
        self.assertEqual(health.build, "b1")
        self.assertEqual(health.epoch, 7)
        self.assertEqual(health.detail, "ok")

    def test_old_health_shape_rejected(self):
        old = {"status": "healthy", "version": "0.1.21", "uptime": 1, "checks": {}}
        with self.assertRaises(InvalidResponseError):
            _client_with(old).health()

    def test_real_metrics_shape(self):
        metrics = _client_with(REAL_METRICS).metrics()
        self.assertEqual(metrics.status, "operational")
        self.assertEqual(metrics.uptime_seconds, 12)
        self.assertEqual(metrics.runtime.total_tasks, 5)
        self.assertEqual(metrics.runtime.memory_records, 6)
        self.assertTrue(metrics.runtime.sched_available)
        self.assertTrue(metrics.evolution.available)
        self.assertEqual(metrics.evolution.source, "monit")
        self.assertEqual(metrics.evolution.metrics["step"], 2.0)
        self.assertEqual(metrics.gateway.requests_total, 10)
        self.assertEqual(metrics.gateway.avg_time_ms, 1.5)
        self.assertEqual(metrics.gateway.peak_concurrent, 2)

    def test_old_metrics_shape_rejected(self):
        old = {"tasks_total": 5, "tasks_completed": 3, "cpu_usage": 0.5}
        with self.assertRaises(InvalidResponseError):
            _client_with(old).metrics()


if __name__ == "__main__":
    unittest.main()
