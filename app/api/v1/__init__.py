"""/api/v1 路由汇总（版本化前缀，未来规范变更时升级 v2）

认证与账号路由只在这里注册一次；业务路由在前，主机维护类路由在后。
"""
from fastapi import APIRouter

from . import (accounts, audit_logs, auth, fields, inventory, items, onboarding,
               operation_history, overview, remote, shops, spus, sync, update,
               view_settings)

router = APIRouter()
router.include_router(auth.router)
router.include_router(accounts.router)
router.include_router(remote.router)
router.include_router(shops.router)
router.include_router(spus.router)
router.include_router(fields.router)
router.include_router(items.router)
router.include_router(inventory.router)
router.include_router(overview.router)
router.include_router(operation_history.router)
router.include_router(audit_logs.router)
router.include_router(view_settings.router)
router.include_router(update.router)
router.include_router(sync.router)
router.include_router(onboarding.router)
