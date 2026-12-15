"""唯一权限规则与可信入口上下文。

- ACTIONS 是全部可用动作，角色到动作的映射只在本模块维护；端点调用
  require_action(action) 表达业务意图，不各写角色 if/else
- 店铺范围判定同样只在这里：root/admin 全部店铺，operator/visitor 按授权集合
- 入口上下文用于 web 进程 → API 进程的信任衔接：web 用本次进程共享秘密对
  入口种类、方法、路径、查询、原始 Host 与 scheme 做 HMAC 签名，API 验签后
  才相信「这条请求来自可信入口」。签名无效直接拒绝，绝不回退为本机免登录。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
from dataclasses import dataclass

from ..errors import ApiError
from .identity import (ROLE_ADMIN, ROLE_ANONYMOUS, ROLE_OPERATOR, ROLE_ROOT, ROLE_VISITOR,
                       Principal, current_principal)

# ---------- 动作 ----------

READ = "business.read"
SKU_CREATE = "sku.create"
SKU_UPDATE = "sku.update"
SPU_CREATE = "spu.create"
SPU_UPDATE = "spu.update"
INVENTORY_IN = "inventory.in"
INVENTORY_OUT = "inventory.out"
INVENTORY_ADJUST = "inventory.adjust"
FIELD_MANAGE = "field.manage"
SHOP_MANAGE = "shop.manage"
SHOP_ACCESS_MANAGE = "shop.access.manage"
HISTORY_READ = "history.read"
AUDIT_READ = "audit.read"

ACTIONS = (
    READ, SKU_CREATE, SKU_UPDATE, SPU_CREATE, SPU_UPDATE,
    INVENTORY_IN, INVENTORY_OUT, INVENTORY_ADJUST,
    FIELD_MANAGE, SHOP_MANAGE, SHOP_ACCESS_MANAGE, HISTORY_READ, AUDIT_READ,
)

_BUSINESS = (READ, SKU_CREATE, SKU_UPDATE, SPU_CREATE, SPU_UPDATE,
             INVENTORY_IN, INVENTORY_OUT, INVENTORY_ADJUST, FIELD_MANAGE, SHOP_MANAGE)

_ROLE_ACTIONS = {
    ROLE_ROOT: frozenset(ACTIONS),
    # 管理员：全部业务管理；不能配置账号、身份、连接、同步恢复或程序更新
    ROLE_ADMIN: frozenset(_BUSINESS + (SHOP_ACCESS_MANAGE, HISTORY_READ, AUDIT_READ)),
    # 操作员：授权店铺内读取 + 新增 SKU/SPU + 三类库存操作
    ROLE_OPERATOR: frozenset((READ, SKU_CREATE, SPU_CREATE,
                              INVENTORY_IN, INVENTORY_OUT, INVENTORY_ADJUST, HISTORY_READ)),
    # 访客：授权店铺内只读
    ROLE_VISITOR: frozenset((READ,)),
}


def has_action(principal: Principal, action: str) -> bool:
    if principal.role == ROLE_ANONYMOUS:
        return False
    return action in _ROLE_ACTIONS.get(principal.role, frozenset())


def actions_of(principal: Principal) -> list[str]:
    """当前主体可执行的动作，按 ACTIONS 顺序；供 /auth/me 与页面能力判断。"""
    if principal.role == ROLE_ANONYMOUS:
        return []
    allowed = _ROLE_ACTIONS.get(principal.role, frozenset())
    return [action for action in ACTIONS if action in allowed]


def _authenticated() -> Principal:
    principal = current_principal()
    if principal.role == ROLE_ANONYMOUS:
        raise ApiError(
            "AUTH_REQUIRED", "请求未携带有效登录会话", status=401,
            hint="先 POST /api/v1/auth/login 建立会话；Cookie 会话失效后需要重新登录",
            user_message="登录状态已失效",
            user_hint="请重新登录后继续")
    return principal


def require_action(action: str):
    """FastAPI 依赖：要求已登录且具备该动作。"""

    def dependency() -> Principal:
        principal = _authenticated()
        if not has_action(principal, action):
            raise ApiError(
                "PERMISSION_DENIED", f"当前身份没有执行 {action} 的权限", status=403,
                hint=f"所需动作：{action}；当前身份：{principal.role}",
                user_message="当前账号没有这项操作权限",
                user_hint="如需调整，请联系管理员")
        return principal

    return dependency


def require_root():
    """FastAPI 依赖：仅本机 root 可用（主机维护、程序更新、同步恢复）。"""

    def dependency() -> Principal:
        principal = _authenticated()
        if not principal.is_root:
            raise ApiError(
                "PERMISSION_DENIED", "该操作仅限本机主机账户", status=403,
                hint="主机维护、程序更新与同步恢复只允许本机 root",
                user_message="该功能仅限本机使用",
                user_hint="请在运行本程序的电脑上操作")
        return principal

    return dependency


def shop_scope(principal: Principal) -> frozenset[str] | None:
    """可见店铺的稳定 UID 集合；None 表示全部店铺。"""
    if principal.is_root:
        return None
    if principal.allowed_shop_uids is None:
        return None
    return principal.allowed_shop_uids


def can_access_shop(principal: Principal, shop_uid: str | None) -> bool:
    return principal.can_access_shop_uid(shop_uid)


# ---------- 可信入口上下文 ----------

CONTEXT_HEADER = "X-XM-Internal-Context"
SIGNATURE_HEADER = "X-XM-Internal-Signature"
SECRET_ENV = "XM_INTERNAL_ACCESS_SECRET"

ENTRY_LOCAL = "local"
ENTRY_REMOTE = "remote"


def internal_secret() -> str | None:
    """本次进程使用的内部秘密；既没有注入也没有生成时返回 None。

    None 表示当前是本机直连/单进程形态：页面与 API 之间不需要签名上下文，
    API 按真实回环客户端判断本机 root。需要区分远程入口的部署（launcher、
    桌面外壳）必须注入该环境变量；合并入口由 ensure_process_secret 在进程内
    生成一次。
    """
    import os

    return os.environ.get(SECRET_ENV) or _PROCESS_SECRET


_PROCESS_SECRET: str | None = None
_PROCESS_SECRET_LOCK = threading.Lock()


def ensure_process_secret() -> str:
    """取本次进程的内部秘密，缺失时生成一次。

    合并入口（app.main）的页面、代理与 API 在同一个进程：远程应用的签名与
    验签共用这份进程级秘密，因此只需要进程内一致，不写环境变量、不落盘。
    双进程启动器与桌面外壳已注入时直接沿用注入值，不覆盖。
    """
    global _PROCESS_SECRET
    existing = internal_secret()
    if existing:
        return existing
    with _PROCESS_SECRET_LOCK:
        if _PROCESS_SECRET is None:
            _PROCESS_SECRET = secrets.token_hex(32)
        return _PROCESS_SECRET


@dataclass(frozen=True)
class EntryContext:
    entry: str
    method: str
    path: str
    query: str
    host: str
    scheme: str

    @property
    def is_local(self) -> bool:
        return self.entry == ENTRY_LOCAL


def _encode(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(value: str) -> dict:
    padding = "=" * (-len(value) % 4)
    raw = base64.urlsafe_b64decode(value + padding)
    return json.loads(raw.decode("utf-8"))


def sign_context(secret: str, *, entry: str, method: str, path: str, query: str,
                 host: str, scheme: str) -> dict[str, str]:
    """构造签名头；只用于进程间请求，不发给浏览器。"""
    payload = _encode({"v": 1, "entry": entry, "method": method.upper(),
                       "path": path, "query": query or "", "host": host or "",
                       "scheme": scheme or ""})
    signature = hmac.new(secret.encode("utf-8"), payload.encode("ascii"),
                         hashlib.sha256).hexdigest()
    return {CONTEXT_HEADER: payload, SIGNATURE_HEADER: signature}


def parse_context(headers) -> EntryContext | None:
    """解析并验证入口上下文。

    返回 None 表示没有上下文头（真实本机直连）；只要出现上下文头就必须验签通过，
    伪造或过期一律拒绝，不能退回本机免登录。
    """
    payload = headers.get(CONTEXT_HEADER)
    signature = headers.get(SIGNATURE_HEADER)
    if not payload and not signature:
        return None
    secret = internal_secret()
    if not payload or not signature or not secret:
        raise _trust_error()
    expected = hmac.new(secret.encode("utf-8"), payload.encode("ascii"),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise _trust_error()
    try:
        data = _decode(payload)
    except (ValueError, TypeError):
        raise _trust_error()
    entry = data.get("entry")
    if entry not in (ENTRY_LOCAL, ENTRY_REMOTE):
        raise _trust_error()
    return EntryContext(entry=entry, method=str(data.get("method", "")),
                        path=str(data.get("path", "")), query=str(data.get("query", "")),
                        host=str(data.get("host", "")), scheme=str(data.get("scheme", "")))


def _trust_error() -> ApiError:
    return ApiError(
        "AUTH_TRUST_INVALID", "请求来源校验失败", status=403,
        hint="内部入口签名无效或缺失；该头只由本程序的页面进程生成",
        user_message="请求来源无法验证",
        user_hint="请刷新页面后重试；若一直如此，请重新启动程序")
