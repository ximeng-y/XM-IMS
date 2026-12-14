# XM-IMS 中继协议 v1

本文是中继服务与主机客户端（#125）之间的权威合同。主机客户端直接按本文实现，
不需要重新设计服务端；两侧的时间、错误码与头部规则以本文为准。

- 协议版本：`1`
- 传输：HTTP/1.1
- 控制区域：`/_xm_relay/v1`
- 编码：JSON（UTF-8），二进制内容用 base64

## 1. 角色与寻址

服务端主动监听一个地址（默认 `127.0.0.1:8080`），`public_url` 是公网浏览器访问的
origin，支持域名或 IP、HTTP 或 HTTPS、可选端口。`public_url` 只接受根路径：
不接受 URL 凭证、业务路径前缀、query 或 fragment。服务端不会自动增加路径前缀。

主机通过握手建立会话，之后仅使用控制接口收消息、提交结果与确认心跳。主机不需要
公网可路由地址，也不需要开放入站端口。公网浏览器不持有服务端 Key 或会话 token；
浏览器身份由主机侧的现有登录体系验证。

一个服务端同一时刻只允许一个活动主机会话。该会话可以同时服务多个浏览器请求。

## 2. 错误结构

所有失败响应统一为：

```json
{"error": {"code": "SESSION_BUSY", "message": "已有活动主机，不能抢占"}}
```

| HTTP | code | 含义 |
|---|---|---|
| 400 | `BAD_REQUEST` | JSON、字段、base64 或头部格式不合法（含头部无法写出） |
| 400 | `PROTOCOL_VERSION_UNSUPPORTED` | 协议版本不是 1 |
| 401 | `KEY_REJECTED` | 握手 body 中的 Key 不正确 |
| 401 | `SESSION_INVALID` | 缺少或无效的会话 token |
| 403 | — | 本协议不使用 403 |
| 404 | `UNKNOWN_CONTROL_PATH` | `/_xm_relay/v1` 下未知路径，不会转发给主机 |
| 405 | `METHOD_NOT_ALLOWED` | 控制路径不支持该方法 |
| 409 | `SESSION_BUSY` | 已有活动主机会话，不能抢占 |
| 409 | `POLL_IN_PROGRESS` | 同一会话已有一个等待中的 poll |
| 409 | `ACK_UNKNOWN_HEARTBEAT` | 没有等待该 `heartbeat_id` 的确认 |
| 413 | `PAYLOAD_TOO_LARGE` | 请求体超过配置上限 |
| 503 | `KEY_UNAVAILABLE` | Key 文件加载失败，握手已禁用 |
| 503 | `NO_ACTIVE_HOST` | 当前没有活动主机 |
| 503 | `SESSION_REVOKED` | 会话已撤销（断开、Key 轮换、心跳超时或退出） |
| 504 | `BUSINESS_TIMEOUT` | 主机未在 600 秒内返回响应 |
| 500 | `INTERNAL_ERROR` | 服务端内部错误 |

客户端应据此区分：错误 Key（401 `KEY_REJECTED`）、主机占用（409 `SESSION_BUSY`）、
网络异常（连接失败或超时）与旧会话失效（503 `SESSION_REVOKED` / 401
`SESSION_INVALID`）。

## 3. 控制接口

### 3.1 `POST /_xm_relay/v1/handshake`

请求：

```json
{"key": "<服务端 Key>", "protocol_version": 1}
```

成功返回：

```json
{
  "session_id": "…",
  "session_token": "…",
  "public_url": "https://relay.example.com",
  "heartbeat_interval": 60,
  "heartbeat_timeout": 30,
  "next_heartbeat_in": 60
}
```

- Key 只出现在握手 body 中，不得放入 URL、请求头或日志。
- `session_token` 是安全随机值，只存服务端内存，除握手外的所有控制接口通过
  `Authorization: Bearer <session_token>` 提交。
- 正确 Key 的第二个握手在有活动主机时返回 409 `SESSION_BUSY`，不能抢占。
- 错误 Key 返回 401 `KEY_REJECTED`，且不影响已有会话。
- 超时的旧会话先被清理，之后才允许新的握手。

### 3.2 `GET /_xm_relay/v1/poll`

`Authorization: Bearer <session_token>`。最长等待 25 秒：

```json
{"messages": []}
```

超时没有消息时返回空数组。有消息时数组元素是第 4 节的 `http_request` 或心跳消息，
心跳排在最前。同一会话只允许一个等待中的 poll；第二个并发 poll 返回 409
`POLL_IN_PROGRESS`。`ack`、`results` 与 `disconnect` 不受该 poll 阻塞。

### 3.3 `POST /_xm_relay/v1/results`

```json
{"results": [
  {"id": "<请求 id>", "status": 200, "headers": [["Content-Type", "text/html"]],
   "body_base64": ""}
]}
```

返回：

```json
{"accepted_ids": ["…"], "ignored_ids": ["…"]}
```

- 服务端先校验整批结构，再提交；任一条不合法则整批拒绝（400）。
- 只有属于当前会话、仍在等待中的 `id` 会被接受。
- 迟到、已取消、已完成的 `id` 进入 `ignored_ids`，不会恢复请求。
- 一条消息可以携带多条结果。

### 3.4 `POST /_xm_relay/v1/ack`

```json
{"heartbeat_id": "<心跳 id>"}
```

成功返回 `{"acknowledged": true}`。迟到或未知的 `heartbeat_id` 返回 409
`ACK_UNKNOWN_HEARTBEAT`。

### 3.5 `POST /_xm_relay/v1/disconnect`

请求体为空 JSON 对象 `{}`，返回：

```json
{"disconnected": true}
```

服务端立即失效 token、清空待转发请求，并唤醒控制 poll 与所有未完成的浏览器请求
（后者得到 503）。服务端进程继续运行并回到被动待命状态。

## 4. 转发消息

### 4.1 HTTP 请求消息（服务端 → 主机）

```json
{
  "type": "http_request",
  "id": "…",
  "method": "GET",
  "raw_path": "/api/v1/items",
  "query_string": "page=1",
  "headers": [["Cookie", "…"], ["X-Shop-Id", "…"]],
  "body_base64": "",
  "scheme": "https",
  "host": "relay.example.com"
}
```

- `id` 唯一，主机必须在响应中原样带回。
- `raw_path` 保持浏览器发送时的转义形式；`query_string` 不含 `?`，无 query 时为空串。
- `headers` 为二维 `[name, value]` 列表，保留重复项。
- `body_base64` 为空字符串表示空 body。
- `scheme`、`host` 取自配置的公网 origin，不取自浏览器请求头。
- 所有非控制路径都使用本规则，包括页面、登录、静态资源与业务 API。

### 4.2 HTTP 响应（主机 → 服务端）

```json
{"id": "…", "status": 200, "headers": [["Set-Cookie", "a=1"], ["Set-Cookie", "b=2"]],
 "body_base64": "…"}
```

- `status` 为 100–599 的整数。
- `headers` 与请求消息同构，`Set-Cookie` 等重复头必须逐条列出。
- `body_base64` 为空字符串表示空 body。

## 5. 头部规则

### 5.1 必须剥离

- 逐跳头：`Connection`、`Keep-Alive`、`Proxy-Authenticate`、`Proxy-Authorization`、
  `TE`、`Trailer`、`Transfer-Encoding`、`Upgrade`、`Proxy-Connection`。
- `Connection` 头中逐条点名的头。
- 公网请求上的 `Host`：主机应以消息的 `host` 字段为准。
- 公网请求上的内部身份头：`X-XM-Internal-*`、`X-XM-Relay-*`、`Forwarded`、
  `X-Forwarded-*`、`X-Real-IP`。

主机侧的 `X-XM-Internal-Context` / `X-XM-Internal-Signature` 由 #121 在本机生成，
不能被公网浏览器透传成可信来源。业务头 `X-Shop-Id` 保留。

### 5.2 必须保留

Cookie、Origin、重复的 `Set-Cookie`（不转字典、不逗号拼接）、`Location`、
`Content-Type`、`Content-Encoding` 等端到端头。

### 5.3 头部可写出

- 头部名称与值都必须是可写出的 HTTP 头部文本：服务端按 latin-1 严格编码写出，
  因此不接受含非 latin-1 字符的名称或值（例如中文值）。
- 该检查在 `results` 整批校验阶段完成，任一条不可写出即整批返回 400，不会出现
  响应写到一半才失败、浏览器拿不到响应的情况。

### 5.4 长度与 body

- 普通响应按实际 body 重新生成 `Content-Length`。
- `HEAD` 与 `304` 保留资源长度元信息或省略，不自动填零。
- `204` 不发送 body。
- 适配层读取并解码普通或合法 chunked 请求体，协议里只传完整 base64 body。
- 本版本不提供流式、TCP、`CONNECT` 或 WebSocket 隧道。

## 6. 心跳与时间合同

| 项目 | 值 |
|---|---|
| 心跳间隔 | 60 秒 |
| 心跳确认超时 | 30 秒 |
| poll 最长等待 | 25 秒 |
| 业务响应等待 | 600 秒 |

心跳消息：

```json
{"type": "heartbeat", "heartbeat_id": "…", "next_heartbeat_in": 60}
```

- 首次到期为握手后 60 秒；每次心跳被 poll 实际取走后，以该时刻 + 60 秒安排下一次。
- 服务端使用单调时钟与相对时长，`next_heartbeat_in` 与真实下一期限一致。
- 心跳优先于业务请求投递。
- 服务端从 poll 取走心跳的时刻起 30 秒未收到对应 `ack`，即撤销会话。
- 心跳到应生成时刻后 30 秒仍未被 poll 取走，同样撤销，不能无限占用会话。
- 其它请求或 `results` 不能代替 `ack`，也不能延长心跳期限。
- 主机按 `next_heartbeat_in` 计算下次预期；预期时刻后 30 秒未收到心跳即判定断联。
- 业务转发等待 600 秒与 poll 25 秒、心跳 60/30 秒互不影响；心跳不能等待某个业务
  任务结束。

## 7. 会话撤销

以下情况共用同一撤销流程：`disconnect`、Key 轮换（SIGHUP）、两类心跳超时、服务退出。

撤销时服务端立即：

1. 失效 `session_token`；
2. 清空当前待转发队列；
3. 唤醒控制 poll 与所有未完成的浏览器请求（后者返回 503）；
4. 回到被动待命状态（服务退出除外）。

主机断开不会关闭服务端进程。600 秒超时只表示中继未收到主机响应，不代表主机侧
业务已回滚；中继不会自动重放浏览器请求。

## 8. 容量

| 项目 | 默认 |
|---|---|
| 单个业务 body | 16 MiB |
| `results` JSON | 32 MiB |
| 小型控制 body | 8 KiB |
| poll 批次（按编码后大小，心跳优先） | 20 MiB |

超限返回 413 `PAYLOAD_TOO_LARGE`。可分别通过 `--max-body-bytes` 与
`--max-results-bytes` 调整。本版本不提供访问者配额或企业级限流。

## 9. 主机客户端要点（#125）

1. 启动后携带 Key 握手；保存 `session_token` 与 `public_url`。
2. 循环 poll；收到心跳立即 `ack`，并按 `next_heartbeat_in` 校验服务端是否按时送达。
3. 收到 `http_request` 后在本地执行，并把结果按 4.2 结构提交到 `results`。
4. 不得因控制连接重试而重放已提交结果；同一 `id` 只提交一次。
5. 收到 503 `SESSION_REVOKED` / 401 `SESSION_INVALID` 时应重新握手，而不是继续
   使用旧 token；重新握手前不要重发未完成的浏览器请求。
