/* 浏览器身份所有者：当前主体、能力判断、登出与身份失效回调。

   - 只在这里保存当前身份与动作集合；页面与组件一律通过 can(action) 判断
   - 不导入 API 客户端：身份读取与失效通知通过注入的回调完成，避免与 xm/api 循环依赖
   - 普通页面启动前先 await init()；登录页显式跳过认证前置，防止循环 */
"use strict";

const ACTIONS = {
  READ: "business.read",
  SKU_CREATE: "sku.create",
  SKU_UPDATE: "sku.update",
  SPU_CREATE: "spu.create",
  SPU_UPDATE: "spu.update",
  INVENTORY_IN: "inventory.in",
  INVENTORY_OUT: "inventory.out",
  INVENTORY_ADJUST: "inventory.adjust",
  FIELD_MANAGE: "field.manage",
  SHOP_MANAGE: "shop.manage",
  SHOP_ACCESS_MANAGE: "shop.access.manage",
  HISTORY_READ: "history.read",
  AUDIT_READ: "audit.read",
};

const LOGIN_PATH = "/login";

let current = null;          // 后端 /auth/me 返回的身份快照
let pending = null;          // 并发 init 共用的同一个请求
let failureHandler = null;   // 身份失效时由接入方提供的跳转/清理回调
let forbiddenHandler = null; // 认证权限变化类 403 时重新取得身份的回调

function reset() {
  current = null;
  pending = null;
}

/** 由 API 模块在 401 时调用：清理身份并交给唯一失效回调处理。 */
function handleUnauthorized() {
  reset();
  if (failureHandler) failureHandler();
}

/** 认证权限变化类 403：重新取得身份与店铺，不当作登出。 */
function handleForbidden() {
  if (forbiddenHandler) forbiddenHandler();
}

/** 接入方注册唯一失效回调；重复注册以最后一次为准。 */
function onUnauthorized(handler) {
  failureHandler = typeof handler === "function" ? handler : null;
}

function onForbidden(handler) {
  forbiddenHandler = typeof handler === "function" ? handler : null;
}

function isLoginPage() {
  return location.pathname === LOGIN_PATH;
}

/** 读取当前身份。isLoginPage() 时返回 null 且不发起请求。 */
async function init(fetchMe) {
  if (isLoginPage()) return null;
  if (current) return current;
  if (pending) return pending;
  pending = Promise.resolve()
    .then(() => fetchMe())
    .then((data) => {
      current = data && data.authenticated ? data : null;
      return current;
    })
    .catch((e) => {
      current = null;
      throw e;
    })
    .finally(() => { pending = null; });
  return pending;
}

/** 权限变化类 403 后重新取得身份与店铺；业务自身 403 不走这里。 */
async function refresh(fetchMe) {
  reset();
  return init(fetchMe);
}

const can = (action) => !!(current && Array.isArray(current.actions) && current.actions.includes(action));

/** 只读身份快照，供页面展示账号名与角色。 */
const snapshot = () => (current ? { ...current, actions: (current.actions || []).slice() } : null);
const authenticated = () => !!current;
const isRoot = () => !!(current && current.role === "root");

async function logout(request) {
  try { await request(); } catch (_) { /* 会话可能已失效，仍按已登出处理 */ }
  reset();
  location.assign(LOGIN_PATH);
}

/** 登录成功后的跳转目标：只接受站内地址。
    按浏览器真实跳转规则解析后比较 origin，反斜杠、协议相对写法与默认端口都按
    同一规则判定。校验通过后返回完整的同源绝对地址：只回传 pathname 会让
    `/a/..//example.com` 这类输入在规整后变成 `//example.com`，被 location.assign
    二次解析成协议相对地址跳到站外。 */
function nextTarget(search = location.search) {
  const next = new URLSearchParams(search).get("next") || "/";
  let url;
  try {
    url = new URL(next, location.origin);
  } catch (_) {
    return "/";
  }
  if (url.origin !== location.origin) return "/";
  return url.href;
}

export const Auth = {
  ACTIONS, LOGIN_PATH,
  init, refresh, reset, can, snapshot, authenticated, isRoot, logout,
  onUnauthorized, onForbidden, handleUnauthorized, handleForbidden,
  nextTarget, isLoginPage,
};
