"""中继协议 v1 的主机侧校验与 DTO 转换。

独立消费 relay/PROTOCOL.md 的合同：不导入独立服务包的实现，也不复制
会话状态；只负责本机 wire 消息的结构校验、头部规则与二进制编码。
"""
from __future__ import annotations

import base64
import binascii
import math

from .ingress import RemoteHttpRequest, RemoteHttpResponse
from .settings import AddressError, validate_public_url

PROTOCOL_VERSION = 1
CONTROL_PREFIX = "/_xm_relay/v1"

HEARTBEAT_INTERVAL_SECONDS = 60
HEARTBEAT_TIMEOUT_SECONDS = 30
POLL_WAIT_SECONDS = 25
BUSINESS_TIMEOUT_SECONDS = 600

_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection",
})
_REQUEST_ONLY_DROP = frozenset({"host", "forwarded", "x-real-ip"})
_INTERNAL_PREFIXES = ("x-forwarded-", "x-xm-internal-", "x-xm-relay-")


class ProtocolError(Exception):
    """wire 消息或握手响应不符合协议。"""


def _connection_tokens(headers):
    tokens = set()
    for name, value in headers:
        if name.lower() == "connection":
            for token in value.split(","):
                token = token.strip().lower()
                if token:
                    tokens.add(token)
    return tokens


def _filter_request_headers(headers):
    tokens = _connection_tokens(headers)
    result = []
    for name, value in headers:
        lower = name.lower()
        if lower in _HOP_BY_HOP or lower in tokens:
            continue
        if lower in _REQUEST_ONLY_DROP or lower.startswith(_INTERNAL_PREFIXES):
            continue
        result.append((name, value))
    return result


def _filter_response_headers(headers):
    tokens = _connection_tokens(headers)
    result = []
    for name, value in headers:
        lower = name.lower()
        if lower in _HOP_BY_HOP or lower in tokens:
            continue
        result.append((name, value))
    return result


def _is_number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def parse_handshake(data) -> dict:
    """校验握手成功响应；时间合同必须与服务端 60/30 秒一致。"""
    if not isinstance(data, dict):
        raise ProtocolError("握手响应必须是 JSON 对象")
    session_id = data.get("session_id")
    token = data.get("session_token")
    public_url = data.get("public_url")
    if not isinstance(session_id, str) or not session_id:
        raise ProtocolError("握手响应缺少 session_id")
    if not isinstance(token, str) or not token:
        raise ProtocolError("握手响应缺少 session_token")
    if not isinstance(public_url, str) or not public_url:
        raise ProtocolError("握手响应缺少 public_url")
    try:
        validate_public_url(public_url)
    except AddressError as exc:
        raise ProtocolError(f"握手响应的 public_url 不合法：{exc}")
    interval = data.get("heartbeat_interval")
    timeout = data.get("heartbeat_timeout")
    next_in = data.get("next_heartbeat_in")
    if not _is_number(interval) or interval != HEARTBEAT_INTERVAL_SECONDS:
        raise ProtocolError("心跳间隔不是 60 秒")
    if not _is_number(timeout) or timeout != HEARTBEAT_TIMEOUT_SECONDS:
        raise ProtocolError("心跳确认超时不是 30 秒")
    if not _is_number(next_in) or next_in <= 0:
        raise ProtocolError("next_heartbeat_in 不合法")
    return {
        "session_id": session_id,
        "session_token": token,
        "public_url": public_url,
        "heartbeat_interval": int(interval),
        "heartbeat_timeout": int(timeout),
        "next_heartbeat_in": float(next_in),
    }


def parse_poll(data) -> list:
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ProtocolError("poll 响应缺少 messages 数组")
    messages = data["messages"]
    if any(not isinstance(item, dict) for item in messages):
        raise ProtocolError("poll 消息必须是对象")
    return messages


def parse_heartbeat(message: dict) -> tuple[str, float]:
    heartbeat_id = message.get("heartbeat_id")
    next_in = message.get("next_heartbeat_in")
    if not isinstance(heartbeat_id, str) or not heartbeat_id:
        raise ProtocolError("心跳消息缺少 heartbeat_id")
    if not _is_number(next_in) or next_in <= 0:
        raise ProtocolError("心跳消息的 next_heartbeat_in 不合法")
    return heartbeat_id, float(next_in)


def parse_results(data) -> tuple[list, list]:
    if not isinstance(data, dict):
        raise ProtocolError("results 响应必须是对象")
    accepted = data.get("accepted_ids")
    ignored = data.get("ignored_ids")
    if not isinstance(accepted, list) or not isinstance(ignored, list):
        raise ProtocolError("results 响应缺少 accepted_ids 或 ignored_ids")
    if any(not isinstance(item, str) for item in accepted + ignored):
        raise ProtocolError("results 响应的 id 必须是字符串")
    return accepted, ignored


def _validate_header_list(value) -> list[tuple[str, str]]:
    if not isinstance(value, list):
        raise ProtocolError("headers 必须是二维列表")
    result = []
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ProtocolError("headers 的每一项必须是 [name, value]")
        name, header_value = item
        if not isinstance(name, str) or not name:
            raise ProtocolError("header 名称必须是非空字符串")
        if not isinstance(header_value, str):
            raise ProtocolError("header 值必须是字符串")
        if "\r" in name or "\n" in name or ":" in name:
            raise ProtocolError("header 名称包含非法字符")
        if "\r" in header_value or "\n" in header_value:
            raise ProtocolError("header 值包含非法字符")
        try:
            name.encode("latin-1")
            header_value.encode("latin-1")
        except UnicodeEncodeError:
            raise ProtocolError("header 无法按 latin-1 编码")
        result.append((name, header_value))
    return result


def parse_http_request(message: dict) -> tuple[str, RemoteHttpRequest]:
    if message.get("type") != "http_request":
        raise ProtocolError("消息类型不是 http_request")
    request_id = message.get("id")
    method = message.get("method")
    raw_path = message.get("raw_path")
    query_string = message.get("query_string", "")
    scheme = message.get("scheme")
    host = message.get("host")
    body_text = message.get("body_base64", "")
    if not isinstance(request_id, str) or not request_id:
        raise ProtocolError("http_request 缺少 id")
    if not isinstance(method, str) or not method or any(ch.isspace() for ch in method):
        raise ProtocolError("http_request 的 method 不合法")
    if not isinstance(raw_path, str):
        raise ProtocolError("http_request 的 raw_path 必须是字符串")
    if not raw_path:
        raw_path = "/"
    if not isinstance(query_string, str):
        raise ProtocolError("http_request 的 query_string 必须是字符串")
    if scheme not in ("http", "https"):
        raise ProtocolError("http_request 的 scheme 不合法")
    if not isinstance(host, str) or not host:
        raise ProtocolError("http_request 缺少 host")
    if not isinstance(body_text, str):
        raise ProtocolError("body_base64 必须是字符串")
    headers = _filter_request_headers(_validate_header_list(message.get("headers")))
    try:
        header_bytes = tuple(
            (name.encode("latin-1"), value.encode("latin-1"))
            for name, value in headers)
        path_bytes = raw_path.encode("latin-1")
        query_bytes = query_string.encode("latin-1")
    except UnicodeEncodeError:
        raise ProtocolError("路径或查询无法按 latin-1 编码")
    if body_text:
        try:
            body = base64.b64decode(body_text.encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            raise ProtocolError("body_base64 不是合法 base64")
    else:
        body = b""
    request = RemoteHttpRequest(
        method=method.upper(), raw_path=path_bytes, query_string=query_bytes,
        headers=header_bytes, body=body, scheme=scheme, host=host)
    return request_id, request


def encode_http_response(request_id: str, response: RemoteHttpResponse) -> dict:
    """把远程应用响应转换为 results 条目；保留重复头与二进制体。"""
    status = int(response.status)
    if not 100 <= status <= 599:
        raise ProtocolError("响应状态码超出 100–599")
    headers = [
        (bytes(name).decode("latin-1"), bytes(value).decode("latin-1"))
        for name, value in response.headers
    ]
    headers = _filter_response_headers(_validate_header_list(
        [[name, value] for name, value in headers]))
    body = bytes(response.body)
    return {
        "id": request_id,
        "status": status,
        "headers": [[name, value] for name, value in headers],
        "body_base64": base64.b64encode(body).decode("ascii") if body else "",
    }
