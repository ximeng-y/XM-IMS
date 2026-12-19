"""标准库 HTTP 控制传输：阻塞请求包装为可在 async 任务中调用。

- 每次控制请求使用独立连接（poll、ack、results 互不阻塞），可从其它线程
  close() 中断所有活动请求的底层 socket，包括正在读取响应的 poll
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
import urllib.parse

from .relay_protocol import CONTROL_PREFIX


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
        self._lock = threading.Lock()
        # 记录每个活动请求实际使用的底层 socket；响应阶段连接对象可能已丢弃引用
        self._active: dict = {}
        self._closed = False

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def _make_connection(self, timeout: float):
        if self._scheme == "https":
            context = ssl.create_default_context()
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=timeout, context=context)
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _request_sync(self, method: str, suffix: str, payload, token: str | None,
                      timeout: float):
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        connection = self._make_connection(timeout)
        response = None
        try:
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
                connection.request(method, CONTROL_PREFIX + suffix, body=body, headers=headers)
                response = connection.getresponse()
                raw = response.read()
                status = response.status
            except (OSError, http.client.HTTPException, ssl.SSLError, ValueError) as exc:
                raise TransportError(f"控制请求失败：{type(exc).__name__}") from exc
        finally:
            with self._lock:
                self._active.pop(connection, None)
            if response is not None:
                try:
                    response.close()
                except OSError:
                    pass
            try:
                connection.close()
            except OSError:
                pass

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
        """在后台线程执行一次独立连接请求，可被任务取消；连接由 close 中止。"""
        return await asyncio.to_thread(
            self._request_sync, method, suffix, payload, token, timeout)

    def close(self) -> None:
        """中断全部活动请求的底层 socket 并阻止新请求；可重复调用。"""
        with self._lock:
            self._closed = True
            sockets = list(self._active.values())
            self._active.clear()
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
