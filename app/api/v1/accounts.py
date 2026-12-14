"""远程账号与店铺授权端点。

- 账号由 root 创建；admin 只能查看 operator/visitor 并调整其可见店铺
- 删除账号与重置密码都在同一账号事务内撤销该账号全部会话
- 授权保存店铺 sync_uid；请求与响应继续使用数字店铺 ID
"""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ...auth.access import SHOP_ACCESS_MANAGE, require_action, require_root
from ...auth.service import auth_service
from ...errors import ApiError

router = APIRouter(prefix="/remote/accounts", tags=["远程账号"])
RootDep = Annotated[object, Depends(require_root())]
AccessManager = Annotated[object, Depends(require_action(SHOP_ACCESS_MANAGE))]


def _require_manager(request: Request):
    """账号写入与授权调整要求本进程已取得主机独占访问权（同步 started 前置）。"""
    manager = getattr(request.app.state, "sync", None)
    if manager is not None and not manager.started:
        raise ApiError("ACCOUNT_NOT_READY", "本机数据尚未取得独占访问权", status=503,
                       hint="主机进程完成数据启动后才能配置远程账号",
                       user_message="账号功能还没有准备好",
                       user_hint="请稍等片刻后重试")


class AccountCreate(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=200)
    role: Literal["admin", "operator", "visitor"]
    scope: Literal["all", "listed"] = Field(default="listed",
                                            description="可见店铺：全部或指定集合；默认指定空集合")
    shop_ids: list[int] = Field(default_factory=list, description="scope=listed 时的店铺数字 ID")


class AccountPatch(BaseModel):
    username: str | None = Field(default=None, min_length=1, max_length=100)
    role: Literal["admin", "operator", "visitor"] | None = None


class PasswordReset(BaseModel):
    password: str = Field(min_length=1, max_length=200)


class AccountShopsIn(BaseModel):
    scope: Literal["all", "listed"]
    shop_ids: list[int] = Field(default_factory=list)


def _principal(request: Request):
    return request.state.principal


@router.get("", summary="账号列表")
def list_accounts(request: Request, _: AccessManager):
    """root 返回全部账号；admin 只返回 operator/visitor 的公开资料与授权。"""
    return {"accounts": auth_service().list_accounts(_principal(request))}


@router.post("", status_code=201, summary="创建账号")
def create_account(body: AccountCreate, request: Request, _: RootDep):
    _require_manager(request)
    return auth_service().create_account(body.model_dump(), _principal(request))


@router.patch("/{account_id}", summary="修改账号名或身份")
def update_account(account_id: str, body: AccountPatch, request: Request, _: RootDep):
    _require_manager(request)
    return auth_service().update_account(account_id, body.model_dump(exclude_unset=True),
                                         _principal(request))


@router.delete("/{account_id}", summary="删除账号")
def delete_account(account_id: str, request: Request, _: RootDep):
    _require_manager(request)
    return auth_service().delete_account(account_id, _principal(request))


@router.post("/{account_id}/password-reset", summary="重置密码并撤销会话")
def reset_password(account_id: str, body: PasswordReset, request: Request, _: RootDep):
    _require_manager(request)
    return auth_service().reset_password(account_id, body.password, _principal(request))


@router.get("/{account_id}/shops", summary="读取店铺授权")
def get_account_shops(account_id: str, request: Request, _: AccessManager):
    return auth_service().get_account_shops(account_id, _principal(request))


@router.put("/{account_id}/shops", summary="调整店铺授权")
def set_account_shops(account_id: str, body: AccountShopsIn, request: Request,
                      _: AccessManager):
    _require_manager(request)
    return auth_service().set_account_shops(account_id, body.model_dump(),
                                            _principal(request))
