"""前端页面骨架与模块资源装配。

页面交互由浏览器原生 ES modules 直接调用 /api/v1 JSON 端点完成，这里只负责：
- 渲染 HTML 骨架（不进 OpenAPI 契约）
- 逐项声明模块名、静态 URL 与文件版本，供模板输出 import map
- 声明每个页面的入口模块与所需样式
"""
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

STATIC_DIR = Path(__file__).parent / "static"

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# 稳定模块名 → (静态 URL, 文件版本)。逐项声明，不扫描目录自动注册。
# 页面与组件只用稳定名互相导入，版本号集中在这里；任何文件内容有实质改动都必须更新它自己的版本，
# 只改启动入口的版本不足以让浏览器更新已缓存的子模块。
MODULES = {
    "xm/api": ("/static/js/api.js", 9),
    "xm/ui": ("/static/js/ui.js", 22),
    "xm/auth": ("/static/js/runtime/auth.js", 3),
    "xm/shop-context": ("/static/js/runtime/shop-context.js", 1),
    "xm/sync": ("/static/js/sync-common.js", 10),
    "xm/update": ("/static/js/update.js", 8),
    "xm/runtime/desktop": ("/static/js/runtime/desktop.js", 2),
    "xm/runtime/view-settings": ("/static/js/runtime/view-settings.js", 5),
    "xm/responsive": ("/static/js/runtime/responsive.js", 3),
    "xm/shell": ("/static/js/runtime/shell.js", 7),
    "xm/components/context-menu": ("/static/js/components/context-menu.js", 3),
    "xm/components/local-backups": ("/static/js/components/local-backups.js", 2),
    "xm/components/delete-flow": ("/static/js/components/delete-flow.js", 2),
    "xm/components/sortable-list": ("/static/js/components/sortable-list.js", 6),
    "xm/components/right-sidebar": ("/static/js/components/right-sidebar.js", 2),
    "xm/components/column-settings": ("/static/js/components/column-settings.js", 1),
    "xm/components/progress-view": ("/static/js/components/progress-view.js", 1),
    "xm/components/formula-editor": ("/static/js/components/formula-editor.js", 6),
    "xm/components/item-form": ("/static/js/components/item-form.js", 15),
    "xm/components/item-info": ("/static/js/components/item-info.js", 2),
    "xm/components/attribute-values-form": (
        "/static/js/components/attribute-values-form.js", 1),
    "xm/components/spu-form": ("/static/js/components/spu-form.js", 1),
    "xm/components/item-picker": ("/static/js/components/item-picker.js", 2),
    "xm/components/ops-forms": ("/static/js/components/ops-forms.js", 11),
    "xm/components/dependency-install": ("/static/js/components/dependency-install.js", 2),
    "xm/components/backup-tools": ("/static/js/components/backup-tools.js", 3),
    "xm/components/shop-access-picker": ("/static/js/components/shop-access-picker.js", 1),
    "xm/components/public-connection": ("/static/js/components/public-connection.js", 3),
    "xm/pages/login": ("/static/js/pages/login.js", 1),
    "xm/pages/overview": ("/static/js/pages/overview.js", 11),
    "xm/pages/inventory": ("/static/js/pages/inventory.js", 23),
    "xm/pages/inventory-data": ("/static/js/pages/inventory-data.js", 1),
    "xm/pages/inventory-viewport": ("/static/js/pages/inventory-viewport.js", 1),
    "xm/pages/items": ("/static/js/pages/items.js", 18),
    "xm/pages/spus": ("/static/js/pages/spus.js", 14),
    "xm/pages/fields": ("/static/js/pages/fields.js", 17),
    "xm/pages/movements": ("/static/js/pages/movements.js", 5),
    "xm/pages/history": ("/static/js/pages/history.js", 2),
    "xm/pages/shops": ("/static/js/pages/shops.js", 7),
    "xm/pages/sync": ("/static/js/pages/sync.js", 18),
    "xm/pages/settings": ("/static/js/pages/settings.js", 5),
    "xm/pages/remote": ("/static/js/pages/remote.js", 3),
    "xm/onboarding/wizard": ("/static/onboarding/wizard.js", 2),
    "xm/onboarding/backup": ("/static/onboarding/backup.js", 6),
    "xm/onboarding/first-use": ("/static/onboarding/first-use.js", 6),
}

# 样式资源同样逐项登记；页面清单只引用这里的键。
# 加载顺序：基础样式（base.html 固定引用）→ 组件样式 → 页面样式。
STYLES = {
    "css/components/formula-editor": ("/static/css/components/formula-editor.css", 3),
    "css/components/item-form": ("/static/css/components/item-form.css", 3),
    "css/components/item-info": ("/static/css/components/item-info.css", 1),
    "css/components/ops-forms": ("/static/css/components/ops-forms.css", 2),
    "css/components/sortable-list": ("/static/css/components/sortable-list.css", 1),
    "css/components/right-sidebar": ("/static/css/components/right-sidebar.css", 1),
    "css/components/column-settings": ("/static/css/components/column-settings.css", 2),
    "css/components/progress-view": ("/static/css/components/progress-view.css", 1),
    "css/components/public-connection": ("/static/css/components/public-connection.css", 1),
    "css/pages/catalog": ("/static/css/pages/catalog.css", 4),
    "css/pages/inventory": ("/static/css/pages/inventory.css", 3),
    "css/pages/movements": ("/static/css/pages/movements.css", 1),
    "css/pages/history": ("/static/css/pages/history.css", 1),
    "css/pages/overview": ("/static/css/pages/overview.css", 1),
    "css/pages/shops": ("/static/css/pages/shops.css", 5),
    "css/pages/sync": ("/static/css/pages/sync.css", 2),
    "css/pages/remote": ("/static/css/pages/remote.css", 1),
    "css/pages/login": ("/static/css/pages/login.css", 1),
    "css/onboarding": ("/static/onboarding/onboarding.css", 5),
}

# 启动入口：所有页面共用同一模块，页面能力由入口模块导出的 page 描述决定。
BOOTSTRAP = ("/static/js/runtime/bootstrap.js", 4)

# 页面清单：入口模块 + 该页需要的样式；页面名称与 body[data-page] 一致（现有 CSS 仍使用它）。
# 组件样式排在页面样式之前，页面样式可覆盖组件的同名规则。
PAGES = {
    "overview": {"module": "xm/pages/overview",
                 "styles": ("css/components/progress-view", "css/pages/overview")},
    "inventory": {"module": "xm/pages/inventory",
                  "styles": ("css/components/sortable-list", "css/components/right-sidebar",
                             "css/components/column-settings", "css/components/item-form",
                             "css/components/item-info", "css/components/ops-forms",
                             "css/components/progress-view", "css/pages/inventory")},
    "items": {"module": "xm/pages/items",
              "styles": ("css/components/sortable-list", "css/components/right-sidebar",
                         "css/components/column-settings", "css/components/item-form",
                         "css/components/item-info", "css/components/progress-view",
                         "css/pages/catalog")},
    "spus": {"module": "xm/pages/spus",
             "styles": ("css/components/sortable-list", "css/components/right-sidebar",
                        "css/components/column-settings", "css/components/item-form",
                        "css/components/item-info", "css/components/progress-view",
                        "css/pages/catalog")},
    "fields": {"module": "xm/pages/fields",
               "styles": ("css/components/formula-editor", "css/components/progress-view",
                          "css/pages/catalog")},
    "movements": {"module": "xm/pages/movements",
                  "styles": ("css/components/progress-view", "css/pages/movements")},
    "history": {"module": "xm/pages/history",
                "styles": ("css/components/progress-view", "css/pages/history")},
    "shops": {"module": "xm/pages/shops",
              "styles": ("css/components/sortable-list", "css/components/progress-view",
                         "css/pages/shops")},
    "sync": {"module": "xm/pages/sync",
             "styles": ("css/components/progress-view", "css/pages/sync", "css/onboarding")},
    "settings": {"module": "xm/pages/settings",
                 "styles": ("css/components/progress-view",)},
    "remote": {"module": "xm/pages/remote",
               "styles": ("css/components/public-connection", "css/pages/remote")},
    "login": {"module": "xm/pages/login", "styles": ("css/pages/login",)},
    "onboarding": {"module": "xm/onboarding/first-use", "styles": ("css/onboarding",)},
}


def _asset_url(url: str, version: int) -> str:
    return f"{url}?v={version}"


def _page(template: str, key: str):
    spec = PAGES[key]
    bootstrap = {"url": _asset_url(*BOOTSTRAP)}
    import_map = {
        "imports": {name: _asset_url(url, version) for name, (url, version) in MODULES.items()}
    }
    styles = [{"url": _asset_url(*STYLES[name])} for name in spec["styles"]]

    async def render(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, template, {
            "import_map": import_map,
            "page_entry": spec["module"],
            "page_styles": styles,
            "bootstrap": bootstrap,
        })
    return render


router.get("/", response_class=HTMLResponse)(_page("overview.html", "overview"))
router.get("/inventory", response_class=HTMLResponse)(_page("inventory.html", "inventory"))
router.get("/items", response_class=HTMLResponse)(_page("items.html", "items"))
router.get("/spus", response_class=HTMLResponse)(_page("spus.html", "spus"))
router.get("/fields", response_class=HTMLResponse)(_page("fields.html", "fields"))
router.get("/movements", response_class=HTMLResponse)(_page("movements.html", "movements"))
router.get("/history", response_class=HTMLResponse)(_page("history.html", "history"))
router.get("/shops", response_class=HTMLResponse)(_page("shops.html", "shops"))

router.get("/sync", response_class=HTMLResponse)(_page("sync.html", "sync"))
router.get("/settings", response_class=HTMLResponse)(_page("settings.html", "settings"))
router.get("/remote", response_class=HTMLResponse)(_page("remote.html", "remote"))
router.get("/login", response_class=HTMLResponse)(_page("login.html", "login"))
router.get("/onboarding", response_class=HTMLResponse)(
    _page("onboarding/first-use.html", "onboarding"))
