/* 库存页：SPU 分组表格（带附属 SKU 的 SPU 行可展开）+ 顶部操作区（新建/出入库/盘点小窗 + 搜索）
   操作区各按钮复用 components/ 下的共享表单组件，避免与单品页、原库存操作页各写一份。
   SKU 明细按 SPU 按需加载（issue #49）由 pages/inventory-data.js 持有，
   列表容器限高内滚与跳转定位由 pages/inventory-viewport.js 持有（issue #54）。 */
"use strict";

import { XM } from "xm/api";
import { UI, $, $$ } from "xm/ui";
import { Auth } from "xm/auth";
import { ShopContext } from "xm/shop-context";
import { ItemForm } from "xm/components/item-form";
import { SpuForm } from "xm/components/spu-form";
import { AttributeValuesForm } from "xm/components/attribute-values-form";
import { OpsForm } from "xm/components/ops-forms";
import { ContextMenu } from "xm/components/context-menu";
import { DeleteFlow } from "xm/components/delete-flow";
import { createStore } from "xm/pages/inventory-data";
import { createViewport } from "xm/pages/inventory-viewport";
import { ViewSettings } from "xm/runtime/view-settings";

// ---------- 页面状态 ----------
let overviewRows = [];          // [{ spu, total }]：SPU 汇总行（SKU 明细不在此长期持有）
let spuFieldsMeta = [];         // SPU 自定义字段定义
let skuFieldsMeta = [];         // SKU 自定义字段定义（新建单品小窗也用）
let spusList = [];              // SPU 列表（传给新建单品小窗的只读副本）
let searchToken = 0;            // 搜索序号：任何新输入都使在途搜索失效
let searchTimer = null;         // 搜索防抖定时器
let skuHits = new Map();        // 搜索命中的 SPU -> 命中 SKU 编号集合（仅识别信息）
let searchError = null;         // 搜索失败文案（与「没有匹配结果」区分开）
let lastAutoExpandQuery = null; // 上次自动展开过的搜索词（同一词只自动展开一次）
let loadError = "";             // 列表加载失败的文案；空串表示正常
let overviewLoaded = false;     // 概览是否已取到过数据：未取到前表格保持「加载中」

const PAGE_SIZE = 200;          // /items 单页上限

// ---------- 列描述 ----------
// SPU 主表与展开后的 SKU 子表各用一组列设置；两组共用库存页的保存记录，
// 但排序、隐藏和恢复默认互不影响。系统列与自定义列都用语义键标识。
function spuColumns() {
  return [
    { key: "expand", label: "展开控制", cls: "col-expand", control: true, header: "" },
    { key: "id", label: "ID", cls: "col-id", headCls: "num" },
    { key: "name", label: "名称", cls: "col-name" },
    { key: "sku_count", label: "SKU 数", cls: "col-sku-count", headCls: "num" },
    { key: "total", label: "合计库存", cls: "col-total", headCls: "num" },
    ...spuFieldsMeta.map((f) => ({
      key: `spu-field:${f.uid}`, label: f.name, cls: "col-field col-spu-field", field: f,
    })),
    { key: "updated_at", label: "更新时间", cls: "col-updated" },
  ];
}

function skuColumns() {
  return [
    { key: "sku:id", label: "SKU 编号", cls: "col-sku-id", headCls: "num" },
    { key: "sku:name", label: "SKU 名称", cls: "col-sku-name" },
    { key: "sku:qty", label: "库存", cls: "col-sku-qty", headCls: "num" },
    ...skuFieldsMeta.map((f) => ({
      key: `field:${f.uid}`, label: f.name, cls: "col-field col-sku-field", field: f,
    })),
    { key: "sku:updated_at", label: "更新时间", cls: "col-sku-updated" },
  ];
}

function columnGroups() {
  return [
    { key: "spu", label: "SPU 列", columns: spuColumns },
    {
      key: "sku", label: "SKU 列", columns: skuColumns,
      // 旧版库存页的平面列设置并入 SKU 组；旧键保留，仅复制首次使用的新键。
      inherit: {
        "sku:id": "id",
        "sku:name": "name",
        "sku:qty": "total",
        "sku:updated_at": "updated_at",
      },
    },
  ];
}

const settings = ViewSettings.create({
  view: "inventory",
  groups: columnGroups,
  // 列设置变化（含首次载入）后按新顺序与可见性重画表头与全部行类型
  onApply: () => renderOverview(),
});


const store = createStore({
  fetchPage: (spuId, offset) =>
    XM.get(`/items?spu_id=${spuId}&offset=${offset}&limit=${PAGE_SIZE}`),
  onStateChange: () => renderOverview(),
  onGroupLoaded: (spuId, items) => syncRowSummary(spuId, items),
});

const viewport = createViewport({
  scroller: $("#inventoryScroll"),
  panel: $("#inventoryPanel"),
  tail: $("#inventoryTail"),
  // 全隐藏提示出现/消失会改变表格上沿位置，与操作区一起参与限高重算
  layoutNodes: [$(".topbar"), $(".sidenav"), $(".page-head"), $(".ops-bar"), $("#columnsHiddenHint")],
  hintOf: () => {
    const scroller = $("#inventoryScroll");
    const hint = scroller && scroller.nextElementSibling;
    return hint && hint.classList.contains("table-scroll-hint") ? hint : null;
  },
});

// ---------- 概览数据 ----------
async function loadOverview() {
  try {
    // 首次只取 SPU 汇总与两组字段定义：SKU 明细按 SPU 展开时再分页加载（issue #49）
    const [spus, spuFields, skuFields] = await Promise.all([
      XM.get("/spus"),
      XM.get("/fields?target=spu"),
      XM.get("/fields?target=sku"),
    ]);
    spusList = spus.spus;
    spuFieldsMeta = spuFields.fields.filter((f) => !f.system);
    skuFieldsMeta = skuFields.fields.filter((f) => !f.system);
    // 合计库存与 SKU 数直接取 SPU 列表的汇总字段，不再拉取全店 SKU
    overviewRows = spusList.map((s) => ({ spu: s, total: s.total_qty }));
    store.reconcile(new Map(spusList.map((s) => [s.id, s.sku_count])));
    loadError = "";
    overviewLoaded = true;
    renderOverview();
  } catch (e) {
    loadError = e.message;
    renderOverview();
    UI.apiFail(e);
  }
}

// 包含式匹配：SPU 名或任一 SKU 名命中即保留该 SPU 组
//   hit: "spu"（组名命中，整组 SKU 都显示）| "sku"（仅 SKU 名命中，只显示命中的 SKU）
// 合计库存 / SKU 数始终按整组计，不随筛选变化
function filterRows() {
  const q = $("#fltQ").value.trim().toLowerCase();
  if (!q) return overviewRows.map((r) => ({ spu: r.spu, total: r.total, shown: null, hit: null }));
  const out = [];
  for (const r of overviewRows) {
    if (r.spu.name.toLowerCase().includes(q)) {
      out.push({ spu: r.spu, total: r.total, shown: store.read(r.spu.id), hit: "spu" });
      continue;
    }
    const ids = skuHits.get(r.spu.id);
    if (ids) {
      const items = store.read(r.spu.id);
      out.push({ spu: r.spu, total: r.total,
                 shown: items ? items.filter((it) => ids.has(it.id)) : null, hit: "sku" });
    }
  }
  return out;
}

function renderOverview() {
  const tbody = $("#spuRows");
  const rows = filterRows();
  const query = $("#fltQ").value.trim();
  const spuKeys = settings.visible("spu");
  const skuKeys = settings.visible("sku");
  const spuCols = spuColumns();
  const skuCols = skuColumns();
  const spuByKey = new Map(spuCols.map((c) => [c.key, c]));
  const skuByKey = new Map(skuCols.map((c) => [c.key, c]));
  const colCount = spuKeys.length;
  // 搜索、展开、数据刷新都会重排内容，旧的定位留白不再适用
  viewport.clearTail();
  // 表头随本店自定义字段与列设置一起重建，顺序与可见性与数据行完全一致
  $("#spuHead").innerHTML = "<tr>" + spuKeys.map((key) => {
    const col = spuByKey.get(key);
    const cls = [col.headCls, col.cls].filter(Boolean).join(" ");
    return `<th class="${cls}">${UI.esc(col.header ?? col.label)}</th>`;
  }).join("") + "</tr>";
  // 任一组的信息列全隐藏时都保留页面级列设置入口；SKU 组还会在子表内保留占位表头。
  const hiddenGroups = [];
  if (!settings.infoVisible("spu")) hiddenGroups.push("SPU");
  if (!settings.infoVisible("sku")) hiddenGroups.push("SKU");
  const hiddenHint = $("#columnsHiddenHint");
  hiddenHint.hidden = hiddenGroups.length === 0;
  const hiddenText = hiddenHint.querySelector("[data-columns-hidden-text]");
  if (hiddenText) {
    hiddenText.textContent = hiddenGroups.length === 1
      ? `${hiddenGroups[0]} 表头的信息列已全部隐藏。`
      : "SPU 与 SKU 表头的信息列已全部隐藏。";
  }

  if (loadError) {
    tbody.innerHTML = `<tr><td colspan="${colCount}" class="t-empty">加载失败：${UI.esc(loadError)}</td></tr>`;
    return;
  }
  if (!overviewLoaded) {
    tbody.innerHTML = `<tr><td colspan="${colCount}" class="t-empty">加载中…</td></tr>`;
    return;
  }
  if (!rows.length) {
    const canCreate = Auth.can(Auth.ACTIONS.SKU_CREATE);
    const msg = searchError ? `搜索失败：${UI.esc(searchError)}`
      : query ? "没有匹配的 SPU / SKU"
      : canCreate
        ? '从第一个单品开始记录库存。<br><a href="/inventory?op=new-item">添加第一个单品</a><br>' +
          '<a href="/fields">设置自定义属性（可稍后）</a>'
        : "这个店铺还没有单品。";
    tbody.innerHTML = `<tr><td colspan="${colCount}" class="t-empty">${msg}</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map(({ spu, total, shown }) => {
    const open = store.isExpanded(spu.id);
    // data-spu 供右键菜单识别目标 SPU（菜单里可「在此 SPU 下新建单品」）
    let row = `<tr class="spu-row" data-spu="${spu.id}">` +
      spuKeys.map((key) => spuCellHtml(spuByKey.get(key), spu, total, open)).join("") + "</tr>";
    if (open) row += skuGroupHtml(spu, shown, skuKeys, skuByKey, colCount);
    return row;
  }).join("");
}

function spuCellHtml(col, spu, total, open) {
  switch (col.key) {
    case "expand":
      // 只有存在附属 SKU 的 SPU 行才渲染展开三角；控件功能不依赖列位置
      return `<td class="tri-cell">${spu.sku_count > 0
        ? `<button type="button" class="tri-btn${open ? " open" : ""}" data-spu="${spu.id}" aria-label="展开/收起 SKU">▼</button>`
        : ""}</td>`;
    case "id": return `<td class="num mono">${spu.id}</td>`;
    case "name": return `<td title="${UI.esc(spu.name)}">${UI.esc(spu.name)}</td>`;
    case "sku_count": return `<td class="num">${spu.sku_count}</td>`;
    case "total": return `<td class="num">${spu.sku_count > 0 ? total : "—"}</td>`;
    case "updated_at": return `<td class="muted">${UI.esc(UI.fmtTime(spu.updated_at))}</td>`;
    default: return col && col.field
      ? fieldCellHtml(col.field, spu)
      : `<td class="muted">—</td>`;
  }
}

// 展开组使用独立表头和表体；外层 SPU 表的列顺序不会影响 SKU 子表。
// SKU 列全隐藏时仍保留一列表头与设置入口，否则展开行会变成无法操作的空表。
const EMPTY_SKU_COLUMN = {
  key: "__sku-empty__", label: "SKU 明细", cls: "col-sku-empty",
};

function skuHeadHtml(keys, byKey) {
  return "<tr>" + keys.map((key) => {
    const col = byKey.get(key) || EMPTY_SKU_COLUMN;
    const cls = [col.headCls, col.cls].filter(Boolean).join(" ");
    if (col === EMPTY_SKU_COLUMN) {
      return `<th class="${cls}">${UI.esc(col.label)} ` +
        `<button type="button" class="btn-outline btn-sm" data-open-columns>打开列设置</button></th>`;
    }
    return `<th class="${cls}">${UI.esc(col.header ?? col.label)}</th>`;
  }).join("") + "</tr>";
}

function skuGroupHtml(spu, shown, keys, byKey, spuColCount) {
  const tableKeys = keys.length ? keys : [EMPTY_SKU_COLUMN.key];
  const emptyRow = (html) =>
    `<tr class="sku-sub-row"><td colspan="${tableKeys.length}" class="t-empty">${html}</td></tr>`;
  let body;
  const error = store.errorOf(spu.id);
  if (error) {
    body = emptyRow(`${UI.esc(error)} ` +
      `<button type="button" class="btn-outline btn-sm" data-retry-spu="${spu.id}">重试</button>`);
  } else if (!store.has(spu.id)) {
    body = emptyRow(store.isLoading(spu.id) ? "加载中…" : "正在准备数据…");
  } else {
    const items = shown ?? store.raw(spu.id);
    body = items.length
      ? items.map((it) => `<tr class="sku-sub-row" data-item="${UI.esc(it.id)}" ` +
          `data-item-name="${UI.esc(it.name)}" data-spu="${spu.id}">` +
          tableKeys.map((key) => skuCellHtml(byKey.get(key), it)).join("") + "</tr>").join("")
      : emptyRow($("#fltQ").value.trim() ? "该 SPU 下没有匹配的 SKU" : "该 SPU 下还没有 SKU");
  }
  return `<tr class="sku-group-row" data-spu-group="${spu.id}">` +
    `<td colspan="${spuColCount}" class="sku-group-cell">` +
      `<table class="columns-table inventory-sku-table">` +
        `<thead>${skuHeadHtml(tableKeys, byKey)}</thead>` +
        `<tbody>${body}</tbody>` +
      `</table>` +
    `</td></tr>`;
}

function skuCellHtml(col, it) {
  if (!col) return `<td class="muted">—</td>`;
  switch (col.key) {
    case "sku:id": return `<td class="num mono">${UI.esc(it.id)}</td>`;
    case "sku:name": return `<td title="${UI.esc(it.name)}">${UI.esc(it.name)}</td>`;
    case "sku:qty": return `<td class="num">${it.qty}</td>`;
    case "sku:updated_at": return `<td class="muted">${UI.esc(UI.fmtTime(it.updated_at))}</td>`;
    default: return col.field
      ? fieldCellHtml(col.field, it)
      : `<td class="muted">—</td>`;
  }
}

// 普通字段与计算字段都挂 title：固定列宽下长值与长金额会被省略号截断，悬停需能看全文。
// 出错时的徽标自带 title（写明原因），悬停徽标显示的是它，不受这里的 title 影响。
function fieldCellHtml(f, entity) {
  if (AttributeValuesForm.isComputed(f)) {
    const calc = entity.calculations?.[f.name];
    const full = calc && !calc.error ? calc.display : "";
    return `<td${full ? ` title="${UI.esc(full)}"` : ""}>${AttributeValuesForm.calcHtml(calc)}</td>`;
  }
  const v = entity.values?.[f.name];
  const s = v === null || v === undefined || v === "" ? "" : String(v);
  return `<td${s ? ` title="${UI.esc(s)}"` : ""}>${UI.fmtVal(v)}</td>`;
}

// 完整明细到位后只校正 SKU 数与库存合计；SPU 计算字段始终保留后端按完整组算出的结果。
function syncRowSummary(spuId, items) {
  const row = overviewRows.find((r) => r.spu.id === spuId);
  if (!row) return;
  const total = items.reduce((acc, it) => acc + it.qty, 0);
  if (row.spu.sku_count === items.length && row.spu.total_qty === total) return;
  row.spu.sku_count = items.length;
  row.spu.total_qty = total;
  row.total = total;
}

function toggleSpu(id) {
  const opening = !store.isExpanded(id);
  store.setExpanded(id, opening);
  renderOverview();
  if (opening) store.ensure([id]);
}

function retrySpu(id) {
  store.clearError(id);
  renderOverview();
  store.ensure([id], { retry: true });
}

// 写入后：作废旧缓存与在途代次，刷新汇总与字段，只重载仍展开的组
async function refreshAfterWrite() {
  store.invalidate();
  await loadOverview();
  await runSearch($("#fltQ").value.trim());
  await store.ensure(store.expandedIds());
}

// ---------- 全店搜索 ----------
// SPU 名本地匹配；SKU 名走 /items?q= 分页查全店，不能只搜缓存
function onSearchInput() {
  searchToken++;                 // 任何新输入（含清空）都立即作废在途搜索
  $("#btnClearQ").hidden = $("#fltQ").value === "";
  const qv = $("#fltQ").value.trim();
  if (!qv) {
    skuHits = new Map();
    searchError = null;
    lastAutoExpandQuery = null;
    renderOverview();
    return;
  }
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => runSearch(qv), 250);
}

async function runSearch(qv) {
  const token = searchToken;
  if (!qv) { skuHits = new Map(); searchError = null; renderOverview(); return; }
  try {
    const hits = await fetchSkuHits(qv, token);
    if (hits === null) return;                   // 已有更新的搜索，丢弃本次结果
    skuHits = hits;
    searchError = null;
    const ids = [...hits.keys()];
    // 同一搜索词只自动展开一次，之后尊重用户的手动收起
    if (qv !== lastAutoExpandQuery) ids.forEach((id) => store.setExpanded(id, true));
    lastAutoExpandQuery = qv;
    renderOverview();
    // 命中组要展示匹配 SKU，就得有整组完整数据；只保障仍展开的组
    await store.ensure(ids.filter((id) => store.isExpanded(id)));
  } catch (e) {
    if (token !== searchToken) return;
    skuHits = new Map();
    searchError = e.message;
    renderOverview();
    UI.apiFail(e, "搜索失败");
  }
}

async function fetchSkuHits(qv, token) {
  const hits = new Map();
  let offset = 0;
  for (;;) {
    const data = await XM.get(`/items?q=${encodeURIComponent(qv)}&offset=${offset}&limit=${PAGE_SIZE}`);
    if (token !== searchToken) return null;
    for (const it of data.items) {
      if (!hits.has(it.spu_id)) hits.set(it.spu_id, new Set());
      hits.get(it.spu_id).add(it.id);
    }
    offset += data.items.length;
    if (!data.items.length || offset >= data.total) break;
  }
  return hits;
}

// ---------- 操作区：各按钮 → 对应小窗 ----------
const afterWrite = () => refreshAfterWrite();

// 组件只读传入的 SPU 列表，有变化时经 onSpusChanged 交回完整新列表，由本页替换自己的数组
function applySpus(next) {
  spusList = next;
}

// 每个入口声明所需动作；无权限时不显示按钮也不绑定事件（后端仍为权威）
const OP_ACTIONS = {
  "new-item": {
    action: Auth.ACTIONS.SKU_CREATE,
    run: () => ItemForm.openCreateItem({
      fields: skuFieldsMeta, spuFields: spuFieldsMeta, spus: spusList,
      onCreated: afterWrite, onSpusChanged: applySpus,
      allowEditExisting: Auth.can(Auth.ACTIONS.SKU_UPDATE),
      // issue #33：同名提醒里选「编辑这个当前已有的 SKU」时打开同一个编辑小窗
      onEditExisting: (item) => ItemForm.openEditItem({
        item, fields: skuFieldsMeta, spus: spusList, onSaved: afterWrite, onSpusChanged: applySpus,
      }),
    }),
  },
  "new-spu": {
    action: Auth.ACTIONS.SPU_CREATE,
    run: async () => {
      if (await SpuForm.openCreate({ fields: spuFieldsMeta })) afterWrite();
    },
  },
  in: { action: Auth.ACTIONS.INVENTORY_IN, run: () => OpsForm.open("in", { onDone: afterWrite }) },
  out: { action: Auth.ACTIONS.INVENTORY_OUT, run: () => OpsForm.open("out", { onDone: afterWrite }) },
  adjust: {
    action: Auth.ACTIONS.INVENTORY_ADJUST,
    run: () => OpsForm.open("adjust", { onDone: afterWrite }),
  },
};

// 按当前能力隐藏操作区按钮：访客无任何写入口，操作员只显示允许的五类操作
function applyCapabilities() {
  $$(".ops-bar button[data-op]").forEach((btn) => {
    const spec = OP_ACTIONS[btn.dataset.op];
    const allowed = !spec || Auth.can(spec.action);
    btn.hidden = !allowed;
  });
}

function bindOpsBar() {
  $$(".ops-bar button[data-op]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const spec = OP_ACTIONS[btn.dataset.op];
      if (spec && Auth.can(spec.action)) spec.run();
    });
  });

  const q = $("#fltQ"), clearBtn = $("#btnClearQ");
  q.addEventListener("input", onSearchInput);
  q.addEventListener("keydown", (e) => { if (e.key === "Escape") { q.value = ""; onSearchInput(); } });
  clearBtn.addEventListener("click", () => { q.value = ""; onSearchInput(); q.focus(); });
}

// ---------- 右键菜单：SPU 行与 SKU 子行 ----------
// 菜单项全部复用操作区已有的小窗实现，不新增后端接口
function openCreateItemForSpu(spuId) {
  ItemForm.openCreateItem({
    fields: skuFieldsMeta, spuFields: spuFieldsMeta, spus: spusList, initialSpuId: spuId,
    onCreated: afterWrite, onSpusChanged: applySpus,
    allowEditExisting: Auth.can(Auth.ACTIONS.SKU_UPDATE),
    onEditExisting: (item) => ItemForm.openEditItem({
      item, fields: skuFieldsMeta, spus: spusList, onSaved: afterWrite, onSpusChanged: applySpus,
    }),
  });
}

// 右键操作前取目标单品。SKU 明细按需加载，缓存只覆盖已展开的组，不能拿本地数据查找，
// 改为按行上的标识向单品接口取一次；取不到说明该单品已不在，按操作失败的既有文案处理。
async function loadItemForAction(itemRef) {
  try {
    return await XM.get(`/items/${encodeURIComponent(itemRef)}`);
  } catch (e) {
    console.info("[inventory] 取单品失败", itemRef, e);
    UI.fail("该单品可能已被删除，请刷新页面后重试");
    return null;
  }
}

// 编辑单品：与单品页「编辑」按钮同一小窗，改名 / 换挂 SPU / 改字段值后刷新列表
function editItemFlow(item) {
  ItemForm.openEditItem({
    item, fields: skuFieldsMeta, spus: spusList,
    onSaved: afterWrite, onSpusChanged: applySpus,
  });
}

// 删除单品：与单品页同一口径，仅从未产生过流水的 SKU 可删
function deleteItemFlow(item) {
  return DeleteFlow.run({
    title: `删除单品 ${item.id}`,
    bodyHtml: `<p>将删除单品 <b>${UI.esc(item.spu_name)}-${UI.esc(item.name)}</b>` +
              `（当前库存 ${item.qty}）及其全部自定义字段值，<b style="color:var(--danger)">操作不可恢复</b>。</p>` +
              `<p class="hint">已有库存流水的单品不能删除：流水是不可变账本，` +
              `录错请用反向操作或盘点调整修正。</p>`,
    path: `/items/${encodeURIComponent(item.id)}?confirm=true`,
    okText: (res) => `单品 ${res.item}「${res.name}」已删除` +
                     (res.deleted_values ? `，连带清除 ${res.deleted_values} 个字段值` : ""),
    onDone: afterWrite,
  });
}

// 删除 SPU：其下还有单品时后端会拒绝，这里先按已知的 sku_count 给出提示
function deleteSpuFlow(spu) {
  return DeleteFlow.run({
    precheck: () => {
      if (spu.sku_count === 0) return true;
      UI.fail(`SPU「${spu.name}」下还有 ${spu.sku_count} 个单品，不能删除`,
              { title: "无法删除", hint: "请先删除该 SPU 下的全部单品（仅从未产生过流水的单品可删除）" });
      return false;
    },
    title: `删除 SPU「${spu.name}」`,
    bodyHtml: `<p>该 SPU 下没有任何单品，删除后<b style="color:var(--danger)">不可恢复</b>。</p>`,
    path: `/spus/${spu.id}?confirm=true`,
    okText: (res) => `SPU「${res.name}」已删除`,
    onDone: afterWrite,
  });
}

// 菜单项按动作过滤：无权限的项直接不出现，不能只隐藏上方操作条
function menuItems(items) {
  return items.filter((item) => !item.action || Auth.can(item.action));
}

function bindContextMenu() {
  $("#spuRows").addEventListener("contextmenu", (e) => {
    const sku = e.target.closest("tr.sku-sub-row[data-item]");
    if (sku) {
      const items = menuItems([
        { action: Auth.ACTIONS.SKU_UPDATE, label: "编辑",
          onClick: async () => {
            const it = await loadItemForAction(sku.dataset.item);
            if (it) editItemFlow(it);
          } },
        { action: Auth.ACTIONS.INVENTORY_IN, label: "入库",
          onClick: () => OpsForm.open("in", { itemRef: sku.dataset.item, onDone: afterWrite }) },
        { action: Auth.ACTIONS.INVENTORY_OUT, label: "出库",
          onClick: () => OpsForm.open("out", { itemRef: sku.dataset.item, onDone: afterWrite }) },
        { action: Auth.ACTIONS.INVENTORY_ADJUST, label: "盘点调整",
          onClick: () => OpsForm.open("adjust", { itemRef: sku.dataset.item, onDone: afterWrite }) },
        { action: Auth.ACTIONS.SKU_CREATE, label: "新建同 SPU 单品",
          onClick: () => openCreateItemForSpu(Number(sku.dataset.spu)) },
        { action: Auth.ACTIONS.SKU_UPDATE, label: "删除", danger: true,
          onClick: async () => {
            const it = await loadItemForAction(sku.dataset.item);
            if (it) void deleteItemFlow(it);
          } },
      ]);
      if (items.length) ContextMenu.open(e, items);
      return;
    }
    const spu = e.target.closest("tr.spu-row[data-spu]");
    if (spu) {
      const target = spusList.find((x) => x.id === Number(spu.dataset.spu));
      const items = menuItems([
        { action: Auth.ACTIONS.SPU_UPDATE, label: "编辑 SPU",
          onClick: () => {
            if (target) {
              void SpuForm.openEdit({ spu: target, fields: spuFieldsMeta, onSaved: afterWrite });
            } else {
              UI.fail("该 SPU 可能已被删除，请刷新页面后重试");
            }
          } },
        { action: Auth.ACTIONS.SKU_CREATE, label: "在此 SPU 下新建单品",
          onClick: () => openCreateItemForSpu(Number(spu.dataset.spu)) },
        { action: Auth.ACTIONS.SPU_UPDATE, label: "删除", danger: true,
          onClick: () => {
            if (target) void deleteSpuFlow(target);
            else UI.fail("该 SPU 可能已被删除，请刷新页面后重试");
          } },
      ]);
      if (items.length) ContextMenu.open(e, items);
    }
  });
}

// ---------- 页面跳转定位（?spu_id= / ?item_id=） ----------
// 消费掉该参数，保留其他参数与 hash，避免随后切店刷新时错误复用目标
function consumeSpuJumpParam() {
  const url = new URL(location.href);
  const raw = url.searchParams.get("spu_id");
  if (raw === null) return null;
  url.searchParams.delete("spu_id");
  history.replaceState(null, "", url.pathname + url.search + url.hash);
  return /^\d+$/.test(raw) && Number(raw) > 0 ? Number(raw) : null;
}

function centerSpuRow(spuId) {
  const scroller = $("#inventoryScroll");
  const row = scroller && scroller.querySelector(`tr.spu-row[data-spu="${spuId}"]`);
  return row ? viewport.centerRow(row) : false;
}

// SKU 子行按公开编号（形如 n-m）精确比对行上的 data-item，不做选择器拼接也不按名称模糊匹配；
// 找不到即返回 false，由调用方提示，绝不退而定位到别的行
function centerSkuRow(itemId) {
  const scroller = $("#inventoryScroll");
  if (!scroller || !itemId) return false;
  const row = [...scroller.querySelectorAll("tr.sku-sub-row[data-item]")]
    .find((tr) => tr.dataset.item === itemId);
  return row ? viewport.centerRow(row) : false;
}

async function initSpuJump(spuId) {
  const spu = spusList.find((s) => s.id === spuId);
  if (!spu) { UI.fail(`SPU #${spuId} 不存在，可能已被删除`); return; }
  if (spu.sku_count > 0) {
    store.setExpanded(spuId, true);
    renderOverview();
    await store.ensure([spuId]);
    if (store.errorOf(spuId)) return;             // 失败就留在该组的错误状态，不伪装成完成
  }
  centerSpuRow(spuId);
}

// 单品页双击 SKU 行跳来：参数同样一次性消费，保留其他参数与 hash
function consumeItemJumpParam() {
  const url = new URL(location.href);
  const raw = url.searchParams.get("item_id");
  if (raw === null) return null;
  url.searchParams.delete("item_id");
  history.replaceState(null, "", url.pathname + url.search + url.hash);
  return raw.trim() || null;
}

// 编号与 SPU 归属以详情接口为准（行上的 data-item 可能与用户手填的参数写法不同），
// 不按名称匹配，也绝不定位到别的 SKU
async function initItemJump(itemId) {
  let item;
  try {
    item = await XM.get(`/items/${encodeURIComponent(itemId)}`);
  } catch (e) {
    UI.apiFail(e, "定位单品失败");
    return;
  }
  const skuId = item && item.id ? String(item.id) : "";
  const spuId = item ? Number(item.spu_id) : NaN;
  if (!skuId || !(spuId > 0)) {
    UI.fail(`找不到单品 ${itemId}，可能已被删除`);
    return;
  }
  if (!spusList.some((s) => s.id === spuId)) {
    UI.fail(`单品 ${skuId} 所属的 SPU 不存在，可能已被删除`);
    return;
  }
  store.setExpanded(spuId, true);
  renderOverview();
  await store.ensure([spuId]);                    // 等该 SPU 的全部 SKU 明细取回
  if (store.errorOf(spuId)) return;               // 沿用组内加载失败与重试状态，不伪装成空结果
  if (!centerSkuRow(skuId)) UI.fail(`单品 ${skuId} 在库存列表中找不到，可能已被删除`);
}

// ---------- 页面初始化 ----------
export const page = {
  shell: true, shopContext: "required", requireSyncReady: true, autoUpdatePrompt: true,
  async init() {
    if (ShopContext.currentId() === null) return;
    viewport.install();
    $("#btnColumns").addEventListener("click", () => settings.open());
    $$("[data-open-columns]").forEach((b) =>
      b.addEventListener("click", () => settings.open()));
    // 事件委托绑在 tbody 上：重渲染后无需重绑
    // 三角按钮与 SPU 行空白区域都触发同一个展开/收起，一次点击只切换一次
    $("#spuRows").addEventListener("click", (e) => {
      const columnsBtn = e.target.closest("[data-open-columns]");
      if (columnsBtn) { settings.open(); return; }
      const retry = e.target.closest("[data-retry-spu]");
      if (retry) { retrySpu(Number(retry.dataset.retrySpu)); return; }
      const btn = e.target.closest(".tri-btn[data-spu]");
      if (btn) { toggleSpu(Number(btn.dataset.spu)); return; }
      // 拖拽选中行内文字后松开也会触发 click，此时不应切换展开状态
      const selection = window.getSelection();
      if (selection && !selection.isCollapsed) return;
      // data-spu 也可能被其它功能（例如右键菜单识别目标行）加到不可展开的行上：
      // 这里以「行内存在三角按钮」作为可展开的判据，避免空 SPU 行被误展开
      const row = e.target.closest("tr.spu-row[data-spu]");
      if (row && row.querySelector(".tri-btn")) toggleSpu(Number(row.dataset.spu));
    });
    bindOpsBar();
    applyCapabilities();
    bindContextMenu();
    setInterval(() => store.sweep(), 60 * 1000);    // 到期实际清理，不等下次点击
    const jumpSpuId = consumeSpuJumpParam();
    const jumpItemId = consumeItemJumpParam();      // 两个参数同时出现时以 item_id 为准
    // 先取回本页已保存的列设置并应用，再加载数据，首次渲染就是用户上次的顺序
    await settings.ready();
    await loadOverview();
    if (jumpItemId) await initItemJump(jumpItemId);
    else if (jumpSpuId) await initSpuJump(jumpSpuId);
    // 概览页快捷入口带 ?op=xxx 跳来：进页后直接弹出对应小窗（定位在先，操作在后）
    const op = new URLSearchParams(location.search).get("op");
    if (op && OP_ACTIONS[op] && Auth.can(OP_ACTIONS[op].action)) OP_ACTIONS[op].run();
  },
};
