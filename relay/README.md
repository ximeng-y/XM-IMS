# XM-IMS Linux VPS 中继服务

部署在 Linux VPS 上的轻量转发服务。XM-IMS 主机主动连接本服务，公网浏览器的请求
经本服务转发给主机；业务数据始终留在主机上。协议细节见同目录 `PROTOCOL.md`。

本服务只用 Python 3.12 标准库，不需要安装 FastAPI 或其它依赖，也不读写 XM-IMS 的
业务数据库。

## 1. 解包与运行

发行包 `XM-IMS-<版本>-linux-relay.zip` 解压后保留 `relay/` 目录，从解压目录的上一级
运行：

```bash
unzip XM-IMS-0.1.5-linux-relay.zip -d /opt/xm-relay
cd /opt/xm-relay
sudo mkdir -p /etc/xm-relay
python3 -B -m relay.main init-key --key-file /etc/xm-relay/relay.key
python3 -B -m relay.main run --key-file /etc/xm-relay/relay.key \
    --host 0.0.0.0 --port 8080 --public-url http://203.0.113.10:8080
```

- 需要 Python 3.12 及以上。
- `-B` 避免在包目录写 `__pycache__`。
- Key 文件放在包外（示例为 `/etc/xm-relay/relay.key`），不要打包进发行包，也不要提交进
  任何仓库。
- `--host` 默认 `127.0.0.1`、`--port` 默认 `8080`，只监听本机；公网直连需要显式指定
  `0.0.0.0`。

## 2. Key 管理

- `init-key` 只在文件不存在时生成，绝不覆盖已有文件；文件权限为 `0600`。
- Key 文件所在目录必须事先存在；服务不会替用户创建系统目录。
- 服务启动要求 Key 文件已存在，不会自动生成或自动轮换。
- 普通输出不显示 Key。只有显式加 `--show-key` 才显示一次：

  ```bash
  python3 -B -m relay.main init-key --key-file /etc/xm-relay/relay.key --show-key
  ```

- 轮换只能由用户手动执行。服务未运行时可以省略 `--pid`：

  ```bash
  python3 -B -m relay.main rotate-key --key-file /etc/xm-relay/relay.key
  ```

- 服务正在运行时必须提供明确的 PID：

  ```bash
  python3 -B -m relay.main rotate-key --key-file /etc/xm-relay/relay.key --pid 12345
  ```

  该命令原子替换 Key 文件后向该 PID 发送 `SIGHUP`。服务收到信号后立即重载 Key 并
  撤销旧会话，旧会话 token 与待转发请求同时失效。

- 如果发送信号失败，命令会明确报告「文件已更新但未通知服务」，不会虚报旧连接已撤销，
  也不会自动回滚已写入的文件。
- 服务重载时若 Key 文件读取失败，会同样撤销旧会话并禁用握手；修复文件后再次发送
  `SIGHUP` 即可。

## 3. 公网地址与 TLS

`--public-url` 是公网浏览器访问的 origin，只接受根路径：

- 允许 `http://` 或 `https://`、域名或 IP、可选端口；
- 不接受 URL 凭证、路径前缀、query 或 fragment。

三种常见部署：

1. **HTTP 直连**：`--public-url http://203.0.113.10:8080`，配合 `--host 0.0.0.0`。
   HTTP 是明文传输，仅适合内网或临时排查。
2. **直接 TLS**：同时提供证书与私钥，服务端用标准库 `ssl` 终止 TLS。

   ```bash
   python3 -B -m relay.main run --key-file /etc/xm-relay/relay.key \
       --host 0.0.0.0 --port 8443 \
       --public-url https://relay.example.com \
       --tls-cert /etc/letsencrypt/live/relay.example.com/fullchain.pem \
       --tls-key /etc/letsencrypt/live/relay.example.com/privkey.pem
   ```

   证书或私钥配置无效时启动直接失败，不会静默降级为 HTTP。

3. **已有 HTTPS 反向代理**：让服务只监听 `127.0.0.1:8080`，由 Nginx/Caddy 等转发到
   本机端口，`--public-url` 填反代的公网地址。反代需保留 `Authorization`、`Cookie`
   与请求体，并把 `/` 全部路径转发给本服务（包括 `/_xm_relay/v1`）。

需要加密时使用上面的 TLS 或已有 HTTPS 入口；HTTP 模式下 Cookie 与业务内容都是明文。

## 4. 可选 systemd 服务

仅作参考，本发行包不包含安装脚本，也不会自动部署：

```ini
[Unit]
Description=XM-IMS relay
After=network-online.target

[Service]
Type=simple
User=xm-relay
WorkingDirectory=/opt/xm-relay
ExecStart=/usr/bin/python3 -B -m relay.main run \
    --key-file /etc/xm-relay/relay.key \
    --host 0.0.0.0 --port 8080 \
    --public-url http://203.0.113.10:8080
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

轮换 Key 时用 `systemctl show -p MainPID --value xm-relay` 取到 PID，再执行
`rotate-key --pid`。

## 5. 运行行为

- 没有主机会话时服务被动待命：不启动心跳线程，不周期轮询任何远端。
- 正确 Key 建立唯一主机会话；错误 Key 直接拒绝，其他主机不能抢占已有会话。
- 心跳每 60 秒一次，30 秒内未确认即判定断联并撤销会话。
- 单个浏览器请求最长等待 600 秒；超时返回 504，但主机侧业务是否已执行需由主机判定，
  中继不会重放请求。
- 服务日志只记录状态码与耗时，不记录 URL、query、Key、token、Cookie 或请求体。

## 6. 容量参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--max-body-bytes` | 16 MiB | 单个业务请求或响应 body 上限 |
| `--max-results-bytes` | 32 MiB | `results` 请求 JSON 上限 |

超过上限返回 413。小型控制请求体上限固定 8 KiB。
