"""远程入口：remote 模式应用与进程内 HTTP 分派。

- create_remote_application 复用 web 工厂的 remote 模式：所有业务请求强制
  远程认证，不能把 LAN 请求或内部回环当成主机身份
- RemoteHttpRequest / RemoteHttpResponse 是不可变 DTO，只承载原始 HTTP 要素；
  公网连接器把协议消息转换成本模块的输入，不复制业务路由与认证
- call_http_app 按 ASGI 规范驱动同一个应用：保留重复头与二进制体，保持
  HEAD/204/304 语义，不声明 pathsend 等没有实现的扩展
"""
from __future__ import annotations

import asyncio
import urllib.parse
from dataclasses import dataclass


@dataclass(frozen=True)
class RemoteHttpRequest:
    """进入远程入口的一次请求；headers 用二维元组保留重复头。"""

    method: str
    raw_path: bytes
    query_string: bytes
    headers: tuple[tuple[bytes, bytes], ...]
    body: bytes
    scheme: str = "http"
    host: str = ""


@dataclass(frozen=True)
class RemoteHttpResponse:
    """远程入口返回的响应；headers 同样保留重复 Set-Cookie 等头部。"""

    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    body: bytes


def create_remote_application(api_base: str):
    """构造远程入口应用；认证、页面与 API 代理全部复用 web 工厂。"""
    # 延迟导入：不使用远程入口的进程不必加载页面模板与代理实现
    from ..web_app import ACCESS_REMOTE, create_web_app

    return create_web_app(access_mode=ACCESS_REMOTE, api_base=api_base)


def _decode_path(raw_path: bytes) -> str:
    """按 uvicorn 的方式把原始路径还原成 ASGI 的 path 文本。"""
    try:
        text = raw_path.decode("ascii")
    except UnicodeDecodeError:
        text = raw_path.decode("latin-1")
    return urllib.parse.unquote(text)


def _server_parts(host: str, scheme: str) -> tuple[str, int]:
    """把 Host 头拆成 ASGI server 元组；没有主机时退回不可达占位。"""
    if not host:
        return "0.0.0.0", 0
    try:
        parsed = urllib.parse.urlsplit("//" + host)
        port = parsed.port
    except ValueError:
        return "0.0.0.0", 0
    name = parsed.hostname or "0.0.0.0"
    if port is None:
        port = 443 if scheme == "https" else 80
    return name, port


async def call_http_app(app, request: RemoteHttpRequest) -> RemoteHttpResponse:
    """在进程内按 ASGI 规范调用远程应用，收集完整响应。"""
    headers = [(bytes(name).lower(), bytes(value)) for name, value in request.headers]
    if request.host and not any(name == b"host" for name, _ in headers):
        headers.append((b"host", request.host.encode("latin-1")))
    scheme = request.scheme or "http"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": request.method.upper(),
        "scheme": scheme,
        "path": _decode_path(request.raw_path),
        "raw_path": request.raw_path,
        "query_string": request.query_string,
        "root_path": "",
        "headers": headers,
        # 明确是远程入口的客户端，不用回环地址冒充本机
        "client": ("0.0.0.0", 0),
        "server": _server_parts(request.host, scheme),
        "state": {},
    }

    result = {"started": False, "status": 500, "headers": [], "body": []}
    delivered = False
    # 请求体交付后保持连接：直到响应结束或取消才报告断开，避免
    # FileResponse / StreamingResponse 的断开监听误伤正常响应
    finished = asyncio.Event()

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": request.body, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        kind = message["type"]
        if kind == "http.response.start":
            result["started"] = True
            result["status"] = int(message["status"])
            result["headers"] = [(bytes(name), bytes(value))
                                 for name, value in (message.get("headers") or [])]
        elif kind == "http.response.body":
            chunk = message.get("body") or b""
            if chunk:
                result["body"].append(bytes(chunk))
            if not message.get("more_body", False):
                finished.set()

    try:
        await app(scope, receive, send)
    except asyncio.CancelledError:
        raise
    except Exception:
        # 应用自己的错误处理已经写出响应时按已收集的内容返回；
        # 尚未开始响应则交给调用方按失败处理
        if not result["started"]:
            raise
    finally:
        finished.set()

    body = b"".join(result["body"])
    # 保持 HEAD / 204 / 304 语义：这些响应不允许带消息体，调用方直接发头部即可。
    # 只丢弃应用已经写出的片段，不改动它给出的 Content-Length 等头部。
    if scope["method"] == "HEAD" or result["status"] in (204, 304):
        body = b""
    return RemoteHttpResponse(result["status"], tuple(result["headers"]), body)
