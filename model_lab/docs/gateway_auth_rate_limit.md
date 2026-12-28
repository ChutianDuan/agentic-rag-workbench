# 网关鉴权、限流与流式连接

[技术手册](README.md) · [API 契约](api.md) · [运行配置](environment.md)

## 请求顺序

```mermaid
flowchart TB
    C[请求] --> Q{探活或预检}
    Q -->|是| H[健康结果或跨域头]
    Q -->|否| A{服务密钥有效}
    A -->|否| U[401]
    A -->|是或关闭鉴权| I[IP 窗口]
    I --> P[身份窗口]
    I -->|超额| R[429]
    P -->|超额| R
    P -->|通过| S{流式请求}
    S -->|否| E[业务处理]
    S -->|是| L{流槽位可用}
    L -->|否| R
    L -->|是| F[订阅上游事件]
```

[GatewayRoutes.cc](../application/gateway/src/GatewayRoutes.cc)登记公开路径。`GET /health` 免鉴权和限流。已注册端点的跨域预检 `OPTIONS` 返回 204，响应向浏览器暴露 `X-User-Message-ID` 和 `Retry-After`。网关会响应请求的 Origin 和预检头，允许跨域调用。面向外部网络前应在可信入口限制允许的来源、协议和路径，保护内部 API 和开发服务器。

## 服务凭据

[GatewaySecurity.cc](../application/gateway/src/common/GatewaySecurity.cc)从环境读取密钥列表。`GATEWAY_AUTH_ENABLED` 留空时，只要密钥列表非空就启用鉴权。列表无法解析出有效密钥时拒绝受保护请求。显式设为 `true` 却不配置任何密钥时，需要鉴权的请求均被拒绝。`GATEWAY_API_KEYS` 使用逗号分隔多个 `名称=密钥`。也可以用不含等号的裸密钥，这时限流身份由网关计算。名称是限流身份，配置时使用稳定的服务名称，不把明文密钥当成名称。

网关先读 `GATEWAY_API_KEY_HEADER` 指定的请求头，默认 `X-API-Key`。该头为空时才读 `Authorization: Bearer …`。工作台通过“设置”在内存中保存密钥。自定义头要让 Vite 的 `VITE_GATEWAY_KEY_HEADER` 与网关匹配。不要把密钥写进前端构建变量、URL、截图或版本库。

**授权边界。** 网关密钥授予服务访问权。浏览器切换用户、指定 `user_id` 或传入 `X-User-Id` 均不验证个人身份。检索使用会话所属用户检查文档范围，但按编号访问资源仍需上游完成身份认证和资源级授权。任务和监控是全局视角。多租户部署需要在可信层绑定身份、资源归属和访问策略。

## 固定窗口限流

Redis 端脚本在一次调用中完成递增、首次设置过期时间和查询剩余时间。先检查连接 IP，再检查 `X-User-Id` 或密钥对应的服务身份，两者均为空时只有 IP 维度。单个固定窗口最多接受对应配额内的请求，跨窗口边界可能出现短时突发。

| 配置项 | 默认值 | 检查要点 |
| --- | --- | --- |
| `GATEWAY_RATE_LIMIT_ENABLED` | `true` | 关闭时不会计数 |
| `GATEWAY_RATE_LIMIT_WINDOW_SECONDS` | 60 | 固定窗口长度，单位秒 |
| `GATEWAY_RATE_LIMIT_IP_LIMIT` | 120 | 多用户共用出口时会共享该配额 |
| `GATEWAY_RATE_LIMIT_USER_LIMIT` | 60 | 仅在存在身份时检查 |
| `GATEWAY_RATE_LIMIT_REDIS_PREFIX` | `rag_gateway:rate_limit` | 隔离不同环境的计数 |
| `GATEWAY_RATE_LIMIT_FAIL_OPEN` | `false` | Redis 故障返回 503，设为 true 时记录告警并放行 |
| `GATEWAY_TRUST_X_FORWARDED_FOR` | `false` | 仅在可信代理负责覆盖来源头时启用 |

| HTTP 状态 | `code` | 客户端处理 |
| --- | --- | --- |
| 401 | `UNAUTHORIZED` | 检查请求头、目标网关和凭据配置 |
| 429 | `RATE_LIMITED` | 读取 `Retry-After`，减少轮询和并发。命令行可检查 `X-RateLimit-*` |
| 503 | `RATE_LIMIT_UNAVAILABLE` | 核对 Redis 连接、超时与网关日志 |
| 429 | `4290` | 活跃流已满。等待已有连接释放，避免立即重复发起 |

所有非流式响应含 `code`、`message`、`data`。错误码既可能是整数，也可能是字符串。前端 [apiClient.ts](../application/frontend/src/services/apiClient.ts) 同时检查 HTTP 状态和响应体。

## SSE 资源边界

[StreamChatHandler](../application/gateway/src/handlers/StreamChatHandler.cc) 校验 HTTP/1.1 持久连接、请求体和游标。普通 Chat 和 Agent 共用 `GATEWAY_MAX_STREAMS`，默认 64。单个订阅对应后台线程和阻塞式 [libcurl 上游连接](../application/gateway/src/clients/PythonSSEClient.cc)。订阅结束后释放槽位。浏览器断开时，Python 中的生成任务可继续运行。

- `GATEWAY_SSE_CONNECT_TIMEOUT_SECONDS` 默认 10 秒。低速条件由 `GATEWAY_SSE_UPSTREAM_IDLE_TIMEOUT_SECONDS` 和 `GATEWAY_SSE_UPSTREAM_LOW_SPEED_BYTES` 控制，默认连续 120 秒低于每秒 1 字节。`GATEWAY_SSE_CURL_BUFFER_BYTES` 默认 1024 字节。
- `GATEWAY_SSE_EMIT_GATEWAY_METRICS=true` 时，初次订阅可从 `id: 0` 的 `gateway_metrics` 观察网关等待上游首批数据的耗时。该时间与用户看到第一个正文字符的时间可能不同。携带 `Last-Event-ID` 续传时省略此帧。
- [SseRelay](../application/gateway/src/clients/SseRelay.cc) 检查帧和编号。发送 `done` 或 `error` 后结束流。代理到网关时不得强制 `Connection: close`，应避免缓冲事件。参见[Vite 代理设置](../application/frontend/vite.config.ts)与[重连契约](api.md#5-sse-与断线续传)。

## 最小检查

选用独立测试网关，配置服务密钥，保持 Redis 可用。下面使用 Bash 从终端读取密钥，经标准输入传入 curl。将 `GATEWAY_BASE_URL` 指向目标网关。

```bash
gateway=${GATEWAY_BASE_URL:-http://127.0.0.1:8080}
curl -si "$gateway/health"
curl -si "$gateway/v1/users/latest?limit=1"
read -rs -p '测试网关密钥 ' test_key
printf '%s: %s\n' "${GATEWAY_API_KEY_HEADER:-X-API-Key}" "$test_key" |
  curl -si -H @- "$gateway/v1/users/latest?limit=1"
unset test_key
```

预期依次为探活结果、401 和 200。要核对配额，在专用测试实例上配置 60 秒窗口、用户上限 2、IP 上限大于 3，连续发出 3 次合法用户查询。第三次应得到 429，响应含正数 `Retry-After`。
