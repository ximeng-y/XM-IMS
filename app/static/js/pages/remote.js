/* 远程连接页：远程账号与店铺授权、内网开放，以及公网区域挂载点。

   - 账号能力全部走后端接口：root 可创建/改名/改身份/重置密码/删除，
     admin 只能调整 operator/visitor 的可见店铺；页面不保存权威权限
   - 内网开关只改远程入口监听，不动本机页面与 API；状态与链接以后端
     实际绑定端口为准
   - 公网区域只保留挂载节点与能力状态，公网握手由后续步骤接入 */
"use strict";

import { XM } from "xm/api";
import { UI, $, $$ } from "xm/ui";
import { Auth } from "xm/auth";
import { DeleteFlow } from "xm/components/delete-flow";
import { ShopAccessPicker } from "xm/components/shop-access-picker";

const ROLE_LABEL = { admin: "管理员", operator: "操作员", visitor: "访客" };

const RemotePage = (() => {
  let shops = [];
  let shopsLoaded = false;
  let accounts = [];
  let lan = null;

  const isRoot = () => Auth.isRoot();
  const canManageAccess = () => Auth.can(Auth.ACTIONS.SHOP_ACCESS_MANAGE);

  // ---------- 店铺与账号 ----------

  async function loadShops() {
    const data = await XM.get("/shops");
    shops = data.shops || [];
    shopsLoaded = true;
  }

  async function loadAccounts() {
    const data = await XM.get("/remote/accounts");
    accounts = data.accounts || [];
    renderAccounts();
  }

  // 授权保存依赖完整店铺选项：读取失败时不能把空列表当成「没有店铺」，
  // 否则以「仅指定店铺」保存会用空集合清掉账号原有授权
  async function ensureShopsLoaded() {
    if (shopsLoaded) return true;
    try {
      await loadShops();
      // 晚到的店铺选项把已有授权从 #编号 还原成店铺名
      if (accounts.length) renderAccounts();
      return true;
    } catch (e) {
      UI.apiFail(e, "读取店铺列表失败，暂时无法调整店铺授权");
      return false;
    }
  }

  function scopeText(account) {
    if (account.role === "admin" || account.scope === "all") return "全部店铺";
    const ids = account.shop_ids || [];
    if (!ids.length) return "未分配店铺";
    const names = ids.map((id) => {
      const shop = shops.find((s) => Number(s.id) === Number(id));
      return shop ? shop.name : `#${id}`;
    });
    return names.join("、");
  }

  function accountRow(account) {
    const roleText = ROLE_LABEL[account.role] || account.role;
    // 管理员本身可见全部店铺，授权接口只接受操作员与访客；不给它显示授权按钮
    const canAssignShops = account.role !== "admin";
    const shopButton = canAssignShops
      ? `<button type="button" class="btn-outline btn-sm" data-act="shops" data-id="${UI.esc(account.id)}">可见店铺</button>`
      : "";
    const rootActions = `
      <button type="button" class="btn-outline btn-sm" data-act="edit" data-id="${UI.esc(account.id)}">改名／身份</button>
      <button type="button" class="btn-outline btn-sm" data-act="password" data-id="${UI.esc(account.id)}">重置密码</button>
      ${shopButton}
      <button type="button" class="btn-danger-outline btn-sm" data-act="delete" data-id="${UI.esc(account.id)}">删除</button>`;
    const adminActions = canManageAccess() ? shopButton : "";
    return `
      <div class="remote-account" data-account="${UI.esc(account.id)}">
        <div class="remote-account-main">
          <div class="remote-account-name" title="${UI.esc(account.username)}">${UI.esc(account.username)}</div>
          <div class="remote-account-meta muted">
            <span class="badge">${UI.esc(roleText)}</span>
            <span class="remote-scope" title="${UI.esc(scopeText(account))}">${UI.esc(scopeText(account))}</span>
          </div>
        </div>
        <div class="remote-account-actions">${isRoot() ? rootActions : adminActions}</div>
      </div>`;
  }

  function renderAccounts() {
    const box = $("#accountList");
    if (!box) return;
    if (!accounts.length) {
      box.innerHTML = `<p class="muted">${isRoot()
        ? "还没有远程账号。新建账号后，对方就能在手机或电脑上登录使用。"
        : "当前没有可调整的操作员或访客账号。"}</p>`;
      return;
    }
    box.innerHTML = accounts.map(accountRow).join("");
    $$("button[data-act]", box).forEach((btn) => {
      const account = accounts.find((a) => String(a.id) === btn.dataset.id);
      if (!account) return;
      if (btn.dataset.act === "edit") btn.addEventListener("click", () => editAccount(account));
      if (btn.dataset.act === "password") btn.addEventListener("click", () => resetPassword(account));
      if (btn.dataset.act === "shops") btn.addEventListener("click", () => editShops(account));
      if (btn.dataset.act === "delete") btn.addEventListener("click", () => deleteAccount(account));
    });
  }

  // ---------- 账号弹窗 ----------

  function roleOptions(selected) {
    return Object.entries(ROLE_LABEL)
      .map(([value, text]) => `<option value="${value}"${value === selected ? " selected" : ""}>${text}</option>`)
      .join("");
  }

  // 回车提交：输入法选字确认时派发的回车不算（isComposing / keyCode 229）
  function submitOnEnter(input, button) {
    input.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      button.click();
    });
  }

  async function createAccount() {
    if (!(await ensureShopsLoaded())) return;
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <label for="acName">账号名</label>
      <input id="acName" maxlength="100" autocomplete="off">
      <label for="acPassword">初始密码</label>
      <input id="acPassword" type="password" maxlength="200" autocomplete="new-password">
      <label for="acRole">身份</label>
      <select id="acRole">${roleOptions("visitor")}</select>
      <label>可见店铺</label>
      <div id="acShops"></div>
      <div id="acResult" class="result-box error-box" hidden></div>`;
    const { dlg, foot } = UI.baseDialog("新建远程账号", wrap);
    dlg.addEventListener("close", () => dlg.remove());
    const picker = ShopAccessPicker.create({ shops, name: "createShops" });
    $("#acShops", wrap).appendChild(picker.element);
    const cancel = UI.mkBtn("取消", "btn-outline");
    const save = UI.mkBtn("创建");
    cancel.type = save.type = "button";
    foot.append(cancel, save);
    cancel.onclick = () => dlg.close();
    submitOnEnter($("#acName", wrap), save);
    save.onclick = () => UI.withBusy(save, async () => {
      const username = $("#acName", wrap).value.trim();
      const password = $("#acPassword", wrap).value;
      if (!username || !password) {
        showDialogError($("#acResult", wrap), "请填写账号名和初始密码");
        return;
      }
      const access = picker.value();
      try {
        await XM.post("/remote/accounts", {
          username, password, role: $("#acRole", wrap).value,
          scope: access.scope, shop_ids: access.shop_ids,
        });
        dlg.close();
        UI.ok(`账号「${username}」已创建`);
        await loadAccounts();
      } catch (e) {
        showDialogError($("#acResult", wrap), e.display || e.message, e.displayHint);
      }
    });
    dlg.showModal();
    setTimeout(() => $("#acName", wrap).focus(), 50);
  }

  function editAccount(account) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <label for="edName">账号名</label>
      <input id="edName" maxlength="100" autocomplete="off" value="${UI.esc(account.username)}">
      <label for="edRole">身份</label>
      <select id="edRole">${roleOptions(account.role)}</select>
      <div id="edResult" class="result-box error-box" hidden></div>`;
    const { dlg, foot } = UI.baseDialog(`修改账号「${account.username}」`, wrap);
    dlg.addEventListener("close", () => dlg.remove());
    const cancel = UI.mkBtn("取消", "btn-outline");
    const save = UI.mkBtn("保存");
    cancel.type = save.type = "button";
    foot.append(cancel, save);
    cancel.onclick = () => dlg.close();
    submitOnEnter($("#edName", wrap), save);
    save.onclick = () => UI.withBusy(save, async () => {
      const username = $("#edName", wrap).value.trim();
      const role = $("#edRole", wrap).value;
      if (!username) { showDialogError($("#edResult", wrap), "账号名不能为空"); return; }
      const body = {};
      if (username !== account.username) body.username = username;
      if (role !== account.role) body.role = role;
      if (!Object.keys(body).length) { dlg.close(); return; }
      try {
        await XM.patch(`/remote/accounts/${account.id}`, body);
        dlg.close();
        UI.ok(`账号「${username}」已更新`);
        await loadAccounts();
      } catch (e) {
        showDialogError($("#edResult", wrap), e.display || e.message, e.displayHint);
      }
    });
    dlg.showModal();
  }

  function resetPassword(account) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <p class="muted">重置后，该账号已登录的设备会全部退出，需要用新密码重新登录。</p>
      <label for="pwValue">新密码</label>
      <input id="pwValue" type="password" maxlength="200" autocomplete="new-password">
      <div id="pwResult" class="result-box error-box" hidden></div>`;
    const { dlg, foot } = UI.baseDialog(`重置「${account.username}」的密码`, wrap);
    dlg.addEventListener("close", () => dlg.remove());
    const cancel = UI.mkBtn("取消", "btn-outline");
    const save = UI.mkBtn("重置密码");
    cancel.type = save.type = "button";
    foot.append(cancel, save);
    cancel.onclick = () => dlg.close();
    submitOnEnter($("#pwValue", wrap), save);
    save.onclick = () => UI.withBusy(save, async () => {
      const password = $("#pwValue", wrap).value;
      if (!password) { showDialogError($("#pwResult", wrap), "请输入新密码"); return; }
      try {
        await XM.post(`/remote/accounts/${account.id}/password-reset`, { password });
        dlg.close();
        UI.ok(`「${account.username}」的密码已重置`);
      } catch (e) {
        showDialogError($("#pwResult", wrap), e.display || e.message, e.displayHint);
      }
    });
    dlg.showModal();
    setTimeout(() => $("#pwValue", wrap).focus(), 50);
  }

  async function editShops(account) {
    if (!(await ensureShopsLoaded())) return;
    const wrap = document.createElement("div");
    wrap.innerHTML = `<div id="esShops"></div><div id="esResult" class="result-box error-box" hidden></div>`;
    const { dlg, foot } = UI.baseDialog(`「${account.username}」的可见店铺`, wrap);
    dlg.addEventListener("close", () => dlg.remove());
    const picker = ShopAccessPicker.create({
      shops, scope: account.scope, shopIds: account.shop_ids, name: "editShops",
    });
    $("#esShops", wrap).appendChild(picker.element);
    const cancel = UI.mkBtn("取消", "btn-outline");
    const save = UI.mkBtn("保存");
    cancel.type = save.type = "button";
    foot.append(cancel, save);
    cancel.onclick = () => dlg.close();
    save.onclick = () => UI.withBusy(save, async () => {
      const access = picker.value();
      try {
        await XM.put(`/remote/accounts/${account.id}/shops`, {
          scope: access.scope, shop_ids: access.shop_ids,
        });
        dlg.close();
        UI.ok(`「${account.username}」的可见店铺已保存`);
        await loadAccounts();
      } catch (e) {
        showDialogError($("#esResult", wrap), e.display || e.message, e.displayHint);
      }
    });
    dlg.showModal();
  }

  async function deleteAccount(account) {
    await DeleteFlow.run({
      title: `删除账号「${account.username}」`,
      bodyHtml: `<p>删除后该账号立即失效，已登录的设备会全部退出。</p>` +
                `<p class="muted">账号历史记录会保留，不会随账号一起清除。</p>`,
      path: `/remote/accounts/${account.id}`,
      okText: () => `账号「${account.username}」已删除`,
      onDone: () => loadAccounts(),
      failPrefix: "删除账号失败",
    });
  }

  function showDialogError(box, text, hint = "") {
    if (!box) return;
    box.hidden = false;
    box.innerHTML = `<div class="headline"><span class="badge red">操作未完成</span> ${UI.esc(text)}</div>` +
      (hint ? `<div class="hint">${UI.esc(hint)}</div>` : "");
  }

  // ---------- 内网访问 ----------

  function renderLan() {
    if (!lan) return;
    const toggle = $("#lanToggle");
    const status = $("#lanStatus");
    const links = $("#lanLinks");
    const hint = $("#lanHint");
    toggle.checked = !!lan.enabled;
    status.className = "muted";
    if (lan.state === "failed" && lan.error) {
      status.textContent = lan.error.user_message || lan.error.message || "内网访问没有开启成功";
      status.className = "remote-error";
      links.hidden = true;
      links.innerHTML = "";
      hint.hidden = !lan.error.user_hint;
      hint.textContent = lan.error.user_hint || "";
      return;
    }
    hint.hidden = true;
    hint.textContent = "";
    if (!lan.enabled) {
      status.textContent = "内网访问已关闭。开启后同一网络中的设备可以访问。";
      links.hidden = true;
      links.innerHTML = "";
      return;
    }
    status.textContent = `内网访问已开启（端口 ${lan.port}）`;
    if (!lan.urls || !lan.urls.length) {
      links.hidden = false;
      links.innerHTML = `<p class="muted">暂时无法识别本机的局域网地址。请确认电脑已连接网络，` +
        `并在手机上手动输入电脑的局域网 IP 与端口 ${UI.esc(lan.port)}。</p>`;
      return;
    }
    links.hidden = false;
    links.innerHTML = lan.urls.map((url, index) => `
      <div class="remote-link">
        <a href="${UI.esc(url)}" target="_blank" rel="noopener">${UI.esc(url)}</a>
        <button type="button" class="btn-outline btn-sm" data-copy="${index}">复制</button>
      </div>`).join("");
    $$("button[data-copy]", links).forEach((btn) => {
      btn.addEventListener("click", () => copyLink(lan.urls[Number(btn.dataset.copy)]));
    });
  }

  async function copyLink(url) {
    if (!url) return;
    try {
      await navigator.clipboard.writeText(url);
      UI.ok("链接已复制");
    } catch (_) {
      UI.toast("无法自动复制，请手动选中链接复制", { title: "请手动复制" });
    }
  }

  async function loadState() {
    try {
      const state = await XM.get("/remote/state");
      lan = state.lan;
      renderLan();
      renderPublic(state.public);
    } catch (e) {
      UI.apiFail(e, "读取远程连接状态失败");
    }
  }

  function bindLan() {
    const toggle = $("#lanToggle");
    toggle.addEventListener("change", async () => {
      const target = toggle.checked;
      toggle.disabled = true;
      try {
        const state = await XM.put("/remote/lan", { enabled: target });
        lan = state.lan;
        renderLan();
        UI.ok(target ? "内网访问已开启" : "内网访问已关闭");
      } catch (e) {
        // 失败回到后端状态，不显示假成功
        UI.apiFail(e, target ? "开启内网访问失败" : "关闭内网访问失败");
        await loadState();
      } finally {
        toggle.disabled = false;
      }
    });
  }

  // ---------- 公网区域 ----------

  function renderPublic(publicState) {
    const box = $("#publicState");
    if (!box || !publicState) return;
    if (!publicState.supported) {
      box.className = "muted";
      box.textContent = "公网访问暂不可用。";
      return;
    }
    box.className = publicState.enabled ? "" : "muted";
    box.textContent = publicState.enabled ? "公网访问已开启。" : "公网访问已关闭。";
  }

  // ---------- 装配 ----------

  function showDenied(text) {
    const box = $("#remoteDenied");
    box.hidden = false;
    box.className = "result-box";
    box.innerHTML = `<div class="headline"><span class="badge gray">仅限本机</span> ${UI.esc(text)}</div>`;
  }

  async function init() {
    const root = isRoot();
    const accessManager = canManageAccess();
    if (!root && !accessManager) {
      showDenied("请在运行本程序的电脑上配置远程连接。");
      return;
    }

    // 店铺列表失败不影响账号列表与内网开关；授权弹窗在保存前会重新确认选项可用
    await ensureShopsLoaded();

    // 账号区：root 可管理全部；admin 只调整 operator/visitor 的可见店铺
    $("#accountPanel").hidden = false;
    $("#accountIntro").textContent = root
      ? "远程账号用于在其他设备上登录。可以为每个账号指定可见的店铺。"
      : "可以调整操作员与访客能看到哪些店铺。";
    $("#accountActions").hidden = !root;
    if (root) $("#btnCreateAccount").addEventListener("click", createAccount);
    try {
      await loadAccounts();
    } catch (e) {
      UI.apiFail(e, "读取账号列表失败");
    }

    // 内网与公网只属于本机 root
    if (root) {
      $("#lanPanel").hidden = false;
      $("#publicPanel").hidden = false;
      bindLan();
      await loadState();
    }
  }

  return { init };
})();

export const page = {
  shell: true, shopContext: "none", requireSyncReady: true, autoUpdatePrompt: true,
  async init() {
    await RemotePage.init();
  },
};
