"""前端独立入口（供双端口启动）：页面 + 静态资源，/api/v1 反向代理到后端

设计：浏览器只访问前端端口（同源），所有 /api/v1 JSON 请求由本应用的
代理转发到后端进程（地址取环境变量 XM_API_BASE，由 launcher.py 注入
后端实际端口，端口顺延后前后端仍能对上）。同源意味着无需 CORS，
Cookie 与自定义请求头天然可用，前端 JS / 模板无需任何改动。

远程模式：create_web_app(access_mode="remote") 供后续任务使用——所有业务请求
强制走远程认证，页面请求先确认会话，未登录跳登录页。本阶段不启动它的监听。
"""
import os
import urllib.parse
from contextlib import asynccontextmanager

import urllib.error
import urllib.request

from fastapi import APIRouter, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import web
from .api.access import (local_request, remote_request, update_request,
                         view_settings_request)
from .auth.access import (ENTRY_LOCAL, ENTRY_REMOTE, internal_secret, sign_context)
from .auth.middleware import request_is_local
from .http_tuning import VersionedStaticFiles, install_gzip
from .version import APP_VERSION
from .errors import error_dict, register_error_handlers
from .service import update

# 后端地址：launcher.py 注入实际端口；未注入时回落默认端口
API_BASE = os.environ.get("XM_API_BASE", "http://127.0.0.1:33111")

ACCESS_LOCAL = "local"
ACCESS_REMOTE = "remote"

# 登录页与静态资源可以匿名加载；业务页面必须先确认会话
PUBLIC_PATHS = ("/login",)
PUBLIC_PREFIXES = ("/static/",)

# 只转发业务相关请求头，跳过后端会自行生成的 hop-by-hop 头（Host/Content-Length/编码等）
_FORWARD_HEADERS = (
    "content-type", "content-disposition", "accept",
    "x-shop-id", "x-api-token", "authorization", "x-idempotency-key", "x-xm-sync", "x-xm-update",
    "x-xm-view-settings", "x-xm-remote", "cookie", "origin",
)

# 需要原样透传给浏览器的响应头：多条 Set-Cookie 必须逐条保留，不能合并成字典
_PASS_HEADERS = ("content-type", "location", "cache-control", "vary")


def _build_response(body: bytes, status: int, message) -> Response:
    """透传端到端响应头；多条 Set-Cookie 逐条追加，不能合并成字典。"""
    headers: dict[str, str] = {}
    cookies: list[str] = []
    if message is not None:
        for name, value in message.items():
            lower = name.lower()
            if lower == "set-cookie":
                cookies.append(value)
            elif lower in _PASS_HEADERS:
                headers[name] = value
    response = Response(body, status_code=status, headers=headers)
    for value in cookies:
        response.raw_headers.append((b"set-cookie", value.encode("latin-1")))
    return response


def _forward(base: str, method: str, path: str, query: str, body: bytes,
             headers: dict) -> Response:
    url = f"{base}/api/v1/{path}"
    if query:
        url += "?" + query
    req = urllib.request.Request(url, data=body or None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=600 if path.startswith(("sync/", "update/")) else 60) as resp:
            return _build_response(resp.read(), resp.status, resp.headers)
    except urllib.error.HTTPError as e:
        # 后端返回的业务/校验错误（含结构化 {code,message,hint}）原样透传，
        # 登录失败的 Set-Cookie 清理等响应头同样保留
        return _build_response(e.read(), e.code, e.headers)
    except urllib.error.URLError:
        # 后端进程不可达：前端仍在运行，用户看到的是页面上的提示而非浏览器错误页
        return JSONResponse(
            status_code=502,
            content=error_dict(
                "UPSTREAM_UNAVAILABLE", "后端服务不可用，请稍后重试或关闭窗口重新启动",
                user_message="程序后台服务没有响应",
                user_hint="请稍后重试；若一直如此，请关闭后重新启动程序"),
        )


def _strip_identity_headers(headers: dict) -> dict:
    """删除客户端提交的内部/转发类身份头；这些头只由本进程重新生成。"""
    return {k: v for k, v in headers.items()
            if not k.lower().startswith(("x-xm-internal-", "x-xm-relay-"))
            and k.lower() not in ("forwarded", "x-forwarded-for", "x-forwarded-host",
                                  "x-forwarded-proto", "x-real-ip")}


def _entry_kind(request: Request, remote_mode: bool) -> str:
    """入口种类：远程模式一律远程；本机工厂只有真实回环客户端才是本机入口。"""
    if remote_mode:
        return ENTRY_REMOTE
    return ENTRY_LOCAL if request_is_local(request) else ENTRY_REMOTE


def _entry_context(request: Request, entry: str, *, method: str | None = None,
                   path: str | None = None, query: str | None = None) -> dict[str, str]:
    """按真实原始 Host/scheme 构造签名上下文，不使用后端回环端口。

    签名描述的是后端实际收到的请求：转发目标与浏览器原始路径不同时（例如页面
    守卫探测 /auth/me），必须显式传入目标方法、路径与查询，否则验签必然失败。
    """
    secret = internal_secret()
    if not secret:
        return {}
    return sign_context(secret, entry=entry, method=method or request.method,
                        path=path or request.url.path,
                        query=request.url.query if query is None else query,
                        host=request.headers.get("host", ""), scheme=request.url.scheme)


def _trust_unavailable() -> JSONResponse:
    """缺少内部秘密时拒绝远程转发。

    否则代理连接来自回环，后端会把这条转发当成真实本机请求而给出 root。
    """
    return JSONResponse(
        status_code=503,
        content=error_dict(
            "AUTH_TRUST_UNAVAILABLE", "缺少内部入口秘密，无法安全转发远程请求",
            user_message="程序未能安全识别请求来源",
            user_hint="请通过启动器或桌面程序重新打开 XM-IMS"))


def _is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def _login_redirect(request: Request) -> RedirectResponse:
    """登录成功后回到经过验证的站内相对路径，不接受外站 next。

    浏览器把反斜杠按斜杠解析，`/\\host` 这类路径会被当成协议相对地址跳去站外，
    因此这里连同 `//` 一并排除；登录页还会再按 origin 校验一次。
    """
    target = request.url.path
    if request.url.query:
        target += "?" + request.url.query
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        target = "/"
    return RedirectResponse(f"/login?next={urllib.parse.quote(target, safe='')}", status_code=302)


def create_web_app(access_mode: str = ACCESS_LOCAL,
                   api_base: str | None = None) -> FastAPI:
    base = api_base or API_BASE
    remote = access_mode == ACCESS_REMOTE

    proxy = APIRouter()

    @proxy.api_route("/api/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def api_proxy(path: str, request: Request):
        # 代理边界只按真实客户端判断：客户端提交的内部头在下面统一删除
        if path.startswith("sync/"):
            local_request(request, trust_context=False)
        if path.startswith("update/"):
            # 必须在转发前检查真实客户端；后端看到的来源已经是本机代理。
            update_request(request, trust_context=False)
        if path.startswith("view-settings/"):
            view_settings_request(request, trust_context=False)
        if path in ("remote/lan", "remote/state"):
            # 连接配置只属于本机；远程账号与店铺授权端点不受此限制
            remote_request(request, trust_context=False)
        entry = _entry_kind(request, remote)
        context = _entry_context(request, entry)
        # 远程入口没有签名就无法证明来源：后端会按回环代理误判为本机 root
        if entry == ENTRY_REMOTE and not context:
            return _trust_unavailable()
        headers = _strip_identity_headers(
            {k: v for k, v in request.headers.items() if k.lower() in _FORWARD_HEADERS})
        headers.update(context)
        body = await request.body()
        return await run_in_threadpool(
            _forward, base, request.method, path, request.url.query, body, headers)

    @asynccontextmanager
    async def lifespan(app):
        update.require_complete_installation()
        yield

    app = FastAPI(
        lifespan=lifespan,
        title="XM-IMS Frontend",
        version=APP_VERSION,
        docs_url=None, redoc_url=None, openapi_url=None,  # 文档属于后端进程
    )
    register_error_handlers(app)

    @app.middleware("http")
    async def update_guard(request, call_next):
        if request.url.path not in ("/api/v1/update/status", "/api/v1/update/install"):
            error = update.maintenance_error()
            if error:
                return JSONResponse(status_code=503, content=error)
        return await call_next(request)

    if remote:
        @app.middleware("http")
        async def remote_page_guard(request, call_next):
            """远程模式：业务页面先确认会话；API 仍返回 JSON 401，不改为 HTML 重定向。

            web 进程不读账号库：用同一个后端身份能力（/auth/me）确认会话。
            """
            path = request.url.path
            if _is_public(path) or path.startswith("/api/v1/"):
                return await call_next(request)
            # 签名必须描述后端实际收到的请求：探测目标是 /api/v1/auth/me，不是页面路径
            context = _entry_context(request, ENTRY_REMOTE, method="GET",
                                     path="/api/v1/auth/me", query="")
            if not context:
                return _trust_unavailable()
            headers = {"cookie": request.headers.get("cookie", ""), **context}
            check = await run_in_threadpool(_forward, base, "GET", "auth/me", "", b"", headers)
            if check.status_code in (401, 403):
                return _login_redirect(request)
            return await call_next(request)

    app.include_router(web.router)
    app.include_router(proxy)
    app.mount("/static", VersionedStaticFiles(directory=web.STATIC_DIR), name="static")
    # 安装在最外层：请求先经此层再进入守卫，响应经守卫返回后统一压缩
    install_gzip(app)
    return app


app = create_web_app()
