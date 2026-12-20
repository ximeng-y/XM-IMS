"""标准库 HTTP 控制传输：阻塞请求包装为可在 async 任务中调用。

- 同一传输实例共享一份默认 TLS SSLContext；poll 使用独占可复用持久连接，
  results/ack 共享有上限与空闲过期的控制连接池，handshake/disconnect 保持短连接
- 可从其它线程 close() 立即中断全部活动请求的底层 socket 并关闭空闲连接
- TLS 使用默认证书校验；不提供忽略证书或代理兼容分支
- 不记录请求体、Authorization、Key 或响应正文
"""
from __future__ import annotations

import asyncio
import http.client
import json
import socket
import ssl
import threading
import time
import urllib.parse

from .relay_protocol import CONTROL_PREFIX

# 小于中继服务端 30 秒单次读超时，减少空闲连接撞上对端超时断开的概率
IDLE_TTL_SECONDS = 20.0
# 控制写空闲连接池容量上限，与主机侧业务并发度一致
CONTROL_POOL_MAX_SIZE = 8

_POLL_SUFFIX = "/poll"
_CONTROL_POOL_SUFFIXES = frozenset({"/results", "/ack"})
# 仅 /results 在中继侧幂等（重复提交已完成的 id 会被安全忽略）；
# /poll 会出队消息、/ack 会消费 heartbeat_id，处理结果不明时不能透明重发
_IDEMPOTENT_RETRY_SUFFIXES = frozenset({"/results"})

# 已确认未向连接写入任何字节的客户端状态异常，任意复用通道均可安全重试
_UNSENT_RETRYABLE_ERRORS = (http.client.CannotSendRequest,)

# 复用空闲连接时对端提前断开的常见异常；不包含超时与 TLS 证书校验错误，
# 除 _UNSENT_RETRYABLE_ERRORS 外仅用于幂等可重复提交的端点
_REUSE_RETRYABLE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)


def _channel_for(suffix: str) -> str | None:
    """按控制端点划分持久连接通道；不入池的端点返回 None。"""
    if suffix == _POLL_SUFFIX:
        return "poll"
    if suffix in _CONTROL_POOL_SUFFIXES:
        return "control"
    return None


def _close_connection_quietly(connection: http.client.HTTPConnection) -> None:
    try:
        connection.close()
    except OSError:
        pass


class TransportError(Exception):
    """连接失败、超时、被关闭或无法解析响应。"""


class RelayResponseError(Exception):
    """中继返回非 2xx 的结构化错误。"""

    def __init__(self, status: int, code: str, message: str = ""):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(f"relay {status} {code}")


class RelayTransport:
    """面向一个已确认 origin 的控制传输；关闭后不再接受新请求。"""

    def __init__(self, address: str):
        try:
            parsed = urllib.parse.urlsplit(address)
            host = parsed.hostname or ""
            port = parsed.port
        except ValueError:
            raise TransportError("公网地址不合法")
        self._scheme = parsed.scheme
        self._host = host
        self._port = port
        if self._scheme not in ("http", "https") or not self._host:
            raise TransportError("公网地址不合法")
        # 同一传输实例在后台请求线程首次建连时按需初始化并复用一份默认 SSLContext，
        # 避免在主事件循环同步加载系统根证书，同时保留 TLS 会话缓存
        self._ssl_context: ssl.SSLContext | None = None
        self._ssl_lock = threading.Lock()
        self._lock = threading.Lock()
        # 记录每个活动请求实际使用的底层 socket；响应阶段连接对象可能已丢弃引用
        self._active: dict[http.client.HTTPConnection, socket.socket | None] = {}
        # poll 独占空闲槽位：(connection, last_used_monotonic)
        self._poll_idle: tuple[http.client.HTTPConnection, float] | None = None
        # results/ack 共享空闲池，尾部为最近使用（LIFO 优先复用）
        self._control_idle: list[tuple[http.client.HTTPConnection, float]] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def _get_ssl_context(self) -> ssl.SSLContext | None:
        if self._scheme != "https":
            return None
        context = self._ssl_context
        if context is not None:
            return context
        with self._ssl_lock:
            if self._ssl_context is None:
                try:
                    self._ssl_context = ssl.create_default_context()
                except (OSError, ssl.SSLError, ValueError) as exc:
                    raise TransportError(f"控制请求失败：{type(exc).__name__}") from exc
            return self._ssl_context

    def _make_connection(self, timeout: float) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=timeout, context=self._get_ssl_context())
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _acquire_connection(self, suffix: str,
                            timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        channel = _channel_for(suffix)
        now = time.monotonic()
        reused_conn: http.client.HTTPConnection | None = None
        stale: list[http.client.HTTPConnection] = []
        with self._lock:
            if self._closed:
                raise TransportError("控制连接已关闭")
            if channel == "poll" and self._poll_idle is not None:
                conn, last_used = self._poll_idle
                self._poll_idle = None
                if conn.sock is not None and (now - last_used) <= IDLE_TTL_SECONDS:
                    reused_conn = conn
                else:
                    stale.append(conn)
            elif channel == "control":
                while self._control_idle:
                    conn, last_used = self._control_idle.pop()
                    if conn.sock is not None and (now - last_used) <= IDLE_TTL_SECONDS:
                        reused_conn = conn
                        break
                    stale.append(conn)
        for conn in stale:
            _close_connection_quietly(conn)
        if reused_conn is not None:
            reused_conn.timeout = timeout
            sock = reused_conn.sock
            if sock is not None:
                try:
                    sock.settimeout(timeout)
                    return reused_conn, True
                except OSError:
                    pass
            _close_connection_quietly(reused_conn)
        return self._make_connection(timeout), False

    def _release_connection(self, suffix: str,
                            connection: http.client.HTTPConnection) -> None:
        channel = _channel_for(suffix)
        if channel is None or connection.sock is None:
            _close_connection_quietly(connection)
            return
        now = time.monotonic()
        to_close: list[http.client.HTTPConnection] = []
        with self._lock:
            if self._closed:
                to_close.append(connection)
            elif channel == "poll":
                if self._poll_idle is not None:
                    to_close.append(self._poll_idle[0])
                self._poll_idle = (connection, now)
            else:
                # 清理已过期或已断开的空闲连接，避免陈旧 socket 长期滞留池中
                while self._control_idle:
                    oldest_conn, last_used = self._control_idle[0]
                    if oldest_conn.sock is None or (now - last_used) > IDLE_TTL_SECONDS:
                        self._control_idle.pop(0)
                        to_close.append(oldest_conn)
                    else:
                        break
                if len(self._control_idle) >= CONTROL_POOL_MAX_SIZE:
                    to_close.append(self._control_idle.pop(0)[0])
                self._control_idle.append((connection, now))
        for conn in to_close:
            _close_connection_quietly(conn)

    def _request_sync(self, method: str, suffix: str, payload, token: str | None,
                      timeout: float):
        channel = _channel_for(suffix)
        headers = {
            "Accept": "application/json",
            "Connection": "keep-alive" if channel is not None else "close",
        }
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"

        raw = b""
        status = 0
        for attempt in range(2):
            if attempt == 0:
                connection, reused = self._acquire_connection(suffix, timeout)
            else:
                with self._lock:
                    if self._closed:
                        raise TransportError("控制连接已关闭")
                connection = self._make_connection(timeout)
                reused = False

            response = None
            reusable = False
            try:
                if not reused:
                    with self._lock:
                        if self._closed:
                            raise TransportError("控制连接已关闭")
                    try:
                        connection.connect()
                    except (OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
                        raise TransportError(f"控制请求失败：{type(exc).__name__}") from exc

                sock = connection.sock
                with self._lock:
                    if self._closed:
                        raise TransportError("控制连接已关闭")
                    # Connection: close 时 getresponse 会清空 connection.sock，
                    # 保存底层 socket 才能在关闭时中断正在读取响应的线程
                    self._active[connection] = sock

                try:
                    connection.request(
                        method, CONTROL_PREFIX + suffix, body=body, headers=headers)
                    response = connection.getresponse()
                except _REUSE_RETRYABLE_ERRORS as exc:
                    # 仅对复用空闲连接在确认未发送，或端点可重复提交（/results）时重试一次；
                    # /poll 与 /ack 遇到处理结果不明的断线直接抛 TransportError 走会话恢复
                    can_retry = (
                        reused
                        and not self.closed
                        and (
                            isinstance(exc, _UNSENT_RETRYABLE_ERRORS)
                            or suffix in _IDEMPOTENT_RETRY_SUFFIXES
                        )
                    )
                    if can_retry:
                        continue
                    raise TransportError(f"控制请求失败：{type(exc).__name__}") from exc
                except (OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
                    raise TransportError(f"控制请求失败：{type(exc).__name__}") from exc

                try:
                    raw = response.read()
                    status = response.status
                    will_close = response.will_close
                    body_done = response.isclosed()
                except (OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
                    raise TransportError(f"控制请求失败：{type(exc).__name__}") from exc

                reusable = (
                    channel is not None
                    and body_done
                    and not will_close
                    and connection.sock is not None
                )
                break
            finally:
                with self._lock:
                    self._active.pop(connection, None)
                if response is not None:
                    try:
                        response.close()
                    except OSError:
                        pass
                if reusable:
                    self._release_connection(suffix, connection)
                else:
                    _close_connection_quietly(connection)

        data = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                data = None
        if not (200 <= status < 300):
            code = f"HTTP_{status}"
            message = ""
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                error = data["error"]
                if isinstance(error.get("code"), str) and error["code"]:
                    code = error["code"]
                if isinstance(error.get("message"), str):
                    message = error["message"]
            raise RelayResponseError(status, code, message)
        if raw and data is None:
            raise TransportError("中继返回的 JSON 无法解析")
        return data

    async def request(self, method: str, suffix: str, payload=None,
                      token: str | None = None, timeout: float = 20.0):
        """在后台线程执行一次控制请求，可被任务取消；底层连接由 close 中止。"""
        return await asyncio.to_thread(
            self._request_sync, method, suffix, payload, token, timeout)

    def close(self) -> None:
        """中断全部活动请求的底层 socket 并关闭全部空闲连接；可重复调用。"""
        with self._lock:
            self._closed = True
            sockets = list(self._active.values())
            self._active.clear()
            idle_connections: list[http.client.HTTPConnection] = []
            if self._poll_idle is not None:
                idle_connections.append(self._poll_idle[0])
                self._poll_idle = None
            if self._control_idle:
                idle_connections.extend(conn for conn, _ in self._control_idle)
                self._control_idle.clear()
        for sock in sockets:
            if sock is None:
                continue
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for conn in idle_connections:
            _close_connection_quietly(conn)
