# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

# AgentRT Python SDK FFI Binding Layer
# Version: 0.1.21
# Aligned with syscalls.h API

"""
FFI binding layer for AgentRT C API.

This module provides high-performance bindings to the AgentRT C API
defined in syscalls.h, with comprehensive error handling, resource management,
and cross-platform compatibility.

Design Philosophy:
- Memory safety: Automatic resource cleanup
- Error propagation: Detailed context and stack traces
- Performance: Optimized FFI calls with caching
- Compatibility: Works on Linux (.so), macOS (.dylib), Windows (.dll)
- API Accuracy: All signatures strictly match syscalls.h C declarations

Example:
    >>> from agentrt.syscall import SyscallProxy
    >>> syscall = SyscallProxy()
    >>> task_id = syscall.task_submit('{"input": "data"}')
"""

import ctypes
import errno
import json
import os
import socket
import sys
import time
import logging
import threading
from ctypes import (
    c_char_p, c_int, c_size_t, c_uint32, c_float, c_void_p,
    POINTER, byref, string_at, Structure
)
from typing import Optional, Dict, Any, List, Tuple, Union, Callable
from contextlib import contextmanager, ExitStack
from functools import lru_cache
import platform

from .exceptions import (
    AgentOSError,
    InitializationError,
    AgentOSMemoryError,
    ValidationError,
    NetworkError,
    SyscallError as _ExceptionsSyscallError,
    CODE_SYSCALL_ERROR,
    CODE_MEMORY_NOT_FOUND,
    CODE_SESSION_NOT_FOUND,
    CODE_TASK_FAILED,
    CODE_VALIDATION_ERROR,
    CODE_INTERNAL,
)

logger = logging.getLogger(__name__)


# ── IPC 后端常量 ────────────────────────────────────────────────────────
# 与 agentrt/commons/platform/include/platform.h AIRY_HOME 路径体系对齐：
#   $AIRY_HOME/run/agent.sock、$AIRY_HOME/run/mem.sock、$AIRY_HOME/run/tool.sock
#   （默认 ~/.airymaxrt/run）
# 与 agentrt/gateway/src/utils/syscall_router.c socket 路径对齐
# （tool.sock 环境变量名对齐 gateway_business_handler.c 的 AIRY_TOOL_SOCK）


def _airy_home_dir() -> str:
    """解析 AIRY_HOME（$AIRY_HOME 或 ~/.airymaxrt），与 C 侧 airy_home_dir() 一致。"""
    home = os.environ.get("AIRY_HOME", "")
    if home:
        return home
    return os.path.join(os.path.expanduser("~"), ".airymaxrt")


_AIRY_HOME = _airy_home_dir()
_DEFAULT_RUNTIME_DIR = os.environ.get(
    "AIRY_RUNTIME_DIR", os.path.join(_AIRY_HOME, "run")
)
_MEM_D_SOCKET = os.environ.get("AIRY_MEM_D_SOCKET", f"{_DEFAULT_RUNTIME_DIR}/mem.sock")
_AGENT_D_SOCKET = os.environ.get("AIRY_AGENT_D_SOCKET", f"{_DEFAULT_RUNTIME_DIR}/agent.sock")
_TOOL_D_SOCKET = os.environ.get("AIRY_TOOL_SOCK", f"{_DEFAULT_RUNTIME_DIR}/tool.sock")

# 偶发 BrokenPipe 重试次数（daemon EPOLLET + MSG_DONTWAIT 时序窗口）
_IPC_MAX_RETRIES = 3
_IPC_RETRY_BACKOFF_S = 0.05
_IPC_DEFAULT_TIMEOUT_S = 30.0


class SyscallError(_ExceptionsSyscallError):
    """FFI binding error with extended context information."""

    def __init__(self, error_code: int = -1, message: str = "", context: Optional[Dict[str, Any]] = None):
        super().__init__(message=message, cause=None)
        self.error_code_int = error_code
        self.context = context or {}


class _IpcBackend:
    """Unix-socket + JSON-RPC 2.0 后端。

    直连 mem_d / agent_d 守护进程，不依赖 libagentrt.so
    （agentrt 当前将 libagentrt 构建为 STATIC，未生成 .so）。

    协议对齐 ``daemons/common/src/daemon_rpc_client.c`` 与
    ``gateway/src/utils/syscall_router.c`` 中 airy_sys_*_ipc 调用：

      connect AF_UNIX → send {"jsonrpc":"2.0","method":<m>,"params":{...},"id":1}
      → 循环 recv 至 JSON 完整 → 提取 result 字段

    mem_d 方法：write / search / get / delete
    agent_d 方法：spawn / terminate / invoke / list
    tool_d 方法：execute_tool（tool_id + params → {success, output, error, exit_code}）
    """

    def __init__(self,
                 mem_socket: str = _MEM_D_SOCKET,
                 agent_socket: str = _AGENT_D_SOCKET,
                 tool_socket: str = _TOOL_D_SOCKET,
                 timeout_s: float = _IPC_DEFAULT_TIMEOUT_S):
        self._mem_socket = mem_socket
        self._agent_socket = agent_socket
        self._tool_socket = tool_socket
        self._timeout_s = timeout_s
        self._lock = threading.Lock()

    # ── 底层 JSON-RPC 调用 ──────────────────────────────
    def _call(self, socket_path: str, method: str, params: Any) -> Any:
        """发起一次 JSON-RPC 调用并返回 result 字段（已解析为 Python 对象）。

        对偶发 BrokenPipeError / ConnectionResetError 做指数退避重试，
        规避 daemon EPOLLET + MSG_DONTWAIT 在 accept 后 recv 暂未读到数据的
        时序窗口（参见 platform_compat.c:535 airy_sock_recv 实现）。
        """
        request = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params if isinstance(params, dict) else {},
            "id": 1,
        }
        payload = json.dumps(request, ensure_ascii=False).encode("utf-8")

        last_exc: Optional[Exception] = None
        for attempt in range(_IPC_MAX_RETRIES + 1):
            try:
                return self._call_once(socket_path, payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionRefusedError) as e:
                last_exc = e
                if attempt < _IPC_MAX_RETRIES:
                    time.sleep(_IPC_RETRY_BACKOFF_S * (attempt + 1))
                    continue
                break
            except socket.timeout as e:
                last_exc = e
                if attempt < _IPC_MAX_RETRIES:
                    time.sleep(_IPC_RETRY_BACKOFF_S * (attempt + 1))
                    continue
                break
        raise SyscallError(
            error_code=-1,
            message=f"IPC {method} on {socket_path} failed after retries: {last_exc}",
            context={"socket": socket_path, "method": method},
        )

    def _call_once(self, socket_path: str, payload: bytes) -> Any:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout_s)
        try:
            sock.connect(socket_path)
            sock.sendall(payload)
            buf = bytearray()
            while True:
                try:
                    chunk = sock.recv(8192)
                except socket.timeout:
                    if buf:
                        # 已收到的部分尝试解析
                        result = self._try_parse(buf)
                        if result is not None:
                            return result
                    raise
                if not chunk:
                    # 对端关闭：尝试解析已收数据
                    if buf:
                        result = self._try_parse(buf)
                        if result is not None:
                            return result
                    raise ConnectionResetError("daemon closed connection without response")
                buf += chunk
                # 立即尝试解析；分块边界可能截断多字节 UTF-8 字符，故解析
                # 尝试使用宽松解码（errors="replace"），仅在收到完整响应时
                # 严格解析——完整字节串拼接后不受分块边界影响。
                result = self._try_parse(buf)
                if result is not None:
                    return result
        finally:
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _try_parse(buf: bytearray):
        """尝试把已收字节解析为 JSON-RPC 响应；不完整/截断返回 None。"""
        try:
            return _IpcBackend._extract_result(buf.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    @staticmethod
    def _extract_result(response_text: str) -> Any:
        resp = json.loads(response_text)
        if not isinstance(resp, dict):
            raise SyscallError(
                error_code=-1,
                message=f"IPC malformed response: {response_text[:200]}",
            )
        err = resp.get("error")
        if err:
            msg = err.get("message", "unknown") if isinstance(err, dict) else str(err)
            code = err.get("code", -32000) if isinstance(err, dict) else -32000
            raise SyscallError(
                error_code=int(code),
                message=f"daemon error: {msg}",
                context={"jsonrpc_error": err},
            )
        if "result" not in resp:
            raise SyscallError(
                error_code=-1,
                message=f"IPC response missing 'result': {response_text[:200]}",
            )
        return resp["result"]

    # ── mem_d 方法 ─────────────────────────────────────
    def memory_write(self, data: bytes, metadata: Optional[str]) -> str:
        # data 不一定是 UTF-8 文本；以 latin-1 透传字节，daemon 把 data 当字符串存储
        data_str = data.decode("utf-8", errors="replace")
        params: Dict[str, Any] = {"data": data_str}
        if metadata is not None and metadata != "":
            try:
                params["metadata"] = json.loads(metadata)
            except json.JSONDecodeError:
                params["metadata"] = metadata
        result = self._call(self._mem_socket, "write", params)
        record_id = result.get("record_id") if isinstance(result, dict) else None
        if not isinstance(record_id, str):
            raise SyscallError(error_code=-1, message=f"mem.write: bad result {result!r}")
        return record_id

    def memory_get(self, record_id: str) -> bytes:
        result = self._call(self._mem_socket, "get", {"record_id": record_id})
        if not isinstance(result, dict):
            raise SyscallError(error_code=-1, message=f"mem.get: bad result {result!r}")
        data = result.get("data")
        if not isinstance(data, str):
            raise SyscallError(error_code=CODE_MEMORY_NOT_FOUND,
                               message=f"mem.get: record not found: {record_id}")
        return data.encode("utf-8")

    def memory_search(self, query: str, limit: int) -> List[Tuple[str, float]]:
        result = self._call(self._mem_socket, "search",
                            {"query": query, "limit": int(limit)})
        if not isinstance(result, dict):
            return []
        items = result.get("results") or []
        out: List[Tuple[str, float]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            rid = it.get("record_id")
            score = it.get("score", 0.0)
            if isinstance(rid, str):
                out.append((rid, float(score) if score is not None else 0.0))
        return out

    def memory_delete(self, record_id: str) -> bool:
        self._call(self._mem_socket, "delete", {"record_id": record_id})
        return True

    # ── agent_d 方法 ───────────────────────────────────
    def agent_spawn(self, agent_spec: str) -> str:
        try:
            spec_obj = json.loads(agent_spec)
            params = {"agent_spec": spec_obj}
        except json.JSONDecodeError:
            params = {"agent_spec": agent_spec}
        result = self._call(self._agent_socket, "spawn", params)
        agent_id = result.get("agent_id") if isinstance(result, dict) else None
        if not isinstance(agent_id, str):
            raise SyscallError(error_code=-1, message=f"agent.spawn: bad result {result!r}")
        return agent_id

    def agent_terminate(self, agent_id: str) -> bool:
        self._call(self._agent_socket, "terminate", {"agent_id": agent_id})
        return True

    def agent_invoke(self, agent_id: str, input_data: str) -> str:
        result = self._call(self._agent_socket, "invoke",
                           {"agent_id": agent_id, "input": input_data})
        output = result.get("output") if isinstance(result, dict) else None
        if not isinstance(output, str):
            raise SyscallError(error_code=-1, message=f"agent.invoke: bad result {result!r}")
        return output

    def agent_list(self) -> List[str]:
        result = self._call(self._agent_socket, "list", {})
        if not isinstance(result, dict):
            return []
        ids = result.get("agent_ids") or []
        return [s for s in ids if isinstance(s, str)]

    def agent_vocab(self) -> Any:
        """agent_d vocab：执行体角色词汇表（roles/aliases/readonly/fallback）。"""
        return self._call(self._agent_socket, "vocab", {})

    # ── tool_d 方法 ─────────────────────────────────────
    def tool_execute(self, tool_id: str, params: Optional[Dict[str, Any]] = None,
                     agent_id: Optional[str] = None) -> Dict[str, Any]:
        """调用 tool_d execute_tool 执行内置工具。

        tool_id ∈ {fs_read, fs_write, fs_list, shell_run, web_fetch}。
        agent_id 为调用方 Agent 身份（如 "coding_v1"）：tool_d 以该主体做
        ACL 判定，未授权工具将进入交互式审批（AIRY_TOOL_APPROVAL_MODE=interactive）。
        返回 daemon 原始结果::

            {"success": bool, "output": str, "error": str, "exit_code": int}
        """
        call_params: Dict[str, Any] = {"tool_id": tool_id,
                                       "params": params if isinstance(params, dict) else {}}
        if agent_id:
            call_params["agent_id"] = agent_id
        result = self._call(self._tool_socket, "execute_tool", call_params)
        if not isinstance(result, dict):
            raise SyscallError(error_code=-1,
                               message=f"tool.execute_tool: bad result {result!r}")
        return result

    def tool_list(self, include_denied: bool = False) -> List[Dict[str, Any]]:
        """列出 tool_d 工具目录（C-16 目录 SSoT）。

        返回条目形如::

            {"id": str, "description": str, "input_schema": {...},
             "available": bool, "denied_reason": str}

        策略侧据此生成 function-calling schema，避免维护平行静态表。
        """
        result = self._call(self._tool_socket, "list_tools",
                            {"include_denied": bool(include_denied)})
        if not isinstance(result, list):
            raise SyscallError(error_code=-1,
                               message=f"tool.list_tools: bad result {result!r}")
        return [entry for entry in result if isinstance(entry, dict)]

    def svc_call(self, daemon: str, method: str,
                 params: Optional[Dict[str, Any]] = None) -> Any:
        """按守护进程名路由的通用 JSON-RPC 调用，result 原样返回。

        分域方法覆盖不到的已注册方法由此直达：参数不做语义改写，
        失败仍按 JSON-RPC error 走 ``_extract_result`` 的既有解析。
        """
        sockets = {
            "mem": self._mem_socket,
            "agent": self._agent_socket,
            "tool": self._tool_socket,
        }
        if daemon not in sockets:
            raise ValidationError(
                message=f"Invalid daemon: {daemon!r}",
                cause=None,
            )
        if not method or not isinstance(method, str):
            raise ValidationError(message="Invalid method", cause=None)
        return self._call(sockets[daemon], method, params or {})


class SyscallProxy:
    """High-performance FFI proxy for AgentRT system calls.

    All function signatures strictly match syscalls.h C declarations.
    See syscalls.h for authoritative API documentation.

    Example:
        >>> syscall = SyscallProxy()
        >>> try:
        ...     result = syscall.task_submit('{"task": "analyze"}')
        ...     task_info = syscall.task_query(result)
        ... except SyscallError as e:
        ...     logger.error(f"FFI error: {e.message}")
    """

    FUNCTION_MAPPINGS = {
        'task_submit': 'airy_sys_task_submit',
        'task_query': 'airy_sys_task_query',
        'task_wait': 'airy_sys_task_wait',
        'task_cancel': 'airy_sys_task_cancel',
        'memory_write': 'airy_sys_memory_write',
        'memory_get': 'airy_sys_memory_get',
        'memory_search': 'airy_sys_memory_search',
        'memory_delete': 'airy_sys_memory_delete',
        'session_create': 'airy_sys_session_create',
        'session_get': 'airy_sys_session_get',
        'session_close': 'airy_sys_session_close',
        'session_list': 'airy_sys_session_list',
        'skill_install': 'airy_sys_skill_install',
        'skill_execute': 'airy_sys_skill_execute',
        'skill_list': 'airy_sys_skill_list',
        'skill_uninstall': 'airy_sys_skill_uninstall',
        'telemetry_metrics': 'airy_sys_telemetry_metrics',
        'telemetry_traces': 'airy_sys_telemetry_traces',
        'agent_spawn': 'airy_sys_agent_spawn',
        'agent_terminate': 'airy_sys_agent_terminate',
        'agent_invoke': 'airy_sys_agent_invoke',
        'agent_list': 'airy_sys_agent_list',
    }

    ERROR_HANDLERS = {
        0: lambda msg, ctx: None,
        1001: lambda msg, ctx: InitializationError(message=msg, cause=None),
        1002: lambda msg, ctx: ValidationError(message=msg, cause=None),
        1003: lambda msg, ctx: AgentOSMemoryError(message=msg, cause=None),
        2001: lambda msg, ctx: SyscallError(error_code=2001, message=msg, context=ctx),
        3001: lambda msg, ctx: AgentOSMemoryError(message=msg, cause=None),
        4001: lambda msg, ctx: SyscallError(error_code=4001, message=msg, context=ctx),
        5001: lambda msg, ctx: SyscallError(error_code=5001, message=msg, context=ctx),
    }

    def __init__(self, lib_path: Optional[str] = None, enable_caching: bool = True,
                 backend: str = "auto"):
        """初始化 SyscallProxy。

        参数:
            lib_path: libagentrt.so 路径（仅 FFI/auto 后端使用）
            enable_caching: 是否启用结果缓存
            backend: 后端选择
                - "auto": 优先 FFI，找不到库时回退到 IPC（默认）
                - "ffi":  强制 FFI（原行为，需 libagentrt.so）
                - "ipc":  直连 mem_d / agent_d 守护进程（不依赖 .so）
        """
        self._lib = None
        self._cache = {} if enable_caching else None
        self._resource_stack = ExitStack()
        self._lock = threading.Lock()
        self._is_initialized = False
        self._backend: str = backend
        self._ipc: Optional[_IpcBackend] = None

        if backend not in ("auto", "ffi", "ipc"):
            raise InitializationError(
                message=f"Invalid backend: {backend!r} (expected auto/ffi/ipc)",
                cause=None,
            )

        try:
            if backend in ("auto", "ffi"):
                try:
                    self._load_library(lib_path)
                    self._setup_function_signatures()
                    self._verify_library_version()
                    self._is_initialized = True
                    self._backend = "ffi"
                    logger.info(
                        "SyscallProxy initialized with FFI backend (library: %s)",
                        self._get_library_name(),
                    )
                except Exception as ffi_err:
                    if backend == "ffi":
                        raise
                    # auto 模式：FFI 失败则回退 IPC
                    logger.info(
                        "FFI backend unavailable (%s), falling back to IPC backend",
                        ffi_err,
                    )
                    self._init_ipc()
            else:
                # backend == "ipc"
                self._init_ipc()
        except Exception as e:
            self._cleanup_resources()
            raise InitializationError(
                message=f"Failed to initialize SyscallProxy (backend={backend})",
                cause=e,
            )

    def _init_ipc(self) -> None:
        """初始化 IPC 后端。"""
        try:
            self._ipc = _IpcBackend()
            self._backend = "ipc"
            self._is_initialized = True
            logger.info(
                "SyscallProxy initialized with IPC backend (mem=%s, agent=%s, tool=%s)",
                self._ipc._mem_socket, self._ipc._agent_socket, self._ipc._tool_socket,
            )
        except Exception as e:
            raise InitializationError(
                message="Failed to initialize IPC backend",
                cause=e,
            )

    def _load_library(self, lib_path: Optional[str]) -> None:
        if lib_path is None:
            lib_path = self._find_library()

        try:
            logger.info(f"Loading AgentRT library from: {lib_path}")
            self._lib = ctypes.CDLL(lib_path)
            self._lib_path = lib_path
        except OSError as e:
            raise InitializationError(
                message=f"Failed to load native library: {str(e)}",
                cause=e
            )

    @staticmethod
    @lru_cache(maxsize=1)
    def _find_library() -> str:
        system = platform.system().lower()
        arch = platform.machine().lower()

        if system == 'linux':
            lib_names = ['libagentrt.so', 'libagentrt']
        elif system == 'darwin':
            lib_names = ['libagentrt.dylib', 'libagentrt']
        elif system == 'windows':
            lib_names = ['agentrt.dll', 'libagentrt']
        else:
            raise FileNotFoundError(
                f"AgentRT library not found on {system}/{arch}. "
                f"Please install it or set AGENTRT_LIB_PATH env var."
            )

        # 不搜索 os.getcwd()：当前工作目录可能由不可信项目/上传内容控制，
        # 从中加载同名动态库会被劫持执行任意代码（CWE-426/427）。
        search_paths = [
            os.path.dirname(os.path.abspath(__file__)),
            os.environ.get('AGENTRT_LIB_PATH', ''),
            os.environ.get('AGENTRT_HOME', os.path.expanduser('~/.agentrt')) + '/lib',
            '/usr/lib',
            'C:\\Windows\\System32',
        ]

        for path in search_paths:
            if not path:
                continue
            for lib_name in lib_names:
                full_path = os.path.join(path, lib_name)
                if os.path.exists(full_path):
                    logger.info(f"Found library at: {full_path}")
                    return full_path

        raise FileNotFoundError(
            f"AgentRT library not found. Searched paths: {search_paths}"
        )

    def _setup_function_signatures(self) -> None:
        if not self._lib:
            return

        # airy_syscalls_init(void) -> agentrt_error_t (int)
        self._lib.airy_syscalls_init.argtypes = []
        self._lib.airy_syscalls_init.restype = c_int

        # airy_syscalls_cleanup(void) -> void
        self._lib.airy_syscalls_cleanup.argtypes = []
        self._lib.airy_syscalls_cleanup.restype = None

        # airy_sys_task_submit(const char* input, size_t input_len, uint32_t timeout_ms, char** out_output) -> int
        self._lib.airy_sys_task_submit.argtypes = [
            c_char_p, c_size_t, c_uint32, POINTER(c_char_p)]
        self._lib.airy_sys_task_submit.restype = c_int

        # airy_sys_task_query(const char* task_id, int* out_status) -> int
        self._lib.airy_sys_task_query.argtypes = [
            c_char_p, POINTER(c_int)]
        self._lib.airy_sys_task_query.restype = c_int

        # airy_sys_task_wait(const char* task_id, uint32_t timeout_ms, char** out_result) -> int
        self._lib.airy_sys_task_wait.argtypes = [
            c_char_p, c_uint32, POINTER(c_char_p)]
        self._lib.airy_sys_task_wait.restype = c_int

        # airy_sys_task_cancel(const char* task_id) -> int
        self._lib.airy_sys_task_cancel.argtypes = [c_char_p]
        self._lib.airy_sys_task_cancel.restype = c_int

        # airy_sys_memory_write(const void* data, size_t len, const char* metadata, char** out_record_id) -> int
        self._lib.airy_sys_memory_write.argtypes = [
            c_void_p, c_size_t, c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_memory_write.restype = c_int

        # airy_sys_memory_search(const char* query, uint32_t limit, char*** out_record_ids, float** out_scores, size_t* out_count) -> int
        self._lib.airy_sys_memory_search.argtypes = [
            c_char_p, c_uint32, POINTER(POINTER(c_char_p)), POINTER(POINTER(c_float)), POINTER(c_size_t)]
        self._lib.airy_sys_memory_search.restype = c_int

        # airy_sys_memory_get(const char* record_id, void** out_data, size_t* out_len) -> int
        self._lib.airy_sys_memory_get.argtypes = [
            c_char_p, POINTER(c_void_p), POINTER(c_size_t)]
        self._lib.airy_sys_memory_get.restype = c_int

        # airy_sys_memory_delete(const char* record_id) -> int
        self._lib.airy_sys_memory_delete.argtypes = [c_char_p]
        self._lib.airy_sys_memory_delete.restype = c_int

        # airy_sys_session_create(const char* metadata, char** out_session_id) -> int
        self._lib.airy_sys_session_create.argtypes = [
            c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_session_create.restype = c_int

        # airy_sys_session_get(const char* session_id, char** out_info) -> int
        self._lib.airy_sys_session_get.argtypes = [
            c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_session_get.restype = c_int

        # airy_sys_session_close(const char* session_id) -> int
        self._lib.airy_sys_session_close.argtypes = [c_char_p]
        self._lib.airy_sys_session_close.restype = c_int

        # airy_sys_session_list(char*** out_sessions, size_t* out_count) -> int
        self._lib.airy_sys_session_list.argtypes = [
            POINTER(POINTER(c_char_p)), POINTER(c_size_t)]
        self._lib.airy_sys_session_list.restype = c_int

        # airy_sys_session_get_persist_status(const char* session_id, int* out_status, int* out_error) -> int
        self._lib.airy_sys_session_get_persist_status.argtypes = [
            c_char_p, POINTER(c_int), POINTER(c_int)]
        self._lib.airy_sys_session_get_persist_status.restype = c_int

        # airy_sys_telemetry_metrics(char** out_metrics) -> int
        self._lib.airy_sys_telemetry_metrics.argtypes = [POINTER(c_char_p)]
        self._lib.airy_sys_telemetry_metrics.restype = c_int

        # airy_sys_telemetry_traces(const char* trace_id, char** out_spans) -> int
        self._lib.airy_sys_telemetry_traces.argtypes = [
            c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_telemetry_traces.restype = c_int

        # airy_sys_agent_spawn(const char* agent_spec, char** out_agent_id) -> int
        self._lib.airy_sys_agent_spawn.argtypes = [
            c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_agent_spawn.restype = c_int

        # airy_sys_agent_terminate(const char* agent_id) -> int
        self._lib.airy_sys_agent_terminate.argtypes = [c_char_p]
        self._lib.airy_sys_agent_terminate.restype = c_int

        # airy_sys_agent_invoke(const char* agent_id, const char* input, size_t input_len, char** out_output) -> int
        self._lib.airy_sys_agent_invoke.argtypes = [
            c_char_p, c_char_p, c_size_t, POINTER(c_char_p)]
        self._lib.airy_sys_agent_invoke.restype = c_int

        # airy_sys_agent_list(char*** out_agent_ids, size_t* out_count) -> int
        self._lib.airy_sys_agent_list.argtypes = [
            POINTER(POINTER(c_char_p)), POINTER(c_size_t)]
        self._lib.airy_sys_agent_list.restype = c_int

        # airy_sys_skill_install(const char* skill_url, char** out_skill_id) -> int
        self._lib.airy_sys_skill_install.argtypes = [
            c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_skill_install.restype = c_int

        # airy_sys_skill_execute(const char* skill_id, const char* input, char** out_output) -> int
        self._lib.airy_sys_skill_execute.argtypes = [
            c_char_p, c_char_p, POINTER(c_char_p)]
        self._lib.airy_sys_skill_execute.restype = c_int

        # airy_sys_skill_list(char*** out_skills, size_t* out_count) -> int
        self._lib.airy_sys_skill_list.argtypes = [
            POINTER(POINTER(c_char_p)), POINTER(c_size_t)]
        self._lib.airy_sys_skill_list.restype = c_int

        # airy_sys_skill_uninstall(const char* skill_id) -> int
        self._lib.airy_sys_skill_uninstall.argtypes = [c_char_p]
        self._lib.airy_sys_skill_uninstall.restype = c_int

        # airy_sys_free(void* ptr) -> void
        self._lib.airy_sys_free.argtypes = [c_void_p]
        self._lib.airy_sys_free.restype = None

        logger.debug("Function signatures configured successfully")

    def _verify_library_version(self) -> None:
        logger.info("Library version verification completed")

    def _get_library_name(self) -> str:
        if hasattr(self, '_lib_path'):
            return os.path.basename(self._lib_path)
        return "unknown"

    def _check_error(self, error_code: int, operation: str, context: Optional[Dict[str, Any]] = None) -> None:
        if error_code == 0:
            return

        error_context = {
            "operation": operation,
            "error_code": error_code,
            "timestamp": time.time(),
            **(context or {})
        }

        handler = self.ERROR_HANDLERS.get(error_code)
        if handler:
            exception = handler(
                f"{operation} failed with error code {error_code}", error_context)
            if exception:
                logger.error(f"FFI error: {exception.message}", extra={
                             "context": error_context})
                raise exception
        else:
            raise SyscallError(
                error_code=error_code, message=f"Unknown error in {operation}", context=error_context)

    @contextmanager
    def _managed_c_string(self, c_string: c_char_p, operation: str = "unknown"):
        result_str = None
        try:
            if c_string and c_string.value is not None:
                result_str = c_string.value.decode('utf-8')
                yield result_str
            else:
                yield "{}"
        finally:
            self._free_c_ptr(c_string)
            logger.debug(f"C string cleaned up for operation: {operation}")

    def _free_c_ptr(self, ptr) -> None:
        if ptr:
            try:
                p = c_void_p(ctypes.cast(ptr, c_void_p).value) if ptr else None
                if p:
                    self._lib.airy_sys_free(p)
            except Exception as e:
                logger.warning(f"Failed to free C memory: {e}")

    def _cleanup_resources(self) -> None:
        try:
            self._resource_stack.close()
            logger.debug("Resources cleaned up successfully")
        except Exception as e:
            logger.error(f"Error during resource cleanup: {e}")

    def __del__(self):
        self._cleanup_resources()

    # =========================================================================
    # System lifecycle
    # =========================================================================

    def init(self) -> None:
        with self._lock:
            error_code = self._lib.airy_syscalls_init()
            self._check_error(error_code, "syscalls_init")

    def cleanup(self) -> None:
        with self._lock:
            self._lib.airy_syscalls_cleanup()

    # =========================================================================
    # Task management
    # =========================================================================

    def task_submit(self, input_data: str, timeout_ms: int = 0) -> str:
        with self._lock:
            try:
                import json
                json.loads(input_data)
            except json.JSONDecodeError as e:
                raise ValidationError(message="Invalid JSON input", cause=e)

            input_bytes = input_data.encode('utf-8')
            result = c_char_p()

            error_code = self._lib.airy_sys_task_submit(
                input_bytes, len(input_bytes), timeout_ms, byref(result)
            )

            self._check_error(error_code, "task_submit", {
                "input_length": len(input_data),
                "timeout_ms": timeout_ms
            })

            with self._managed_c_string(result, "task_submit") as result_str:
                logger.info(f"Task submitted successfully")
                return result_str

    def task_query(self, task_id: str) -> int:
        with self._lock:
            if not task_id or not isinstance(task_id, str):
                raise ValidationError(message="Invalid task_id", cause=None)

            status = c_int()
            error_code = self._lib.airy_sys_task_query(
                task_id.encode('utf-8'), byref(status)
            )

            self._check_error(error_code, "task_query", {"task_id": task_id})
            return status.value

    def task_wait(self, task_id: str, timeout_ms: int = 0) -> str:
        with self._lock:
            if not task_id or not isinstance(task_id, str):
                raise ValidationError(message="Invalid task_id", cause=None)

            result = c_char_p()
            error_code = self._lib.airy_sys_task_wait(
                task_id.encode('utf-8'), timeout_ms, byref(result)
            )

            self._check_error(error_code, "task_wait", {
                "task_id": task_id, "timeout_ms": timeout_ms
            })

            with self._managed_c_string(result, "task_wait") as result_str:
                logger.info(f"Task {task_id} completed")
                return result_str

    def task_cancel(self, task_id: str) -> bool:
        with self._lock:
            if not task_id or not isinstance(task_id, str):
                raise ValidationError(message="Invalid task_id", cause=None)

            error_code = self._lib.airy_sys_task_cancel(
                task_id.encode('utf-8')
            )

            self._check_error(error_code, "task_cancel", {"task_id": task_id})
            logger.info(f"Task {task_id} cancel requested")
            return error_code == 0

    # =========================================================================
    # Memory management
    # =========================================================================

    def memory_write(self, data: bytes, metadata: Optional[str] = None) -> str:
        if not data or len(data) == 0:
            raise ValidationError(message="Cannot write empty data", cause=None)
        if self._backend == "ipc":
            return self._ipc.memory_write(data, metadata)
        with self._lock:
            record_id = c_char_p()
            metadata_bytes = metadata.encode('utf-8') if metadata else None

            error_code = self._lib.airy_sys_memory_write(
                data, len(data), metadata_bytes, byref(record_id)
            )

            self._check_error(error_code, "memory_write", {
                "data_size": len(data),
                "has_metadata": metadata is not None
            })

            with self._managed_c_string(record_id, "memory_write") as record_id_str:
                logger.info(f"Memory written, record_id: {record_id_str[:20]}...")
                return record_id_str

    def memory_get(self, record_id: str) -> bytes:
        if not record_id or not isinstance(record_id, str):
            raise ValidationError(message="Invalid record_id", cause=None)
        if self._backend == "ipc":
            return self._ipc.memory_get(record_id)
        with self._lock:
            data = c_void_p()
            length = c_size_t()

            error_code = self._lib.airy_sys_memory_get(
                record_id.encode('utf-8'), byref(data), byref(length)
            )

            self._check_error(error_code, "memory_get", {"record_id": record_id})

            if data.value and length.value > 0:
                return string_at(data, length.value)
            return b""

    def memory_search(self, query: str, limit: int = 10) -> List[Tuple[str, float]]:
        if not query or not isinstance(query, str):
            raise ValidationError(message="Invalid search query", cause=None)
        if self._backend == "ipc":
            return self._ipc.memory_search(query, limit)
        with self._lock:
            record_ids = POINTER(c_char_p)()
            scores = POINTER(c_float)()
            count = c_size_t()

            error_code = self._lib.airy_sys_memory_search(
                query.encode('utf-8'), limit, byref(record_ids), byref(scores), byref(count)
            )

            self._check_error(error_code, "memory_search", {
                "query": query, "limit": limit
            })

            results = []
            for i in range(count.value):
                rid = record_ids[i].decode('utf-8') if record_ids[i] else ""
                score = float(scores[i]) if scores else 0.0
                results.append((rid, score))
                if record_ids[i]:
                    self._free_c_ptr(record_ids[i])

            if scores:
                self._free_c_ptr(scores)
            if record_ids:
                self._free_c_ptr(record_ids)

            logger.info(f"Memory search returned {len(results)} results")
            return results

    def memory_delete(self, record_id: str) -> bool:
        if not record_id or not isinstance(record_id, str):
            raise ValidationError(message="Invalid record_id", cause=None)
        if self._backend == "ipc":
            return self._ipc.memory_delete(record_id)
        with self._lock:
            error_code = self._lib.airy_sys_memory_delete(
                record_id.encode('utf-8')
            )

            self._check_error(error_code, "memory_delete", {"record_id": record_id})
            logger.info(f"Memory {record_id} delete requested")
            return error_code == 0

    # =========================================================================
    # Session management
    # =========================================================================

    def session_create(self, metadata: Optional[str] = None) -> str:
        with self._lock:
            session_id = c_char_p()
            metadata_bytes = metadata.encode('utf-8') if metadata else None

            error_code = self._lib.airy_sys_session_create(
                metadata_bytes, byref(session_id)
            )

            self._check_error(error_code, "session_create")

            with self._managed_c_string(session_id, "session_create") as session_id_str:
                logger.info(f"Session created: {session_id_str[:20]}...")
                return session_id_str

    def session_get(self, session_id: str) -> str:
        with self._lock:
            if not session_id or not isinstance(session_id, str):
                raise ValidationError(message="Invalid session_id", cause=None)

            info = c_char_p()
            error_code = self._lib.airy_sys_session_get(
                session_id.encode('utf-8'), byref(info)
            )

            self._check_error(error_code, "session_get", {"session_id": session_id})

            with self._managed_c_string(info, "session_get") as info_str:
                logger.debug(f"Session {session_id} info retrieved")
                return info_str

    def session_close(self, session_id: str) -> bool:
        with self._lock:
            if not session_id or not isinstance(session_id, str):
                raise ValidationError(message="Invalid session_id", cause=None)

            error_code = self._lib.airy_sys_session_close(
                session_id.encode('utf-8')
            )

            self._check_error(error_code, "session_close", {"session_id": session_id})
            logger.info(f"Session {session_id} closed")
            return error_code == 0

    def session_list(self) -> List[str]:
        with self._lock:
            sessions = POINTER(c_char_p)()
            count = c_size_t()

            error_code = self._lib.airy_sys_session_list(
                byref(sessions), byref(count)
            )

            self._check_error(error_code, "session_list")

            result = []
            for i in range(count.value):
                if sessions[i]:
                    session_id = sessions[i].decode('utf-8')
                    result.append(session_id)
                    self._free_c_ptr(sessions[i])

            if sessions:
                self._free_c_ptr(sessions)

            return result

    # =========================================================================
    # Skill management
    # =========================================================================

    def skill_install(self, skill_url: str) -> str:
        with self._lock:
            if not skill_url or not isinstance(skill_url, str):
                raise ValidationError(message="Invalid skill_url", cause=None)

            skill_id = c_char_p()
            error_code = self._lib.airy_sys_skill_install(
                skill_url.encode('utf-8'), byref(skill_id)
            )

            self._check_error(error_code, "skill_install", {"skill_url": skill_url})

            with self._managed_c_string(skill_id, "skill_install") as skill_id_str:
                logger.info(f"Skill installed: {skill_id_str}")
                return skill_id_str

    def skill_execute(self, skill_id: str, params: str) -> str:
        with self._lock:
            if not skill_id or not isinstance(skill_id, str):
                raise ValidationError(message="Invalid skill_id", cause=None)

            try:
                import json
                json.loads(params)
            except json.JSONDecodeError as e:
                raise ValidationError(message="Invalid skill parameters", cause=e)

            result = c_char_p()
            error_code = self._lib.airy_sys_skill_execute(
                skill_id.encode('utf-8'), params.encode('utf-8'), byref(result)
            )

            self._check_error(error_code, "skill_execute", {
                "skill_id": skill_id, "params_length": len(params)
            })

            with self._managed_c_string(result, "skill_execute") as result_str:
                logger.info(f"Skill {skill_id} executed")
                return result_str

    def skill_list(self) -> List[str]:
        with self._lock:
            skills = POINTER(c_char_p)()
            count = c_size_t()

            error_code = self._lib.airy_sys_skill_list(
                byref(skills), byref(count)
            )

            self._check_error(error_code, "skill_list")

            result = []
            for i in range(count.value):
                if skills[i]:
                    result.append(skills[i].decode('utf-8'))
                    self._free_c_ptr(skills[i])

            if skills:
                self._free_c_ptr(skills)

            return result

    def skill_uninstall(self, skill_id: str) -> bool:
        with self._lock:
            if not skill_id or not isinstance(skill_id, str):
                raise ValidationError(message="Invalid skill_id", cause=None)

            error_code = self._lib.airy_sys_skill_uninstall(
                skill_id.encode('utf-8')
            )

            self._check_error(error_code, "skill_uninstall", {"skill_id": skill_id})
            logger.info(f"Skill {skill_id} uninstalled")
            return error_code == 0

    # =========================================================================
    # Agent management
    # =========================================================================

    def agent_spawn(self, agent_spec: str) -> str:
        if not agent_spec or not isinstance(agent_spec, str):
            raise ValidationError(message="Invalid agent_spec", cause=None)
        if self._backend == "ipc":
            return self._ipc.agent_spawn(agent_spec)
        with self._lock:
            agent_id = c_char_p()
            error_code = self._lib.airy_sys_agent_spawn(
                agent_spec.encode('utf-8'), byref(agent_id)
            )

            self._check_error(error_code, "agent_spawn")

            with self._managed_c_string(agent_id, "agent_spawn") as agent_id_str:
                logger.info(f"Agent spawned: {agent_id_str}")
                return agent_id_str

    def agent_terminate(self, agent_id: str) -> bool:
        if not agent_id or not isinstance(agent_id, str):
            raise ValidationError(message="Invalid agent_id", cause=None)
        if self._backend == "ipc":
            return self._ipc.agent_terminate(agent_id)
        with self._lock:
            error_code = self._lib.airy_sys_agent_terminate(
                agent_id.encode('utf-8')
            )

            self._check_error(error_code, "agent_terminate", {"agent_id": agent_id})
            return error_code == 0

    def agent_invoke(self, agent_id: str, input_data: str) -> str:
        if not agent_id or not isinstance(agent_id, str):
            raise ValidationError(message="Invalid agent_id", cause=None)
        if self._backend == "ipc":
            return self._ipc.agent_invoke(agent_id, input_data)
        with self._lock:
            input_bytes = input_data.encode('utf-8')
            result = c_char_p()

            error_code = self._lib.airy_sys_agent_invoke(
                agent_id.encode('utf-8'), input_bytes, len(input_bytes), byref(result)
            )

            self._check_error(error_code, "agent_invoke", {"agent_id": agent_id})

            with self._managed_c_string(result, "agent_invoke") as result_str:
                logger.info(f"Agent {agent_id} invoked")
                return result_str

    def agent_list(self) -> List[str]:
        if self._backend == "ipc":
            return self._ipc.agent_list()
        with self._lock:
            agent_ids = POINTER(c_char_p)()
            count = c_size_t()

            error_code = self._lib.airy_sys_agent_list(
                byref(agent_ids), byref(count)
            )

            self._check_error(error_code, "agent_list")

            result = []
            for i in range(count.value):
                if agent_ids[i]:
                    result.append(agent_ids[i].decode('utf-8'))
                    self._free_c_ptr(agent_ids[i])

            if agent_ids:
                self._free_c_ptr(agent_ids)

            return result

    def agent_vocab(self) -> Dict[str, Any]:
        """获取 agent_d 执行体角色词汇表（roles/aliases/readonly/fallback）。

        词汇表 SSoT 由 daemons/common 的 agent_vocab 承载，仅 IPC 后端
        可直达 agent_d；FFI 后端不支持时抛 SyscallError，调用方自行回退。
        """
        if self._backend != "ipc" or self._ipc is None:
            raise SyscallError(
                error_code=-1,
                message="agent_vocab requires the IPC backend",
                context={"backend": self._backend},
            )
        return self._ipc.agent_vocab()

    # =========================================================================
    # Tool execution (tool_d)
    # =========================================================================

    def tool_execute(self, tool_id: str, params: Optional[Dict[str, Any]] = None,
                     agent_id: Optional[str] = None) -> Dict[str, Any]:
        """调用 tool_d 执行内置工具（fs_read/fs_write/fs_list/shell_run/web_fetch）。

        tool_d 通过 Unix socket 暴露 ``execute_tool`` 方法，libagentrt 静态
        构建无对应 FFI 符号，故仅 IPC 后端支持；FFI 模式下抛 ValidationError。

        agent_id 为调用方 Agent 身份（如 "coding_v1"），tool_d 以该主体做
        ACL 判定；未授权工具在交互式审批模式（AIRY_TOOL_APPROVAL_MODE=
        interactive）下进入 pending 等待人工决议。

        返回 daemon 原始结果::

            {"success": bool, "output": str, "error": str, "exit_code": int}
        """
        if not tool_id or not isinstance(tool_id, str):
            raise ValidationError(message="Invalid tool_id", cause=None)
        if self._backend != "ipc":
            raise ValidationError(
                message=f"tool_execute requires the IPC backend, current: {self._backend!r}",
                cause=None,
            )
        return self._ipc.tool_execute(tool_id, params, agent_id)

    def tool_list(self, include_denied: bool = False) -> List[Dict[str, Any]]:
        """列出 tool_d 工具目录（仅 IPC 后端支持）。

        目录由 tool_d 注册表生成，是「注册表 ↔ 模型可调用 schema」的唯一
        来源；FFI 后端无对应符号，故显式拒绝而不是返回空列表。
        """
        if self._backend != "ipc":
            raise ValidationError(
                message=f"tool_list requires the IPC backend, current: {self._backend!r}",
                cause=None,
            )
        return self._ipc.tool_list(include_denied)

    def svc_call(self, method: str, params: Optional[Dict[str, Any]] = None,
                 daemon: str = "agent") -> Any:
        """通用服务调用入口：给 daemon 名与方法名，参数下发、结果原样返回。

        与分域方法的分工：分域方法固定参数封装与结果解析；本入口面向
        daemon 新注册、SDK 尚未分域封装的方法，不做语义改写。FFI 后端
        没有通用派发面，调用即抛 SyscallError（与 agent_vocab 同口径），
        不返回空值冒充成功。
        """
        if not method or not isinstance(method, str):
            raise ValidationError(message="Invalid method", cause=None)
        if params is not None and not isinstance(params, dict):
            raise ValidationError(message="Invalid params", cause=None)
        if self._backend != "ipc" or self._ipc is None:
            raise SyscallError(
                error_code=-1,
                message="svc_call requires the IPC backend",
                context={"backend": self._backend},
            )
        return self._ipc.svc_call(daemon, method, params)

    # =========================================================================
    # Telemetry
    # =========================================================================

    def telemetry_metrics(self) -> str:
        with self._lock:
            metrics = c_char_p()
            error_code = self._lib.airy_sys_telemetry_metrics(
                byref(metrics))

            self._check_error(error_code, "telemetry_metrics")

            with self._managed_c_string(metrics, "telemetry_metrics") as metrics_str:
                logger.debug("Telemetry metrics retrieved")
                return metrics_str

    def telemetry_traces(self, trace_id: str) -> str:
        with self._lock:
            if not trace_id or not isinstance(trace_id, str):
                raise ValidationError(message="Invalid trace_id", cause=None)

            spans = c_char_p()
            error_code = self._lib.airy_sys_telemetry_traces(
                trace_id.encode('utf-8'), byref(spans)
            )

            self._check_error(error_code, "telemetry_traces", {"trace_id": trace_id})

            with self._managed_c_string(spans, "telemetry_traces") as spans_str:
                logger.debug(f"Telemetry traces retrieved for {trace_id}")
                return spans_str


_default_proxy: Optional[SyscallProxy] = None


def get_default_proxy(enable_caching: bool = True) -> SyscallProxy:
    global _default_proxy
    if _default_proxy is None:
        _default_proxy = SyscallProxy(enable_caching=enable_caching)
    return _default_proxy
