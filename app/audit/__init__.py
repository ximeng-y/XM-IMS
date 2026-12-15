"""两类严格分开的记录：业务操作历史与主机级 Audit Logs。

- 业务操作历史来自各店铺库的 movements 与 audit_log，随业务快照保存
- 主机级 Audit Logs 记录账号、权限、配置与登录登出，存放于主机本地 JSONL，
  不随 active.json 切换，也不进入业务 Git

包入口保持轻量：导入时不打开文件、不安装记录器。
"""
