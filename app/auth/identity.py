"""请求主体与作者快照。

- Principal：不可变主体，root 或远程账号；授权集合为只读集合，None 表示全部店铺
- ActorSnapshot：可供业务与审计读取的作者快照，留给后续任务使用
- 当前主体只存在于请求上下文（ContextVar），不提供全局可写的「当前用户」

没有 HTTP 上下文的本机直接调用（后台线程、启动流程、桌面控制）按 root 处理。
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass

ROLE_ROOT = "root"
ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"
ROLE_VISITOR = "visitor"
ROLE_ANONYMOUS = "anonymous"

# 远程账号可以使用的身份；root 只能由本机入口获得
REMOTE_ROLES = (ROLE_ADMIN, ROLE_OPERATOR, ROLE_VISITOR)


@dataclass(frozen=True)
class Principal:
    """当前请求的主体。授权集合不可变，None 表示全部店铺。"""

    subject_id: str
    username: str
    role: str
    allowed_shop_uids: frozenset[str] | None = None

    @property
    def is_root(self) -> bool:
        return self.role == ROLE_ROOT

    @property
    def is_anonymous(self) -> bool:
        return self.role == ROLE_ANONYMOUS

    def can_access_shop_uid(self, shop_uid: str | None) -> bool:
        """能否访问该稳定店铺 UID；root 与「全部店铺」不受集合限制。"""
        if self.is_root:
            return True
        if self.is_anonymous:
            return False
        if self.allowed_shop_uids is None:
            return True
        return bool(shop_uid) and shop_uid in self.allowed_shop_uids


ROOT = Principal(subject_id="root", username="root", role=ROLE_ROOT, allowed_shop_uids=None)
ANONYMOUS = Principal(subject_id="", username="", role=ROLE_ANONYMOUS,
                      allowed_shop_uids=frozenset())

_UNSET = object()
_current: ContextVar = ContextVar("xm_principal", default=_UNSET)


def current_principal() -> Principal:
    """当前请求主体；没有请求上下文时按 root（本机直接调用）。"""
    value = _current.get()
    return ROOT if value is _UNSET else value


@contextlib.contextmanager
def use_principal(principal: Principal):
    token = _current.set(principal)
    try:
        yield principal
    finally:
        _current.reset(token)


@dataclass(frozen=True)
class ActorSnapshot:
    """作者快照：actor 是可直接展示的 root 或账号名。"""

    actor_id: str
    actor_name: str
    actor_role: str
    actor: str


def snapshot_of(principal: Principal) -> ActorSnapshot:
    if principal.is_root:
        return ActorSnapshot("root", "root", ROLE_ROOT, "root")
    if principal.is_anonymous:
        return ActorSnapshot("", "", ROLE_ANONYMOUS, ROLE_ANONYMOUS)
    return ActorSnapshot(principal.subject_id, principal.username, principal.role,
                         principal.username)


def actor_snapshot() -> ActorSnapshot:
    return snapshot_of(current_principal())
