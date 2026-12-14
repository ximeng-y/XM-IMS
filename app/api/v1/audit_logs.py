"""主机级 Audit Logs 端点（仅 root/admin，不要求店铺头）

只读主机本地 JSONL，不读业务流水或当前账号表；已删除账号按事件快照仍可筛选。
文件不存在视为没有记录，查询不会创建文件。
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ...audit import history
from ...auth.access import AUDIT_READ, require_action
from ...auth.identity import Principal
from ...schemas import AuditActorList, AuditLogPage

router = APIRouter(prefix="/audit-logs", tags=["操作日志"])
Reader = Annotated[Principal, Depends(require_action(AUDIT_READ))]


@router.get("", response_model=AuditLogPage, summary="主机级操作日志")
def list_audit_logs(principal: Reader,
                    account: str | None = Query(default=None,
                                                description="稳定账号 ID（事件发生时的主体）"),
                    actor_role: str | None = Query(default=None,
                                                   description="操作时身份：root | admin | operator"),
                    start_at: str | None = Query(default=None,
                                                 description="起始时间，带时区 ISO8601（含）"),
                    end_at: str | None = Query(default=None,
                                               description="结束时间，带时区 ISO8601（不含）"),
                    offset: int = Query(default=0, ge=0),
                    limit: int = Query(default=50, ge=1, le=200)):
    """账号、权限与登录登出等管理事件的记录，按实际时间倒序分页。"""
    return history.audit_logs(principal, account=account, role=actor_role,
                              start_at=start_at, end_at=end_at, offset=offset, limit=limit)


@router.get("/actors", response_model=AuditActorList, summary="主机日志中的账号")
def list_audit_actors(principal: Reader):
    """主机日志中出现过的账号快照；已删除账号仍保留在选择项中。"""
    return history.audit_actors(principal)
