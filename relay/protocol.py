"""中继协议 v1：常量、消息校验、头部规则与错误结构。

服务端各模块与 #125 主机客户端都执行本模块的同一份合同，人类可读的权威
说明见 relay/PROTOCOL.md。不要在其它模块复制这里的限额、时间或头处理规则。
"""

from __future__ import annotations

import base64
import binascii
import json

PROTOCOL_VERSION = 1
CONTROL_PREFIX = "/_xm_relay/v1"

# 时间合同：心跳 60 秒一次，确认 30 秒超时，poll 最长 25 秒，业务等待 600 秒
HEARTBEAT_INTERVAL_SECONDS = 60
HEARTBEAT_TIMEOUT_SECONDS = 30
POLL_WAIT_SECONDS = 25
BUSINESS_TIMEOUT_SECONDS = 600

# 容量限额：约束缓冲内存，不提供访问者配额或限流
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_RESULTS_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_CONTROL_BYTES = 8 * 1024
DEFAULT_POLL_BATCH_BYTES = 20 * 1024 * 1024

# 错误码：客户端据此区分错误 Key、主机占用、网络异常与旧会话失效
BAD_REQUEST = "BAD_REQUEST"
PROTOCOL_VERSION_UNSUPPORTED = "PROTOCOL_VERSION_UNSUPPORTED"
KEY_REJECTED = "KEY_REJECTED"
KEY_UNAVAILABLE = "KEY_UNAVAILABLE"
SESSION_INVALID = "SESSION_INVALID"
SESSION_BUSY = "SESSION_BUSY"
SESSION_REVOKED = "SESSION_REVOKED"
POLL_IN_PROGRESS = "POLL_IN_PROGRESS"
ACK_UNKNOWN_HEARTBEAT = "ACK_UNKNOWN_HEARTBEAT"
METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
UNKNOWN_CONTROL_PATH = "UNKNOWN_CONTROL_PATH"
PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
NO_ACTIVE_HOST = "NO_ACTIVE_HOST"
BUSINESS_TIMEOUT = "BUSINESS_TIMEOUT"
INTERNAL_ERROR = "INTERNAL_ERROR"

_STATUS_BY_CODE = {
    BAD_REQUEST: 400,
    PROTOCOL_VERSION_UNSUPPORTED: 400,
    KEY_REJECTED: 401,
    SESSION_INVALID: 401,
    SESSION_BUSY: 409,
    POLL_IN_PROGRESS: 409,
    ACK_UNKNOWN_HEARTBEAT: 409,
    METHOD_NOT_ALLOWED: 405,
    UNKNOWN_CONTROL_PATH: 404,
    PAYLOAD_TOO_LARGE: 413,
    KEY_UNAVAILABLE: 503,
    NO_ACTIVE_HOST: 503,
    SESSION_REVOKED: 503,
    BUSINESS_TIMEOUT: 504,
    INTERNAL_ERROR: 500,
}

# 逐跳头：不得转发给主机或浏览器
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection",
})
# 公网请求不得伪装内部身份：#121 只信任本机来源的签名头
_INTERNAL_EXACT = frozenset({"forwarded", "x-real-ip"})
_INTERNAL_PREFIXES = ("x-forwarded-", "x-xm-internal-", "x-xm-relay-")
# Host 由消息的 host 字段提供，避免头部与字段各说一套
_REQUEST_ONLY_DROP = frozenset({"host"})


class RelayError(Exception):
    """协议错误：所有对外错误都用 {error:{code,message}} 结构返回。"""

    def __init__(self, code, message, status=None):
        self.code = code
        self.message = message
        self.status = _STATUS_BY_CODE.get(code, 500) if status is None else status
        super().__init__(message)

    def payload(self):
        return {"error": {"code": self.code, "message": self.message}}


def is_control_path(path):
    """控制区域固定为前缀本身及其子路径，未知子路径不转发给主机。"""
    return path == CONTROL_PREFIX or path.startswith(CONTROL_PREFIX + "/")


def _connection_tokens(headers):
    tokens = set()
    for name, value in headers:
        if name.lower() == "connection":
            for token in value.split(","):
                token = token.strip().lower()
                if token:
                    tokens.add(token)
    return tokens


def filter_request_headers(headers):
    """剥离逐跳头、Connection 点名的头与内部身份头，保留 Cookie、X-Shop-Id 等。"""
    tokens = _connection_tokens(headers)
    result = []
    for name, value in headers:
        lower = name.lower()
        if lower in _HOP_BY_HOP or lower in tokens:
            continue
        if lower in _INTERNAL_EXACT or lower.startswith(_INTERNAL_PREFIXES):
            continue
        if lower in _REQUEST_ONLY_DROP:
            continue
        result.append([name, value])
    return result


def filter_response_headers(headers):
    """剥离逐跳头；Content-Length 留给适配层按实际 body 重新生成。

    Set-Cookie 等端到端头保持逐条原样，不转成字典也不合并。
    """
    tokens = _connection_tokens(headers)
    result = []
    for name, value in headers:
        lower = name.lower()
        if lower in _HOP_BY_HOP or lower in tokens:
            continue
        result.append([name, value])
    return result


def _is_writable_header_text(text):
    """HTTP 写出层按 latin-1 严格编码头部；无法编码的名称或值发不出去。"""
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def validate_headers(value):
    """校验二维 [name, value] 列表，拒绝换行与非法名称，防止头部注入。

    同时要求名称与值可按 latin-1 写出：这一约束由 HTTP 适配层的实际编码方式
    决定，在整批提交前拒绝，避免响应写出一半才失败。
    """
    if not isinstance(value, list):
        raise RelayError(BAD_REQUEST, "headers 必须是二维列表")
    result = []
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise RelayError(BAD_REQUEST, "headers 的每一项必须是 [name, value]")
        name, header_value = item
        if not isinstance(name, str) or not name:
            raise RelayError(BAD_REQUEST, "header 名称必须是非空字符串")
        if not isinstance(header_value, str):
            raise RelayError(BAD_REQUEST, "header 值必须是字符串")
        if "\r" in name or "\n" in name or ":" in name:
            raise RelayError(BAD_REQUEST, "header 名称包含非法字符")
        if not _is_writable_header_text(name):
            raise RelayError(BAD_REQUEST, "header 名称无法按 latin-1 写出")
        if "\r" in header_value or "\n" in header_value:
            raise RelayError(BAD_REQUEST, "header 值包含非法字符")
        if not _is_writable_header_text(header_value):
            raise RelayError(BAD_REQUEST, "header 值无法按 latin-1 写出")
        result.append([name, header_value])
    return result


def encode_body(body):
    """空 body 编码为空字符串，非空 body 使用标准 base64。"""
    return base64.b64encode(body).decode("ascii") if body else ""


def decode_body(text, limit):
    if not isinstance(text, str):
        raise RelayError(BAD_REQUEST, "body_base64 必须是字符串")
    if not text:
        return b""
    try:
        body = base64.b64decode(text.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        raise RelayError(BAD_REQUEST, "body_base64 不是合法 base64")
    if len(body) > limit:
        raise RelayError(PAYLOAD_TOO_LARGE, f"body 超过 {limit} 字节上限")
    return body


def encode_message(message):
    """消息统一紧凑编码；poll 直接拼接这些片段，不重复编码大 body。"""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


def heartbeat_message(heartbeat_id):
    return {
        "type": "heartbeat",
        "heartbeat_id": heartbeat_id,
        "next_heartbeat_in": HEARTBEAT_INTERVAL_SECONDS,
    }


def validate_handshake(payload):
    if not isinstance(payload, dict):
        raise RelayError(BAD_REQUEST, "请求体必须是 JSON 对象")
    key = payload.get("key")
    version = payload.get("protocol_version")
    if not isinstance(key, str) or not key:
        raise RelayError(BAD_REQUEST, "缺少 key")
    if not isinstance(version, int) or isinstance(version, bool):
        raise RelayError(BAD_REQUEST, "protocol_version 必须是整数")
    if version != PROTOCOL_VERSION:
        raise RelayError(PROTOCOL_VERSION_UNSUPPORTED, f"协议版本必须是 {PROTOCOL_VERSION}")
    return key


def validate_results(payload, body_limit):
    """先校验整批结构，再由会话层提交；任一条不合格即整批拒绝。"""
    if not isinstance(payload, dict):
        raise RelayError(BAD_REQUEST, "请求体必须是 JSON 对象")
    results = payload.get("results")
    if not isinstance(results, list):
        raise RelayError(BAD_REQUEST, "results 必须是数组")
    normalized = []
    for item in results:
        if not isinstance(item, dict):
            raise RelayError(BAD_REQUEST, "results 的每一项必须是对象")
        request_id = item.get("id")
        status = item.get("status")
        if not isinstance(request_id, str) or not request_id:
            raise RelayError(BAD_REQUEST, "结果缺少 id")
        if not isinstance(status, int) or isinstance(status, bool) or not 100 <= status <= 599:
            raise RelayError(BAD_REQUEST, "结果 status 必须是 100–599 的整数")
        headers = filter_response_headers(validate_headers(item.get("headers")))
        body = decode_body(item.get("body_base64"), body_limit)
        normalized.append({
            "id": request_id,
            "status": status,
            "headers": headers,
            "body": body,
        })
    return normalized
