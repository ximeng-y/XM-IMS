/* 店铺可见范围选择器：root 创建账号与 root/admin 调整授权共用。

   - 只负责渲染与收集输入，通过参数接收店铺选项与已选值，返回
     { scope: "all" | "listed", shop_ids }；不改外部数组，也不自行保存权限
   - 权限以后端结果为准：本组件不缓存授权，调用方每次以服务端数据重建
   - 采用既有 .form-check 原生复选框，不引入下拉库或通用表格框架 */
"use strict";

import { UI, $, $$ } from "xm/ui";

const esc = UI.esc;

// options:
//   shops        [{ id, name }]，由调用方按当前可见范围提供
//   scope        "all" | "listed"，初始可见范围
//   shopIds      已选店铺数字 ID 列表（scope=all 时忽略）
//   name         复选框组的 name，默认 "shopIds"
function create({ shops = [], scope = "listed", shopIds = [], name = "shopIds" } = {}) {
  const root = document.createElement("div");
  root.className = "shop-access-picker";
  const selected = new Set((shopIds || []).map(Number));
  const allChecked = scope === "all";

  const shopRows = shops.length
    ? shops.map((shop) => `
        <div class="form-check">
          <input type="checkbox" id="sap-${esc(name)}-${esc(shop.id)}"
                 name="${esc(name)}" value="${esc(shop.id)}"
                 ${selected.has(Number(shop.id)) ? "checked" : ""}>
          <label for="sap-${esc(name)}-${esc(shop.id)}">${esc(shop.name)}（#${esc(shop.id)}）</label>
        </div>`).join("")
    : `<p class="muted">当前没有可分配的店铺。</p>`;

  root.innerHTML = `
    <div class="form-check">
      <input type="radio" id="sap-${esc(name)}-all" name="sap-scope-${esc(name)}" value="all"
             ${allChecked ? "checked" : ""}>
      <label for="sap-${esc(name)}-all">允许所有店铺</label>
    </div>
    <div class="form-check">
      <input type="radio" id="sap-${esc(name)}-listed" name="sap-scope-${esc(name)}" value="listed"
             ${allChecked ? "" : "checked"}>
      <label for="sap-${esc(name)}-listed">仅指定店铺</label>
    </div>
    <div class="sap-shops" ${allChecked ? "hidden" : ""}>${shopRows}</div>`;

  const scopeInputs = $$(`input[name="sap-scope-${name}"]`, root);
  const shopBox = $(".sap-shops", root);
  const syncDisabled = () => {
    const all = $('input[value="all"]', root).checked;
    shopBox.hidden = all;
    $$(`input[name="${name}"]`, root).forEach((box) => { box.disabled = all; });
  };
  scopeInputs.forEach((input) => input.addEventListener("change", syncDisabled));
  syncDisabled();

  // 当前输入：仅收集，不做权限判断
  function value() {
    const all = $('input[value="all"]', root).checked;
    if (all) return { scope: "all", shop_ids: [] };
    const ids = $$(`input[name="${name}"]:checked`, root)
      .map((box) => Number(box.value))
      .filter(Number.isInteger);
    return { scope: "listed", shop_ids: ids };
  }

  return { element: root, value };
}

export const ShopAccessPicker = { create };
