"""公网连接配置：只保存规范化地址与 Windows DPAPI 密文。

文件位于主机级目录 data/remote-access/settings.json，不随业务代次切换；
不保存 enabled、会话 token、心跳期限或自动重连状态。保存不触发连接。
"""
from __future__ import annotations

import ipaddress
import re
import urllib.parse

from .. import config
from ..storage.files import atomic_json, read_json

SETTINGS_VERSION = 1

_DOMAIN_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class AddressError(ValueError):
    """公网地址或服务返回的 public_url 不是合法 http(s) origin。"""


def settings_path():
    return config.DATA_ROOT / "remote-access" / "settings.json"


def _normalize_host(host: str) -> str:
    if not host:
        raise AddressError("缺少主机名或 IP")
    # IPv6 字面量在 URL 中必须使用方括号；urlsplit 的 hostname 会去掉方括号
    if ":" in host:
        try:
            return f"[{ipaddress.IPv6Address(host)}]"
        except ipaddress.AddressValueError:
            raise AddressError("IPv6 地址格式不正确")
    try:
        return str(ipaddress.IPv4Address(host))
    except ipaddress.AddressValueError:
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise AddressError("域名格式不正确")
    if len(ascii_host) > 253:
        raise AddressError("域名过长")
    labels = ascii_host.split(".")
    if not labels or any(not _DOMAIN_LABEL.match(label) for label in labels):
        raise AddressError("域名格式不正确")
    return ascii_host


def _parse_origin(raw, *, allow_scheme_fill: bool) -> str:
    if not isinstance(raw, str):
        raise AddressError("地址必须是字符串")
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text) or any(ord(ch) < 0x20 for ch in text):
        raise AddressError("地址不能为空或包含空白字符")
    if "?" in text or "#" in text:
        raise AddressError("地址不接受 query 或 fragment")
    if "://" not in text:
        if not allow_scheme_fill:
            raise AddressError("地址必须包含 http 或 https 协议")
        text = "http://" + text
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        raise AddressError("地址格式不正确")
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise AddressError("只支持 http 或 https")
    if parsed.username is not None or parsed.password is not None:
        raise AddressError("地址不接受用户名或密码")
    if parsed.query or parsed.fragment:
        raise AddressError("地址不接受 query 或 fragment")
    if parsed.path not in ("", "/"):
        raise AddressError("地址只能是根路径，不接受业务路径前缀")
    try:
        hostname = parsed.hostname or ""
    except ValueError:
        raise AddressError("主机名格式不正确")
    host = _normalize_host(hostname)
    try:
        port = parsed.port
    except ValueError:
        raise AddressError("端口格式不正确")
    if port is not None and not (1 <= port <= 65535):
        raise AddressError("端口必须在 1–65535 之间")
    default_port = 80 if scheme == "http" else 443
    port_part = f":{port}" if port is not None and port != default_port else ""
    return f"{scheme}://{host}{port_part}"


def normalize_public_address(raw) -> str:
    """规范化用户填写的公网地址；未写协议时统一补 http。"""
    return _parse_origin(raw, allow_scheme_fill=True)


def validate_public_url(value) -> str:
    """校验中继握手返回的 public_url：必须是带协议的 http(s) origin。"""
    return _parse_origin(value, allow_scheme_fill=False)


def load_settings() -> dict:
    """读取已保存配置；缺失或无法解析时按未配置处理。"""
    path = settings_path()
    if not path.exists():
        return {"address": "", "protected_key": None}
    try:
        data = read_json(path)
    except (OSError, ValueError, TypeError):
        return {"address": "", "protected_key": None}
    if not isinstance(data, dict):
        return {"address": "", "protected_key": None}
    address = data.get("public_address")
    if not isinstance(address, str):
        address = ""
    protected = data.get("protected_key")
    if not isinstance(protected, str) or not protected:
        protected = None
    return {"address": address, "protected_key": protected}


def save_settings(address: str, protected_key: str | None) -> None:
    """原子保存规范化地址与 base64 密文；不写入运行状态。"""
    atomic_json(settings_path(), {
        "version": SETTINGS_VERSION,
        "public_address": address,
        "protected_key": protected_key,
    })
