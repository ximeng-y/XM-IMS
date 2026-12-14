"""业务操作历史与主机级 Audit Logs 的查询。

业务历史直接读取当前店铺库的 movements 与 audit_log，不建第三份记录、不写查询日志。
主机日志读取管理事件 JSONL，两者互不混合。

读取都在现有代次协调锁内完成；历史记录的作者名称来自记录本身（发生时名称），
不回查当前账号表，因此账号改名、换角色或删除都不重新解释旧记录。
"""
from __future__ import annotations

import json
from datetime import datetime

from .. import db
from ..auth.access import shop_scope
from ..auth.identity import ROLE_OPERATOR, Principal
from ..errors import ApiError
from . import management

# 旧记录没有稳定主体 ID 时使用的只读查询标识
LEGACY_LOCAL = "legacy:local"
SYSTEM_SYNC = "system:sync"
SYSTEM_ACTOR = "sync:user"

_MOVEMENT_ACTIONS = {"in": "movement.in", "out": "movement.out", "adjust": "movement.adjust"}


def _time_invalid(field: str) -> ApiError:
    return ApiError(
        "HISTORY_TIME_INVALID", f"{field} 必须是带时区的 ISO8601 时间",
        hint="例如 2026-12-01T00:00:00+08:00；结束时间不包含在本次范围内", status=400,
        user_message="时间筛选的格式不正确",
        user_hint="请重新选择开始与结束时间后重试")


def parse_time(value: str | None, field: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise _time_invalid(field)
    if parsed.tzinfo is None:
        raise _time_invalid(field)
    return parsed


def _account_key(actor_id, actor) -> str:
    """记录 → 可用作筛选与展示的账号标识。

    旧记录 actor_id 为 NULL：原始本机记录标为 legacy:local，系统生成记录标为
    system:sync；其他历史名称保留为 legacy:<原名称>。不猜角色、不写回账号表。
    """
    if actor_id:
        return actor_id
    if actor == SYSTEM_ACTOR:
        return SYSTEM_SYNC
    if actor == "local":
        return LEGACY_LOCAL
    return "legacy:" + str(actor or "")


def _account_condition(account: str | None, alias: str) -> tuple[str, list]:
    if not account:
        return "", []
    if account == LEGACY_LOCAL:
        return f"{alias}actor_id IS NULL AND {alias}actor = 'local'", []
    if account == SYSTEM_SYNC:
        return (f"({alias}actor_id = ? OR ({alias}actor_id IS NULL AND {alias}actor = ?))",
                [SYSTEM_SYNC, SYSTEM_ACTOR])
    if account.startswith("legacy:"):
        # 旧记录只有名称：按原名称精确匹配，不回查账号表
        return f"{alias}actor_id IS NULL AND {alias}actor = ?", [account[len("legacy:"):]]
    return f"{alias}actor_id = ?", [account]


def _visible_shops(principal: Principal, shop_id: int | None) -> list:
    """当前店铺中主体可访问的部分；shop_id 只能进一步缩小范围。"""
    idx = db.index_db()
    with idx.lock:
        rows = idx.conn.execute("SELECT id, sync_uid, name FROM shops ORDER BY id").fetchall()
    scope = shop_scope(principal)
    shops = [r for r in rows if scope is None or r["sync_uid"] in scope]
    if shop_id is not None:
        shops = [r for r in shops if r["id"] == shop_id]
    return shops


def _filters(alias, account, role, start, end) -> tuple[str, list]:
    where, params = [], []
    condition, values = _account_condition(account, alias)
    if condition:
        where.append(condition)
        params.extend(values)
    if role:
        where.append(f"{alias}actor_role = ?")
        params.append(role)
    if start is not None:
        where.append(f"julianday({alias}created_at) >= julianday(?)")
        params.append(start.isoformat())
    if end is not None:
        where.append(f"julianday({alias}created_at) < julianday(?)")
        params.append(end.isoformat())
    return (" WHERE " + " AND ".join(where)) if where else "", params


def _sort_key(record: dict) -> tuple:
    # 实际时间排序，再以来源与稳定记录 UID 作为并列次序；不按带不同偏移的原文排序
    try:
        stamp = datetime.fromisoformat(record["created_at"]).timestamp()
    except (TypeError, ValueError):
        stamp = 0.0
    return (stamp, record["source"], record["uid"])


def query(principal: Principal, *, account: str | None = None, role: str | None = None,
          start_at: str | None = None, end_at: str | None = None,
          shop_id: int | None = None, offset: int = 0, limit: int = 50) -> dict:
    """业务操作历史：两来源按同一权限与筛选计数，合并排序后切本页。"""
    if principal.role == ROLE_OPERATOR:
        # 操作员只能看本人的记录，传入其他账号或身份筛选都不放大范围
        account = principal.subject_id
    start, end = parse_time(start_at, "start_at"), parse_time(end_at, "end_at")
    window = offset + limit
    records, total = [], 0
    with db.coordinated_access():
        shops = _visible_shops(principal, shop_id)
        for shop in shops:
            database = db.shop_db(shop["id"])
            with database.lock:
                movement_where, movement_params = _filters("m.", account, role, start, end)
                audit_where, audit_params = _filters("a.", account, role, start, end)
                total += database.conn.execute(
                    "SELECT COUNT(*) FROM movements m" + movement_where,
                    movement_params).fetchone()[0]
                total += database.conn.execute(
                    "SELECT COUNT(*) FROM audit_log a" + audit_where,
                    audit_params).fetchone()[0]
                movements = database.conn.execute(
                    "SELECT m.sync_uid, m.item_id, m.type, m.qty, m.unit_price, m.batch_no, "
                    "m.supplier, m.channel, m.customer, m.note, m.actor, m.actor_id, "
                    "m.actor_role, m.created_at, i.spu_id AS item_spu_id, i.seq AS item_seq, "
                    "i.name AS item_name, i.sync_uid AS item_uid "
                    "FROM movements m LEFT JOIN items i ON i.id = m.item_id" + movement_where +
                    " ORDER BY julianday(m.created_at) DESC, m.sync_uid DESC LIMIT ?",
                    [*movement_params, window]).fetchall()
                audits = database.conn.execute(
                    "SELECT a.sync_uid, a.action, a.entity_type, a.entity_id, a.entity_uid, "
                    "a.detail, a.actor, a.actor_id, a.actor_role, a.created_at "
                    "FROM audit_log a" + audit_where +
                    " ORDER BY julianday(a.created_at) DESC, a.sync_uid DESC LIMIT ?",
                    [*audit_params, window]).fetchall()
            for row in movements:
                entity_id = None
                if row["item_spu_id"] is not None and row["item_seq"] is not None:
                    entity_id = f"{row['item_spu_id']}-{row['item_seq']}"
                records.append({
                    "source": "movement", "uid": row["sync_uid"],
                    "created_at": row["created_at"],
                    "shop_id": shop["id"], "shop_uid": shop["sync_uid"],
                    "shop_name": shop["name"],
                    "action": _MOVEMENT_ACTIONS.get(row["type"], row["type"]),
                    "entity_type": "item", "entity_id": entity_id,
                    "entity_uid": row["item_uid"], "entity_name": row["item_name"],
                    "detail": {"qty_delta": row["qty"],
                               "unit_price": (None if row["unit_price"] is None
                                              else row["unit_price"] / 100),
                               "batch_no": row["batch_no"], "supplier": row["supplier"],
                               "channel": row["channel"], "customer": row["customer"],
                               "note": row["note"]},
                    "actor": row["actor"], "account": _account_key(row["actor_id"], row["actor"]),
                    "actor_role": row["actor_role"]})
            for row in audits:
                try:
                    detail = json.loads(row["detail"])
                except (TypeError, ValueError):
                    detail = {"raw": row["detail"]}
                records.append({
                    "source": "audit", "uid": row["sync_uid"],
                    "created_at": row["created_at"],
                    "shop_id": shop["id"], "shop_uid": shop["sync_uid"],
                    "shop_name": shop["name"],
                    "action": row["action"], "entity_type": row["entity_type"],
                    "entity_id": row["entity_id"], "entity_uid": row["entity_uid"],
                    "entity_name": None, "detail": detail,
                    "actor": row["actor"], "account": _account_key(row["actor_id"], row["actor"]),
                    "actor_role": row["actor_role"]})
    records.sort(key=_sort_key, reverse=True)
    return {"records": records[offset:offset + limit], "total": total}


def actors(principal: Principal, shop_id: int | None = None) -> dict:
    """有权历史中出现过的账号与操作时身份；已删除账号仍在选择项中。"""
    seen: dict[tuple, dict] = {}
    with db.coordinated_access():
        for shop in _visible_shops(principal, shop_id):
            database = db.shop_db(shop["id"])
            with database.lock:
                for table in ("movements", "audit_log"):
                    rows = database.conn.execute(
                        f"SELECT DISTINCT actor, actor_id, actor_role FROM {table}").fetchall()
                    for row in rows:
                        account = _account_key(row["actor_id"], row["actor"])
                        if principal.role == ROLE_OPERATOR \
                                and account != principal.subject_id:
                            continue
                        key = (account, row["actor"], row["actor_role"])
                        seen[key] = {"account": account, "name": row["actor"],
                                     "role": row["actor_role"]}
    items = sorted(seen.values(), key=lambda item: (item["account"], item["name"] or ""))
    return {"actors": items}


def audit_logs(principal: Principal, *, account: str | None = None, role: str | None = None,
               start_at: str | None = None, end_at: str | None = None,
               offset: int = 0, limit: int = 50) -> dict:
    """主机级 Audit Logs：只读 JSONL，不读业务流水或当前账号表。"""
    start, end = parse_time(start_at, "start_at"), parse_time(end_at, "end_at")
    records = []
    for record in management.read_all():
        actor = record.get("actor") if isinstance(record.get("actor"), dict) else {}
        if account and actor.get("id") != account:
            continue
        if role and actor.get("role") != role:
            continue
        # 主机日志里的时间由本程序写入；出现无法解析或不带时区的值说明文件已损坏，明确报告而不跳过
        try:
            stamp = datetime.fromisoformat(str(record.get("created_at")))
            if stamp.tzinfo is None:
                raise ValueError("缺少时区")
        except (TypeError, ValueError):
            raise management.unreadable("存在无法解析事件时间的记录")
        if start is not None and stamp < start:
            continue
        if end is not None and stamp >= end:
            continue
        records.append({"event_id": record.get("event_id"), "created_at": record["created_at"],
                        "action": record.get("action"), "actor": actor,
                        "target": record.get("target") or {},
                        "changes": record.get("changes") or {}})
    records.sort(key=lambda item: (datetime.fromisoformat(item["created_at"]).timestamp(),
                                   item["event_id"] or ""), reverse=True)
    return {"records": records[offset:offset + limit], "total": len(records)}


def audit_actors(principal: Principal) -> dict:
    """主机日志中出现过的账号快照；已删除账号仍保留在选择项中。"""
    seen: dict[tuple, dict] = {}
    for record in management.read_all():
        actor = record.get("actor") if isinstance(record.get("actor"), dict) else {}
        account = actor.get("id")
        if not account:
            continue
        seen[(account, actor.get("role"))] = {"account": account,
                                              "name": actor.get("name"),
                                              "role": actor.get("role")}
    return {"actors": sorted(seen.values(),
                             key=lambda item: (item["account"], item["role"] or ""))}
