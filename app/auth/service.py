"""登录、会话、账号与店铺授权业务。

唯一的 AuthService 持有主机账号库；API 与页面进程共用同一实现。
所有校验先于写入，写成功后在同一事务提交账号与会话变更，再发布管理事件。
"""
from __future__ import annotations

import sqlite3

from .. import db
from ..errors import ApiError
from . import events
from .identity import (REMOTE_ROLES, ROLE_ADMIN, ROLE_OPERATOR, ROLE_VISITOR,
                       Principal, snapshot_of)
from .store import AccountStore

COOKIE_NAME = "xm_session"
SESSION_MAX_AGE = 365 * 24 * 60 * 60
MIN_PASSWORD_LENGTH = 8
MAX_USERNAME_LENGTH = 100
RESERVED_USERNAME_KEY = "root"


def _account_error(code: str, message: str, *, hint: str, user_message: str,
                   user_hint: str, status: int = 400) -> ApiError:
    return ApiError(code, message, hint=hint, status=status,
                    user_message=user_message, user_hint=user_hint)


def _record(action: str, principal: Principal, *, target: dict, changes: dict) -> None:
    """提交成功后发布一条管理事件：作者取当前主体快照，正文只含非敏感字段。"""
    events.emit_management_event(events.build_event(
        action, actor_snapshot=snapshot_of(principal), target=target, changes=changes))


def _invalid_credentials() -> ApiError:
    return _account_error(
        "AUTH_INVALID_CREDENTIALS", "用户名或密码不正确",
        hint="用户名与密码由管理员创建；系统不提供注册与自助找回",
        user_message="用户名或密码不正确", user_hint="请核对后重试", status=401)


class AuthService:
    def __init__(self, store: AccountStore | None = None):
        self.store = store or AccountStore()

    # ---------- 主体 ----------

    def principal_of(self, row: sqlite3.Row) -> Principal:
        """账号行 → 不可变主体。

        admin 固定可见全部店铺；operator/visitor 可选「全部」或指定集合。
        每次请求都重新读取，不使用登录时缓存的角色。
        """
        if row["role"] == ROLE_ADMIN:
            allowed = None
        elif row["shops_all"]:
            allowed = None
        else:
            allowed = frozenset(self.store.shop_uids(row["id"]))
        return Principal(subject_id=row["id"], username=row["username"], role=row["role"],
                         allowed_shop_uids=allowed)

    def session_principal(self, token: str | None) -> Principal | None:
        if not token:
            return None
        row = self.store.session_account(token)
        return self.principal_of(row) if row is not None else None

    # ---------- 登录 / 登出 ----------

    def login(self, username: str, password: str) -> tuple[Principal, str]:
        username = (username or "").strip()
        if not username or not password:
            raise _invalid_credentials()
        row = self.store.get_by_username(username)
        # 用户名不存在与密码错误返回同一错误，避免暴露账号是否存在
        if row is None or not self.store.verify_password(row["id"], password):
            raise _invalid_credentials()
        token = self.store.create_session(row["id"])
        principal = self.principal_of(row)
        _record("auth.login", principal,
                target={"id": row["id"], "username": row["username"], "role": row["role"]},
                changes={"logged_in": True})
        return principal, token

    def logout(self, token: str | None, principal: Principal | None) -> None:
        """撤销会话；只有确实存在会话时才记录成功登出事件。"""
        if not token:
            return
        self.store.revoke_session(token)
        if principal is not None and not principal.is_anonymous:
            _record("auth.logout", principal,
                    target={"id": principal.subject_id, "username": principal.username,
                            "role": principal.role},
                    changes={"logged_out": True})

    # ---------- 账号读取 ----------

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_accounts(self, principal: Principal) -> list[dict]:
        """root 查看全部账号；admin 只获得 operator/visitor 的公开资料与授权。"""
        out = []
        for row in self.store.list_accounts():
            if principal.role == ROLE_ADMIN and row["role"] not in (ROLE_OPERATOR, ROLE_VISITOR):
                continue
            item = self._public(row)
            item["scope"] = "all" if (row["role"] == ROLE_ADMIN or row["shops_all"]) else "listed"
            item["shop_ids"] = self._shop_ids(row["id"], all_shops=row["shops_all"])
            out.append(item)
        return out

    def get_account(self, account_id: str, principal: Principal) -> dict:
        row = self.store.get_account(account_id)
        if row is None:
            raise self._not_found(account_id)
        if principal.role == ROLE_ADMIN and row["role"] not in (ROLE_OPERATOR, ROLE_VISITOR):
            raise self._forbidden()
        item = self._public(row)
        item["scope"] = "all" if (row["role"] == ROLE_ADMIN or row["shops_all"]) else "listed"
        item["shop_ids"] = self._shop_ids(account_id, all_shops=row["shops_all"])
        return item

    # ---------- 账号写入 ----------

    def _validate_username(self, username: str) -> str:
        username = (username or "").strip()
        if not username:
            raise _account_error("ACCOUNT_NAME_INVALID", "账号名不能为空白",
                                 hint="账号名去除首尾空白后需要 1 个以上字符",
                                 user_message="账号名不能为空",
                                 user_hint="请输入账号名")
        if len(username) > MAX_USERNAME_LENGTH:
            raise _account_error("ACCOUNT_NAME_INVALID", "账号名过长",
                                 hint=f"账号名最长 {MAX_USERNAME_LENGTH} 个字符",
                                 user_message="账号名过长",
                                 user_hint=f"请使用不超过 {MAX_USERNAME_LENGTH} 个字符的账号名")
        if username.casefold() == RESERVED_USERNAME_KEY:
            raise _account_error("ACCOUNT_NAME_INVALID", "账号名 root 为本机保留名称",
                                 hint="root 是本机免登录身份，不能创建同名远程账号",
                                 user_message="该账号名不可用",
                                 user_hint="请换一个账号名")
        return username

    def _validate_password(self, password: str) -> str:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
            raise _account_error("ACCOUNT_PASSWORD_INVALID", "密码长度不足",
                                 hint=f"密码至少 {MIN_PASSWORD_LENGTH} 个字符；系统不禁用特殊字符",
                                 user_message="密码过短",
                                 user_hint=f"请设置至少 {MIN_PASSWORD_LENGTH} 个字符的密码")
        return password

    @staticmethod
    def _validate_role(role: str) -> str:
        if role not in REMOTE_ROLES:
            raise _account_error("ACCOUNT_ROLE_INVALID", f"不支持的身份：{role}",
                                 hint="身份只能是 admin / operator / visitor",
                                 user_message="账号身份无效",
                                 user_hint="请选择管理员、操作员或访客")
        return role

    def _ensure_unique(self, username: str, except_id: str | None = None) -> None:
        row = self.store.get_by_username(username)
        if row is not None and row["id"] != except_id:
            raise _account_error("ACCOUNT_NAME_EXISTS", f"账号名「{username}」已存在",
                                 hint="账号名不区分大小写且唯一，请换一个名称",
                                 user_message=f"账号名「{username}」已被使用",
                                 user_hint="账号名不能重复，请换一个名称", status=409)

    def create_account(self, body: dict, principal: Principal) -> dict:
        username = self._validate_username(body.get("username"))
        self._validate_password(body.get("password"))
        role = self._validate_role(body.get("role"))
        self._ensure_unique(username)
        scope, shop_uids = self._scope_from_body(body)
        account_id = self.store.create_account(username=username, password=body["password"],
                                               role=role, shop_uids=shop_uids,
                                               shops_all=(scope == "all"))
        row = self.store.get_account(account_id)
        _record("account.create", principal,
                target={"id": account_id, "username": username, "role": role},
                changes={"scope": scope, "shop_uids": list(shop_uids)})
        return self.get_account(account_id, principal) if principal.is_root else self._public(row)

    def update_account(self, account_id: str, body: dict, principal: Principal) -> dict:
        row = self.store.get_account(account_id)
        if row is None:
            raise self._not_found(account_id)
        changes: dict = {}
        username = None
        if body.get("username") is not None:
            username = self._validate_username(body["username"])
            self._ensure_unique(username, except_id=account_id)
            if username != row["username"]:
                changes["username"] = username
        role = None
        if body.get("role") is not None:
            role = self._validate_role(body["role"])
            if role != row["role"]:
                changes["role"] = role
        if username is None and role is None:
            raise _account_error("ACCOUNT_NO_CHANGE", "没有可更新的账号字段",
                                 hint="可更新字段：username、role",
                                 user_message="没有需要保存的修改",
                                 user_hint="修改账号名或身份后再保存")
        self.store.update_account(account_id, username=username, role=role)
        _record("account.update", principal,
                target={"id": account_id, "username": username or row["username"]},
                changes=changes)
        return self.get_account(account_id, principal)

    def delete_account(self, account_id: str, principal: Principal) -> dict:
        row = self.store.get_account(account_id)
        if row is None:
            raise self._not_found(account_id)
        target = {"id": account_id, "username": row["username"], "role": row["role"]}
        self.store.delete_account(account_id)
        _record("account.delete", principal, target=target, changes={"deleted": True})
        return {"deleted": True, **target}

    def reset_password(self, account_id: str, password: str, principal: Principal) -> dict:
        row = self.store.get_account(account_id)
        if row is None:
            raise self._not_found(account_id)
        self._validate_password(password)
        self.store.reset_password(account_id, password)
        _record("account.password_reset", principal,
                target={"id": account_id, "username": row["username"], "role": row["role"]},
                changes={"credentials_changed": True, "sessions_revoked": True})
        return {"id": account_id, "username": row["username"], "credentials_changed": True}

    # ---------- 店铺授权 ----------

    def _target_for_scope(self, account_id: str, principal: Principal) -> sqlite3.Row:
        row = self.store.get_account(account_id)
        if row is None:
            raise self._not_found(account_id)
        # 管理员只能调整操作员与访客的可见店铺，不能借授权接口调整身份
        if row["role"] not in (ROLE_OPERATOR, ROLE_VISITOR):
            raise self._forbidden()
        return row

    def get_account_shops(self, account_id: str, principal: Principal) -> dict:
        row = self._target_for_scope(account_id, principal)
        all_shops = row["role"] == ROLE_ADMIN or bool(row["shops_all"])
        return {"id": account_id, "scope": "all" if all_shops else "listed",
                "shop_ids": self._shop_ids(account_id, all_shops=all_shops)}

    def set_account_shops(self, account_id: str, body: dict, principal: Principal) -> dict:
        self._target_for_scope(account_id, principal)
        scope, shop_uids = self._scope_from_body(body)
        self.store.set_shops(account_id, shop_uids, shops_all=(scope == "all"))
        _record("account.shops_update", principal,
                target={"id": account_id}, changes={"scope": scope, "shop_uids": list(shop_uids)})
        return self.get_account_shops(account_id, principal)

    def _shop_ids(self, account_id: str, *, all_shops: bool) -> list[int]:
        if all_shops:
            return []
        ids = []
        for uid in self.store.shop_uids(account_id):
            row = self._shop_by_uid(uid)
            if row is not None:
                ids.append(row["id"])
        return sorted(ids)

    @staticmethod
    def _shop_by_uid(uid: str):
        idx = db.index_db()
        with idx.lock:
            return idx.conn.execute("SELECT id FROM shops WHERE sync_uid = ?", (uid,)).fetchone()

    def _scope_from_body(self, body: dict) -> tuple[str, list[str]]:
        """请求体 → (scope, sync_uid 集合)；省略 scope 时按「指定集合」处理，允许为空。

        默认不给全部店铺：新建账号与调整授权都要求显式传 all 才放开整店可见。
        """
        scope = body.get("scope")
        if scope is None:
            scope = "listed"
        if scope not in ("all", "listed"):
            raise _account_error("ACCOUNT_SCOPE_INVALID", f"不支持的店铺范围：{scope}",
                                 hint="scope 只能是 all 或 listed",
                                 user_message="店铺范围无效",
                                 user_hint="请选择全部店铺或指定店铺")
        if scope == "all":
            return "all", []
        shop_ids = body.get("shop_ids")
        if shop_ids is None:
            shop_ids = []
        if not isinstance(shop_ids, list) or not all(
                isinstance(x, int) and not isinstance(x, bool) for x in shop_ids):
            raise _account_error("ACCOUNT_SCOPE_INVALID", "shop_ids 必须是店铺数字 ID 列表",
                                 hint="如 {\"scope\":\"listed\",\"shop_ids\":[1,2]}",
                                 user_message="店铺列表格式不正确",
                                 user_hint="请重新选择店铺后保存")
        uids: list[str] = []
        for shop_id in dict.fromkeys(shop_ids):
            row = db.get_shop_row(shop_id)
            if row is None:
                raise ApiError("SHOP_NOT_FOUND", f"店铺 {shop_id} 不存在", status=404,
                               hint="GET /api/v1/shops 查看可分配的店铺",
                               user_message=f"店铺 {shop_id} 不存在",
                               user_hint="该店铺可能已被删除，请刷新后重新选择")
            uids.append(row["sync_uid"])
        return "listed", uids

    # ---------- 错误 ----------

    @staticmethod
    def _not_found(account_id: str) -> ApiError:
        return _account_error("ACCOUNT_NOT_FOUND", f"账号 {account_id} 不存在",
                              hint="GET /api/v1/remote/accounts 查看账号列表",
                              user_message="账号不存在",
                              user_hint="该账号可能已被删除，请刷新后重试", status=404)

    @staticmethod
    def _forbidden() -> ApiError:
        return _account_error("ACCOUNT_TARGET_INVALID", "不能对该账号执行此操作",
                              hint="管理员只能查看与调整操作员、访客的店铺授权",
                              user_message="没有权限操作该账号",
                              user_hint="管理员只能调整操作员与访客的店铺", status=403)


_service: AuthService | None = None


def auth_service() -> AuthService:
    global _service
    if _service is None:
        _service = AuthService()
    return _service
