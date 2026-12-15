"""远程连接端点：内网开放状态与开关，以及远程入口内部目标准备。

- 连接配置只允许本机 root；远程 admin 只使用既有账号与店铺授权端点
- 状态读取不写管理事件；成功开启或关闭发布一条 #121 管理事件
- 内网地址由本机网卡识别，不访问互联网探测，也不用回环地址冒充手机链接
"""
from __future__ import annotations

import os
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from ...auth.access import require_root
from ...auth.events import build_event, emit_management_event
from ...auth.identity import actor_snapshot
from ...errors import ApiError
from ..access import local_request

router = APIRouter(prefix="/remote", tags=["远程连接"])
RootDep = Annotated[object, Depends(require_root())]


class LanSwitch(BaseModel):
    enabled: bool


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


def _publish(action: str, *, changes: dict) -> None:
    """成功的管理动作发布到 #121 事件合同；正文只含非敏感字段。"""
    emit_management_event(build_event(
        action, actor_snapshot=actor_snapshot(), target={"connection": "lan"},
        changes=changes))


@router.get("/state", summary="远程连接状态")
def remote_state(request: Request, _: RootDep):
    """内网状态、实际端口与链接，以及公网能力占位状态。"""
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
