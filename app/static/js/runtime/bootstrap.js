/* 页面启动入口：所有页面共用，按页面描述的能力决定安装顺序。

   顺序固定为：身份（登录页跳过）→ 外壳（导航、表格提示、右键基础监听、顶栏）
   → 自动更新提示 → 同步就绪检查 → 店铺上下文 → 页面 init。任一步失败或发生
   跳转即停止，不再继续后面的业务初始化。 */
"use strict";

import { UI } from "xm/ui";
import { XM } from "xm/api";
import { Auth } from "xm/auth";
import { Sync } from "xm/sync";
import { initResponsive } from "xm/responsive";
import { installShell, loadShops } from "xm/shell";
import { startAutoCheck } from "xm/update";
import { Desktop } from "xm/runtime/desktop";

// 页面描述缺省值：新增页面必须显式声明能力，未声明时不获得业务上下文。
const DEFAULT_PAGE = {
  shell: false, shopContext: "none", requireSyncReady: false, autoUpdatePrompt: false,
  requireAuth: true,
  init: async () => {},
};

// 权限变化类 403 后重新取得身份并整页刷新一次；业务自身 403 不走这里。
// 刷新标记只在身份内容确实变化后清除：权限未变时再次 403 不再刷新，避免死循环
const FORBIDDEN_RELOAD_KEY = "xmims.forbiddenReload";
const IDENTITY_SIG_KEY = "xmims.identitySig";

function identitySignature(snapshot) {
  return `${snapshot.role}|${(snapshot.actions || []).join(",")}`;
}

function highlightNav() {
  const page = document.body.dataset.page;
  UI.$$(".sidenav a").forEach((a) => {
    if (a.dataset.nav === page) {
      a.classList.add("active");
      a.setAttribute("aria-current", "page");
    }
  });
}

let booted = false;

export async function boot(module) {
  if (booted) return;
  booted = true;
  const spec = { ...DEFAULT_PAGE, ...(module.page || {}) };

  // 身份优先：登录页显式跳过认证前置，避免循环
  Auth.onUnauthorized(() => { location.assign(Auth.LOGIN_PATH); });
  Auth.onForbidden(refreshAfterForbidden);
  if (spec.requireAuth) {
    let me;
    try {
      me = await Auth.init(() => XM.get("/auth/me"));
    } catch (e) {
      // 401 已由 API 层转入登录页；其他错误（网络、初始化未完成）给出提示并停止
      if (e.status !== 401 && !Auth.isLoginPage()) {
        UI.fail("无法确认登录状态：" + (e.display || e.message));
      }
      return;
    }
    if (!me) {
      if (!Auth.isLoginPage()) location.assign(Auth.LOGIN_PATH);
      return;
    }
    // 身份内容变化（角色或能力不同）才允许再刷新一次；未变化时保留已有标记
    const signature = identitySignature(me);
    const previous = sessionStorage.getItem(IDENTITY_SIG_KEY);
    if (previous !== null && previous !== signature) {
      sessionStorage.removeItem(FORBIDDEN_RELOAD_KEY);
    }
    sessionStorage.setItem(IDENTITY_SIG_KEY, signature);
  }

  if (!spec.shell) {
    // 独立页面不加载普通外壳：不触碰 shopSelect/btnNewShop/toasts，也不拦截全站右键
    Sync.initSync();
    await spec.init({});
    confirmDesktopReady();
    return;
  }

  // 导航与提示先就位：同步检查期间仍要能切换页面
  initResponsive();
  installShell();
  highlightNav();
  if (spec.autoUpdatePrompt && Auth.isRoot()) startAutoCheck();

  // 非本机降级必须在分支之前无条件执行：ensureReady 在非本机时直接返回 true，
  // 若只在 else 分支调用，局域网访问普通业务页时同步入口不会被隐藏
  Sync.initSync();

  // 同步检查失败或发生跳转时不再继续
  if (spec.requireSyncReady) {
    try { if (!await Sync.ensureReady()) return; }
    catch (e) {
      // 无维护权限的账号不读取同步状态，直接进入业务页面（后端门禁仍然生效）
      if (Auth.isRoot()) { UI.fail("无法检查同步状态：" + e.message); return; }
    }
  }

  if (spec.shopContext === "none") {
    const box = UI.$(".shop-box");
    if (box) box.hidden = true;
  } else {
    // required 与 optional 都载入店铺；无店铺时的提示与按钮禁用已在 shell 内应用，
    // optional（店铺管理页）不参与整页禁用，页面自行决定是否继续
    const loaded = await loadShops({ isShopsPage: spec.shopContext === "optional" });
    if (!loaded) return;
  }

  try {
    await spec.init({ shopContext: spec.shopContext });
    // 首屏确认只在本页面初始化成功后上报；失败时保持候选未就绪，由监督回退
    confirmDesktopReady();
  } catch (e) {
    console.error(e);
    UI.fail("页面初始化失败：" + (e.message || e));
  }
}

/** 权限变化后重新取得身份与店铺：每个页面生命周期只整页刷新一次，避免循环。 */
async function refreshAfterForbidden() {
  try {
    await Auth.refresh(() => XM.get("/auth/me"));
  } catch (_) { return; }
  if (sessionStorage.getItem(FORBIDDEN_RELOAD_KEY) === "1") return;
  sessionStorage.setItem(FORBIDDEN_RELOAD_KEY, "1");
  location.reload();
}

/** 首屏本地模块初始化成功后通知桌面；不等待远端更新检查。
    桌面首次启动用它确认候选版本可用；普通启动与源码模式没有影响。 */
function confirmDesktopReady() {
  if (!Desktop.available()) return;
  Desktop.confirmPageReady().catch(() => {});
}
