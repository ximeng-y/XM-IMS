"""进程边界共享的本机/同源访问校验。

同步管理、程序更新与页面列设置都只允许从本机页面发起；前端代理在转发前用同一套
规则校验真实客户端，后端在验签后用已解析主体再次确认。

- 入口种类来自签名上下文：`remote` 入口即使经回环代理转发也不得取得主机权限
- 无签名时只认真实回环客户端与回环 Host，不读取可伪造的转发头
- 主机维护类操作在两端都要求主体为 root
"""
import ipaddress
from urllib.parse import urlsplit

from ..auth.access import ENTRY_LOCAL, parse_context
from ..auth.identity import current_principal
from ..errors import ApiError


def _client_is_local(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_only(scope: str, label: str) -> ApiError:
    return ApiError(f"{scope}_LOCAL_ONLY", f"{label}仅允许从本机访问", status=403,
                    user_message=f"{label}仅限本机使用",
                    user_hint="请在运行本程序的电脑上打开这个页面")


def local_request(request, *, scope="SYNC", header="x-xm-sync", label="同步管理",
                  trust_context=True):
    """主机维护类请求的统一前置。

    trust_context=True 用于后端进程：读取签名上下文判断入口，并要求已解析主体为 root。
    trust_context=False 用于前端代理边界：客户端提交的内部头一律不可信，只按真实
    客户端与 Host 判断。
    """
    context = parse_context(request.headers) if trust_context else None
    if context is not None:
        if context.entry != ENTRY_LOCAL:
            # 远程入口（包括回环转发）不能获得主机维护能力
            raise _local_only(scope, label)
        host, scheme = context.host, context.scheme
    else:
        host = request.client.host if request.client else ""
        if not _client_is_local(host):
            raise _local_only(scope, label)
        host, scheme = request.headers.get("host", ""), request.url.scheme

    hostname = urlsplit("http://" + host).hostname
    if hostname not in ("localhost", "127.0.0.1", "::1"):
        raise _local_only(scope, label)
    # 后端进程再确认主体确为 root；代理连接来自 127.0.0.1 不足以获得主机权限
    if trust_context and not current_principal().is_root:
        raise _local_only(scope, label)

    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if request.headers.get(header) != "1" or request.headers.get("sec-fetch-site") == "cross-site":
            raise ApiError(f"{scope}_ORIGIN", f"{label}请求缺少同源校验", status=403,
                           user_message=f"{label}请求无法验证来源",
                           user_hint="请刷新页面后重试")
        if origin and (urlsplit(origin).netloc != host or urlsplit(origin).scheme != scheme):
            raise ApiError(f"{scope}_ORIGIN", f"拒绝跨站{label}请求", status=403,
                           user_message=f"已拒绝来自其他页面的{label}请求",
                           user_hint="请在运行本程序的电脑上直接打开这个页面")


def update_request(request, *, trust_context=True):
    """在直连后端和前端代理边界使用同一访问规则。"""
    local_request(request, scope="UPDATE", header="x-xm-update", label="程序更新",
                  trust_context=trust_context)


def view_settings_request(request, *, trust_context=True):
    """页面列设置只需本机与同源：读请求走本机校验，写请求额外要求同源标记。"""
    local_request(request, scope="VIEW_SETTINGS", header="x-xm-view-settings",
                  label="页面设置", trust_context=trust_context)


def remote_request(request, *, trust_context=True):
    """远程连接开关属于主机维护：只允许本机页面发起，写请求额外要求同源标记。"""
    local_request(request, scope="REMOTE", header="x-xm-remote", label="远程连接",
                  trust_context=trust_context)


def require_sync_manager(request):
    """同步管理接口的统一前置：本机校验 + 写操作需要服务已取得独占访问权。"""
    local_request(request)
    service = request.app.state.sync
    if request.method not in ("GET", "HEAD") and not service.started:
        raise ApiError("SYNC_NOT_STARTED", "数据目录尚未取得独占访问权", status=503,
                       user_message="同步服务还没有启动完成",
                       user_hint="请稍等片刻后重试；若一直如此，请确认程序没有被重复打开")
    return service
