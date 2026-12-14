"""请求身份安装：解析可信入口、恢复当前主体、结束后复原。

- 有签名上下文：web 进程转发的请求，按上下文种类决定本机 root 或远程会话
- 无签名上下文：真实回环客户端且回环 Host 才是本机 root，其余按远程会话处理
- 签名无效直接拒绝，绝不回退为本机免登录

ContextVar 在进入下游应用前设置；asyncio.to_thread / run_in_threadpool 会复制
当前上下文，因此线程池中的业务与同步调用仍能读到同一主体。
"""
from __future__ import annotations

import ipaddress

from fastapi.responses import JSONResponse

from ..errors import ApiError, error_payload
from .access import ENTRY_LOCAL, ENTRY_REMOTE, parse_context
from .identity import ANONYMOUS, ROOT, Principal, use_principal
from .service import COOKIE_NAME, auth_service


def _is_loopback(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _hostname(request) -> str:
    host = request.headers.get("host", "")
    # 去掉端口；IPv6 形如 [::1]:8000
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if ":" in host else host


def request_is_local(request) -> bool:
    """真实回环客户端 + 回环 Host；不使用可伪造的转发头。"""
    client = request.client.host if request.client else ""
    if not _is_loopback(client):
        return False
    return _hostname(request) in ("localhost", "127.0.0.1", "::1")


def resolve_principal(request) -> Principal:
    context = parse_context(request.headers)
    if context is not None:
        # 上下文里的方法、路径与查询必须与本次请求一致，避免签名被挪用到别的端点
        if (context.method and context.method != request.method.upper()) \
                or context.path != request.url.path \
                or (context.query or "") != (request.url.query or ""):
            raise ApiError(
                "AUTH_TRUST_INVALID", "请求来源校验失败", status=403,
                hint="内部入口签名的上下文与本次请求不一致",
                user_message="请求来源无法验证",
                user_hint="请刷新页面后重试；若一直如此，请重新启动程序")
        entry = context.entry
    else:
        entry = ENTRY_LOCAL if request_is_local(request) else ENTRY_REMOTE

    if entry == ENTRY_LOCAL:
        return ROOT
    principal = auth_service().session_principal(request.cookies.get(COOKIE_NAME))
    return principal or ANONYMOUS


def install_identity(app) -> None:
    @app.middleware("http")
    async def identity(request, call_next):
        try:
            principal = resolve_principal(request)
        except ApiError as exc:
            # 中间件自身的错误不能依赖路由异常处理器，这里按既有错误结构直接返回
            return JSONResponse(status_code=exc.status, content=error_payload(exc))
        request.state.principal = principal
        with use_principal(principal):
            return await call_next(request)
