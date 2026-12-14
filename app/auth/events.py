"""管理事件接入：账号与授权变更成功后发布一条事件。

本阶段不落盘、不建多订阅总线：只保留一个 recorder 位置，后续任务安装 JSONL
记录器即可。事件正文只允许非敏感字段——账号 ID、名称、身份、店铺 UID、
状态与「凭证已更改」标记，不能带密码、派生值、Cookie 或内部秘密。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from .. import config
from .identity import ActorSnapshot

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManagementEvent:
    event_id: str
    created_at: str
    actor_snapshot: ActorSnapshot
    action: str
    target: dict
    changes: dict


_recorder: Callable[[ManagementEvent], None] | None = None


def install_management_recorder(callback) -> None:
    """安装唯一 recorder；传 None 取消安装。"""
    global _recorder
    _recorder = callback


def build_event(action: str, *, actor_snapshot: ActorSnapshot,
                target: dict | None = None, changes: dict | None = None) -> ManagementEvent:
    """构造待发布事件：补齐事件 ID 与时间，正文按调用方给出的非敏感字段。"""
    from ..db import new_uid

    return ManagementEvent(
        event_id=new_uid(), created_at=config.now_iso(), actor_snapshot=actor_snapshot,
        action=action, target=dict(target or {}), changes=dict(changes or {}))


def emit_management_event(event: ManagementEvent) -> None:
    """操作已提交后发布事件。

    recorder 异常不把已成功的操作改成失败、不回滚账号事务：只写一条不含事件正文的
    服务日志，不重试、不建补偿队列。
    """
    if _recorder is None:
        return
    try:
        _recorder(event)
    except Exception:
        log.warning("management event recorder failed: action=%s target=%s",
                    event.action,
                    event.target.get("id") or event.target.get("username") or "")
