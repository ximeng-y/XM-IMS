"""HTTP 适配层：控制路由、浏览器转发、TLS 与静默待命。

只做协议搬运，不解释业务路径：除控制区域外的所有路径（页面、登录、静态
资源、业务 API）走同一套转发规则。
"""

from __future__ import annotations

import http.server
import json
import ssl
import sys
import time
import uuid
from urllib.parse import urlsplit

from . import protocol

# 控制接口后缀及其允许的方法
_ROUTES = {
    "/handshake": ("POST",),
    "/poll": ("GET",),
    "/results": ("POST",),
    "/ack": ("POST",),
    "/disconnect": ("POST",),
}


class RelayConfig:
    """启动配置；public_url 已由 CLI 校验为根路径 origin。"""

    __slots__ = ("host", "port", "public_url", "tls_cert", "tls_key",
                 "max_body_bytes", "max_results_bytes", "max_control_bytes")

    def __init__(self, host, port, public_url, tls_cert=None, tls_key=None,
                 max_body_bytes=protocol.DEFAULT_MAX_BODY_BYTES,
                 max_results_bytes=protocol.DEFAULT_MAX_RESULTS_BYTES,
                 max_control_bytes=protocol.DEFAULT_MAX_CONTROL_BYTES):
        self.host = host
        self.port = port
        self.public_url = public_url
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.max_body_bytes = max_body_bytes
        self.max_results_bytes = max_results_bytes
        self.max_control_bytes = max_control_bytes


class RelayHTTPServer(http.server.ThreadingHTTPServer):
    """线程化 HTTP 服务：业务等待 600 秒不堵住 ack/poll。

    TLS 包装监听 socket 时关闭「握手即连」，实际握手发生在工作线程的首次读写，
    不会延迟主循环的 Key 重载。
    """

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, config, manager):
        self.config = config
        self.manager = manager
        super().__init__((config.host, config.port), RelayRequestHandler)
        if config.tls_cert and config.tls_key:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(config.tls_cert, config.tls_key)
            self.socket = context.wrap_socket(
                self.socket, server_side=True, do_handshake_on_connect=False,
            )

    def handle_error(self, request, client_address):
        """只记录连接级异常类别：TLS 握手失败多由公网扫描触发，不打完整堆栈。"""
        error = sys.exc_info()[1]
        name = type(error).__name__ if error is not None else "unknown"
        sys.stderr.write(f"{client_address[0]} connection error: {name}\n")


class RelayRequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "XMRelay/1"
    sys_version = ""
    # 启用 TCP_NODELAY，避免长连接上小包触发 Nagle + Delayed ACK 延迟
    disable_nagle_algorithm = True
    # 不超过 64 KiB 的响应将头部与正文合并为单次写入，减少系统调用与拆包；
    # 超过阈值继续分段写出，避免大正文在拼接时额外拷贝整块内存
    _COALESCE_BODY_LIMIT = 64 * 1024
    # 单次读写超时：TLS 握手在首次读取时进行，避免慢速连接长期占用工作线程
    timeout = 30
    # 请求体是否读完、响应是否已开始写出：解析阶段出错时也要有默认值
    _body_consumed = False
    _response_started = False

    # ---- 分派 -----------------------------------------------------------

    def do_GET(self):
        self._dispatch()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = do_GET

    def _dispatch(self):
        started = time.monotonic()
        self._body_consumed = False
        self._response_started = False
        status = 500
        try:
            raw_path, query_string = self._request_target()
            if protocol.is_control_path(raw_path):
                if query_string:
                    raise protocol.RelayError(protocol.BAD_REQUEST, "控制接口不接受 query")
                status = self._handle_control(raw_path)
            else:
                status = self._handle_forward(raw_path, query_string)
        except protocol.RelayError as error:
            status = error.status
            if not self._body_consumed:
                # 请求体没有读完，连接状态不可复用
                self.close_connection = True
            try:
                if self._response_started:
                    # 响应已开始写出，不能再追加错误体
                    self.close_connection = True
                else:
                    self._send_json(error.status, error.payload(),
                                    close=not self._body_consumed)
            except OSError:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return
        except Exception:
            # 兜底：不把内部异常细节与 URL 暴露给公网
            status = 500
            self.close_connection = True
            if self._response_started:
                return
            try:
                self._send_json(500, protocol.RelayError(
                    protocol.INTERNAL_ERROR, "中继内部错误").payload(), close=True)
            except Exception:
                pass
        finally:
            self.log_message("status=%s elapsed_ms=%d", status,
                             int((time.monotonic() - started) * 1000))

    def _request_target(self):
        """返回 (原始路径, 不含 ? 的 query)；保持浏览器发送时的转义形式。"""
        target = self.path
        if target.startswith(("http://", "https://")):
            # 绝对形式（少见）：只取路径与 query，避免把 authority 当路径
            split = urlsplit(target)
            return split.path or "/", split.query
        raw_path, _, query_string = target.partition("?")
        return raw_path or "/", query_string

    # ---- 控制接口 -------------------------------------------------------

    def _handle_control(self, path):
        suffix = path[len(protocol.CONTROL_PREFIX):] or "/"
        allowed = _ROUTES.get(suffix)
        if allowed is None:
            raise protocol.RelayError(protocol.UNKNOWN_CONTROL_PATH, "未知控制路径")
        if self.command not in allowed:
            raise protocol.RelayError(protocol.METHOD_NOT_ALLOWED, "该控制路径不支持此方法")
        if suffix == "/handshake":
            return self._control_handshake()
        if suffix == "/poll":
            return self._control_poll()
        if suffix == "/results":
            return self._control_results()
        if suffix == "/ack":
            return self._control_ack()
        return self._control_disconnect()

    def _control_handshake(self):
        payload = self._read_json(self.server.config.max_control_bytes)
        key = protocol.validate_handshake(payload)
        result = self.server.manager.handshake(key, self.server.config.public_url)
        self._send_json(200, result)
        return 200

    def _control_poll(self):
        token = self._bearer_token()
        self._read_body(self.server.config.max_control_bytes)  # 丢弃意外的请求体
        messages = self.server.manager.poll(token)
        body = ("{\"messages\":[" + ",".join(messages) + "]}").encode("utf-8")
        self._send_bytes(200, "application/json; charset=utf-8", body)
        return 200

    def _control_results(self):
        token = self._bearer_token()
        payload = self._read_json(self.server.config.max_results_bytes)
        results = protocol.validate_results(payload, self.server.config.max_body_bytes)
        accepted, ignored = self.server.manager.submit_results(token, results)
        self._send_json(200, {"accepted_ids": accepted, "ignored_ids": ignored})
        return 200

    def _control_ack(self):
        token = self._bearer_token()
        payload = self._read_json(self.server.config.max_control_bytes)
        heartbeat_id = payload.get("heartbeat_id") if isinstance(payload, dict) else None
        if not isinstance(heartbeat_id, str) or not heartbeat_id:
            raise protocol.RelayError(protocol.BAD_REQUEST, "缺少 heartbeat_id")
        self.server.manager.ack(token, heartbeat_id)
        self._send_json(200, {"acknowledged": True})
        return 200

    def _control_disconnect(self):
        token = self._bearer_token()
        payload = self._read_json(self.server.config.max_control_bytes)
        if not isinstance(payload, dict):
            raise protocol.RelayError(protocol.BAD_REQUEST, "请求体必须是 JSON 对象")
        self.server.manager.disconnect(token)
        self._send_json(200, {"disconnected": True})
        return 200

    def _bearer_token(self):
        header = self.headers.get("Authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            raise protocol.RelayError(protocol.SESSION_INVALID, "缺少会话 token")
        return value.strip()

    # ---- 浏览器转发 -----------------------------------------------------

    def _handle_forward(self, raw_path, query_string):
        config = self.server.config
        body = self._read_body(config.max_body_bytes)
        headers = protocol.filter_request_headers(
            [(name, value) for name, value in self.headers.items()])
        origin = urlsplit(config.public_url)
        message = {
            "type": "http_request",
            "id": uuid.uuid4().hex,
            "method": self.command,
            "raw_path": raw_path,
            "query_string": query_string,
            "headers": headers,
            "body_base64": protocol.encode_body(body),
            # scheme 与 host 一律取自配置的公网 origin，不信任浏览器头
            "scheme": origin.scheme,
            "host": origin.netloc,
        }
        result = self.server.manager.enqueue(message["id"], message)
        self._send_business_response(result)
        return result["status"]

    def _send_business_response(self, result):
        status = result["status"]
        body = result["body"]
        headers = result["headers"]
        no_entity = status == 204 or status == 304 or 100 <= status < 200
        if no_entity:
            body = b""
        is_head = getattr(self, "command", None) == "HEAD"

        provided_length = None
        for name, value in headers:
            if name.lower() == "content-length":
                provided_length = value
        self.send_response_only(status)
        # 状态行一经写出，后续任何异常都只能关闭连接，不能再追加错误响应
        self._response_started = True
        # 主机已给出的 Server/Date 原样保留，避免出现重复头
        lower_names = {name.lower() for name, _ in headers}
        if "server" not in lower_names:
            self.send_header("Server", self.server_version)
        if "date" not in lower_names:
            self.send_header("Date", self.date_time_string())
        for name, value in headers:
            if name.lower() == "content-length":
                continue
            self.send_header(name, value)

        if status == 204:
            # 204 不发送 body，也不需要长度元信息；连接可以保持复用
            self.end_headers()
            return

        if 100 <= status < 200:
            # 本版本不提供协议升级或隧道，告知后关闭连接
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            return

        if no_entity or is_head:
            # 304 与 HEAD 本身没有 body；有长度元信息就保留，没有则省略而不填零
            if provided_length is not None:
                self.send_header("Content-Length", provided_length)
            self.end_headers()
            return

        self.send_header("Content-Length", str(len(body)))
        self._finish_response(body)

    # ---- 请求体读取 -----------------------------------------------------

    def _read_body(self, limit):
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            body = self._read_chunked(limit)
        else:
            length_text = self.headers.get("Content-Length")
            if not length_text:
                body = b""
            else:
                try:
                    length = int(length_text)
                except ValueError:
                    raise protocol.RelayError(protocol.BAD_REQUEST, "Content-Length 非法")
                if length < 0:
                    raise protocol.RelayError(protocol.BAD_REQUEST, "Content-Length 非法")
                if length > limit:
                    # 不读完超限 body：连接随即关闭，避免把剩余数据当作下一个请求
                    raise protocol.RelayError(
                        protocol.PAYLOAD_TOO_LARGE, f"请求体超过 {limit} 字节上限")
                body = self.rfile.read(length) if length else b""
                if len(body) != length:
                    raise protocol.RelayError(protocol.BAD_REQUEST, "请求体不完整")
        self._body_consumed = True
        return body

    def _read_chunked(self, limit):
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                raise protocol.RelayError(protocol.BAD_REQUEST, "分块请求体不完整")
            size_text = line.split(b";", 1)[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError:
                raise protocol.RelayError(protocol.BAD_REQUEST, "分块大小非法")
            if size == 0:
                # 丢弃 trailer，直到空行
                while True:
                    trailer = self.rfile.readline(65536)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += size
            if total > limit:
                raise protocol.RelayError(protocol.PAYLOAD_TOO_LARGE,
                                          f"请求体超过 {limit} 字节上限")
            data = self.rfile.read(size)
            if len(data) != size:
                raise protocol.RelayError(protocol.BAD_REQUEST, "分块请求体不完整")
            chunks.append(data)
            # 分块数据后必须跟 CRLF；用 readline 兼容只有 LF 的客户端
            ending = self.rfile.readline(8)
            if ending not in (b"\r\n", b"\n"):
                raise protocol.RelayError(protocol.BAD_REQUEST, "分块请求体格式非法")
        return b"".join(chunks)

    def _read_json(self, limit):
        body = self._read_body(limit)
        if not body:
            raise protocol.RelayError(protocol.BAD_REQUEST, "请求体不能为空")
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise protocol.RelayError(protocol.BAD_REQUEST, "请求体不是合法 JSON")

    # ---- 响应写出 -------------------------------------------------------

    def _send_json(self, status, payload, close=False):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body, close=close)

    def _send_bytes(self, status, content_type, body, close=False):
        # send_response 补 Date；log_request 已置空，不会记录请求行
        self.send_response(status)
        self._response_started = True
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if close or getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        # 解析失败时 command 可能还没赋值
        self._finish_response(b"" if getattr(self, "command", None) == "HEAD" else body)

    def _finish_response(self, body: bytes):
        """结束响应头并写出正文；小响应与头部合并为单次写入。"""
        if not body:
            self.end_headers()
            return
        if (
            len(body) <= self._COALESCE_BODY_LIMIT
            and self.request_version != "HTTP/0.9"
            and getattr(self, "_headers_buffer", None)
        ):
            self._headers_buffer.append(b"\r\n")
            self._headers_buffer.append(body)
            payload = b"".join(self._headers_buffer)
            self._headers_buffer = []
            self.wfile.write(payload)
            return
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        """替换基类错误路径：它会把含 URL 的请求行写进日志。"""
        self.close_connection = True
        if code == 501:
            error = protocol.RelayError(protocol.METHOD_NOT_ALLOWED, "不支持该方法")
        else:
            error = protocol.RelayError(protocol.BAD_REQUEST, "请求无法解析")
        try:
            self._send_json(error.status, error.payload(), close=True)
        except Exception:
            pass
        # 请求行无法解析时 _dispatch 不会执行，这里补一条只含状态码的日志
        self.log_message("status=%s elapsed_ms=0", error.status)

    # ---- 日志 -----------------------------------------------------------

    def log_message(self, format, *args):
        """只记录状态与耗时：不输出 URL、query、Key、token、Authorization 或 body。"""
        sys.stderr.write(f"{self.address_string()} {format % args}\n")

    def log_error(self, format, *args):
        """基类的超时错误会带原始请求行，这里只记录错误类别。"""
        if format.startswith("Request timed out"):
            sys.stderr.write(f"{self.address_string()} request timeout\n")
            return
        sys.stderr.write(f"{self.address_string()} {format % args}\n")

    def log_request(self, code="-", size="-"):
        """屏蔽基类默认日志：它会把完整请求行（含 URL）写进日志。"""
