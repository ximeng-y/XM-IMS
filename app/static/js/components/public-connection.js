/* 公网连接组件：公网地址与 Key 配置、确认连接/关闭、公网 URL 与状态展示。
   - 只负责本区域展示与请求编排；握手、心跳、重连与转发都在主机后端
   - 页面只读取后端状态；离开页面不关闭已开启的连接
   - 已保存 Key 只显示「已保存」，不回填密文或原文；留空表示继续使用保存值
   - 状态轮询只在组件存在期间运行，pagehide 或 destroy 时清理 */
"use strict";

import { XM } from "xm/api";
import { UI } from "xm/ui";

const POLL_MS = 3000;

const PublicConnection = (() => {
  function create(mount) {
    if (!mount) throw new Error("缺少公网连接挂载节点");

    mount.innerHTML = `
      <div class="public-connection">
        <p class="muted">由本机主动连接 VPS 中继，让其他网络中的设备也能用浏览器访问。连接期间请保持程序运行。</p>
        <div class="pc-form">
          <label for="pcAddress">公网地址</label>
          <input id="pcAddress" data-field="address" type="text" maxlength="300"
                 autocomplete="off" spellcheck="false"
                 placeholder="https://relay.example.com 或 203.0.113.10:8080">
          <label for="pcKey">连接 Key</label>
          <input id="pcKey" data-field="key" type="password" maxlength="500"
                 autocomplete="new-password" placeholder="填写 VPS 上设置的 Key">
          <p class="pc-key-state muted" data-field="keyState"></p>
          <p class="pc-warning" data-field="warning" hidden>连接未加密</p>
          <div class="pc-actions">
            <button type="button" class="btn-sm" data-action="connect">确认连接</button>
            <button type="button" class="btn-outline btn-sm" data-action="disconnect">关闭</button>
          </div>
        </div>
        <div class="result-box error-box" data-field="error" hidden></div>
        <p class="pc-status muted" data-field="status" aria-live="polite">正在读取状态…</p>
        <div class="pc-link" data-field="link" hidden></div>
      </div>`;

    const addressInput = mount.querySelector('[data-field="address"]');
    const keyInput = mount.querySelector('[data-field="key"]');
    const keyState = mount.querySelector('[data-field="keyState"]');
    const warning = mount.querySelector('[data-field="warning"]');
    const connectBtn = mount.querySelector('[data-action="connect"]');
    const disconnectBtn = mount.querySelector('[data-action="disconnect"]');
    const errorBox = mount.querySelector('[data-field="error"]');
    const statusBox = mount.querySelector('[data-field="status"]');
    const linkBox = mount.querySelector('[data-field="link"]');

    let config = { address: "", has_key: false };
    let publicState = null;
    let connecting = false;
    let disconnecting = false;
    let cancelRequested = false;
    let polling = false;
    let destroyed = false;
    let pollTimer = null;

    function showError(text, hint = "", { badge = "操作未完成", badgeClass = "red",
                                         boxClass = "error-box" } = {}) {
      if (!text) {
        errorBox.hidden = true;
        errorBox.className = "result-box error-box";
        errorBox.innerHTML = "";
        return;
      }
      errorBox.hidden = false;
      errorBox.className = `result-box ${boxClass}`;
      errorBox.innerHTML =
        `<div class="headline"><span class="badge ${badgeClass}">${UI.esc(badge)}</span> ${UI.esc(text)}</div>` +
        (hint ? `<div class="hint">${UI.esc(hint)}</div>` : "");
    }

    function refreshWarning() {
      const value = (addressInput.value || config.address || "").trim();
      warning.hidden = !/^http:\/\//i.test(value);
    }

    function applyConfig(data) {
      config = {
        address: (data && data.address) || "",
        has_key: !!(data && data.has_key),
      };
      addressInput.value = config.address;
      keyInput.value = "";
      keyInput.placeholder = config.has_key
        ? "已保存，留空表示继续使用"
        : "填写 VPS 上设置的 Key";
      keyState.textContent = config.has_key
        ? "连接 Key：已保存"
        : "连接 Key：尚未保存";
      refreshWarning();
    }

    function updateControls() {
      const busy = connecting || disconnecting;
      addressInput.disabled = busy;
      keyInput.disabled = busy;
      connectBtn.disabled = busy;
      const st = publicState ? publicState.status : "closed";
      const enabled = !!(publicState && publicState.enabled);
      // 连接等待期间保留关闭按钮，用户可取消尚未完成的首次握手
      disconnectBtn.disabled = disconnecting || (!enabled && st === "closed" && !connecting);
      connectBtn.textContent = connecting ? "正在连接…" : "确认连接";
      disconnectBtn.textContent = disconnecting ? "正在关闭…" : "关闭";
    }

    function renderState(state) {
      publicState = state || { supported: false, enabled: false, status: "closed" };
      const st = publicState.status || (publicState.enabled ? "connected" : "closed");
      const enabled = !!publicState.enabled;
      linkBox.hidden = true;
      linkBox.innerHTML = "";

      if (publicState.supported === false) {
        statusBox.className = "pc-status muted";
        statusBox.textContent = "公网访问暂不可用。";
        showError("");
        updateControls();
        return;
      }

      if (st === "connected" && publicState.public_url) {
        statusBox.className = "pc-status pc-ok";
        statusBox.textContent = "公网访问已开启";
        linkBox.hidden = false;
        linkBox.innerHTML = `
          <a href="${UI.esc(publicState.public_url)}" target="_blank"
             rel="noopener">${UI.esc(publicState.public_url)}</a>
          <button type="button" class="btn-outline btn-sm" data-copy>复制</button>`;
        const copyBtn = linkBox.querySelector("[data-copy]");
        if (copyBtn) copyBtn.addEventListener("click", () => copyLink(publicState.public_url));
        showError("");
      } else if (st === "connecting") {
        statusBox.className = "pc-status muted";
        statusBox.textContent = "正在连接公网中继…";
        showError("");
      } else if (st === "key_rejected") {
        statusBox.className = "pc-status remote-error";
        statusBox.textContent = "连接 Key 被拒绝，已停止自动尝试。";
        const err = publicState.last_error || {};
        showError(err.user_message || err.message || "连接 Key 不正确",
                  err.user_hint || "");
      } else if (st === "disconnected" && enabled) {
        statusBox.className = "pc-status pc-warn";
        statusBox.textContent = "公网连接已断开，正在自动重连…";
        const err = publicState.last_error || {};
        showError(err.user_message || err.message || "公网连接已断开",
                  err.user_hint || "", {
                    badge: "连接中断", badgeClass: "warn", boxClass: "warn-box",
                  });
      } else if (enabled) {
        statusBox.className = "pc-status muted";
        statusBox.textContent = "公网访问已开启，尚未连接。";
        showError("");
      } else if (st === "disconnected") {
        statusBox.className = "pc-status muted";
        statusBox.textContent = "公网访问已断开。";
        showError("");
      } else {
        statusBox.className = "pc-status muted";
        statusBox.textContent = "公网访问已关闭。";
        showError("");
      }
      updateControls();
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

    async function loadConfig() {
      const data = await XM.get("/remote/public/config");
      applyConfig(data);
    }

    async function refreshState(showFailure = false) {
      if (destroyed || polling) return;
      polling = true;
      try {
        const state = await XM.get("/remote/state");
        if (!destroyed) renderState(state.public);
      } catch (e) {
        if (showFailure && !destroyed) {
          statusBox.className = "pc-status remote-error";
          statusBox.textContent = e.display || e.message || "读取公网状态失败";
        }
      } finally {
        polling = false;
      }
    }

    async function closeAfterCancel() {
      try {
        const closed = await XM.post("/remote/public/disconnect");
        renderState(closed.public);
      } catch (e) {
        // 补发关闭失败时保留错误提示，避免把仍在自动重连的状态当作已关闭
        await refreshState();
        showError(e.display || e.message, e.displayHint);
      }
    }

    async function saveAndConnect() {
      if (connecting || disconnecting) return;
      const address = addressInput.value.trim();
      const key = keyInput.value;
      if (!address) {
        showError("请填写公网地址");
        addressInput.focus();
        return;
      }
      connecting = true;
      cancelRequested = false;
      let connectRequested = false;
      showError("");
      updateControls();
      try {
        const body = { address };
        if (key) body.key = key;
        const saved = await XM.put("/remote/public/config", body);
        applyConfig(saved);
        if (cancelRequested) {
          await refreshState();
          return;
        }
        connectRequested = true;
        const state = await XM.post("/remote/public/connect");
        if (cancelRequested) {
          // 关闭请求可能先于连接请求抵达后端；此时补发关闭确保最终关闭
          await closeAfterCancel();
          return;
        }
        renderState(state.public);
        UI.ok("公网访问已开启");
      } catch (e) {
        if (cancelRequested && connectRequested) {
          // 首次握手失败时后端仍保持连接意图并自动重试，取消后同样需要补发关闭
          await closeAfterCancel();
          return;
        }
        await refreshState();
        if (!cancelRequested) showError(e.display || e.message, e.displayHint);
      } finally {
        connecting = false;
        cancelRequested = false;
        updateControls();
      }
    }

    async function disconnect() {
      if (disconnecting) return;
      if (connecting) cancelRequested = true;
      disconnecting = true;
      showError("");
      updateControls();
      try {
        const state = await XM.post("/remote/public/disconnect");
        renderState(state.public);
        UI.ok("公网访问已关闭");
      } catch (e) {
        await refreshState();
        showError(e.display || e.message, e.displayHint);
      } finally {
        disconnecting = false;
        updateControls();
      }
    }

    connectBtn.addEventListener("click", saveAndConnect);
    disconnectBtn.addEventListener("click", disconnect);
    addressInput.addEventListener("input", () => {
      refreshWarning();
      if (!connecting && !disconnecting) showError("");
    });
    keyInput.addEventListener("input", () => {
      if (!connecting && !disconnecting) showError("");
    });

    function stopPolling() {
      if (pollTimer !== null) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function onPageHide() {
      stopPolling();
    }

    async function init() {
      try {
        await loadConfig();
      } catch (e) {
        showError(e.display || e.message, e.displayHint);
      }
      await refreshState(true);
      if (destroyed) return;
      pollTimer = setInterval(() => { refreshState(); }, POLL_MS);
      window.addEventListener("pagehide", onPageHide);
    }

    function destroy() {
      destroyed = true;
      stopPolling();
      window.removeEventListener("pagehide", onPageHide);
    }

    return { init, destroy, refreshState };
  }

  return { create };
})();

export { PublicConnection };
