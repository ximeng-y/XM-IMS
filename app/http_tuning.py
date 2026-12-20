"""HTTP 传输调优：带版本静态资源强缓存与选择性 GZip 压缩。

供 app.web_app（双端口前端与远程入口）与 app.main（合并入口）共用，
维护静态资源强缓存和选择性压缩的唯一权威实现。
"""
from urllib.parse import parse_qs

from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware
from starlette.types import Scope

_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

# xlsx 本身是 zip 压缩格式，跳过 GZip 以避免无效 CPU 消耗
_GZIP_EXCLUDE_CONTENT_TYPES: tuple[str, ...] = (
    *DEFAULT_EXCLUDED_CONTENT_TYPES,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
)


def _has_version_query(scope: Scope) -> bool:
    """判断请求查询串中是否包含非空的 v 版本参数。"""
    raw_query = scope.get("query_string")
    if not raw_query:
        return False
    query = raw_query.decode("latin-1") if isinstance(raw_query, bytes) else str(raw_query)
    values = parse_qs(query).get("v")
    return bool(values and any(value.strip() for value in values))


class VersionedStaticFiles(StaticFiles):
    """带有效 ?v= 查询参数的 200 静态响应启用一年强缓存，其余保持原有协商缓存。"""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if (
            response.status_code == 200
            and _has_version_query(scope)
            and "cache-control" not in response.headers
        ):
            response.headers["Cache-Control"] = _IMMUTABLE_CACHE_CONTROL
        return response


def install_gzip(app: FastAPI) -> None:
    """在应用最外层安装选择性 GZip 压缩中间件。"""
    app.add_middleware(
        GZipMiddleware,
        minimum_size=512,
        compresslevel=6,
        exclude_content_types=_GZIP_EXCLUDE_CONTENT_TYPES,
    )
