"""API 依赖：X-Shop-Id 请求头解析、店铺存在性与主体授权校验"""
from fastapi import Header

from .. import db
from ..auth.access import can_access_shop, has_action, READ
from ..auth.identity import current_principal
from ..errors import ApiError


def _header_error() -> ApiError:
    return ApiError("SHOP_HEADER_MISSING", "缺少 X-Shop-Id 请求头",
                    hint="业务端点需要 X-Shop-Id 头指定店铺；GET /api/v1/shops 查看店铺列表",
                    status=400,
                    user_message="没有指定店铺",
                    user_hint="请在顶栏的「店铺」下拉框中选择一个店铺后重试")


def _not_found(shop_id) -> ApiError:
    return ApiError("SHOP_NOT_FOUND", f"店铺 {shop_id} 不存在",
                    hint="GET /api/v1/shops 查看店铺列表", status=404,
                    user_message=f"店铺 {shop_id} 不存在",
                    user_hint="该店铺可能已被删除，请在顶栏的「店铺」下拉框中重新选择")


def require_shop(x_shop_id: str | None = Header(default=None, alias="X-Shop-Id")) -> int:
    """业务端点统一依赖：从 X-Shop-Id 头取店铺，校验存在性与主体授权。

    授权按店铺 sync_uid 判定，API 继续接受数字店铺 ID：恢复或同步改号后权限
    仍指向同一间店铺。无权限与不存在返回同一错误，不暴露未授权店铺是否存在。
    """
    principal = current_principal()
    if principal.is_anonymous:
        raise ApiError(
            "AUTH_REQUIRED", "请求未携带有效登录会话", status=401,
            hint="先 POST /api/v1/auth/login 建立会话；Cookie 会话失效后需要重新登录",
            user_message="登录状态已失效",
            user_hint="请重新登录后继续")
    if x_shop_id is None:
        raise _header_error()
    try:
        shop_id = int(x_shop_id)
    except ValueError:
        raise _not_found(x_shop_id)
    row = db.get_shop_row(shop_id)
    if row is None or not can_access_shop(principal, row["sync_uid"]):
        raise _not_found(shop_id)
    if not has_action(principal, READ):
        raise ApiError(
            "PERMISSION_DENIED", "当前身份没有读取业务数据的权限", status=403,
            hint=f"所需动作：{READ}；当前身份：{principal.role}",
            user_message="当前账号没有查看店铺数据的权限",
            user_hint="如需调整，请联系管理员")
    return shop_id
