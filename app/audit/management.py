"""主机级 Audit Logs：消费管理事件并按行追加到主机本地 JSONL。

存储位置固定在 `config.DATA_ROOT / "remote-access" / "audit.jsonl"`：它与账号库同处
主机级目录，不随 active.json 的业务代次切换，也不进入业务 Git 快照。

只保留白名单内的非敏感字段。每次写入单独打开、追加一行、关闭，不使用常驻句柄、
后台队列、轮转或自动清理；损坏与截断修复同样不在本模块处理。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from .. import config
from ..errors import ApiError
from ..storage.files import dump

# 允许落盘的事件动作：账号、授权、登录登出等已提交的管理变更
ACTIONS = frozenset({
    "auth.login", "auth.logout",
    "account.create", "account.update", "account.delete", "account.password_reset",
    "account.shops_update",
})

# target 允许出现的键：账号稳定 ID、展示名、身份、店铺范围标识
TARGET_KEYS = ("id", "username", "role", "shop_uid", "name")
# changes 允许出现的键：范围与状态标记，不含密码、盐、派生值、Cookie 或秘密
CHANGES_KEYS = ("scope", "shop_uids", "deleted", "logged_in", "logged_out",
                "credentials_changed", "sessions_revoked", "username", "role")

# 追加写互斥：同一进程内两个请求可能并发写同一文件，只保证不交错
_lock = threading.Lock()


def audit_path() -> Path:
    return config.DATA_ROOT / "remote-access" / "audit.jsonl"


def unreadable(detail: str) -> ApiError:
    """已有日志读不出来时明确报错：不自动截断、删除或跳过记录。"""
    return ApiError(
        "AUDIT_LOG_UNREADABLE", f"主机操作日志无法读取：{detail}", status=500,
        hint="可备份并移走 data/remote-access/audit.jsonl 后重试；程序不会自动改写已有日志",
        user_message="读取操作日志失败",
        user_hint="请稍后重试；若一直失败，请检查程序数据目录下 remote-access/audit.jsonl")


def _pick(source: dict, allowed) -> dict:
    return {key: source[key] for key in allowed if key in source}


def record_of(event) -> dict:
    """管理事件 → 落盘记录；只取白名单字段，其余（含任何凭证）一律丢弃。"""
    snapshot = event.actor_snapshot
    return {
        "event_id": event.event_id,
        "created_at": event.created_at,
        "action": event.action,
        "actor": {"id": snapshot.actor_id or None,
                  "name": snapshot.actor_name or snapshot.actor or None,
                  "role": snapshot.actor_role or None},
        "target": _pick(dict(event.target or {}), TARGET_KEYS),
        "changes": _pick(dict(event.changes or {}), CHANGES_KEYS),
    }


def append(event) -> None:
    """追加一条事件记录。

    事件由已提交的管理操作发布，写失败只向上抛给发射器记录服务日志，
    不改变已提交的操作结果，也不在本阶段建补偿。
    """
    if event.action not in ACTIONS:
        return
    line = dump(record_of(event))
    path = audit_path()
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line + "\n")


def install() -> None:
    """安装为 #121 管理事件的唯一 recorder。"""
    from ..auth.events import install_management_recorder

    install_management_recorder(append)


def read_all() -> list[dict]:
    """读取全部记录；文件不存在视为没有记录，不因查询创建文件。

    已有文件无法读取或某行无法解析时明确报错，不跳过、不截断、不删除任何行。
    """
    path = audit_path()
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise unreadable(str(exc))
    records = []
    # 只按写入端使用的 LF 切分：账号名里的 U+2028、U+2029、U+0085 属于合法 JSON 内容，
    # splitlines() 会把它们当作换行把记录拆断，导致整份日志无法查询
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError as exc:
            raise unreadable(f"第 {number} 行无法解析（{exc}）")
        if not isinstance(value, dict):
            raise unreadable(f"第 {number} 行不是事件对象")
        records.append(value)
    return records
