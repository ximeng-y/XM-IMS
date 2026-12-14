/* 登录页：账号密码登录；成功后回到经过验证的站内相对路径。
   只有账号、密码、登录按钮与明确错误，没有注册入口。 */
"use strict";

import { XM } from "xm/api";
import { UI, $ } from "xm/ui";
import { Auth } from "xm/auth";

export const page = {
  shell: false, shopContext: "none", requireSyncReady: false, autoUpdatePrompt: false,
  requireAuth: false,
  async init() {
    const form = $("#loginForm");
    const user = $("#loginUser");
    const pass = $("#loginPass");
    const btn = $("#btnLogin");
    const result = $("#loginResult");
    const showError = (text) => {
      result.hidden = false;
      result.innerHTML = `<div class="headline"><span class="badge red">登录未完成</span> ${UI.esc(text)}</div>`;
    };

    form.addEventListener("submit", (e) => {
      e.preventDefault();
      submit();
    });

    async function submit() {
      if (btn.disabled) return;
      const username = user.value.trim();
      if (!username || !pass.value) { showError("请输入账号和密码"); return; }
      result.hidden = true;
      btn.disabled = true;
      btn.textContent = "登录中…";
      try {
        await XM.post("/auth/login", { username, password: pass.value });
        location.assign(Auth.nextTarget());
      } catch (err) {
        showError(err.display || err.message || "登录失败");
        btn.disabled = false;
        btn.textContent = "登录";
        pass.select();
      }
    }

    setTimeout(() => user.focus(), 50);
  },
};
