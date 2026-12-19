"""远程连接端点：内网开放状态与开关、公网配置与连接，以及远程入口内部目标准备。

- 连接配置只允许本机 root；远程 admin 只使用既有账号与店铺授权端点
- 状态读取不写管理事件；成功开启或关闭发布一条 #121 管理事件
- 内网地址由本机网卡识别，不访问互联网探测，也不用回环地址冒充手机链接
- 公网配置只保存地址与 Key 密文，不自动连接；连接握手与转发在公网连接器
"""
from __future__ import annotations

import base64
import binascii
import os
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from ...auth.access import require_root
from ...auth.events import build_event, emit_management_event
from ...auth.identity import actor_snapshot
from ...errors import ApiError
from ...remote import secrets as remote_secrets
from ...remote import settings as remote_settings
from ..access import local_request

router = APIRouter(prefix="/remote", tags=["远程连接"])
RootDep = Annotated[object, Depends(require_root())]


class LanSwitch(BaseModel):
    enabled: bool


class PublicConfigIn(BaseModel):
    address: str
    key: str | None = None


def _manager(request: Request):
    manager = getattr(request.app.state, "remote", None)
    if manager is None:
        raise ApiError(
            "REMOTE_UNAVAILABLE", "远程访问组件没有装配", status=503,
            hint="应用生命周期尚未完成装配，请稍后重试",
            user_message="远程访问暂时不可用",
            user_hint="请稍后重试；若一直如此，请重新启动程序")
    return manager


def _local_api_base(request: Request) -> str | None:
    """内部 API 的实际地址：优先启动器注入值，其次本次真实监听端口。

    合并入口（app.main）把页面与 API 放在同一端口，这里用 ASGI server 的
    实际端口构造 127.0.0.1 目标；不使用客户端 Host 或转发头，也不猜固定端口。
    """
    injected = (os.environ.get("XM_API_BASE") or "").strip()
    if injected:
        return injected
    server = request.scope.get("server")
    port = server[1] if isinstance(server, tuple) and len(server) == 2 else None
    if not port:
        return None
    return f"http://127.0.0.1:{int(port)}"


def prepare_remote_target(request: Request, manager) -> str | None:
    """开启内网或接入公网之前准备远程应用；无法确定目标时返回 None。

    双端口与合并入口都适用；#125 的公网连接同样调用这里，确保不开启内网
    也能准备远程应用。
    """
    api_base = _local_api_base(request)
    if api_base is None:
        return None
    return manager.prepare_remote_application(api_base)


def _publish(action: str, *, changes: dict, connection: str = "lan") -> None:
    """成功的管理动作发布到 #121 事件合同；正文只含非敏感字段。"""
    emit_management_event(build_event(
        action, actor_snapshot=actor_snapshot(),
        target={"connection": connection}, changes=changes))


@router.get("/state", summary="远程连接状态")
def remote_state(request: Request, _: RootDep):
    """内网状态、实际端口与链接，以及公网连接器只读快照。"""
    return _manager(request).connection_status()


@router.put("/lan", summary="开启或关闭内网访问")
def set_lan(body: LanSwitch, request: Request, _: RootDep):
    """仅本机 root 与同源请求；请求体只接受 enabled。"""
    local_request(request, scope="REMOTE", header="x-xm-remote", label="远程连接")
    manager = _manager(request)
    if body.enabled and prepare_remote_target(request, manager) is None:
        raise ApiError(
            "REMOTE_TARGET_UNAVAILABLE", "无法确定内部 API 地址", status=503,
            hint="启动器未注入 XM_API_BASE，且本次请求没有可用的监听端口",
            user_message="内网访问没有开启成功",
            user_hint="请通过启动器或桌面程序重新打开 XM-IMS")
    before = manager.connection_status()
    status = manager.set_lan_enabled(body.enabled)
    # 状态没有变化（重复开启或关闭已关闭的入口）不记管理事件，避免审计噪声
    if before["lan"]["state"] != status["lan"]["state"]:
        _publish("remote.lan_enabled" if body.enabled else "remote.lan_disabled",
                 changes={"enabled": body.enabled, "port": status["lan"].get("port"),
                          "previous_state": before["lan"]["state"]})
    return status


# ---------- 公网连接 ----------

def _public_config_required(request) -> None:
    local_request(request, scope="REMOTE", header="x-xm-remote", label="远程连接")


def _existing_key_matches(protected: str | None, provided: str) -> bool:
    """比较语义上的 Key 是否相同；不把随机变化的密文当作变更。"""
    if not protected:
        return False
    try:
        ciphertext = base64.b64decode(protected.encode("ascii"), validate=True)
        return remote_secrets.unprotect(ciphertext) == provided
    except (ValueError, UnicodeError, binascii.Error, remote_secrets.SecretError):
        return False


@router.get("/public/config", summary="读取公网连接配置")
def get_public_config(request: Request, _: RootDep):
    """只返回地址与是否已保存 Key，不返回 Key 原文或密文。"""
    stored = remote_settings.load_settings()
    return {"address": stored["address"], "has_key": bool(stored["protected_key"])}


@router.put("/public/config", summary="保存公网连接配置")
async def set_public_config(body: PublicConfigIn, request: Request, _: RootDep):
    """仅本机 root 与同源；保存地址与可选新 Key，不自动发起连接。"""
    _public_config_required(request)
    manager = _manager(request)
    try:
        address = remote_settings.normalize_public_address(body.address)
    except remote_settings.AddressError as exc:
        raise ApiError(
            "REMOTE_PUBLIC_ADDRESS_INVALID", f"公网地址格式不合法：{exc}", status=400,
            hint="填写 http(s) origin，可为域名或 IP 加可选端口；不接受用户名密码、路径、query 或 fragment",
            user_message="公网地址格式不正确",
            user_hint="填写域名或 IP（可带端口），例如 https://relay.example.com 或 203.0.113.10:8080")
    stored = remote_settings.load_settings()
    old_address = stored["address"]
    old_protected = stored["protected_key"]
    provided = body.key if body.key not in (None, "") else None
    key_changed = False
    new_protected = old_protected
    if provided is not None and not _existing_key_matches(old_protected, provided):
        key_changed = True
        try:
            ciphertext = remote_secrets.protect(provided)
        except remote_secrets.SecretError:
            raise ApiError(
                "REMOTE_PUBLIC_KEY_SAVE_FAILED", "无法使用当前 Windows 用户的 DPAPI 保存连接 Key",
                status=500,
                hint="CryptProtectData 在当前环境不可用或失败，未保存任何配置",
                user_message="无法安全保存连接 Key",
                user_hint="请确认程序运行在 Windows 当前用户下后重试")
        new_protected = base64.b64encode(ciphertext).decode("ascii")
    address_changed = address != old_address
    if not address_changed and not key_changed:
        # 语义上没有变化：不重复写文件，也不记审计
        return {"address": old_address, "has_key": bool(old_protected)}
    remote_settings.save_settings(address, new_protected)
    # 已开启时修改地址或 Key：关闭旧连接并停止重试，由用户重新确认连接
    previous = manager.connection_status().get("public") or {}
    if previous.get("enabled") or previous.get("status") not in (None, "closed"):
        await manager.disconnect_public()
    after = manager.connection_status().get("public") or {}
    _publish(
        "remote.public_config_updated", connection="public",
        changes={
            "address": address,
            "key_changed": key_changed,
            "status": after.get("status", "closed"),
        })
    return {"address": address, "has_key": bool(new_protected)}


@router.post("/public/connect", summary="开启公网连接")
async def connect_public(request: Request, _: RootDep):
    """仅本机 root 与同源；按已保存配置设置本次 enabled 并发起握手。"""
    _public_config_required(request)
    manager = _manager(request)
    if prepare_remote_target(request, manager) is None:
        raise ApiError(
            "REMOTE_TARGET_UNAVAILABLE", "无法确定内部 API 地址", status=503,
            hint="启动器未注入 XM_API_BASE，且本次请求没有可用的监听端口",
            user_message="公网连接没有开启成功",
            user_hint="请通过启动器或桌面程序重新打开 XM-IMS")
    previous = manager.connection_status().get("public") or {}
    await manager.connect_public()
    status = manager.connection_status()
    public = status.get("public") or {}
    if previous.get("status") != "connected" and public.get("status") == "connected":
        address = remote_settings.load_settings()["address"]
        _publish(
            "remote.public_connected", connection="public",
            changes={"address": address, "status": "connected"})
    return status


@router.post("/public/disconnect", summary="关闭公网连接")
async def disconnect_public(request: Request, _: RootDep):
    """仅本机 root 与同源；停止连接与重试并通知中继断开。"""
    _public_config_required(request)
    manager = _manager(request)
    previous = manager.connection_status().get("public") or {}
    await manager.disconnect_public()
    status = manager.connection_status()
    public = status.get("public") or {}
    if previous.get("enabled") or previous.get("status") not in (None, "closed"):
        address = remote_settings.load_settings()["address"]
        _publish(
            "remote.public_disconnected", connection="public",
            changes={
                "address": address,
                "status": public.get("status", "closed"),
                "previous_status": previous.get("status"),
            })
    return status
