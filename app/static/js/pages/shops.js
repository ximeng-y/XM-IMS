/* 店铺管理页：卡片列表、创建 / 切换 / 重命名 / 删除，以及本机拖动排序

   排列顺序只保存在 localStorage，由 runtime/shop-context.js 拥有；
   本页读取上下文快照渲染卡片，改动后显式刷新顶栏，不共享同一个数组对象。 */
"use strict";

import { XM } from "xm/api";
import { UI, $, $$ } from "xm/ui";
import { Auth } from "xm/auth";
import { ShopContext } from "xm/shop-context";
import { createShopFlow, refreshShopChrome } from "xm/shell";
import { SortableList } from "xm/components/sortable-list";

const ShopsPage = (() => {
  const list = () => $("#shopList");
  let shops = [];               // 当前页面的店铺列表（已按本地顺序）
  let sortable = null;          // 拖动排序组件；容器只在页面初始化时绑定一次

  const currentId = () => ShopContext.currentId();

  // 上下文变化后统一刷新：顶栏与卡片顺序都由上下文快照重算
  function syncChrome() {
    shops = refreshShopChrome({ isShopsPage: true });
  }

  function cardHtml(shop) {
    const active = String(shop.id) === String(currentId());
    const canManage = Auth.can(Auth.ACTIONS.SHOP_MANAGE);
    // 首个操作位二选一：非当前店铺显示切换按钮，当前店铺在同一槽位显示标签；
    // 槽位宽度由 CSS 固定，保证后面的「重命名」「删除」在各卡片间对齐
    const switchSlot = active
      ? `<span class="shop-current-tag">当前店铺</span>`
      : `<button type="button" class="btn-outline btn-sm" data-switch="${shop.id}">切换到此店铺</button>`;
    // 非管理角色保留查看与切换，不显示店铺管理写入口，也不提供拖动排序
    const manageActions = canManage
      ? `<button type="button" class="btn-outline btn-sm" data-rename="${shop.id}">重命名</button>
         <button type="button" class="btn-outline btn-sm btn-danger-outline" data-del="${shop.id}">删除</button>`
      : "";
    const handle = canManage
      ? `<span class="shop-drag sortable-handle" title="按住拖动调整顺序" aria-hidden="true"><span></span></span>`
      : "";
    return `
      <div class="shop-card${active ? " is-current" : ""}" data-shop="${shop.id}">
        <div class="shop-card-accent" aria-hidden="true"></div>
        <div class="shop-card-main">
          <h2 class="shop-card-name" title="${UI.esc(shop.name)}">${UI.esc(shop.name)}</h2>
          <div class="shop-card-actions">
            <span class="shop-switch-slot">${switchSlot}</span>
            ${manageActions}
          </div>
        </div>
        ${handle}
      </div>`;
  }

  function render() {
    const box = list();
    if (!shops.length) {
      box.innerHTML = Auth.can(Auth.ACTIONS.SHOP_MANAGE)
        ? `<div class="shop-empty">当前还没有店铺，点击「创建店铺」来创建一个吧~</div>`
        : `<div class="shop-empty">当前账号还没有可访问的店铺，请联系管理员分配。</div>`;
      return;
    }
    box.innerHTML = shops.map(cardHtml).join("");
    bindCards();
  }

  function bindCards() {
    const box = list();
    $$("button[data-switch]", box).forEach((b) => b.addEventListener("click", switchShop));
    $$("button[data-rename]", box).forEach((b) => b.addEventListener("click", renameShop));
    $$("button[data-del]", box).forEach((b) => b.addEventListener("click", deleteShop));
  }

  // 拖动排序：通用组件负责指针跟随与让位动画，本页只提供手柄、项选择器并负责落盘。
  // 监听挂在列表容器上，卡片重渲染不需要重新绑定
  function bindSorting() {
    if (sortable) return;
    // 无店铺管理权限时不做拖动排序：排序是本机偏好，但排序入口属于店铺管理
    if (!Auth.can(Auth.ACTIONS.SHOP_MANAGE)) return;
    sortable = SortableList.create(list(), {
      handle: ".shop-drag",
      item: ".shop-card",
      onEnd: persistOrder,
    });
  }

  function persistOrder(cards) {
    const ids = cards.map((c) => Number(c.dataset.shop));
    // 落盘的是本次拖动产生的新顺序；不能再套用旧的本地偏好，
    // 否则页面暂时显示新顺序、刷新后回退
    ShopContext.reorder(ids);
    // 卡片的 DOM 顺序已经是拖动结果，这里只刷新顶栏与内存中的列表，
    // 不重渲染卡片，避免把正在播放的落位动画连同元素一起替换掉
    syncChrome();
  }

  // ---------- 店铺操作 ----------
  function switchShop(ev) {
    const id = Number(ev.currentTarget.dataset.switch);
    if (id === currentId()) return;
    ShopContext.rememberSelection(id);
    // 切换后整页刷新，确保页面数据与业务请求都使用新店铺
    location.reload();
  }

  async function renameShop(ev) {
    const id = Number(ev.currentTarget.dataset.rename);
    const shop = shops.find((s) => s.id === id);
    if (!shop) return;
    const name = await UI.promptDialog({
      title: `重命名「${shop.name}」`, label: "新名称（全局唯一）",
      value: shop.name, submitText: "保存", maxLength: 100,
    });
    if (name === null || name === shop.name) return;
    try {
      const res = await XM.patch(`/shops/${id}`, { name });
      ShopContext.rename(res.id, res.name);
      syncChrome();
      render();
      UI.ok(`店铺已改名为「${res.name}」`);
    } catch (e) { UI.apiFail(e, "改名失败"); }
  }

  async function deleteShop(ev) {
    const id = Number(ev.currentTarget.dataset.del);
    const shop = shops.find((s) => s.id === id);
    if (!shop) return;
    const isCurrent = String(id) === String(currentId());
    const confirmed = await UI.confirmDialog({
      title: `删除店铺「${shop.name}」`,
      bodyHtml: `<p>将清除该店铺的<b>商品、规格、自定义字段、库存流水</b>及其他全部所属数据，` +
                `<b style="color:var(--danger)">不可恢复</b>。</p>` +
                (isCurrent ? `<p>删除的是当前店铺，完成后会自动切换到另一间店铺。</p>` : ""),
      confirmText: "确认删除", danger: true,
    });
    if (!confirmed) return;
    try {
      const res = await XM.del(`/shops/${id}?confirm=true`);
      // 本地顺序与选择同步清理；删的是当前店铺时，顺序中的第一间剩余店铺成为当前店铺
      ShopContext.remove(id);
      syncChrome();
      render();
      UI.ok(`店铺「${res.name}」已删除`);
      // 当前店铺变化后，页面上下文（业务数据）需要重新读取
      if (isCurrent && shops.length) setTimeout(() => location.reload(), 400);
    } catch (e) { UI.apiFail(e, "删除店铺失败"); }
  }

  function load() {
    // 外壳已请求过店铺列表并交给上下文；本页只按快照渲染卡片
    shops = ShopContext.snapshot();
    // 本页进入时会落盘默认选择：没有本地记录的客户端刷新后仍回到同一间店铺
    const saved = localStorage.getItem(ShopContext.SHOP_KEY);
    if (shops.length && !shops.some((s) => String(s.id) === saved)) {
      ShopContext.rememberSelection(shops[0].id);
    }
    bindSorting();
    render();
  }

  return { load };
})();

export const page = {
  shell: true, shopContext: "optional", requireSyncReady: true, autoUpdatePrompt: true,
  async init() {
    // 本页不使用 X-Shop-Id，零店铺时也必须能用
    const createBtn = $("#btnCreateShop");
    const canManage = Auth.can(Auth.ACTIONS.SHOP_MANAGE);
    createBtn.hidden = !canManage;
    if (canManage) {
      createBtn.addEventListener("click", async () => {
        await createShopFlow();
      });
    }
    ShopsPage.load();
  },
};
