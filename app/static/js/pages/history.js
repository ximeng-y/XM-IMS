/* 历史页：业务操作历史与主机操作日志两个独立分区
   - 两区各自筛选、加载、错误与分页；切换一边条件只重置该区页码
   - 业务区自行读取有权店铺，主机区不带店铺；任一区失败不影响另一区显示
   - 权限来自身份模块：root/admin 两区可见，operator 仅业务区，访客无入口 */
"use strict";

import { XM } from "xm/api";
import { UI, $ } from "xm/ui";
import { Auth } from "xm/auth";

const LIMIT = 50;

const ROLE_LABELS = { root: "本机", admin: "管理员", operator: "操作员", visitor: "访客" };
const ACTION_LABELS = {
  "movement.in": "入库", "movement.out": "出库", "movement.adjust": "盘点调整",
  item_create: "新建单品", item_rename: "单品改名", item_spu_relink: "单品换挂 SPU",
  item_delete: "删除单品", field_value_change: "修改属性值", field_clear: "清除属性值",
  field_create: "新建属性", field_rename: "属性改名", field_delete: "删除属性",
  field_convert: "属性类型转换", field_formula: "修改计算公式",
  spu_create: "新建 SPU", spu_rename: "SPU 改名", spu_delete: "删除 SPU",
  shop_create: "新建店铺", shop_rename: "店铺改名",
  sync_merge: "同步合并", "auth.login": "登录", "auth.logout": "登出",
  "account.create": "新建账号", "account.update": "修改账号", "account.delete": "删除账号",
  "account.password_reset": "重置密码", "account.shops_update": "调整店铺授权",
};
const ENTITY_LABELS = { item: "单品", spu: "SPU", field: "属性", shop: "店铺", sync: "同步" };
const SPECIAL_ACCOUNTS = {
  "legacy:local": "历史本机记录",
  "system:sync": "系统生成",
};

const roleText = (role) => ROLE_LABELS[role] || (role ? role : "—");
const actionText = (action) => ACTION_LABELS[action] || action || "—";
/* 详情里的值只做文本化，转义统一交给 textCell，避免二次转义 */
const valueText = (v) => v === null || v === undefined || v === "" ? "—" : String(v);

/* datetime-local 的值不带时区：按浏览器本地时区换算成带偏移的 ISO8601 再提交 */
function toIso(value) {
  if (!value) return "";
  const date = new Date(value);
  return isNaN(date) ? "" : date.toISOString();
}

/* 文本列：长内容省略号截断，悬停显示全文 */
function textCell(value) {
  const text = value === null || value === undefined ? "" : String(value).trim();
  return text ? `<td title="${UI.esc(text)}">${UI.esc(text)}</td>` : `<td class="muted">—</td>`;
}

/* 操作者列显示记录自身保存的发生时名称；特殊历史标识给出说明，稳定 ID 只作兜底 */
function accountLabel(record) {
  if (SPECIAL_ACCOUNTS[record.account]) return SPECIAL_ACCOUNTS[record.account];
  return record.actor || record.account;
}

function detailText(record) {
  const detail = record.detail || {};
  if (record.source === "movement") {
    const parts = [`数量 ${detail.qty_delta > 0 ? "+" : ""}${detail.qty_delta}`];
    if (detail.unit_price !== null && detail.unit_price !== undefined) {
      parts.push(`单价 ¥${Number(detail.unit_price).toFixed(2)}`);
    }
    if (detail.batch_no) parts.push(`批次 ${detail.batch_no}`);
    if (detail.supplier) parts.push(`供应商 ${detail.supplier}`);
    if (detail.channel) parts.push(`渠道 ${detail.channel}`);
    if (detail.customer) parts.push(`客户 ${detail.customer}`);
    if (detail.note) parts.push(`备注 ${detail.note}`);
    return parts.join("；");
  }
  const parts = [];
  if (detail.old !== undefined || detail.new !== undefined) {
    parts.push(`${valueText(detail.old)} → ${valueText(detail.new)}`);
  }
  if (detail.field) parts.push(detail.field);
  if (detail.name && !detail.field) parts.push(detail.name);
  if (detail.from !== undefined && detail.to !== undefined) {
    parts.push(`${valueText(detail.from)} → ${valueText(detail.to)}`);
  }
  if (detail.cleared_values) parts.push(`清空 ${detail.cleared_values} 个值`);
  if (detail.deleted_values) parts.push(`删除 ${detail.deleted_values} 个值`);
  if (detail.affected_items) parts.push(`影响 ${detail.affected_items} 个单品`);
  if (detail.affected_spus) parts.push(`影响 ${detail.affected_spus} 个 SPU`);
  if (!parts.length) {
    const keys = Object.keys(detail);
    if (keys.length) parts.push(keys.map((key) => `${key}：${valueText(detail[key])}`).join("；"));
  }
  return parts.join("；");
}

function objectText(record) {
  const label = ENTITY_LABELS[record.entity_type] || record.entity_type || "";
  const name = record.entity_name || "";
  const ref = record.entity_id === null || record.entity_id === undefined ? "" : String(record.entity_id);
  return [label, name, ref].filter(Boolean).join(" · ");
}

/* 主机日志的 target/changes 使用稳定键，界面按业务含义显示 */
const AUDIT_KEYS = {
  id: "账号 ID", username: "账号", role: "身份", shop_uid: "店铺", name: "名称",
  scope: "店铺范围", shop_uids: "店铺", deleted: "已删除", logged_in: "登录",
  logged_out: "登出", credentials_changed: "凭证已更改", sessions_revoked: "会话已失效",
};

function auditFields(source) {
  const pairs = Object.entries(source || {}).map(([key, value]) => {
    const label = AUDIT_KEYS[key] || key;
    const text = Array.isArray(value) ? value.join("、") : valueText(value);
    return `${label}：${text}`;
  });
  return pairs.join("；");
}

/* ---------- 业务操作历史 ---------- */

const biz = { offset: 0, loading: false, pending: false };

function bizParams(offset) {
  const params = new URLSearchParams({ offset: String(offset), limit: String(LIMIT) });
  const shop = $("#bizShop").value;
  const account = $("#bizAccount").value;
  const role = $("#bizRole").value;
  const start = toIso($("#bizStart").value);
  const end = toIso($("#bizEnd").value);
  if (shop) params.set("shop_id", shop);
  if (account) params.set("account", account);
  if (role) params.set("actor_role", role);
  if (start) params.set("start_at", start);
  if (end) params.set("end_at", end);
  return params;
}

function renderBiz(records) {
  const tbody = $("#bizRows");
  if (!records.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="t-empty">没有符合条件的记录</td></tr>`;
    return;
  }
  tbody.innerHTML = records.map((r) => `
    <tr>
      <td class="muted" style="white-space:nowrap">${UI.esc(UI.fmtTime(r.created_at))}</td>
      ${textCell(r.shop_name)}
      <td>${UI.esc(actionText(r.action))}</td>
      ${textCell(objectText(r))}
      ${textCell(detailText(r))}
      ${textCell(accountLabel(r))}
      <td class="muted">${UI.esc(roleText(r.actor_role))}</td>
    </tr>`).join("");
}

async function loadBiz() {
  // 加载期间的新筛选或翻页不丢弃：记下待查，本次结束后按最新条件重新请求
  if (biz.loading) { biz.pending = true; return; }
  biz.loading = true;
  const tbody = $("#bizRows");
  const offset = biz.offset;  // 本次请求固定页码与筛选，避免结果与分页器错位
  try {
    const data = await XM.get("/operation-history?" + bizParams(offset));
    renderBiz(data.records);
    UI.renderPager("#bizPager", { offset, limit: LIMIT, total: data.total },
      (go) => { biz.offset = go; loadBiz(); });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="7" class="t-empty">加载失败：${UI.esc(e.display || e.message)}</td></tr>`;
    UI.apiFail(e);
  } finally {
    biz.loading = false;
    if (biz.pending) { biz.pending = false; loadBiz(); }
  }
}

async function loadBizShops() {
  try {
    const data = await XM.get("/shops");
    $("#bizShop").innerHTML = `<option value="">全部店铺</option>` +
      data.shops.map((s) => `<option value="${s.id}">${UI.esc(s.name)}</option>`).join("");
  } catch (e) {
    UI.apiFail(e, "加载店铺列表失败");
  }
}

async function loadBizActors() {
  const sel = $("#bizAccount");
  const shop = $("#bizShop").value;
  try {
    const data = await XM.get("/operation-history/actors" + (shop ? "?shop_id=" + shop : ""));
    sel.innerHTML = `<option value="">全部账号</option>` + data.actors.map((a) => {
      const label = SPECIAL_ACCOUNTS[a.account] || [a.name, roleText(a.role)].filter(Boolean).join(" · ");
      return `<option value="${UI.esc(a.account)}">${UI.esc(label || a.account)}</option>`;
    }).join("");
  } catch (e) {
    // 账号选择项加载失败不阻塞历史列表本身
    console.warn("[history]", e.code, e.message);
  }
}

/* ---------- 主机操作日志 ---------- */

const audit = { offset: 0, loading: false, pending: false };

function auditParams(offset) {
  const params = new URLSearchParams({ offset: String(offset), limit: String(LIMIT) });
  const account = $("#auditAccount").value;
  const role = $("#auditRole").value;
  const start = toIso($("#auditStart").value);
  const end = toIso($("#auditEnd").value);
  if (account) params.set("account", account);
  if (role) params.set("actor_role", role);
  if (start) params.set("start_at", start);
  if (end) params.set("end_at", end);
  return params;
}

function renderAudit(records) {
  const tbody = $("#auditRows");
  if (!records.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="t-empty">没有符合条件的记录</td></tr>`;
    return;
  }
  tbody.innerHTML = records.map((r) => {
    const actor = r.actor || {};
    return `
      <tr>
        <td class="muted" style="white-space:nowrap">${UI.esc(UI.fmtTime(r.created_at))}</td>
        <td>${UI.esc(actionText(r.action))}</td>
        ${textCell(auditFields(r.target))}
        ${textCell(auditFields(r.changes))}
        ${textCell(actor.name || actor.id || "")}
        <td class="muted">${UI.esc(roleText(actor.role))}</td>
      </tr>`;
  }).join("");
}

async function loadAudit() {
  // 与业务区一致：加载期间的新条件记下待查，结束后按最新条件重新请求
  if (audit.loading) { audit.pending = true; return; }
  audit.loading = true;
  const tbody = $("#auditRows");
  const offset = audit.offset;
  try {
    const data = await XM.get("/audit-logs?" + auditParams(offset));
    renderAudit(data.records);
    UI.renderPager("#auditPager", { offset, limit: LIMIT, total: data.total },
      (go) => { audit.offset = go; loadAudit(); });
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="6" class="t-empty">加载失败：${UI.esc(e.display || e.message)}</td></tr>`;
    UI.apiFail(e);
  } finally {
    audit.loading = false;
    if (audit.pending) { audit.pending = false; loadAudit(); }
  }
}

async function loadAuditActors() {
  const sel = $("#auditAccount");
  try {
    const data = await XM.get("/audit-logs/actors");
    sel.innerHTML = `<option value="">全部账号</option>` + data.actors.map((a) => {
      const label = [a.name, roleText(a.role)].filter(Boolean).join(" · ") || a.account;
      return `<option value="${UI.esc(a.account)}">${UI.esc(label)}</option>`;
    }).join("");
  } catch (e) {
    console.warn("[history]", e.code, e.message);
  }
}

function bindSection(prefix, state, reload) {
  $(`#${prefix}Query`).addEventListener("click", () => { state.offset = 0; reload(); });
  [`#${prefix}Account`, `#${prefix}Role`, `#${prefix}Start`, `#${prefix}End`]
    .forEach((sel) => $(sel).addEventListener("change", () => { state.offset = 0; reload(); }));
}

export const page = {
  shell: true, shopContext: "none", requireSyncReady: false, autoUpdatePrompt: true,
  async init() {
    const canBiz = Auth.can(Auth.ACTIONS.HISTORY_READ);
    const canAudit = Auth.can(Auth.ACTIONS.AUDIT_READ);
    if (!canBiz && !canAudit) {
      // 无历史权限的账号不显示入口，直接给出说明
      const nav = document.querySelector('[data-nav="history"]');
      if (nav) nav.hidden = true;
      $("#bizPanel").hidden = true;
      $("#noHistoryPanel").hidden = false;
      return;
    }

    if (canBiz) {
      bindSection("biz", biz, loadBiz);
      $("#bizShop").addEventListener("change", () => {
        biz.offset = 0;
        loadBizActors();
        loadBiz();
      });
      loadBizShops();
      loadBizActors();
      loadBiz();
    } else {
      $("#bizPanel").hidden = true;
    }

    if (canAudit) {
      $("#auditPanel").hidden = false;
      bindSection("audit", audit, loadAudit);
      loadAuditActors();
      loadAudit();
    } else {
      $("#auditPanel").hidden = true;
    }
  },
};
