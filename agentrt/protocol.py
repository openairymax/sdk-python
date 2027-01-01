# SPDX-FileCopyrightText: 2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0
"""
AgentRT Python SDK — Protocol Client Module

提供多协议客户端支持，允许通过统一接口与不同协议后端交互：
- JSON-RPC 2.0 (默认)
- MCP (Model Context Protocol) v1.0
- A2A (Agent-to-Agent) v0.3
- OpenAI API 兼容

@since 0.1.0
"""

from __future__ import annotations

from urllib.parse import quote

import codecs
import json
import logging
import os
import time
import asyncio
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

logger = logging.getLogger(__name__)


class ProtocolType(IntEnum):
    """Supported protocol types for AgentRT communication."""
    JSONRPC = 0
    MCP = 1
    A2A = 2
    OPENAI = 3
    AUTO_DETECT = 99


PROTOCOL_NAMES = {
    ProtocolType.JSONRPC: "jsonrpc",
    ProtocolType.MCP: "mcp",
    ProtocolType.A2A: "a2a",
    ProtocolType.OPENAI: "openai",
    ProtocolType.AUTO_DETECT: "auto",
}


@dataclass
class ProtocolConfig:
    """Configuration for a protocol client."""
    protocol_type: ProtocolType = ProtocolType.JSONRPC
    endpoint: str = field(default_factory=lambda: os.environ.get("AGENTRT_ENDPOINT", "http://127.0.0.1:2027"))
    api_key: Optional[str] = None
    timeout: int = 30
    retry_count: int = 3
    retry_delay: float = 1.0
    enable_streaming: bool = False
    headers: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "ProtocolConfig":
        """Create configuration from environment variables."""
        import os
        return cls(
            endpoint=os.getenv("AGENTRT_ENDPOINT", cls.endpoint),
            api_key=os.getenv("AGENTRT_API_KEY", cls.api_key),
            timeout=int(os.getenv("AGENTRT_TIMEOUT", str(cls.timeout))),
        )


@dataclass
class ProtocolDetectionResult:
    """Result of automatic protocol detection."""
    detected_type: ProtocolType
    type_name: str
    confidence: float
    is_streaming: bool
    has_binary_payload: bool


@dataclass
class ConnectionTestResult:
    """Result of a connection test to a protocol endpoint."""
    protocol: str
    status: str
    status_code: Optional[int] = None
    latency_ms: Optional[float] = None
    error: Optional[str] = None


class ProtocolClient:
    """
    Unified multi-protocol client for AgentRT.

    Provides a single interface for communicating via JSON-RPC, MCP, A2A,
    or OpenAI-compatible endpoints. Automatically handles message format
    transformation between protocols.

    Usage::

        client = ProtocolClient(ProtocolConfig(protocol_type=ProtocolType.AUTO_DETECT))
        result = await client.send_request(
            "tool.execute_tool", {"tool_id": "echo", "params": {}}
        )
    """

    def __init__(self, config: Optional[ProtocolConfig] = None):
        self._config = config or ProtocolConfig()
        self._session = None
        self._stats = {"requests_sent": 0, "transformations": 0}

    @property
    def config(self) -> ProtocolConfig:
        return self._config

    async def detect_protocol(self) -> ProtocolDetectionResult:
        """
        Auto-detect the appropriate protocol by querying the gateway.

        网关只提供 JSON-RPC 2.0（POST /）与 SSE（/api/v1/agent/run/stream），
        没有协议注册表端点；以 GET /health 可达性作为唯一判据。

        Returns:
            ProtocolDetectionResult with detected type and confidence score.
        """
        import aiohttp

        try:
            async with aiohttp.ClientSession() as session:
                url = f"{self._config.endpoint}/health"
                async with session.get(
                    url, headers=self._build_headers(),
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status >= 400:
                        return _undetected_result()
                    return ProtocolDetectionResult(
                        detected_type=ProtocolType.JSONRPC,
                        type_name=PROTOCOL_NAMES[ProtocolType.JSONRPC],
                        confidence=100.0,
                        is_streaming=True,
                        has_binary_payload=False,
                    )
        except Exception as e:
            logger.warning(f"Protocol detection failed: {e}")
            return _undetected_result()

    async def send_request(self, method: str,
                           params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send a unified request through the configured protocol.

        Args:
            method: The RPC method name (e.g., "tool.execute_tool")
            params: Method parameters as a dictionary

        Returns:
            Parsed JSON response as a dictionary

        Raises:
            SessionError: On network/protocol errors
            AgentOSError: On server-side errors
        """
        import aiohttp
        from .session import SessionError

        params = params or {}
        self._stats["requests_sent"] += 1

        payload = self._build_request_payload(method, params)
        url_path = self._get_url_path()

        url = f"{self._config.endpoint}{url_path}"
        headers = self._build_headers()

        last_error = None
        delay = self._config.retry_delay

        for attempt in range(self._config.retry_count + 1):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        url,
                        data=json.dumps(payload),
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=self._config.timeout),
                    ) as resp:

                        body = await resp.text()
                        if resp.status >= 400:
                            raise SessionError(
                                f"Protocol HTTP {resp.status}: {body[:200]}"
                            )

                        response_data = json.loads(body) if body else {}

                        if self._config.protocol_type not in (ProtocolType.JSONRPC, ProtocolType.AUTO_DETECT):
                            self._stats["transformations"] += 1

                        return response_data

            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_error = e
                if attempt < self._config.retry_count:
                    await asyncio.sleep(delay)
                    delay *= 2

        raise SessionError(f"All retries exhausted: {last_error}")

    async def stream_request(self, method: str,
                             params: Optional[Dict[str, Any]] = None,
                             on_chunk: Callable[[bytes], Awaitable[None]] = None) -> None:
        """
        Send a streaming request and deliver chunks via callback.

        网关唯一流式入口是 POST /api/v1/agent/run/stream，请求体为
        {"method": "...", "params": {...}}，响应为逐帧 SSE（data: <json>）。
        """
        import aiohttp
        from .exceptions import AgentOSError, CODE_NOT_SUPPORTED

        if not self._config.enable_streaming:
            result = await self.send_request(method, params)
            if on_chunk:
                await on_chunk(json.dumps(result).encode())
            return

        if self._config.protocol_type != ProtocolType.JSONRPC:
            raise AgentOSError("网关仅提供 JSON-RPC SSE 流", error_code=CODE_NOT_SUPPORTED)

        stream_method = _map_stream_method(method)
        if stream_method is None:
            raise AgentOSError(
                f"网关不支持流式方法 {method}（仅 agent.run / task.submit）",
                error_code=CODE_NOT_SUPPORTED,
            )

        url = f"{self._config.endpoint}/api/v1/agent/run/stream"
        headers = self._build_headers()
        headers["Accept"] = "text/event-stream"
        body = {"method": stream_method, "params": params or {}}

        async with aiohttp.ClientSession() as session:
            async with session.post(
                url, data=json.dumps(body), headers=headers,
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=self._config.timeout
                ),
            ) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise AgentOSError(f"SSE HTTP {resp.status}: {text[:200]}")
                decoder = _SseIncrementalDecoder()
                async for chunk in resp.content:
                    for payload in decoder.feed(chunk):
                        if on_chunk:
                            await on_chunk(payload.encode("utf-8"))
                for payload in decoder.flush():
                    if on_chunk:
                        await on_chunk(payload.encode("utf-8"))

    async def list_protocols(self) -> List[str]:
        """Query available protocols from the gateway（仅实现 JSON-RPC 2.0）。"""
        return [PROTOCOL_NAMES[ProtocolType.JSONRPC]]

    async def test_connection(self, protocol_name: str) -> ConnectionTestResult:
        """
        Test connectivity to a specific protocol endpoint.

        只有 JSON-RPC 可被探测（GET /health）；其余协议名直接标记为不支持。
        """
        import aiohttp

        if protocol_name not in ("jsonrpc", "gateway"):
            return ConnectionTestResult(
                protocol=protocol_name,
                status="unsupported",
                error="网关仅提供 JSON-RPC 2.0",
            )

        url = f"{self._config.endpoint}/health"
        start = time.monotonic()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=self._build_headers(),
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    latency = (time.monotonic() - start) * 1000
                    return ConnectionTestResult(
                        protocol=protocol_name,
                        status="ok" if resp.status < 400 else "error",
                        status_code=resp.status,
                        latency_ms=round(latency, 2),
                    )
        except Exception as e:
            latency = (time.monotonic() - start) * 1000
            return ConnectionTestResult(
                protocol=protocol_name,
                status="error",
                latency_ms=round(latency, 2),
                error=str(e),
            )

    async def get_capabilities(self, protocol_name: str) -> Dict[str, Any]:
        """Get capabilities of a specific protocol adapter."""
        from .exceptions import AgentOSError, CODE_NOT_SUPPORTED

        if protocol_name not in ("jsonrpc", "gateway"):
            raise AgentOSError(
                f"网关未提供 {protocol_name} 协议适配",
                error_code=CODE_NOT_SUPPORTED,
            )
        return {
            "name": PROTOCOL_NAMES[ProtocolType.JSONRPC],
            "version": "2.0",
            "supportedMethods": [
                "sched.schedule_task", "sched.get_task", "sched.cancel",
                "sched.get_stats", "mem.write", "mem.get", "mem.search",
                "mem.recent", "mem.delete", "mem.count", "mem.evolve",
                "mem.get_stats", "tool.list_tools", "tool.get_tool",
                "tool.execute_tool", "tool.register", "agent.run",
                "agent.cancel", "agent.turns",
            ],
            "features": ["json-rpc-over-http", "sse-stream"],
            "streamingSupported": True,
            "authenticationRequired": False,
        }

    def get_stats(self) -> Dict[str, int]:
        """Return internal statistics about this client instance."""
        return dict(self._stats)

    # ==========================================================================
    # Internal helpers
    # ==========================================================================

    def _build_headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **self._config.headers,
        }
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        return headers

    def _get_url_path(self) -> str:
        """JSON-RPC 唯一入口是 POST /；OpenAI/MCP/A2A 路由在网关上不存在。"""
        from .exceptions import AgentOSError, CODE_NOT_SUPPORTED

        if self._config.protocol_type in (
            ProtocolType.OPENAI, ProtocolType.MCP, ProtocolType.A2A
        ):
            raise AgentOSError(
                f"网关未提供 {PROTOCOL_NAMES.get(self._config.protocol_type, '')} 适配路由，仅支持 JSON-RPC 2.0",
                error_code=CODE_NOT_SUPPORTED,
            )
        return "/"

    def _build_request_payload(self, method: str,
                               params: Dict[str, Any]) -> Dict[str, Any]:

        if self._config.protocol_type == ProtocolType.OPENAI:
            local_params = dict(params)
            messages = local_params.pop("messages", [])
            return {
                "model": local_params.pop("model", "gpt-4o"),
                "messages": messages,
                "temperature": local_params.pop("temperature", 0.7),
                "max_tokens": local_params.pop("max_tokens", 2048),
                "stream": self._config.enable_streaming,
            }

        elif self._config.protocol_type == ProtocolType.MCP:
            mcp_method = method.split(".")[-1] if "." in method else method
            return {
                "protocol": "mcp",
                "version": "1.0",
                "method": mcp_method,
                "params": params,
            }

        elif self._config.protocol_type == ProtocolType.A2A:
            mapping = {"agent.list": "agent/discover", "task.create": "task/delegate"}
            a2a_method = mapping.get(method, method)
            return {
                "protocol": "a2a",
                "version": "0.3",
                "method": a2a_method,
                "params": params,
            }

        return {
            "jsonrpc": "2.0",
            "id": f"req_{int(time.time() * 1000)}_{id(params)}",
            "method": method,
            "params": params,
        }


def _undetected_result() -> ProtocolDetectionResult:
    return ProtocolDetectionResult(
        detected_type=ProtocolType.JSONRPC,
        type_name=PROTOCOL_NAMES[ProtocolType.JSONRPC],
        confidence=0.0,
        is_streaming=False,
        has_binary_payload=False,
    )


def _map_stream_method(method: str) -> Optional[str]:
    mapping = {
        "agent.run": "agent.run_stream",
        "agent.run_stream": "agent.run_stream",
        "task.submit": "task.submit_stream",
        "task.submit_stream": "task.submit_stream",
    }
    return mapping.get(method)


def _sse_frame_data(frame: str) -> Optional[str]:
    """从单帧 SSE 文本中取出 data 行载荷（无 data 行的帧返回 None）。"""
    data_lines = []
    for line in frame.split("\n"):
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if not data_lines:
        return None
    return "\n".join(data_lines)


class _SseIncrementalDecoder:
    """跨网络分块保持 UTF-8 字符完整，并切分完整 SSE 帧。"""

    __slots__ = ("_decoder", "_pending")

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""

    def feed(self, chunk: bytes) -> List[str]:
        self._pending += self._decoder.decode(chunk)
        payloads: List[str] = []
        while "\n\n" in self._pending:
            frame, self._pending = self._pending.split("\n\n", 1)
            payload = _sse_frame_data(frame)
            if payload is not None:
                payloads.append(payload)
        return payloads

    def flush(self) -> List[str]:
        self._pending += self._decoder.decode(b"", final=True)
        if not self._pending.strip():
            self._pending = ""
            return []
        frame, self._pending = self._pending, ""
        payload = _sse_frame_data(frame)
        return [payload] if payload is not None else []
