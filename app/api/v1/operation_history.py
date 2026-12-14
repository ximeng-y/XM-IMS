"""业务操作历史端点（跨店铺，不强制 X-Shop-Id 单店）

权限：root/admin 读取当前全部店铺，operator 只能看到本人且可见店铺内的记录，
visitor 由 history.read 权限直接拒绝。筛选只能缩小上述范围。
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ...audit import history
from ...auth.access import HISTORY_READ, require_action
from ...auth.identity import Principal
from ...schemas import HistoryActorList, OperationHistoryPage

router = APIRouter(prefix="/operation-history", tags=["操作历史"])
Reader = Annotated[Principal, Depends(require_action(HISTORY_READ))]


@router.get("", response_model=OperationHistoryPage, summary="业务操作历史")
def list_operation_history(principal: Reader,
                           account: str | None = Query(
                               default=None,
                               description="稳定账号 ID（root、账号 UUID、legacy:local、system:sync）"),
                           actor_role: str | None = Query(
                               default=None, description="操作时身份：root | admin | operator"),
                           start_at: str | None = Query(
                               default=None, description="起始时间，带时区 ISO8601（含）"),
                           end_at: str | None = Query(
                               default=None, description="结束时间，带时区 ISO8601（不含）"),
                           shop_id: int | None = Query(default=None, description="限定店铺数字 ID"),
                           offset: int = Query(default=0, ge=0),
                           limit: int = Query(default=50, ge=1, le=200)):
    """来源为库存流水与主数据审计，合并后按实际时间倒序分页。

    操作员传入其他账号或身份筛选不会放大范围；时区范围按实际时间比较，
    不使用带不同偏移的 ISO 原文排序。
    """
    return history.query(principal, account=account, role=actor_role,
                         start_at=start_at, end_at=end_at, shop_id=shop_id,
                         offset=offset, limit=limit)


@router.get("/actors", response_model=HistoryActorList, summary="业务历史中的账号")
def list_operation_actors(principal: Reader,
                          shop_id: int | None = Query(default=None, description="限定店铺数字 ID")):
    """返回有权历史中出现过的账号与操作时身份，供「按账号查看」使用。

    已删除账号仍保留在选择项中；操作员只返回本人项。
    """
    return history.actors(principal, shop_id=shop_id)
