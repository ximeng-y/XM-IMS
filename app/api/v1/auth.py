"""认证端点：登录、登出与当前主体。

登录只在用户名密码正确时创建会话；不提供注册、自助身份调整或自助重置密码。
Cookie 使用持久有效期，关闭浏览器不失效；服务端会话同期限。
"""
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from ...auth.access import actions_of, parse_context, shop_scope
from ...auth.identity import ROLE_ANONYMOUS, current_principal
from ...auth.service import COOKIE_NAME, SESSION_MAX_AGE, auth_service
from ...errors import ApiError

router = APIRouter(prefix="/auth", tags=["认证"])


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=100, description="账号名")
    password: str = Field(min_length=1, max_length=200, description="密码")


def _secure_cookie(request: Request) -> bool:
    """按可信入口协议决定 Secure：本机回环 http 不加，经 https 入口转发时加。"""
    context = parse_context(request.headers)
    scheme = context.scheme if context is not None else request.url.scheme
    return scheme == "https"


def _set_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token, max_age=SESSION_MAX_AGE, path="/",
        httponly=True, samesite="lax", secure=_secure_cookie(request))


def principal_payload() -> dict:
    principal = current_principal()
    if principal.role == ROLE_ANONYMOUS:
        return {"authenticated": False}
    scope = shop_scope(principal)
    return {
        "authenticated": True,
        "subject_id": principal.subject_id,
        "username": principal.username,
        "role": principal.role,
        "actions": actions_of(principal),
        "shops_scope": "all" if scope is None else "listed",
    }


@router.post("/login", summary="登录")
def login(body: LoginBody, request: Request, response: Response):
    """验证用户名密码并创建会话；成功后 Set-Cookie 持久保存。"""
    principal, token = auth_service().login(body.username, body.password)
    _set_cookie(response, request, token)
    request.state.principal = principal
    return {
        "authenticated": True,
        "subject_id": principal.subject_id,
        "username": principal.username,
        "role": principal.role,
        "actions": actions_of(principal),
        "shops_scope": "all" if shop_scope(principal) is None else "listed",
    }


@router.post("/logout", summary="登出")
def logout(request: Request, response: Response):
    """撤销当前会话并清除 Cookie；本机 root 没有会话，返回成功即可。"""
    principal = current_principal()
    auth_service().logout(request.cookies.get(COOKIE_NAME),
                          None if principal.role == ROLE_ANONYMOUS else principal)
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.get("/me", summary="当前登录主体")
def me():
    """返回当前主体、角色、能力与授权范围；未登录 401；不返回任何凭证。"""
    payload = principal_payload()
    if not payload["authenticated"]:
        raise ApiError(
            "AUTH_REQUIRED", "请求未携带有效登录会话", status=401,
            hint="先 POST /api/v1/auth/login 建立会话；Cookie 会话失效后需要重新登录",
            user_message="登录状态已失效",
            user_hint="请重新登录后继续")
    return payload
